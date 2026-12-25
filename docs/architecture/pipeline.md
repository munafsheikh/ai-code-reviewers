# CI/CD pipeline

Every change takes the same path. First it is checked and reviewed. Then, on `main`, it is
released automatically.

Each step runs in a container, so you can [run the same steps locally](#run-the-same-steps-locally).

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

## Run the same steps locally

```bash
docker compose run --rm dev ci              # what the test job runs
docker compose run --rm dev e2e             # compose end-to-end
docker compose run --rm dev release plan    # what the next release would be
docker compose run --rm dev docs-site       # the documentation site, into out/site
docker compose run --rm dev prove-offline   # the isolation proof (see "Prove your code stays local")
```
