# Threat model

Scope: the reviewer (engine, wrappers, HTTP service, container), the model runtime, CI adapters.

## Assets
Source code under review · CI credentials of consumers · integrity of the gate decision ·
integrity of released images · the host running the stack.

## Trust boundaries

```mermaid
flowchart TB
  U[Untrusted input] -->|data only| E[Engine]
  O[Operator settings] --> E
  E -->|allowed hosts only| R[Model runtime]
  E --> Out[Report and decision]
  R -.->|pull only| I[(Model registry)]
```

- **Untrusted:** the diff, settings inside the reviewed repository, and everything the model says.
- **Trusted:** the operator's profiles, policies and wrappers.

## Threats and controls

| # | Threat (STRIDE) | Control | Verified by |
|---|---|---|---|
| T1 | Prompt injection in code/comments flips the verdict (T) | Diff fenced as data; fence-closing tags neutralised; deterministic rules can block regardless of model output; model findings are hypotheses | `tests/security/test_untrusted_input.py`, fixture `prompt-injection` |
| T2 | Model hallucinates files/lines (T) | Findings for files not in the diff, or quoting code that is not in the changed lines, discarded; quoted findings moved to the quoted line; unquoted findings on blank or unchanged lines discarded | `test_model_cannot_invent_findings_outside_the_diff` |
| T3 | Source code exfiltration (I) | Egress allowlist in code, proxies bypassed, `backend` network `internal: true`, no telemetry | `test_egress_*`, `test_proxy_environment_is_ignored_by_default` |
| T4 | Repo-controlled git config executes commands (E) | `--no-textconv --no-ext-diff`, `core.fsmonitor=false`, hooks disabled; image ships without git | `test_git_range_does_not_execute_repo_controlled_textconv` |
| T5 | Secrets echoed into reports/PR comments (I) | Evidence redaction for common secret shapes in all formats | `test_secrets_are_redacted_in_every_output_format` |
| T6 | Malicious/over-privileged wrapper (E) | Manifest-declared permissions, AST check of imports/calls, no auto-install | `acr validate`, `test_permission_checker_detects_violations` |
| T7 | Tampered or swapped model (T) | Manifest digest compared with runtime digest; mismatch disables the model; strict policy requires pins | `test_model_digest_mismatch_disables_model` |
| T8 | DoS via huge diffs or request floods (D) | Body limit (413), concurrency limit (429), file/char/call budgets, deadlines, circuit breaker | `test_service_rejects_oversized_and_unknown_profiles`, `test_model_call_budget_is_enforced` |
| T9 | Container escape / host impact (E) | uid 10001, read-only rootfs, `cap_drop: ALL`, `no-new-privileges`, loopback-only port, resource limits | `tests/end-to-end/compose_e2e.sh` |
| T10 | Supply chain (T) | Stdlib-only runtime, except the MCP image (official SDK, pinned with hashes, scanned); actions pinned by SHA, images by digest (`check_pins.py`); SBOM + SBOM diff; trivy gate; cosign keyless signing; Dependabot | `security.yml`, `release.yml` |
| T11 | Silent weakening of gates (R) | Baseline/trivy exceptions need reason, owner, expiry; expired ones fail `check_exceptions.py`; CODEOWNERS on `policies/` and fixtures; fixture checksums | `validate`, `scheduled.yml` |
| T13 | Prompt injection makes the classifier stage wave a file past the model review (T) | The classifier can only narrow the model review. Rules always run, and `never_skip` categories (default `security`) are always reviewed. Unknown paths, unknown labels and failures keep every category. Coverage counts only what a model examined. An invalid classification file exits 2 | `test_classification_narrows_the_review_but_never_security_or_rules`, `test_invalid_documents_are_refused`, `test_cli_refuses_an_invalid_classification` |
| T14 | A crafted change makes a change classifier under-report it (T) | Rules only, so there is no model to persuade, and no network. A failed label takes its more careful value: `destructive` for the database, `unknown` for coverage, never `docs_only`. If the selector fails, every classifier runs. Coverage reports are read with regexes, not an XML parser, and entity declarations are refused | `test_broken_classifier_fails_towards_scrutiny`, `test_selector_failure_runs_every_classifier`, `test_coverage_rejects_unknown_or_entity_reports`, `labels bench --gate` |
| T15 | A mounted skill, agent or tool silently replaces a built-in one and weakens the review (T) | Drop-ins add. An id or tool name that is taken is ignored and reported on stderr, and `acr validate` fails. Classifiers may be replaced by design | `test_a_mounted_skill_cannot_replace_a_built_in_one`, `test_agent_collisions_keep_the_first`, `test_a_mount_cannot_replace_or_break_the_built_in_tools` |
| T16 | An AI agent misuses the MCP server, or reviewed code steers the agent through it (T, I) | No port; runs with no network, read-only. The caller cannot choose the profile, the policy or a file path. Diffs have a size limit, and text that is not a diff is an error. Clients are told to treat quoted code as data. Tool files are code, so operators must trust them | `test_the_caller_gets_reasons_not_a_clean_review`, `test_official_client_over_stdio`, `tests/end-to-end/mcp_e2e.py` |
| T12 | Corrupted cache returns attacker content (T) | Content-addressed, sha256-verified entries; atomic writes; corrupt entries evicted | `test_cache_roundtrip_and_corruption_self_heals` |

## Residual risks
- An AI agent that calls the MCP server sees the diff and the findings. If it uses a cloud model, so does that model.
- The completion cache stores model output, which can quote reviewed code; it lives in the same
  trust domain as the code (local volume). Do not share cache volumes across tenants.
- Regex rules can miss obfuscated defects; they are a floor, not a proof of absence.
- Ollama runs as root inside its container (upstream image); mitigated by dropped capabilities
  and read-only rootfs.

Reassess quarterly or on any new wrapper, network path or privilege change (Level 4).

<sub>For AI coding agents: [agent guide](../../AGENTS.md).</sub>
