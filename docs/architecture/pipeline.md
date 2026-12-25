# CI/CD pipeline

Every change takes the same path. First it is checked and reviewed. Then, on `main`, it is
released automatically.

Each step runs in a container, so you can [run the whole pipeline locally](#run-the-whole-pipeline-locally).

**1. Check:** for every pull request and every push to `main`.

```mermaid
flowchart TB
  pr([Change]) --> test[Tests and<br/>containers]
  pr --> scan[Security scans<br/>and self-review]
  test --> green{All green?}
  scan --> green
```

**2. Release:** on `main`, only when every check passed.

```mermaid
flowchart TB
  plan[Choose the version] --> bump[Update, re-test, tag]
  bump --> pub[Publish to GitHub]
  pub --> img[Publish to Docker Hub]
  img --> dep[Test deployment]
  plan --> site[Publish these docs]
```

## CI (`.github/workflows/ci.yml`): every pull request and every push to `main`

| Job | What it checks |
|---|---|
| `test` | Manifests, lint, tests with coverage, generated docs and benchmarks |
| `python-compat` | The same tests on Python 3.11, the oldest supported version |
| `container` | The image runs read-only, the Compose stack works, and a failed deployment rolls back |
| `security` (`security.yml`) | Secrets, unsafe code, dependencies and images. It also compares the SBOM (the list of components) with the base branch |
| `review (code)`, `review (security)`, `review (docs)` | This project reviews its own change in three parallel lanes. Each lane uses rules and a real local model |
| `review-gate` | Combines the three lanes into one decision and one PR comment |

The `test` job runs five tasks: `validate`, `lint`, `test`, `docs-check` and `bench-gate`.

The review gate (`acr merge`) removes duplicate findings. It fails if:

- a finding is serious enough to block;
- a changed file was not covered by any lane;
- the model did not run.

A pull request is compared with its base branch. A push to `main` is compared with the
previous commit on `main`. Nothing is released without a review.

## Release (`.github/workflows/release.yml`): after CI is green on `main`

Release starts only when the whole CI run passed, including the review gate.

1. **Plan.** `release plan` chooses the version from the `[Unreleased]` section of the
   CHANGELOG, or from a `release:*` label on the merged PR. If there is nothing to release,
   only the docs are published.
2. **Bump.** `release apply` writes the new version everywhere. The `ci` task tests the result.
   Then the release commit and its tag `vX.Y.Z` are pushed to `main` together.
3. **Publish.** The reviewer image is scanned, signed and pushed to GHCR with its SBOM. A
   GitHub release is created.
4. **Images** (`images.yml`). The base image is built first and the others on top of it. The
   runtime image includes the model. All are signed and pushed to Docker Hub as `X.Y.Z`,
   `X.Y` and `latest`, for amd64 and arm64.
5. **Deploy** (`deploy.yml`). The previous release is installed in a throwaway environment, then
   upgraded to the new one. If the new one is unhealthy, it is rolled back.
6. **Docs** (`pages.yml`). This site is built and published to GitHub Pages.

| CHANGELOG section | Version change |
|---|---|
| Removed, or marked BREAKING | major (minor while the version is 0.x) |
| Added, Changed or Deprecated | minor |
| Fixed or Security | patch |

Every green `main` also publishes `edge` and `sha-<12>` images (`images.yml`).

## Run the whole pipeline locally

Every workflow job is a job in [`infrastructure/pipeline.py`](../../infrastructure/pipeline.py). The
workflows only check out the code, call that job and keep its reports, so a local run executes the
same code as GitHub. Only Docker and a full clone are needed.

```bash
docker compose run --rm dev pipeline              # what a push runs: ci, security, docs build
docker compose run --rm dev pipeline ci.container # one job
docker compose run --rm dev pipeline release      # rehearse a release; nothing leaves the machine
docker compose run --rm dev pipeline full         # also nightly, scheduled, model e2e and release
docker compose run --rm dev pipeline --list       # every job
```

| Workflow | Local target | Notes |
|---|---|---|
| `ci.yml` | `ci` | the review lanes run one at a time with nothing beside them, using the `patient` profile |
| `security.yml` | `security` | `level3` downloads CodeQL (about 110 MB) once; amd64 |
| `scheduled.yml` | `scheduled` | the issue text is written to `out/pipeline/issue.md` |
| `model-e2e.yml` | `model-e2e` | `--model REF` |
| `model-matrix.yml` | `model-matrix` | one model at a time: `--select small`, or registry ids |
| `release.yml`, `images.yml`, `deploy.yml`, `pages.yml` | `release` | rehearsal by default |

Logs, `summary.md` and reports go to `out/pipeline/`. Reviews cover commits, not uncommitted changes:
the diff is `HEAD` against `origin/main`, or `--base REF`.

**Rehearsal.** Without `--publish`, the release jobs run the same build, scan, push, sign, verify and
deploy code against a throwaway registry on `localhost:5055`, a bare Git repository in
`out/pipeline/origin.git` and a throwaway signing key, for amd64 only.

**Really publishing from your machine** changes public state, so it takes a flag and credentials:

```bash
export GH_TOKEN=... DOCKERHUB_USERNAME=... DOCKERHUB_TOKEN=... COSIGN_PRIVATE_KEY=... COSIGN_PASSWORD=...
docker compose run --rm dev pipeline release --publish
```

`GH_TOKEN` needs `contents:write` and `packages:write`. `--publish` installs arm64 emulation on the
host kernel until the next reboot. `--github` separately allows PR comments (with `PR_NUMBER`),
issues and SARIF uploads.

What a local run cannot reproduce:

- **Keyless signatures.** They prove that a GitHub workflow built the image. A local release is signed
  with your key instead, and its release notes say to verify with the attached `cosign.pub`. Anyone
  checking for the GitHub identity will reject it.
- **The documentation site.** Pages takes this site from GitHub Actions only, so a local run builds it and
  rehearses the push. `pages.deploy --publish` works only if Pages is set to deploy from `gh-pages`.
- **Speed.** Locally the review lanes use the `patient` profile: the model, skills and policy of
  `balanced`, with longer time limits. `--profile balanced` gives GitHub's limits. A review whose model
  calls still time out is degraded and fails the gate, as on GitHub.
- **Swap for large models.** The matrix adds swap on GitHub runners only. On your machine a model that
  does not fit in RAM is pulled and pinned but not benchmarked.
