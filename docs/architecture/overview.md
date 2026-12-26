# Architecture

## Components

A change goes through the rules and the model side by side. Their findings are merged, and
the policy makes the decision.

```mermaid
flowchart TB
  D[Diff] --> P[Diff parser]
  P --> R[Rules engine]
  P --> RT[Router]
  RT --> W[Wrapper]
  W <--> O[(Local model)]
  W --> PA[Output parser]
  R --> M[Merge]
  PA --> M
  M --> G{Gate}
  G --> OUT[Report]
```

| Part | What it does |
|---|---|
| Diff parser | Reads a diff from stdin, a file, a Git range or HTTP |
| Rules engine | Runs the patterns in `skills/**/skill.toml`, and analyzers for questions about code structure |
| Router | Picks a model for each skill, using the profile and the model registry |
| Wrapper | Talks to the model runtime (Ollama, llama.cpp or a CLI). It can only use loopback, the Compose network and allowed hosts |
| Recovery | Handles retries, repeated failures, caching and the time limit for model calls |
| Output parser | Drops model findings about files or code that are not in the diff |
| Merge | Combines findings and removes duplicates |
| Gate | Applies the policy and the baseline of accepted findings |
| Report | JSON (`acr.result/v1`), SARIF 2.1.0, Markdown or legacy text |

### Where each part is defined

| Layer | Path | Contract |
|---|---|---|
| Models | `models/registry/*.toml` | `acr.model/v1`: source, license, digest, context size and resources |
| Skills | `skills/**/skill.toml` (+ `prompt.md`) | `acr.skill/v1`: rules with test examples, and an optional model prompt |
| Agents | `agents/*/agent.toml` (+ `prompt.md`) | `acr.agent/v1`: which skills to run and guidance for the model; no rules or code |
| MCP server | `mcp_server/` (image `ai-code-reviewers-mcp`) | MCP over stdin/stdout. Tools reach the application only through `mcp_server/engine.py` |
| Wrappers | `wrappers/*/wrapper.toml` (+ `adapter.py`) | `acr.wrapper/v1`: `health()`, `generate()` and declared permissions, which are checked against the code |
| Profiles | `profiles/*/profile.toml` | Which model to use, limits, retries and cache |
| Policies | `policies/review/*.toml` | What blocks, which models are trusted, and what happens when the model is down |
| Results | `orchestrator/schemas/review-result.schema.json` | `acr.result/v1` |
| Change classifiers | `classifiers/*/classifier.toml`, `acr labels run` (image `ai-code-reviewers-change-classifiers`) | `acr.classifier/v1` in, `acr.labels/v1` out: what kind of change this is, with evidence |
| Classifier stage | `acr classify` (image `ai-code-reviewers-classifier`) | `acr.classification/v1`: which review categories each changed file needs |

Reference tables generated from these sources: [skills](../generated/skills.md),
[models](../generated/models.md), [profiles and policies](../generated/profiles.md),
[schemas](../generated/schemas.md), [CLI](../generated/cli.md), [environment](../generated/configuration.md).

## Review flow

```mermaid
sequenceDiagram
  participant C as Caller
  participant E as Engine
  participant M as Model
  C->>E: Diff and profile
  Note over E: Run the rules
  E->>M: Are you healthy?
  alt Model is ready
    E->>M: Review this part
    M-->>E: Findings
    Note over E: Check findings against the diff
  else Model is unavailable
    Note over E: Continue with rules only
  end
  Note over E: Merge and apply the policy
  E-->>C: Report and exit code
```

1. The rules run first, on the added lines.
2. The engine checks that the model is healthy and that its digest matches the registry.
3. It sends the diff in parts, within the call and time limits. Cached answers are reused.
4. Model findings must match the change. Those about other files, or quoting code that is not
   there, are dropped.
5. If the model is unavailable, the result is marked `degraded` and contains rule findings only.
6. When the model and a rule flag the same place, they become one finding, unless the model rates it
   more severe. Then both are kept.

Exit codes: `0` pass or warn, `1` blocked, `2` could not review.

## Design decisions

| Decision | Why |
|---|---|
| The runtime uses only the Python standard library | No third-party packages means fewer supply-chain risks. The image is about 178 MB, with pip removed. |
| The MCP server is a separate image layer | It needs the official SDK, which brings third-party packages. Only that image has them, pinned with hashes. The application never imports it, and a test checks this. |
| Images and mounts use separate folders | Mounting over a folder hides it. With `/usr/local/share/acr` for images and `/etc/acr` for mounts, both are read. A taken id is ignored, so a drop-in cannot quietly replace a built-in rule. |
| Rules and models, never models alone | Rules always give the same answer, and text in a change cannot persuade them. Models add ideas on top. |
| Analyzers answer questions about code structure, not models | A pattern finds candidates, then an analyzer (`orchestrator/engine/analyzers.py`) confirms or rejects each one. In the [tiny-verify experiment](../../benchmarks/experiments/tiny-verify/README.md), analyzers scored F1 1.0 on these cases. Models of 135M–1.5B scored 0.0–0.68. |
| Model findings are always `hypothesis` | A model can be wrong. Only high-confidence rule matches are `verified`. |
| A model finding must point at changed code | Models sometimes invent files or code, and those findings are dropped. If a finding quotes code that is in the change, it moves to that line. Without a usable quote (8 characters or more), the line it names must be a changed line that is not blank. |
| A model finding next to a rule finding is not reported twice | Within one line of a rule finding, it is recorded there as `corroborated_by`. If the model rates it more severe, it stays separate, so the gate never sees less. |
| Continue without the model by default | A model that is down should not stop delivery. The report always says so. The `strict` policy fails instead (exit 2). |
| TOML manifests with JSON Schema | People can read, edit and comment them. Tests check the published schemas. |
| Legacy profile | Gives exactly the same prompt, output and exit codes as Firefly's `ReviewGate.java`. Tests guard this. |
| Wrappers are loaded from manifests | You can drop in your own wrapper. Its permissions are checked before it loads. |

## Deployment topology

```mermaid
flowchart TB
  user([Your machine]) -->|127.0.0.1:8088| backend
  subgraph backend[Internal network, no internet]
    reviewer[Reviewer] --- runtime[Model runtime]
  end
```

- **Isolation:** the `backend` network has `internal: true`, so it has no route to the internet.
  The model runtime is on this network only.
- **Published port:** the reviewer also joins the `edge` network, which publishes its port on
  loopback only.
- **No downloads:** the model is baked into the runtime image when the image is built.
- **Limited privileges:** both containers are read-only, run as uid 10001 and drop all
  capabilities.
- **Allowed hosts:** the reviewer may contact only loopback, Compose service names and hosts in
  `ACR_ALLOWED_HOSTS`. It ignores proxies.
- **Tests:** the `test` profile uses `fake-runtime` in place of the real model.

<sub>For AI coding agents: [agent guide](../../AGENTS.md).</sub>
