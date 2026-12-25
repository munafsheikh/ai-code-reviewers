#!/usr/bin/env bash
# The GitHub Action's steps as one script, so the same review runs on any machine with Docker and git.
#   acr-review.sh diff|image|runtime|review|comment|stop
# action.yml calls these in order; `docker compose run --rm dev pipeline ci.review-code` does the same
# locally. Inputs are the environment variables action.yml sets. Results go to $GITHUB_OUTPUT and
# $GITHUB_STEP_SUMMARY when set, and always to $OUT.
set -euo pipefail
ACTION_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${GITHUB_OUTPUT:=/dev/null}" "${GITHUB_STEP_SUMMARY:=/dev/null}" "${GITHUB_SERVER_URL:=https://github.com}"
: "${GITHUB_REPOSITORY:=munafsheikh/ai-code-reviewers}" "${OUT:=acr-review}" "${HEAD_REF:=HEAD}"
: "${PROFILE:=balanced}" "${BASE:=}" "${PATHS:=}" "${IMAGE:=}" "${POLICY:=}" "${MODEL:=}" "${CLASSIFY:=false}" "${SKILLS:=}"
: "${MIN_CONFIDENCE:=}" "${INSTRUCTIONS:=}" "${MERGE:=}" "${LANES:=}" "${MODELS:=}" "${LLM_MODEL:=}" "${ACR_INSTRUCTIONS:=}"
DIFF="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/acr.diff"

diff_() {   # $BASE...$HEAD_REF, limited to $PATHS -> $DIFF
  # A new branch's push has an all-zero "before": review against the default branch instead.
  if [[ "$BASE" =~ ^0+$ ]]; then BASE="${DEFAULT_BRANCH:-main}"; fi
  if [[ "$BASE" =~ ^[0-9a-f]{40}$ ]]; then
    git cat-file -e "$BASE^{commit}" 2>/dev/null || git fetch --no-tags --depth=200 origin "$BASE"
    base_rev="$BASE"
  else
    git fetch --no-tags --depth=200 origin "$BASE"
    base_rev="origin/$BASE"
  fi
  git cat-file -e "$HEAD_REF^{commit}" 2>/dev/null || git fetch --no-tags --depth=200 origin "$HEAD_REF"
  HEAD_REF_RESOLVED=$(git rev-parse "$HEAD_REF")
  read -r -a specs <<< "$PATHS"
  git -c core.fsmonitor=false diff --no-color --no-ext-diff --no-textconv "$base_rev...$HEAD_REF_RESOLVED" -- "${specs[@]}" > "$DIFF"
  echo "diff lines: $(wc -l < "$DIFF")"
}

image() {   # $IMAGE, or build it from this action's source
  if [ -z "$IMAGE" ]; then
    IMAGE="acr-reviewer:action-$(git -C "$ACTION_PATH" rev-parse --short HEAD 2>/dev/null || echo local)"
    docker build -q -f "$ACTION_PATH/../../infrastructure/docker/Dockerfile" -t "$IMAGE" "$ACTION_PATH/../.."
  else
    docker pull -q "$IMAGE"
  fi
  echo "image=$IMAGE" >> "$GITHUB_OUTPUT"
}

runtime() {   # start $RUNTIME_IMAGE and make sure it has $MODELS
  docker network create acr-net >/dev/null 2>&1 || true
  if [ "$(docker inspect -f '{{.State.Running}}' llm-runtime 2>/dev/null)" != true ]; then  # lanes on one machine share it
    docker rm -f llm-runtime >/dev/null 2>&1 || true
    docker run -d --name llm-runtime --network acr-net -v acr-models:/root/.ollama "$RUNTIME_IMAGE" >/dev/null
  fi
  for i in $(seq 1 30); do docker exec llm-runtime ollama list >/dev/null 2>&1 && break; sleep 2; done
  # A runtime image with the models baked in (munafsheikh/ai-code-reviewers-runtime) needs no pull.
  have=$(docker exec llm-runtime ollama list | awk 'NR>1 {print $1}')
  for m in $MODELS; do
    case " $(echo $have) " in *" $m "*|*" $m:latest "*) echo "$m: already in the image"; continue;; esac
    for attempt in 1 2 3; do docker exec llm-runtime ollama pull "$m" && break || sleep $((attempt * 5)); done
  done
  docker exec llm-runtime ollama list
}

review() {   # review $DIFF, or merge the lanes in $MERGE -> $OUT/review.{json,sarif,md,txt}
  set +e   # the reviewer's exit code is handled below
  mkdir -p "$OUT"
  # The container writes to $OUT as the folder's owner: this user, or the checkout's owner when run as root.
  owner="$(id -u):$(id -g)"
  if [ "$(id -u)" = 0 ]; then
    owner="$(stat -c %u:%g .)"
    [ "${owner%%:*}" != 0 ] || owner=10001:10001
    chown "$owner" "$OUT"
  fi
  if [ -n "$MERGE" ]; then
    mounts=(); files=(); i=0
    for f in $MERGE; do mounts+=(-v "$PWD/$f:/in/$i.json:ro"); files+=("/in/$i.json"); i=$((i + 1)); done
    [ "$i" -gt 0 ] || { echo "::error::merge-results matched no files"; exit 2; }
    args=(merge "${files[@]}" --format json,sarif,markdown,legacy --out-dir /out --stdout markdown)
    [ -n "$LANES" ] && args+=(--names "$LANES")
    [ -n "$MIN_CONFIDENCE" ] && args+=(--min-confidence "$MIN_CONFIDENCE")
    [ -n "$POLICY" ] && args+=(--policy "$POLICY")
    docker run --rm --user "$owner" --read-only --cap-drop ALL --security-opt no-new-privileges:true --network none \
      --tmpfs /tmp -v "$PWD/$OUT:/out" "${mounts[@]}" "$IMAGE" "${args[@]}" 2> "$OUT/review.log"
    code=$?
  else
    HEAD_REF_RESOLVED=$(git rev-parse "$HEAD_REF")
    net=(); docker network inspect acr-net >/dev/null 2>&1 && net=(--network acr-net)
    args=(review --profile "$PROFILE" --format json,sarif,markdown,legacy --out-dir /out --stdout markdown -v
          --revision "$HEAD_REF_RESOLVED" --repository "$GITHUB_SERVER_URL/$GITHUB_REPOSITORY")
    [ -n "$POLICY" ] && args+=(--policy "$POLICY")
    [ -n "$MODEL" ] && args+=(--model "$MODEL")
    [ -n "$SKILLS" ] && args+=(--skills "$SKILLS")
    [ -n "$MIN_CONFIDENCE" ] && args+=(--min-confidence "$MIN_CONFIDENCE")
    cmounts=()
    if [ "$CLASSIFY" = "true" ]; then  # classifier stage: its only output is the file the review reads
      cargs=(classify --profile "$PROFILE" -v)
      [ -n "$SKILLS" ] && cargs+=(--skills "$SKILLS")
      docker run --rm -i "${net[@]}" --read-only --cap-drop ALL --security-opt no-new-privileges:true \
        --tmpfs /tmp -e ACR_MODEL_HOST=http://llm-runtime:11434 -e ACR_CACHE_DIR=/tmp/acr-cache \
        ${LLM_MODEL:+-e LLM_MODEL="$LLM_MODEL"} "$IMAGE" "${cargs[@]}" \
        < "$DIFF" > "$OUT/classification.json" 2>> "$OUT/review.log" \
        || { echo "::error::classifier stage failed (exit $?)"; exit 2; }
      cmounts=(-v "$PWD/$OUT/classification.json:/in/classification.json:ro")
      args+=(--classification /in/classification.json)
    fi
    # Added to any instructions baked into the image (/etc/acr/instructions.d), not instead of them.
    imounts=(); n=0
    for f in $INSTRUCTIONS; do
      [ -f "$f" ] || { echo "::error::instructions file not found: $f"; exit 2; }
      target="/opt/acr-action/instructions/$n-$(basename "$f")"
      imounts+=(-v "$PWD/$f:$target:ro"); args+=(--instructions "$target"); n=$((n + 1))
    done
    docker run --rm -i --user "$owner" "${net[@]}" --read-only --cap-drop ALL --security-opt no-new-privileges:true \
      --tmpfs /tmp -v "$PWD/$OUT:/out" -e ACR_MODEL_HOST=http://llm-runtime:11434 \
      -e ACR_CACHE_DIR=/tmp/acr-cache \
      -e ACR_RUN_URL="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/${GITHUB_RUN_ID:-0}" \
      ${LLM_MODEL:+-e LLM_MODEL="$LLM_MODEL"} ${ACR_INSTRUCTIONS:+-e ACR_INSTRUCTIONS} "${imounts[@]}" "${cmounts[@]}" \
      "$IMAGE" "${args[@]}" < "$DIFF" 2>> "$OUT/review.log"
    code=$?
  fi
  cat "$OUT/review.log" >&2
  read -r gate degraded < <(docker run --rm -i --entrypoint python "$IMAGE" -c \
    'import json,sys; r=json.load(sys.stdin); print(r["gate"]["status"], str(r["run"]["degraded"]).lower())' \
    < "$OUT/review.json" 2>/dev/null || echo "error true")
  echo "exit_code=$code" >> "$GITHUB_OUTPUT"
  echo "gate=$gate" >> "$GITHUB_OUTPUT"
  echo "degraded=$degraded" >> "$GITHUB_OUTPUT"
  [ -f "$OUT/review.md" ] && cat "$OUT/review.md" >> "$GITHUB_STEP_SUMMARY"
  exit 0
}

comment() {   # create or update the report comment on pull request $PR_NUMBER (needs $GH_TOKEN)
  docker run --rm -i --network host --entrypoint python -e GH_TOKEN -e GITHUB_API_URL -e PR_NUMBER -e GITHUB_REPOSITORY="$GITHUB_REPOSITORY" \
    -v "$ACTION_PATH/pr_comment.py:/pr_comment.py:ro" "$IMAGE" /pr_comment.py \
    < <(cat "$OUT/review.md" 2>/dev/null || echo 'Review did not produce a report; see job logs.')
}

stop() { docker rm -f llm-runtime >/dev/null 2>&1 || true; }

case "${1:-}" in
  diff) diff_ ;;
  image | runtime | review | comment | stop) "$1" ;;
  *) sed -n '2,6p' "$0" >&2; exit 2 ;;
esac
