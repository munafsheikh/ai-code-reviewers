# Getting started

You need Docker, and Compose v2 for the full stack. You do not need an account or an API key.
After you download the images, you do not need the internet either.

Steps 1 and 2 give you a working review. The other steps are extras.

## The images

| Image | What it is | Use it to |
|---|---|---|
| `munafsheikh/ai-code-reviewers:0.15.0` | The reviewer: CLI, HTTP service, rules, skills, policies | Review a diff, run the service, gate CI |
| `munafsheikh/ai-code-reviewers-classifier:0.15.0` | The classifier stage: decides which kinds of review each file needs | Use the model only on the files that need it ([classifier stage](customize.md#classifier-stage)) |
| `munafsheikh/ai-code-reviewers-change-classifiers:0.15.0` | The change classifiers: say what a change touches (docs, tickets, database, tests, coverage) | Decide how closely to review a change ([change classifiers](customize.md#change-classifiers)) |
| `munafsheikh/ai-code-reviewers-mcp:0.15.0` | The reviewer as tools for AI agents, over MCP | [Connect your agent](mcp.md) |
| `munafsheikh/ai-code-reviewers-runtime:0.15.0` | Ollama (CPU build) with `qwen2.5-coder:1.5b` baked in | Give the reviewer a local model; never downloads at run time |
| `munafsheikh/ai-code-reviewers-base:0.15.0` | Python slim + non-root user, shared by the others | Build your own images on the same layers |
| `munafsheikh/ai-code-reviewers-toolbox:0.15.0` | Pinned development tooling | Contribute to this project (the `dev` Compose service) |
| `munafsheikh/ai-code-reviewers-fake-runtime:0.15.0` | Deterministic model stand-in | End-to-end tests without model weights |

All images are multi-arch (amd64, arm64) and signed. The reviewer is also published, signed
and attested, as `ghcr.io/munafsheikh/ai-code-reviewers`.

## Step 1: pull the images (the only step that needs a network)

```bash
docker pull munafsheikh/ai-code-reviewers:0.15.0
docker pull munafsheikh/ai-code-reviewers-runtime:0.15.0     # ~1.2 GB: Ollama (CPU) + model weights
```

If the machine has no internet, pull the images on another one and copy them across:

```bash
docker save munafsheikh/ai-code-reviewers:0.15.0 munafsheikh/ai-code-reviewers-runtime:0.15.0 | gzip > acr.tgz
docker load < acr.tgz     # on the machine without internet
```

## Step 2: your first review (rules only, seconds)

From any Git repository, review your branch against `main`:

```bash
git diff main... | docker run --rm -i --read-only --network none \
  munafsheikh/ai-code-reviewers:0.15.0 review --profile offline
```

`--network none` gives the container no network at all. The `offline` profile uses only the
rules, so it does not need one.

The command prints a Markdown report. The exit code is the verdict:

| Exit code | Meaning |
|---|---|
| `0` | pass or warn (minor findings only) |
| `1` | blocked: fix the findings, or record an exception with an expiry date |
| `2` | could not review (bad input, or a strict policy with the model unavailable) |

To save the report in every format, add `--format json,sarif,markdown,legacy --out-dir out/`.
GitHub code scanning accepts the SARIF file.

## Step 3: add the local model

Start the model on a private network with no internet access. Then review with it:

```bash
docker network create --internal acr
docker run -d --name llm-runtime --network acr --read-only --tmpfs /tmp \
  munafsheikh/ai-code-reviewers-runtime:0.15.0

git diff main... | docker run --rm -i --read-only --network acr \
  -e ACR_MODEL_HOST=http://llm-runtime:11434 \
  munafsheikh/ai-code-reviewers:0.15.0 review --profile balanced
```

The report now says `Models: qwen2.5-coder:1.5b`. Model findings are marked as *hypotheses*.

If the model is not running, you still get the rule findings and the report says `degraded`.
To fail instead, add `--policy strict`.

A profile sets the balance between speed and depth:

| Profile | Model | Use |
|---|---|---|
| `offline` | none | fastest; deterministic rules only |
| `fast` | 0.5B, one call | pre-commit |
| `balanced` | 1.5B | default for pull requests |
| `deep`, `laptop`, `gpu` | 4B to 14B | scheduled or release reviews |
| `legacy` | as configured | Firefly `ReviewGate.java` compatibility |

Larger models need a runtime with them baked in: see [Customize reviews](customize.md#use-a-different-model).

## Step 4 (optional): the stack with Compose

[`examples/compose/compose.yaml`](https://github.com/munafsheikh/ai-code-reviewers/blob/main/examples/compose/compose.yaml)
runs the same two containers on an internal network. It also reads your team instructions from
`./instructions.d`:

```bash
curl -sSLO https://raw.githubusercontent.com/munafsheikh/ai-code-reviewers/main/examples/compose/compose.yaml
mkdir -p instructions.d
docker compose up -d --wait
git diff main... | docker compose run --rm -T reviewer review
docker compose down
```

To build the same stack from source, run `docker compose --profile model up -d --build` in a
checkout of this repository. The model is downloaded once, during the build.

## Step 5 (optional): the HTTP service

The service joins two networks:

- a normal network, which publishes the port on `127.0.0.1` only;
- the internal `acr` network, where it reaches the model.

The model stays on the internal network only.

```bash
docker network create acr-edge
docker run -d --name acr --network acr-edge -p 127.0.0.1:8088:8088 --read-only --tmpfs /tmp \
  -e ACR_MODEL_HOST=http://llm-runtime:11434 \
  munafsheikh/ai-code-reviewers:0.15.0 serve
docker network connect acr acr
curl -s --data-binary @change.patch http://127.0.0.1:8088/v1/review        # JSON result
curl -s http://127.0.0.1:8088/readyz                                       # ready (model reachable)?
```

| Endpoint | Use |
|---|---|
| `POST /v1/review` | Review a diff. Size and parallel requests are limited |
| `/healthz` | Is the service running? |
| `/readyz` | Is the model reachable? |
| `/metrics` | Prometheus metrics |

The reviewer only contacts hosts on its allowed list, even on the normal network
(see [Prove your code stays local](privacy.md)).

## Step 6: gate pull requests in CI

On GitHub Actions, this action reviews the pull request, adds a comment and uploads the SARIF
report. The job fails when the review blocks.

```yaml
permissions: {contents: read, pull-requests: write, security-events: write}
jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: {fetch-depth: 0}
      - uses: munafsheikh/ai-code-reviewers/integrations/github@v0.15.0
        with:
          profile: balanced          # runtime defaults to the image with the model baked in
          require-model: 'true'      # fail instead of silently falling back to rules
```

Large reviews can run in parallel lanes. Run the action once per lane with `skills:`, then
combine the results with `merge-results:`. This project does the same: see
[the pipeline](../architecture/pipeline.md).

GitLab, Azure DevOps and Firefly templates are in
[`integrations/`](https://github.com/munafsheikh/ai-code-reviewers/tree/main/integrations).

## Step 7 (optional): review issues before work starts

```bash
gh issue view 42 --json number,title,body,labels,url | \
  docker run --rm -i --read-only --network none munafsheikh/ai-code-reviewers:0.15.0 review --issue - --profile offline
```

The review checks that an issue is ready to work on:

- it has acceptance criteria;
- a bug report explains how to reproduce the bug;
- it has no placeholder text;
- it is not described by screenshots alone.

## Next

- [Code review examples](examples.md): real changes and what the reviewer reports.
- [Customize reviews](customize.md): team instructions, your own rules, your own image.
- [Prove your code stays local](privacy.md): how to verify nothing leaves the machine.
