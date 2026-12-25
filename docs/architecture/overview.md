# Architecture

## Components

```mermaid
flowchart LR
  subgraph Inputs
    D[unified diff<br/>stdin / file / git range / HTTP]
  end
  subgraph Engine[orchestrator]
    P[diff parser] --> R[rules engine<br/>skills/*/skill.toml<br/>+ analyzers]
    P --> RT[router<br/>profiles + model registry]
    RT --> W[wrapper adapter<br/>acr.wrapper/v1]
    W --> REC[recovery<br/>retry · circuit · cache · deadline]
    R --> M[merge + dedupe]
    REC --> PA[output parser<br/>validates against diff]
    PA --> M
    M --> G[gate<br/>policy + baseline]
  end
  subgraph Runtime[model runtime, local]
    O[Ollama / llama.cpp / CLI]
  end
  W <-->|loopback / compose network only| O
  G --> J[JSON acr.result/v1]
  G --> S[SARIF 2.1.0]
  G --> MD[Markdown]
  G --> L[legacy SEVERITY text]
  D --> P
```

| Layer | Path | Contract |
|---|---|---|
| Models | `models/registry/*.toml` | `acr.model/v1` — identity, source, license, digest, context, resources |
| Skills | `skills/**/skill.toml` (+ `prompt.md`) | `acr.skill/v1` — deterministic rules with self-test examples, optional model prompt and tier |
| Wrappers | `wrappers/*/wrapper.toml` (+ `adapter.py`) | `acr.wrapper/v1` — `health()`, `generate()`; declared permissions statically enforced |
| Profiles | `profiles/*/profile.toml` | routing, budgets, retry, circuit, cache, generation settings |
| Policies | `policies/review/*.toml` | gate thresholds, model trust, infrastructure-failure behaviour, baseline |
| Results | `orchestrator/schemas/review-result.schema.json` | `acr.result/v1` |
| Change classifiers | `classifiers/*/classifier.toml`, `acr labels run` (image `ai-code-reviewers-change-classifiers`) | `acr.classifier/v1` manifests: rules, label failure values, when required; output `acr.labels/v1` — what kind of change this is, with evidence |
| Classifier stage | `acr classify` (image `ai-code-reviewers-classifier`) | `acr.classification/v1` — which review categories each changed file needs; read by `acr review --classification` |

Reference tables generated from these sources: [skills](../generated/skills.md),
[models](../generated/models.md), [profiles and policies](../generated/profiles.md),
[schemas](../generated/schemas.md), [CLI](../generated/cli.md), [environment](../generated/configuration.md).

## Review flow

```mermaid
sequenceDiagram
  participant C as Caller (CLI / CI / HTTP)
  participant E as Engine
  participant Ru as Rules
  participant Ro as Router
  participant W as Wrapper
  participant Rt as Runtime
  C->>E: diff + profile
  E->>Ru: added lines
  Ru-->>E: rule findings (verified / hypothesis)
  E->>Ro: skills with prompts
  Ro-->>E: routes (tier -> model | rules-only + reason)
  E->>W: health (bounded retry, circuit breaker)
  alt runtime healthy and model digest OK
    loop chunks within budget and deadline
      E->>W: generate (cache first)
      W->>Rt: HTTP / subprocess
      Rt-->>W: completion
      W-->>E: text
      E->>E: parse, discard hallucinated paths and evidence, mark unverified lines
    end
  else unavailable
    E->>E: audit fallback_rules_only, degraded = true
  end
  E->>E: merge (model corroborates rules), baseline, gate
  E-->>C: result + exit code (0 pass/warn, 1 block, 2 error)
```

## Design decisions

| Decision | Rationale |
|---|---|
| Python stdlib-only runtime | No third-party runtime dependencies → minimal supply-chain surface; image is ~178 MB with pip removed. |
| Rules + models, never models alone | Rules give a deterministic recall floor and cannot be talked out of a finding by prompt injection; models add hypotheses. |
| Structural questions go to analyzers, not models | A regex finds candidates; a stdlib analyzer (`orchestrator/engine/analyzers.py`: Python `ast`, `shlex`) confirms or rejects each one, and confirmed findings are `verified`. In the [tiny-verify experiment](../../benchmarks/experiments/tiny-verify/README.md) analyzers scored F1 1.0 on structural cases where models of 135M–1.5B scored 0.0–0.68. |
| Model findings are always `hypothesis` | Probabilistic output is labelled as such; only high-confidence rule matches are `verified`. |
| Findings must cite a file in the diff, and quote code that is in it | Hallucinated paths are discarded. A finding whose quoted `evidence` is not in the changed code is discarded; one whose quote is found moves to the line it quotes. Without a usable quote (under 8 characters), a finding on a blank or unchanged line is discarded. A model finding within one line of a rule finding in the same file, and no more severe than it, is recorded on it as `corroborated_by`, not reported twice; a more severe one is kept, so the gate never sees less. |
| Degrade, don't fail, by default | An unavailable model must not block delivery; the `strict` policy opts into failing (exit 2). Degradation is always reported. |
| TOML manifests + JSON Schema | Human-editable, comment-friendly, parsed by `tomllib`; schemas are published and cross-checked with `jsonschema` in tests. |
| Legacy profile | Byte-identical prompt and wire payload, same stdout and exit codes as Firefly's `ReviewGate.java` (regression-tested). |
| Wrappers loaded from manifests | Hyphenated directories (`llama-cpp`), drop-in custom wrappers, and static permission checks before load. |

## Deployment topology

```mermaid
flowchart TB
  subgraph host[Docker host]
    subgraph edge[network: edge]
      direction LR
    end
    subgraph backend[network: backend, internal]
      reviewer[reviewer<br/>uid 10001 · read-only · cap_drop ALL<br/>127.0.0.1:8088]
      runtime[llm-runtime<br/>Ollama · model baked into the image<br/>OLLAMA_NO_CLOUD · uid 10001 · read-only]
      fake[fake-runtime<br/>profile: test]
    end
  end
  reviewer --- runtime
  reviewer -. published port .- edge
```

The runtime image (`runtime` target) contains the model weights; they are downloaded once,
when the image is built, so the running runtime is attached to `backend` only and has no
route to the internet.

The `backend` network is `internal: true`. Wrapper egress is additionally restricted in
code to loopback, compose service names and `ACR_ALLOWED_HOSTS`, with proxies bypassed.

<sub>For AI coding agents: [agent guide](../../AGENTS.md).</sub>
