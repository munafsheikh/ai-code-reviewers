# Operations runbook

## Start, check, stop

| Task | Command |
|---|---|
| Start with a local model | `docker compose --profile model up -d --build --wait` (reviewer + runtime with the model baked in) |
| Start without weights (tests/demo) | `docker compose --profile test up -d --build --wait` |
| Health / readiness | `curl -s 127.0.0.1:8088/healthz` · `curl -s 127.0.0.1:8088/readyz` |
| Metrics (Prometheus text) | `curl -s 127.0.0.1:8088/metrics` |
| Review a diff | `docker compose run --rm -T reviewer review < change.patch` or `git diff main... \| docker compose run --rm -T reviewer review` |
| Stop | `docker compose --profile model --profile test down` (volumes kept) |
| Logs | `docker compose logs -f` — JSON lines; `component` is `http`, `recovery`, `watchdog`, `deploy` |

`/readyz` returns `ready` or `degraded`. It is `degraded` when the runtime is down or a model is
missing (see `missing_models`). Reviews still run the rules, and every report says so.

## Self-healing (bounded)

| Failure | Detection | Automatic action | Bound | Audit |
|---|---|---|---|---|
| Container exits | Docker | `restart: unless-stopped` | Docker backoff | `docker events` |
| Container unhealthy | healthcheck | the `watchdog` task restarts it | `MAX_RESTARTS` per `WINDOW_S` (3/h), then circuit opens + diagnostics, exit 1 | `out/watchdog/audit.log` |
| Runtime transient error (5xx, timeout, refused) | wrapper | retry with exponential backoff | `retry.attempts`, `max_delay_s`, review deadline | `recovery_events[]` in result |
| Repeated runtime failures | circuit breaker | stop calling for `cooldown_s`, then half-open probe | `failure_threshold` | `recovery_events[]` |
| Runtime/model unavailable | health / 404 | rules-only fallback (`degraded: true`) or exit 2 under `strict` | — | `fallback_rules_only` |
| Corrupt cache entry | sha256 check | evict + recompute | per entry | `cache_entry_evicted` |
| Model digest mismatch | `/api/tags` digest vs manifest | disable model for the run | — | `model_integrity_mismatch` |
| Stalled review | `review_timeout_s` deadline | skip remaining calls | per review | `review_deadline_exceeded` |
| Failed deployment | `up --wait` / smoke | roll back to last verified image, keep diagnostics | 1 rollback | `out/deploy/` |

These actions never change policies, credentials or images, and never delete data.

Run the watchdog on a schedule, with cron or a systemd timer:

```text
*/5 * * * * cd /opt/acr && docker compose run --rm -T dev watchdog
```

## Deploy and roll back (test environment)

```bash
docker compose run --rm dev build --image acr-reviewer:candidate
docker compose run --rm dev deploy-test --image acr-reviewer:candidate   # smoke-tested; auto-rollback on failure
docker compose run --rm dev rollback                                     # manual rollback to last verified
docker compose run --rm dev teardown                                     # destroy the disposable environment
```

State (`last_verified`, history) lives in `out/deploy/state.json`. Releases are signed with
cosign keyless signing; `deploy.yml` refuses unsigned GHCR images.

## Releases

Releases are automatic. Every green CI run on `main` starts the `Release` workflow. The
[pipeline page](../architecture/pipeline.md) explains its steps and how the CHANGELOG sets the
next version.

### Choose the version yourself

Add a label to the PR before you merge it:

| Label | Result |
|---|---|
| `release:major`, `release:minor`, `release:patch` | That kind of release |
| `release:skip` | No release yet. The entries stay under `[Unreleased]` |

To put several PRs in one release, label all but the last one `release:skip`.

!!! warning "Do not merge while a release is running"
    The bump job pushes `Release X.Y.Z` to `main`. That push fails if `main` has moved.

### What the bump changes

`release apply X.Y.Z` updates `pyproject.toml`, `orchestrator.__version__`, the CHANGELOG, and the
tag and image references in `integrations/`.

### Release by hand

- **Force a level:** open `Release`, choose *Run workflow* and set `bump`.
- **Publish an existing version:** set `version`, and `commit` if needed. For example, to publish
  `0.2.0` after the fact.
- **Push a tag:** a `vX.Y.Z` tag that you push is tested and published.

### What a release needs

- GitHub Actions must be able to push to `main`. If branch protection blocks it, add a bypass.
- Docker Hub needs the secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`.
- CI must pass, including the self-review. A failing commit is never released.

See also [troubleshooting](troubleshooting.md).

<sub>For AI coding agents: [agent guide](../../AGENTS.md).</sub>
