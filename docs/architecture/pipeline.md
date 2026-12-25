# CI/CD pipeline

Every change goes through the same path: checks and the project's own review in parallel,
one gate, then (on `main`) an automatic release, image publishing, a test deployment and
the documentation site. Repository logic in the workflows is a task of the `dev` Compose service
(`docker compose run --rm dev <task>`) or this repository's own action, so each step runs in the same containers locally and in CI.

```mermaid
flowchart LR
  pr([pull request or push to main]) --> build
  subgraph CI["CI: every pull request and every push to main"]
    direction TB
    build["checks in the toolbox<br/>validate · lint · tests 3.13 + 3.11<br/>docs · benchmark gate"]
    cont["containers<br/>build · compose e2e<br/>deploy + rollback rehearsal"]
    scan["security<br/>secrets · SAST · deps · image scan"]
    subgraph lanes["review lanes, in parallel: rules + local model"]
      direction LR
      code["code"]
      sec["security"]
      docs["docs"]
    end
    gate{"review gate<br/>acr merge: findings · coverage · policy"}
    code --> gate
    sec --> gate
    docs --> gate
  end
  pr --> cont
  pr --> scan
  pr --> lanes
  gate -->|"PR: one comment, pass or block"| merged([merge to main])
  subgraph REL["Release: after CI is green on main"]
    direction TB
    plan["plan<br/>next version from CHANGELOG / label"]
    bump["bump · re-test · tag vX.Y.Z"]
    pub["GHCR: scan gate · SBOM · sign · GitHub release"]
    img["Docker Hub: base, then reviewer · classifier · change-classifiers ·<br/>toolbox · fake-runtime · runtime with model baked in"]
    dep["test deployment<br/>smoke · auto-rollback"]
    site["docs site to GitHub Pages"]
    plan --> bump --> pub --> img --> dep
    plan --> site
  end
  gate -->|"main: all green"| plan
  build --> plan
  cont --> plan
  scan --> plan
```

## CI (`.github/workflows/ci.yml`): every pull request and every push to `main`

| Job | What it proves |
|---|---|
| `test` | the `validate`, `lint`, `test`, `docs-check` and `bench-gate` tasks in the toolbox: manifests and rule examples, lint, tests with coverage gate, generated docs current, benchmark precision/recall |
| `python-compat` | the same tests in a toolbox built on Python 3.11, the minimum supported |
| `container` | the reviewer image builds and runs read-only; Compose end-to-end with the fake runtime; a deploy with automatic rollback is rehearsed |
| `security` (`security.yml`) | secrets, SAST, dependency and image scans; SBOM diff against the base branch |
| `review (code)`, `review (security)`, `review (docs)` | this project reviewing its own change, **in parallel**: each lane runs rules plus a real local model on its skill set (`--skills`) |
| `review-gate` | merges the three lanes (`acr merge`): findings de-duplicated, coverage judged across lanes (a file no lane covered blocks), one PR comment, one gate; also fails if the model did not run |

Pull requests are reviewed against their base branch; pushes to `main` against the previous
tip, so nothing reaches a release without having been reviewed.

## Release (`.github/workflows/release.yml`): after CI is green on `main`

Release starts only when the whole CI run, review gate included, succeeded.

1. **plan**: `release plan` reads the CHANGELOG `[Unreleased]` section (Added/Changed
   → minor, Fixed/Security → patch, Removed or BREAKING → major) or a `release:*` label on
   the merged PR; nothing to release stops here (docs are still published).
2. **bump**: `release apply` writes the version everywhere, the `ci` task re-tests the
   bumped tree, then `Release X.Y.Z` and tag `vX.Y.Z` are pushed to `main` together.
3. **publish**: scan gate, SBOM, signed and attested reviewer image on GHCR, GitHub release.
4. **images** (`images.yml`): the base image first, then reviewer, classifier, change-classifiers, toolbox, fake-runtime
   layered on its digest, plus the model runtime with the weights baked in; multi-arch,
   signed, to Docker Hub as `X.Y.Z`, `X.Y` and `latest`.
5. **deploy** (`deploy.yml`): the previous release, then the candidate, into a disposable
   environment; smoke-tested, rolled back automatically if unhealthy.
6. **docs** (`pages.yml`): the `docs-site` task (MkDocs, strict) published to GitHub Pages,
   built from the release commit when a version was cut.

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
