---
template: home.html
hide: [navigation, toc]
---

# ai-code-reviewers

Free, open-source code review that runs on your own machine or CI runner. There are no paid
APIs and no telemetry, and your code never leaves the machine.

Try it on your branch:

```bash
git diff main... | docker run --rm -i --read-only --network none \
  munafsheikh/ai-code-reviewers:0.14.0 review --profile offline
```

| Start here | |
|---|---|
| [For business teams](business/quick-start.md) | Not technical? See what you get, what to do and how |
| [Getting started](usage/getting-started.md) | Run your first review, then add the model and CI |
| [Code review examples](usage/examples.md) | Real changes and what the reviewer says about them |
| [Customize reviews](usage/customize.md) | Add team instructions, rules or another model |
| [Use it from an AI agent](usage/mcp.md) | Let your agent ask for a review, over MCP |
| [Prove your code stays local](usage/privacy.md) | Check the claim yourself with one command |
| [CI/CD pipeline](architecture/pipeline.md) | How changes are tested and released |

## How a review works

1. **Rules** check every added line. They are fixed patterns, so text in the change cannot talk them out of a finding.
2. **A local model** looks for problems that rules miss. Its findings are marked as *hypotheses*.
3. **Your policy** decides which findings block the change.

If the model is unavailable, the rules still run and the report says `degraded`.

```mermaid
flowchart TB
  diff[Your change] --> rules[Rules]
  diff --> model[Local model]
  rules --> gate{Policy gate}
  model --> gate
  gate --> out[Report and exit code]
```

## How this project ships

Every change is tested, scanned and reviewed by this project itself. Once `main` is green,
a new version is released automatically.

```mermaid
flowchart TB
  pr([Change]) --> checks[Tests, scans and self-review]
  checks --> gate{All green?}
  gate -->|yes, on main| release[Release and images]
  release --> deploy[Test deployment]
```

[See the full pipeline](architecture/pipeline.md).
