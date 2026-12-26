# Customize reviews

Pick the lightest option that does what you need. None of them needs a fork of this project.

| You want to | Use | Affects |
|---|---|---|
| Tell the model what your team cares about | [Team instructions](#team-instructions-at-run-time) | the model |
| Always enforce a rule | [Your own skills](#your-own-rules-and-skills) | the rules, and the model if you want |
| Give a reviewer one job, such as security | [Agents](#your-own-agents) | the rules and the model |
| Let AI agents ask for reviews | [The MCP server](mcp.md) | who can start a review |
| Give everyone the same setup | [Your own image](#your-own-image) or [Compose mounts](#compose-map-them-in) | everything |
| Use a bigger or different model | [A runtime with that model](#use-a-different-model) | the model |
| Hide findings you don't trust enough | [A minimum confidence](#confidence-levels) | what is reported and what blocks |

## Where your files go

Everything you add goes in one of two places. They add up, and neither replaces what is built in.

| Place | Use it for | How |
|---|---|---|
| `/usr/local/share/acr/<kind>.d` | an image | `COPY` in a Dockerfile |
| `/etc/acr/<kind>.d` | a mount | `-v` or Compose `volumes` |

`<kind>` is `skills`, `agents`, `instructions`, `classifiers` or, in the MCP image, `mcp`.

Files are read in this order: built-in, image, `$ACR_*_DIRS`, mount.

- **A mount never hides the image's files.** Docker hides a folder when you mount over it. That is why
  images and mounts have separate folders.
- **An id that is already taken is ignored**, with a message on stderr. So a mounted skill cannot
  quietly switch off a built-in security rule. `acr validate` reports it as an error.
- **Classifiers are the exception.** One with the same id [replaces the earlier one](#your-own-classifiers).

!!! note "Images that copy into `/etc/acr`"
    They still work, but mounting the same folder hides their files. Copy to `/usr/local/share/acr` instead.

Do not mount over `/opt/acr`. That is the application itself.

## Team instructions at run time

Instructions are plain Markdown that the model reads with every review. Use them to describe
your conventions, your codebase, and where to be strict or lenient.

They can come from three places. All are optional, and they are combined in this order:

1. **Folders:** every `*.md` and `*.txt` file in the image's `/usr/local/share/acr/instructions.d`,
   then in the mounted `/etc/acr/instructions.d`, sorted by name. `README*` files are ignored.
   Set `$ACR_INSTRUCTIONS_DIR` to mount somewhere else.
2. **A file:** `--instructions FILE` on `acr review`. You can repeat it.
3. **Inline text:** `$ACR_INSTRUCTIONS`, which is handy in CI.

```markdown
<!-- instructions.d/10-team.md -->
- Money is always `Decimal` or integer cents; flag any float arithmetic on amounts.
- Every new HTTP handler must check authorization before reading the request body.
- Be strict about missing tests in `billing/`; be lenient about style.
```

```bash
git diff main... | docker run --rm -i --read-only --network acr \
  -v "$PWD/instructions.d:/etc/acr/instructions.d:ro" \
  -e ACR_MODEL_HOST=http://llm-runtime:11434 \
  munafsheikh/ai-code-reviewers:0.15.0 review --profile balanced

# or one file for this run, or inline:
... review --instructions .github/review-instructions.md
... -e ACR_INSTRUCTIONS="This PR is a hotfix: only report correctness and security issues." ...
```

What to know:

- **They are kept apart from the change.** The model gets your instructions as trusted text and
  the diff as untrusted data, so text in the diff cannot pose as an instruction. Your
  instructions cannot override the security rules or the output format.
- **They affect the model only.** They cannot switch off a rule. To enforce a convention, write
  a rule (below).
- **They are recorded.** The report lists each source with its size and SHA-256, for example
  `Team instructions: 10-team.md (3f1c2a9b)`. The JSON has the same in `run.instructions`. The
  text itself is never stored.
- **They have a limit** of 8,000 characters in total, to leave room for the diff.

## Your own rules and skills

A skill is a folder with a `skill.toml` file. It holds:

- rules: regular expressions, each with examples that `acr validate` tests;
- the files and languages the rules apply to;
- optionally, a `prompt.md` for the model.

Mount your skills at `/etc/acr/skills.d`, or list folders in `$ACR_SKILLS_DIRS`. They are
[added to the built-in ones](#where-your-files-go).

```toml
# skills.d/team-money/skill.toml
id = "team.money"
version = "1.0.0"
interface = "acr.skill/v1"
category = "code-quality"
description = "Team rule: money must never be a float."
languages = ["python", "java", "javascript", "typescript"]
file_globs = ["*"]
tier = "none"

[[rules]]
id = "MON-001"
title = "Float used for a money amount"
severity = "major"
confidence = "medium"
pattern = '''(?i)\b(?:float|parseFloat|Number)\s*\(\s*\w*(?:amount|price|total|balance)\w*'''
explanation = "Binary floating point cannot represent most decimal amounts exactly."
remediation = "Use Decimal (Python), BigDecimal (Java) or integer cents."
examples.match = ["total = float(amount)", "const p = parseFloat(priceText)"]
examples.no_match = ["total = Decimal(amount)", "ratio = float(count)"]
```

Under the default policy, a `major` rule finding blocks the change.

Every skill id must be unique. A second skill with the same id is ignored. To leave out a built-in skill, list the skills you do want with
`--skills` or `$ACR_SKILLS`. Patterns work, for example `"security.*,team.*"`.

See [Extending](../development/extending.md) for the full format.

## Your own agents

An agent is a reviewer with one job. It picks skills and tells the model what to look for. It adds
no rules of its own.

```bash
git diff main... | docker run --rm -i --read-only --network none \
  munafsheikh/ai-code-reviewers:0.15.0 review --profile offline --agent security-reviewer
```

`acr agents` lists them, and so does the [catalog](../generated/agents.md). To add one, mount a
folder at `/etc/acr/agents.d`:

```toml
# agents.d/payments-reviewer/agent.toml
id = "payments-reviewer"
version = "1.0.0"
interface = "acr.agent/v1"
description = "Reviews changes to payment code: security, and the team's own rules."
skills = ["security.*", "team.*"]     # ids or patterns, built-in or your own
prompt = "prompt.md"                  # optional guidance for the model
```

What to know:

- **An agent's skills replace the profile's list.** `--skills` can then narrow them, never widen them.
- **Only the chosen skills run.** `security-reviewer` does not check documentation. For a merge gate,
  review without an agent, or run several agents.
- **The guidance is for the model.** With `--profile offline` only the choice of skills matters.
- **It is recorded** in the report and in `run.agent`.

## Your own image

Build an image that contains your instructions and skills. Every developer and pipeline then
runs the same review. This example is in
[`examples/custom-image`](https://github.com/munafsheikh/ai-code-reviewers/tree/main/examples/custom-image):

```dockerfile
ARG REVIEWER_IMAGE=munafsheikh/ai-code-reviewers:0.15.0
FROM ${REVIEWER_IMAGE}
COPY instructions.d/ /usr/local/share/acr/instructions.d/
COPY skills.d/ /usr/local/share/acr/skills.d/
RUN acr validate --skip structure,fixtures     # fail the build if a rule's examples misbehave
```

```bash
docker build -t my-org/code-reviewer examples/custom-image
printf -- '--- a/billing/pay.py\n+++ b/billing/pay.py\n@@ -0,0 +1 @@\n+total = float(amount) * 1.2\n' \
  | docker run --rm -i --read-only --network none my-org/code-reviewer review --profile offline
# BLOCK: MON-001 Float used for a money amount (billing/pay.py:1)
```

To use it in CI, set the action's `image:` input. The image is the same reviewer with two more
folders. It adds no network access and no dependencies.

You can build on that image again. `COPY` adds to the folders, so each image keeps what the one
below it brought. Anything you mount at run time comes on top.

Start from `munafsheikh/ai-code-reviewers`, as above. `ai-code-reviewers-base` is only the
shared Python layer, for building a different tool.

## Compose: map them in

Mount the folders to change them without rebuilding an image. This repository's `compose.yaml`
mounts `instructions.d`, `skills.d` and `agents.d` from `./config`. Set `ACR_INSTRUCTIONS_PATH`,
`ACR_SKILLS_PATH` and `ACR_AGENTS_PATH` to use other folders.

[`examples/compose/compose.yaml`](https://github.com/munafsheikh/ai-code-reviewers/blob/main/examples/compose/compose.yaml)
does the same with the published images:

```yaml
services:
  reviewer:
    image: munafsheikh/ai-code-reviewers:0.15.0
    volumes:
      - ./instructions.d:/etc/acr/instructions.d:ro
      - ./skills.d:/etc/acr/skills.d:ro
```

The next review uses your edits. You do not need to restart anything.

## Use a different model

The model is part of the runtime image, so a different model needs a different image. Build it
once, on a machine with internet access:

```bash
docker build -f infrastructure/docker/Dockerfile --target runtime \
  --build-arg MODELS="qwen2.5-coder:7b" -t my-org/acr-runtime:7b .
# GPU hosts: --target runtime-gpu (full Ollama image with CUDA/ROCm), run with --gpus all
```

Then choose the matching profile or model:

```bash
... review --model qwen2.5-coder:7b          # 7B for every model-backed skill
... review --profile deep                   # 1.5B for focused skills, 7B for architecture and performance:
                                            # needs a runtime built with MODELS="qwen2.5-coder:1.5b qwen2.5-coder:7b"
```

One runtime can hold several models: `--build-arg MODELS="qwen2.5-coder:1.5b qwen2.5-coder:7b"`.

To see which models fit your memory, run `acr models recommend --ram-mb 16000`.
[Model selection](../operations/model-selection.md) compares them.

## Classifier stage

The classifier is an optional step before the review. A small model looks at each changed file
and decides which kinds of review it needs, such as `security` or `performance`. A trivial
change may need none.

The main model then reads only the files that need it. This saves the most time with large
models (`deep`, `gpu`).

The classifier writes a file (`acr.classification/v1`), and the review reads it:

```bash
docker run --rm -i --network acr munafsheikh/ai-code-reviewers-classifier:0.15.0 \
  < change.diff > classification.json
docker run --rm -i --network acr -v "$PWD/classification.json:/in/c.json:ro" \
  munafsheikh/ai-code-reviewers:0.15.0 review --classification /in/c.json < change.diff
```

With this repository's Compose stack: `docker compose run --rm -T classifier < change.diff`.
In the GitHub Action: `classify: true`.

**A wrong answer cannot switch off the important checks:**

- Rules still run on every file.
- Categories in `never_skip` are always reviewed. By default, that is `security`.
- If the classifier skips a file or gives an unknown label, that file gets a full review.
- If the classifier fails, every file gets a full review. `status` is then `failed`, and `detail`
  says why.
- Only files that a model really read count as covered by the model. A policy with
  `require_coverage` still blocks a file that nothing checked.

The result records what was used in `run.classification`. `dropped_pairs` counts the file and
skill pairs that were not sent to the model.

You can change these settings in the profile. All are optional:

```toml
[classifier]
model = "qwen2.5-coder-0.5b"   # default: the profile's small_model ($ACR_CLASSIFIER_MODEL, --model)
never_skip = ["security"]      # categories the classifier can never drop
excerpt_lines = 40             # added lines shown per file
max_tokens = 512
```

## Change classifiers

Change classifiers say what a change touches: documentation, tickets, database, tests or
coverage. They use rules only, so they need no model and no network.

The output (`acr.labels/v1`) lists each label with the rule and line behind it. It also has a
simple `labels` map, such as `db-changes.db_impact`, that later steps can read.

```bash
docker run --rm -i --network none munafsheikh/ai-code-reviewers-change-classifiers:0.15.0 \
  < change.diff > labels.json
# with coverage reports of the base and the change (Cobertura or JaCoCo XML, LCOV, coverage.py or istanbul JSON):
docker run --rm -i --network none -v "$PWD/cov:/in:ro" munafsheikh/ai-code-reviewers-change-classifiers:0.15.0 \
  --diff - --coverage-before /in/base.xml --coverage-after /in/head.xml < change.diff > labels.json
```

Other ways to run them:

- With Compose: `docker compose run --rm -T change-classifiers < change.diff`
- Locally: `acr labels run --git-range origin/main...HEAD`
- To list them: `acr labels list`, or see the [catalog](../generated/classifiers.md)

**Which ones run.** A step called the `selector` decides. A classifier with `when.paths` runs only
when a changed file matches, or when you gave its optional input, such as coverage reports. One
without `when.paths` always runs. A classifier that is not needed reports `not_required` and its
default labels. To choose them yourself, use `--only a,b`.

**When something fails.** The answer is always the more careful one:

- If `db-changes` fails, it reports a destructive database change.
- Without two readable coverage reports, `coverage_dropped` is `unknown`, never `false`.
- If the selector fails, every classifier runs.

Each label sets this value with `on_failure`. The exit code is 0, or 2 if the input cannot be read.

### Your own classifiers

A classifier is one file: `classifiers/<id>/classifier.toml`. Mount yours at
`/etc/acr/classifiers.d`, bake it into `/usr/local/share/acr/classifiers.d`, or list its folder in
`$ACR_CLASSIFIERS_DIRS`. If it has the same id as a built-in one, it replaces it.

This example is for tickets that live in `requirements/`:

```toml
id = "ticket-changes"
version = "2.0.0"
interface = "acr.classifier/v1"
description = "Requirement documents under requirements/."
decided_by = "rules"
inputs = ["diff"]

[when]
paths = ["requirements/*"]

[labels.ticket_changed]
type = "bool"            # bool, level (with levels = [...], highest wins) or number
description = "A requirement changed."
default = false
on_failure = true

[[rules]]
id = "REQ-001"
label = "ticket_changed"
title = "Requirement changed"
paths = ["requirements/*"]          # globs on the path or file name
# added / removed / lines = 'regex' on added, removed or both; unless = 'regex'; status = ["deleted"]
# scope = "all-files": fires only when every changed file qualifies
examples.paths = ["requirements/export.md"]
```

`acr validate` checks the format, the labels and each rule's own examples.

For each label you add, also add a case to `benchmarks/classifiers/`. `acr labels bench --gate`
expects every bool label to be tested as both true and false.

## Confidence levels

Every finding has a confidence: `low`, `medium` or `high`. It says how likely the problem is to be real.

| Source | Confidence | Reported as |
|---|---|---|
| Rule marked `high` (a precise pattern) | `high` | *verified* |
| Rule marked `medium` or `low` (it can also match harmless code) | as marked | *hypothesis* |
| Model, with a confidence | as the model says | *hypothesis* |
| Model, without a confidence | `medium` | *hypothesis* |

Model findings are always hypotheses. The tool checks that they point at real changed code, but it
cannot check the model's reasoning.

### Minimum confidence

Findings below the minimum are not reported and cannot block. The first of these that is set wins:

1. `--min-confidence low|medium|high` on `acr review` or `acr merge` (`min-confidence:` in the GitHub action)
2. `$ACR_MIN_CONFIDENCE`
3. `min_confidence` under `[gate]` in the policy
4. The default, `low`

Every policy we ship uses `low`, so you see everything. Raise it when you want less noise:

```bash
git diff main... | docker run --rm -i --read-only --network none \
  munafsheikh/ai-code-reviewers:0.15.0 review --profile offline --min-confidence high
# Minimum confidence: high (from --min-confidence); hidden below it: 1 critical, 1 major
```

The report always says how many findings were hidden. The JSON has the details in `run.confidence`.

!!! warning "Be careful with `high`"
    Several security rules are `medium`, because they also match some safe code. A minimum of
    `high` hides them.

A separate setting decides which *model* findings may block: `[gate] model_min_confidence_to_block`.
It is `medium` in `default` and `low` in `strict`. Rule findings at or above the minimum can
always block.

## Policies

A policy decides which findings block a change:

- `default` blocks on `major` findings.
- `strict` also fails when the model is unavailable.
- Findings in the baseline never block. Each has an owner and an expiry date.

See [Profiles & policies](../generated/profiles.md).
