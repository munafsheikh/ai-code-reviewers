"""Every GitHub workflow of this repository, runnable on any machine with Docker.

    docker compose run --rm dev pipeline [TARGET ...] [options]

A TARGET is a workflow (`ci`), one job (`ci.container`) or a set: `all` (default: what a push runs,
ci + security + docs build) and `full` (all, plus nightly, weekly, model and release rehearsal).
`--list` shows every job. The workflows in .github/workflows call exactly these jobs, so a local run
and a GitHub run execute the same code.

Nothing leaves the machine unless asked:
  --github   report to GitHub: PR comment, issues, SARIF upload          (needs GH_TOKEN)
  --publish  push images, release commit and tag, GitHub release, site   (needs GH_TOKEN, DOCKERHUB_*)
Without --publish the release jobs run the same code against a throwaway registry and git remote.
Logs, reports and summary.md go to out/pipeline/.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import datetime as dt
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "out/pipeline"
STATE = WORK / "state.json"
DOCKERFILE = "infrastructure/docker/Dockerfile"
REPO = (os.environ.get("GITHUB_REPOSITORY") or "munafsheikh/ai-code-reviewers").lower()
ON_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"
OIDC = "https://token.actions.githubusercontent.com"
BOT = ["-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com"]

OLLAMA = "ollama/ollama:0.40.11@sha256:dea72d1e22270fe095b68fdf756d2b489d615643c5a2eaebbc5f569181e322d8"
PYTHON_MIN = "python:3.11-slim@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535"
GITLEAKS = "zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f"
TRIVY = "aquasec/trivy:0.76.2@sha256:8f6bb947dbc528902e11f2f5be52f7b519f6a39d5d148f41166f2040499768fb"
OSV = "ghcr.io/google/osv-scanner:v2.8.0@sha256:ac5adadd5ad1bedcb2b09b68f7955084237754dbcc2cb77220fdb05d3d71cb7e"
BINFMT = "tonistiigi/binfmt:qemu-v10.0.4@sha256:8f58e6214f4cc9dc83ce8f5acad1ece508eb6b20e696a8c1e9f274481982c541"
BUILDKIT = "moby/buildkit:v0.26.2@sha256:de10faf919fc71ba4eb1dd7bd6449566d012b0c9436b1c61bfee21d621b009aa"
REGISTRY_IMAGE = "registry:2.8.3@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
LOCAL_REGISTRY = "localhost:5055"

# The three review lanes (ci.yml passes the same values to the action; a contract test compares them).
LANES = {
    "code": "code-quality.*,maintainability.*,testing.*,architecture.*,performance.*,lang.*",
    "security": "security.*",
    "docs": "documentation.*,refinement.*",
}
LANE_PATHS = (
    ":!benchmarks/fixtures :!skills/security/secrets :!tests/unit/test_rules.py :!tests/unit/test_analyzers.py "
    ":!tests/integration/test_review_pipeline.py :!docs/usage/examples.md"
)
# Published images: Dockerfile target -> (repository, blocked by the vulnerability gate).
IMAGES = {
    "reviewer": ("ai-code-reviewers", True),
    "classifier": ("ai-code-reviewers-classifier", True),
    "change-classifiers": ("ai-code-reviewers-change-classifiers", True),
    "mcp": ("ai-code-reviewers-mcp", True),
    "toolbox": ("ai-code-reviewers-toolbox", False),
    "fake-runtime": ("ai-code-reviewers-fake-runtime", False),
    "runtime": ("ai-code-reviewers-runtime", False),
}

JOBS: dict[str, dict] = {}


def job(name: str, help_: str, needs: tuple[str, ...] = (), lock: str = ""):
    def deco(fn):
        JOBS[name] = {"fn": fn, "help": help_, "needs": needs, "lock": lock}
        return fn

    return deco


class JobFailed(Exception):
    pass


# --- helpers -----------------------------------------------------------------------------


def sh(*cmd: str, ok: tuple[int, ...] = (0,), cwd: Path = ROOT, env: dict | None = None, stdin=None, out: Path | None = None) -> int:
    print("+ " + " ".join(cmd), flush=True)
    full = {**os.environ, "PWD": str(cwd), **(env or {})}
    kw = {"input": stdin} if isinstance(stdin, bytes) else {"stdin": stdin}
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("wb") as fh:
            rc = subprocess.run(cmd, cwd=cwd, env=full, stdout=fh, **kw).returncode
    else:
        rc = subprocess.run(cmd, cwd=cwd, env=full, **kw).returncode
    if ok and rc not in ok:
        raise JobFailed(f"exit {rc}: {' '.join(cmd)[:200]}")
    return rc


def cap(*cmd: str, cwd: Path = ROOT, check: bool = True) -> str:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env={**os.environ, "PWD": str(cwd)})
    if check and r.returncode:
        raise JobFailed(f"exit {r.returncode}: {' '.join(cmd)[:200]}\n{r.stderr.strip()}")
    return r.stdout.strip()


def quiet(*cmd: str) -> bool:
    return subprocess.run(cmd, cwd=ROOT, capture_output=True).returncode == 0


def dev(*args: str, root: Path = ROOT, **kw) -> int:
    return sh(sys.executable, "infrastructure/tasks.py", *args, cwd=root, **kw)


def scan(image: str, what: str) -> int:
    return sh("infrastructure/scripts/security-scan.sh", image, what)


def need(cond, message: str) -> None:
    if not cond:
        raise JobFailed(message)


def ram_mb() -> int:
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**20


_state_lock = threading.Lock()


def state(**values) -> dict:
    """Values one job hands to the next: merged into state.json, and into outputs.env for GitHub job outputs."""
    with _state_lock:
        data = json.loads(STATE.read_text()) if STATE.exists() else {}
        if values:
            data.update(values)
            WORK.mkdir(parents=True, exist_ok=True)
            STATE.write_text(json.dumps(data, indent=2))
            (WORK / "outputs.env").write_text("".join(f"{k}={v}\n" for k, v in data.items()))
    return data


def github(method: str, path: str, data: dict | None = None):
    need(os.environ.get("GH_TOKEN"), "--github / --publish need GH_TOKEN")
    base = os.environ.get("GITHUB_API_URL") or "https://api.github.com"
    url = path if path.startswith("https://") else f"{base}/repos/{REPO}/{path}"
    req = urllib.request.Request(url, method=method, data=json.dumps(data).encode() if data is not None else None)
    req.add_header("Authorization", f"Bearer {os.environ['GH_TOKEN']}")
    req.add_header("Accept", "application/vnd.github+json")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raise JobFailed(f"GitHub {method} {path}: {e.code} {e.read()[:300].decode(errors='replace')}") from None


def issue(a, title: str, body: str, labels: list[str], update: bool = False) -> None:
    """Open an issue once per title; `update` rewrites the open one."""
    if not a.github:
        (WORK / "issue.md").write_text(f"# {title}\n\nlabels: {', '.join(labels)}\n\n{body}")
        print(f"not reported (no --github): {title}; body in out/pipeline/issue.md")
        return
    found = next((i for i in github("GET", f"issues?state=open&per_page=100&labels={labels[0]}") if i["title"] == title), None)
    if found and update:
        github("PATCH", f"issues/{found['number']}", {"body": body})
    elif not found:
        found = github("POST", "issues", {"title": title, "body": body, "labels": labels})
    print(f"issue: {found['html_url']}")


def run_link() -> str:
    server = os.environ.get("GITHUB_SERVER_URL") or "https://github.com"
    rid = os.environ.get("GITHUB_RUN_ID")
    return f"Run: {server}/{REPO}/actions/runs/{rid}" if rid else "Run: local pipeline"


def upload_sarif(a, *files: Path) -> None:
    present = [f for f in files if f.exists()]
    if not a.github:
        print(f"SARIF kept locally (no --github): {', '.join(str(f.relative_to(ROOT)) for f in present) or 'none'}")
        return
    ref = os.environ.get("GITHUB_REF") or f"refs/heads/{cap('git', 'rev-parse', '--abbrev-ref', 'HEAD')}"
    for f in present:
        blob = base64.b64encode(gzip.compress(f.read_bytes())).decode()
        github("POST", "code-scanning/sarifs", {"commit_sha": cap("git", "rev-parse", "HEAD"), "ref": ref, "sarif": blob})
        print(f"uploaded {f.name}")


def base_commit(a) -> str:
    """What the change is compared with: --base, else the merge base with origin/main, else the first parent."""
    head = cap("git", "rev-parse", "HEAD")
    ref = a.base
    if not ref or set(ref) == {"0"}:
        ref = "origin/main"
    if not quiet("git", "cat-file", "-e", f"{ref}^{{commit}}"):
        ref = f"origin/{ref}"
    base = cap("git", "merge-base", ref, head)
    return cap("git", "rev-parse", f"{head}^1") if base == head else base


# --- ci.yml ------------------------------------------------------------------------------


@job("ci.test", "validate, lint, tests, docs, benchmark gate, schema-checked fixture reviews")
def ci_test(a):
    for t in ("validate", "lint", "test", "docs-check", "bench-gate"):
        dev(t)
    outs = []
    for d in [*sorted((ROOT / "benchmarks/fixtures").glob("*/")), ROOT / "examples/sample-repo"]:
        diff = next((d / n for n in ("diff.patch", "change.patch") if (d / n).exists()), None)
        if diff:
            out = f"out/reviews/{d.name}"
            shutil.rmtree(ROOT / out, ignore_errors=True)
            dev("review-offline", "--diff", str(diff.relative_to(ROOT)), "--out", out, ok=(0, 1), out=WORK / "reviews.txt")  # 1 = blocked
            outs.append(f"{out}/review.json")
    dev("schema-check", *outs)


@job("ci.python-compat", "the same tests on Python 3.11, the minimum supported")
def ci_python_compat(a):
    sh(
        "docker",
        "build",
        "-q",
        "-f",
        DOCKERFILE,
        "--target",
        "toolbox",
        "--build-arg",
        f"PYTHON_IMAGE={PYTHON_MIN}",
        "-t",
        "acr-toolbox:py311",
        ".",
    )
    sh(
        *("docker", "run", "--rm", "-u", "0:0", "-v", f"{ROOT}:{ROOT}", "-w", str(ROOT)),
        *("-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "COVERAGE_FILE=/tmp/.coverage", "--entrypoint", "python"),
        *("acr-toolbox:py311", "infrastructure/tasks.py", "test", "--out", "out/py311", "-p", "no:cacheprovider"),
    )


@job("ci.container", "image runs hardened, README claims, Compose and MCP end-to-end, deploy with rollback rehearsal", lock="compose")
def ci_container(a):
    dev("build", "--image", "acr-reviewer:ci")
    diff = (ROOT / "examples/sample-repo/change.patch").read_bytes()
    hard = ("docker", "run", "--rm", "-i", "--read-only", "--cap-drop", "ALL", "acr-reviewer:ci")
    sh(*hard, "review", "--profile", "offline", "--format", "legacy", stdin=diff, ok=(1,))
    dev("verify-claims", "--image", "acr-reviewer:ci")
    dev("e2e")
    dev("mcp-e2e")
    env = {"ACR_STATE_DIR": "out/pipeline/deploy-rehearsal"}
    shutil.rmtree(ROOT / env["ACR_STATE_DIR"], ignore_errors=True)
    try:
        sh("docker", "tag", "acr-reviewer:ci", "acr-reviewer:ci-verified")
        dev("deploy-test", "--image", "acr-reviewer:ci-verified", env=env)
        broken = b'FROM acr-reviewer:ci\nENTRYPOINT ["python","-c","import time; time.sleep(600)"]\n'
        sh("docker", "build", "-q", "-t", "acr-reviewer:ci-broken", "-", stdin=broken)
        rc = dev("deploy-test", "--image", "acr-reviewer:ci-broken", env={**env, "DEPLOY_TIMEOUT": "45"}, ok=())
        need(rc != 0, "a broken image was deployed")
        live = cap("docker", "ps", "--filter", "label=com.docker.compose.project=acr-test", "--format", "{{.Image}}").split()
        need("acr-reviewer:ci-verified" in live, f"rollback did not restore the verified image (running: {live})")
    finally:
        dev("teardown", ok=())


def action(step: str, **env) -> int:
    values = {"GITHUB_REPOSITORY": REPO, "RUNNER_TEMP": str(WORK), **env}
    return sh("integrations/github/acr-review.sh", step, env=values)


def lane(a, name: str) -> None:
    out = f"out/pipeline/lanes/review-{name}"
    shutil.rmtree(ROOT / out, ignore_errors=True)
    image = "acr-reviewer:lanes"
    dev("build", "--image", image)
    action("diff", BASE=base_commit(a), PATHS=LANE_PATHS)
    action("runtime", RUNTIME_IMAGE=OLLAMA, MODELS="qwen2.5-coder:1.5b")
    action("review", IMAGE=image, PROFILE=a.profile, SKILLS=LANES[name], OUT=out)
    need((ROOT / out / "review.json").exists(), f"lane {name} produced no result; see {out}/review.log")


for _n in LANES:
    job(f"ci.review-{_n}", f"review this change with the {_n} skills: rules + local model", lock="model")(lambda a, n=_n: lane(a, n))


@job("ci.review-gate", "merge the three lanes and enforce one gate", needs=tuple(f"ci.review-{n}" for n in LANES))
def ci_review_gate(a):
    out, image = "out/pipeline/review", "acr-reviewer:lanes"
    files = [f"out/pipeline/lanes/review-{n}/review.json" for n in LANES]
    missing = [f for f in files if not (ROOT / f).exists()]
    need(not missing, f"missing lane results: {missing}")
    result = WORK / "review-outputs.env"
    result.unlink(missing_ok=True)
    action("review", IMAGE=image, MERGE=" ".join(files), LANES=",".join(LANES), OUT=out, GITHUB_OUTPUT=str(result))
    got = dict(line.split("=", 1) for line in result.read_text().splitlines())
    if a.github and os.environ.get("PR_NUMBER"):
        action("comment", IMAGE=image, OUT=out)
    print(f"gate={got['gate']} degraded={got['degraded']} report={out}/review.md")
    need(got["degraded"] == "false", "review ran degraded: the model did not answer (see the lanes' review.log)")
    need(got["exit_code"] == "0", f"review gate: {got['gate']}")


# --- security.yml ------------------------------------------------------------------------


@job("security.level1", "secrets in the full history, SAST, Dockerfile, dependencies, pins and permissions")
def security_level1(a):
    sh(
        "docker",
        "run",
        "--rm",
        "-v",
        f"{ROOT}:/src:ro",
        GITLEAKS,
        "git",
        "/src",
        "--config",
        "/src/.gitleaks.toml",
        "--redact",
        "--no-banner",
    )
    failed = [w for w in ("sast", "dockerfile", "deps") if sh("infrastructure/scripts/security-scan.sh", "-", w, ok=())]
    dev("validate")
    upload_sarif(a, ROOT / "out/security/semgrep.sarif", ROOT / "out/security/trivy-fs.sarif")
    need(not failed, f"findings in: {', '.join(failed)}")


@job("security.osv", "known vulnerabilities in dependency manifests (OSV)")
def security_osv(a):
    sarif = ROOT / "out/security/osv.sarif"
    src = ("docker", "run", "--rm", "-v", f"{ROOT}:/src:ro", OSV, "scan", "source", "--recursive")
    sh(*src, "--format", "sarif", "/src", out=sarif, ok=(0, 1))
    upload_sarif(a, sarif)
    sh(*src, "/src")


@job("security.level2", "image scan gate, and SBOM diff against the base commit")
def security_level2(a):
    dev("build", "--image", "acr-reviewer:pr")
    scan("acr-reviewer:pr", "image")
    sh("docker", "build", "-q", "-f", DOCKERFILE, "--target", "mcp", "-t", "acr-mcp:pr", ".")  # has third-party packages
    scan("acr-mcp:pr", "image")
    sec = ROOT / "out/security"
    scan("acr-reviewer:pr", "sbom")
    shutil.move(sec / "sbom.cdx.json", sec / "sbom-pr.cdx.json")
    tree = WORK / "base"
    shutil.rmtree(tree, ignore_errors=True)
    tree.mkdir(parents=True)
    tar = subprocess.run(["git", "archive", base_commit(a)], cwd=ROOT, capture_output=True, check=True).stdout
    sh("tar", "-x", "-C", str(tree), stdin=tar)
    if (tree / DOCKERFILE).exists():
        sh("docker", "build", "-q", "-f", DOCKERFILE, "--target", "reviewer", "-t", "acr-reviewer:base", ".", cwd=tree)
        scan("acr-reviewer:base", "sbom")
        shutil.move(sec / "sbom.cdx.json", sec / "sbom-base.cdx.json")
        dev(
            "py",
            "infrastructure/scripts/sbom_diff.py",
            "out/security/sbom-base.cdx.json",
            "out/security/sbom-pr.cdx.json",
            out=sec / "sbom-diff.md",
        )
        print((sec / "sbom-diff.md").read_text())


@job("security.level3", "nightly: CodeQL, all-severity image scan, attack surface, prompt-injection suite")
def security_level3(a):
    sec = ROOT / "out/security"
    sec.mkdir(parents=True, exist_ok=True)
    try:
        sh("docker", "build", "-q", "--platform", "linux/amd64", "-f", DOCKERFILE, "--target", "codeql", "-t", "acr-codeql:local", ".")
        script = (
            "/opt/codeql/codeql database create /tmp/db --language=python --source-root=/src --threads=0 -q && "
            "/opt/codeql/codeql database analyze /tmp/db codeql/python-queries:codeql-suites/python-security-extended.qls "
            f"--threads=0 --ram={max(3000, ram_mb() // 2)} -q "
            "--format=sarif-latest --sarif-category=/language:python --output=/tmp/codeql.sarif && cat /tmp/codeql.sarif"
        )
        run = ("docker", "run", "--rm", "--platform", "linux/amd64", "--network", "none", "-v", f"{ROOT}:/src:ro", "--entrypoint", "sh")
        sh(*run, "acr-codeql:local", "-c", f"({script}) 2>/tmp/log || {{ cat /tmp/log >&2; exit 1; }}", out=sec / "codeql.sarif")
        text = (sec / "codeql.sarif").read_text()
        (sec / "codeql.sarif").write_text(text[text.index("{") :])
        found = [r for x in json.loads((sec / "codeql.sarif").read_text())["runs"] for r in x.get("results", [])]
        print(f"CodeQL: {len(found)} result(s) (report-only)")
        for r in found:
            loc = r["locations"][0]["physicalLocation"]
            print(f"  {r['ruleId']} {loc['artifactLocation']['uri']}:{loc.get('region', {}).get('startLine', '?')}")
        upload_sarif(a, sec / "codeql.sarif")
        dev("build", "--image", "acr-reviewer:nightly")
        sh(
            *("docker", "run", "--rm", "-v", "/var/run/docker.sock:/var/run/docker.sock:ro", "-v", "acr-trivy-cache:/root/.cache/trivy"),
            *("-v", f"{sec}:/out", TRIVY, "image", "--scanners", "vuln,secret,misconfig", "--format", "json"),
            *("--output", "/out/trivy-full.json", "acr-reviewer:nightly"),
        )
        dev("py", "infrastructure/scripts/attack_surface.py")
        dev("test-security")
    except JobFailed:
        today = dt.date.today().isoformat()
        body = f"{run_link()}\n\nReproduce: `docker compose run --rm dev pipeline security.level3`. Reports: out/security."
        issue(a, f"Nightly security scan failed ({today})", body, ["automated", "security"])
        raise


# --- scheduled.yml -----------------------------------------------------------------------


@job("scheduled.daily", "quick regression, docs, dependency and secret checks")
def scheduled_daily(a):
    for t in ("validate", "test-fast", "docs-check"):
        dev(t)
    scan("-", "deps")
    scan("-", "secrets")


@job("scheduled.weekly", "benchmark stability, fault injection, Compose resilience", lock="compose")
def scheduled_weekly(a):
    dev("bench-gate", "--repeat", "3")
    dev("test-resilience")
    dev("resilience")


@job("scheduled.monthly", "improvement proposal, kept as one issue per month")
def scheduled_monthly(a):
    dev("evolve")
    title = f"Monthly improvement proposal {dt.date.today():%Y-%m}"
    issue(a, title, (ROOT / "out/proposal.md").read_text(), ["evolution", "automated"], update=True)


@job("scheduled.report-failure", "open an issue saying the scheduled run failed")
def scheduled_report_failure(a):
    body = f"{run_link()}\n\nReproduce locally: `docker compose run --rm dev pipeline scheduled`."
    issue(a, f"Scheduled automation failed ({dt.date.today().isoformat()})", body, ["automated", "bug"])


# --- model-e2e.yml -----------------------------------------------------------------------


@job("model-e2e.run", "every fixture reviewed through a real model baked into the runtime image (--model)", lock="model")
def model_e2e(a):
    ref, port = a.model or "qwen2.5-coder:0.5b", "18090"
    env = {
        "ACR_RUNTIME_MODELS": ref,
        "ACR_SMALL_MODEL": ref,
        "LLM_MEMORY": "6g",
        "ACR_HOST_PORT": port,
        "COMPOSE_PROJECT_NAME": "acr-model-e2e",
        "LLM_RUNTIME_IMAGE": "acr-runtime:model-e2e",
    }
    if (os.cpu_count() or 4) < 4:
        env["LLM_CPUS"] = str(os.cpu_count())
    compose, url, out = ("docker", "compose", "--profile", "model"), f"http://127.0.0.1:{port}", ROOT / "out/model"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)

    def review(fixture: Path) -> dict:
        req = urllib.request.Request(f"{url}/v1/review", data=(fixture / "diff.patch").read_bytes(), headers={"Content-Type": "text/plain"})
        with urllib.request.urlopen(req, timeout=900) as r:
            return json.load(r)

    try:
        sh(*compose, "build", "llm-runtime", env=env)
        sh(*compose, "up", "-d", "--build", "--wait", "--wait-timeout", "900", env=env)
        sh("infrastructure/scripts/smoke.sh", env={**env, "BASE_URL": url, "REQUIRE_MODEL": "1", "SMOKE_TIMEOUT": "600"})
        fixtures = sorted(p.parent for p in (ROOT / "benchmarks/fixtures").glob("*/diff.patch"))
        rows = {}
        for f in fixtures:
            rows[f.name] = review(f)
            (out / f"{f.name}.json").write_text(json.dumps(rows[f.name]))
        dev("schema-check", *(f"out/model/{n}.json" for n in rows))
        degraded = [n for n, r in rows.items() if r["run"]["degraded"]]
        print(
            f"reviews={len(rows)} degraded={len(degraded)} model_findings={sum(r['summary']['by_source']['model'] for r in rows.values())}"
        )
        need(not degraded, f"model runs must not be degraded: {degraded}")
        sh(*compose, "exec", "-T", "reviewer", "acr", "models", "verify", env=env, out=out / "digests.txt")
        prints = [sorted(x["fingerprint"] for x in review(ROOT / "benchmarks/fixtures/python-unsafe")["findings"]) for _ in range(2)]
        need(prints[0] == prints[1], "the same input gave different findings")
    finally:
        sh(*compose, "logs", "--no-color", env=env, out=out / "compose.log", ok=())
        sh(*compose, "down", "-v", env=env, ok=())


# --- model-matrix.yml --------------------------------------------------------------------


@job("model-matrix.plan", "choose the models (--select all|small|changed|IDS, --max-disk-mb)")
def matrix_plan(a):
    changed = WORK / "changed.txt"
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text(cap("git", "diff", "--name-only", base_commit(a), "HEAD", "--", "models/registry") + "\n")
    script = (sys.executable, "infrastructure/scripts/model_matrix.py", "plan")
    models = cap(*script, "--select", a.select, "--max-disk-mb", a.max_disk_mb, "--changed-files", str(changed))
    state(models=models)
    print(models)


def evaluate(model: dict) -> None:
    mid, ref, out = model["id"], model["ref"], ROOT / "out/matrix" / model["id"]
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    os.chown(out, 10001, 10001)  # the reviewer image's user writes bench.json
    free = shutil.disk_usage("/").free // 2**20  # this container's root is on Docker's disk, where the model goes
    need(free >= model["disk_mb"] + 8000, f"{mid}: {free} MB free, needs {model['disk_mb'] + 8000}")
    net, rt = "acr-matrix-net", "acr-matrix-runtime"
    quiet("docker", "rm", "-f", rt)
    quiet("docker", "network", "create", net)
    try:
        sh("docker", "run", "-d", "--name", rt, "--network", net, "--network-alias", "llm-runtime", "-p", "127.0.0.1::11434", OLLAMA)
        for _ in range(30):
            if quiet("docker", "exec", rt, "ollama", "list"):
                break
            time.sleep(2)
        pulled = False
        for wait in (10, 20, 0):
            pulled = pulled or sh("docker", "exec", rt, "ollama", "pull", ref, ok=()) == 0
            if pulled:
                break
            time.sleep(wait)
        result = {"id": mid, "ref": ref, "pulled": pulled, "digest": "", "bench": None}
        have, swap = ram_mb(), int(re.search(r"SwapTotal:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) // 1024
        short, rc = model["min_ram_mb"] - have, 0
        if pulled and short > 0 and ON_GITHUB and swap >= short:  # the workflow added swap; never swap someone's own machine
            result["swap_mb"] = swap
            short = 0
        if pulled and short > 0:
            result["bench_skipped"] = f"needs {model['min_ram_mb']} MB RAM, this machine has {have}"
        elif pulled:
            start = time.monotonic()  # load before timing: a cold load on CPU can outlast one review call
            rc = sh("timeout", "1200", "docker", "exec", rt, "ollama", "run", ref, "Reply with OK.", ok=())
            print(f"{mid} loaded in {time.monotonic() - start:.0f} s, exit {rc}")
        if pulled and short <= 0 and rc == 0:
            run = ("docker", "run", "--rm", "--network", net, "-v", f"{ROOT}/benchmarks:/opt/acr/benchmarks:ro", "-v", f"{out}:/out")
            env = ("-e", "ACR_MODEL_HOST=http://llm-runtime:11434", "-e", f"ACR_SMALL_MODEL={mid}", "-e", "ACR_MEMORY_BUDGET_MB=65536")
            rc = sh(
                *run,
                *env,
                "acr-reviewer:matrix",
                "bench",
                "--profile",
                "balanced",
                "--policy",
                "evaluation",
                "--out",
                "/out/bench.json",
                ok=(),
            )
            if (out / "bench.json").exists():
                result["bench"] = json.loads((out / "bench.json").read_text())
        if pulled:
            port = cap("docker", "port", rt, "11434/tcp").splitlines()[0]
            with urllib.request.urlopen(f"http://{port}/api/tags", timeout=30) as r:
                tags = json.load(r)["models"]
            result["digest"] = next((m["digest"] for m in tags if m["name"] in (ref, f"{ref}:latest")), "")
        need(rc == 0, f"{mid}: loading or benchmarking exited {rc}")  # after the digest, so a failed model is still pinned
    finally:
        if "result" in locals():
            (out / "result.json").write_text(json.dumps(result))
            print(json.dumps({k: v for k, v in result.items() if k != "bench"}))
        quiet("docker", "rm", "-f", "-v", rt)
        quiet("docker", "network", "rm", net)


@job(
    "model-matrix.evaluate",
    "pull, benchmark and record the digest of each planned model, one at a time",
    needs=("model-matrix.plan",),
    lock="model",
)
def matrix_evaluate(a):
    models = json.loads(a.matrix_model or state().get("models", "[]"))
    models = models if isinstance(models, list) else [models]
    dev("build", "--image", "acr-reviewer:matrix")
    failed = []
    for m in models:
        try:
            evaluate(m)
        except JobFailed as e:
            print(f"FAILED {m['id']}: {e}")
            failed.append(m["id"])
    need(not failed, f"models failed: {failed}")


@job("model-matrix.report", "comparison table, and manifests with the digests pinned (out/pinned)", needs=("model-matrix.evaluate",))
def matrix_report(a):
    script, pinned = "infrastructure/scripts/model_matrix.py", ROOT / "out/pinned"
    if not list((ROOT / "out/matrix").glob("*/result.json")):
        print("no models were evaluated")
        return
    rc = sh(sys.executable, script, "report", "out/matrix", out=ROOT / "out/matrix/report.md", ok=())
    print((ROOT / "out/matrix/report.md").read_text())
    shutil.rmtree(pinned, ignore_errors=True)
    shutil.copytree(ROOT / "models/registry", pinned)
    rc |= sh(sys.executable, script, "pin", "out/matrix", str(pinned), ok=())
    need(rc == 0, "a model could not be pulled or pinned, or failed every case")


# --- pages.yml ---------------------------------------------------------------------------


@job("pages.build", "documentation site into out/site")
def pages_build(a):
    dev("docs-site")


@job("pages.deploy", "push out/site to the gh-pages branch, if Pages serves it (GitHub deploys its own build)", needs=("pages.build",))
def pages_deploy(a):
    site = ROOT / "out/site"
    need((site / "index.html").exists(), "out/site is empty: run pages.build first")
    if a.publish:
        source = github("GET", "pages")
        ours = source["build_type"] == "legacy" and source["source"]["branch"] == "gh-pages"
        need(ours, "not published: Pages is not set to deploy from the gh-pages branch, so GitHub publishes this site itself")
    tree = WORK / "gh-pages"
    shutil.rmtree(tree, ignore_errors=True)
    shutil.copytree(site, tree)
    (tree / ".nojekyll").touch()
    sh("git", "init", "-q", "-b", "gh-pages", cwd=tree)
    sh("git", "add", "-A", cwd=tree)
    sh("git", *BOT, "commit", "-q", "-m", f"Documentation site for {cap('git', 'rev-parse', '--short', 'HEAD')}", cwd=tree)
    push(a, tree, "+HEAD:refs/heads/gh-pages")


# --- publishing: rehearsed against a local registry and git remote unless --publish ------


def push(a, tree: Path, *refs: str) -> None:
    """Push to GitHub with --publish; otherwise to a throwaway bare repository, so the push itself is exercised."""
    if a.publish:
        need(os.environ.get("GH_TOKEN"), "--publish needs GH_TOKEN")
        ask = WORK / "askpass.sh"
        ask.write_text('#!/bin/sh\ncase "$1" in *sername*) echo x-access-token ;; *) echo "$GH_TOKEN" ;; esac\n')
        ask.chmod(0o755)
        url, env = f"https://github.com/{REPO}.git", {"GIT_ASKPASS": str(ask), "GIT_TERMINAL_PROMPT": "0"}
    else:
        url, env = str(WORK / "origin.git"), {}
        if not Path(url).exists():
            sh("git", "clone", "-q", "--bare", str(ROOT), url)
    sh("git", "push", "--atomic", url, *refs, cwd=tree, env=env)


def registry(a) -> tuple[str, str]:
    """(GHCR host/repository, Docker Hub host/namespace); both on the throwaway registry when rehearsing."""
    if a.publish:
        return f"ghcr.io/{REPO}", f"docker.io/{(os.environ.get('DOCKERHUB_NAMESPACE') or REPO.split('/')[0]).lower()}"
    name = "acr-pipeline-registry"
    if cap("docker", "inspect", "-f", "{{.State.Running}}", name, check=False) != "true":
        quiet("docker", "rm", "-f", "-v", name)
        sh("docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{LOCAL_REGISTRY.split(':')[1]}:5000", REGISTRY_IMAGE)
        time.sleep(2)
    return f"{LOCAL_REGISTRY}/ghcr/{REPO}", f"{LOCAL_REGISTRY}/{REPO.split('/')[0]}"


def login(a, host: str) -> None:
    if not a.publish:
        return
    user, var = ("x-access-token", "GH_TOKEN") if host == "ghcr.io" else (os.environ.get("DOCKERHUB_USERNAME"), "DOCKERHUB_TOKEN")
    need(user and os.environ.get(var), f"--publish to {host} needs {var}" + ("" if host == "ghcr.io" else " and DOCKERHUB_USERNAME"))
    sh("docker", "login", host, "-u", user, "--password-stdin", stdin=os.environ[var].encode())


def signing(a) -> tuple[list[str], list[str]]:
    """cosign (sign, verify) arguments: keyless on GitHub, $COSIGN_PRIVATE_KEY elsewhere, a throwaway key when rehearsing."""
    if a.publish and os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
        return [], ["--certificate-identity-regexp", f"(?i)^https://github.com/{REPO}/", "--certificate-oidc-issuer", OIDC]
    keys = WORK / "keys"
    keys.mkdir(parents=True, exist_ok=True)
    if a.publish:
        need(os.environ.get("COSIGN_PRIVATE_KEY"), "publishing outside GitHub needs COSIGN_PRIVATE_KEY (and COSIGN_PASSWORD) to sign")
        (keys / "publish.pub").write_text(cap("cosign", "public-key", "--key", "env://COSIGN_PRIVATE_KEY") + "\n")
        return ["--key", "env://COSIGN_PRIVATE_KEY"], ["--key", str(keys / "publish.pub")]
    os.environ["COSIGN_PASSWORD"] = ""
    if not (keys / "cosign.key").exists():
        sh("cosign", "generate-key-pair", cwd=keys)
    offline = ["--tlog-upload=false", "--use-signing-config=false"]  # a rehearsal must not write to the public log
    return ["--key", str(keys / "cosign.key"), *offline], ["--key", str(keys / "cosign.pub"), "--insecure-ignore-tlog=true"]


def verify_signature(ref: str, verify: list[str], out: Path, waits: tuple[int, ...] = (2, 5, 10, 20, 30, 60, 120, 180, 180)) -> None:
    """Docker Hub can take over a minute to serve a signature it just accepted, so retry for ~10 min; the last attempt must pass."""
    for wait in waits:
        if sh("cosign", "verify", *verify, ref, out=out, ok=()) == 0:
            return
        print(f"signature not verified yet, trying again in {wait} s", flush=True)
        time.sleep(wait)
    sh("cosign", "verify", *verify, ref, out=out)


def buildx_push(a, target: str, repo: str, tags: list[str], args: dict[str, str], tree: Path = ROOT) -> str:
    """Build for every platform, push with provenance and SBOM, sign, verify; returns the digest."""
    if a.publish:
        sh("docker", "run", "--privileged", "--rm", BINFMT, "--install", "arm64")
    builder = "acr-pipeline"
    if not quiet("docker", "buildx", "inspect", builder):
        opts = ("--driver-opt", "network=host", "--driver-opt", f"image={BUILDKIT}")
        sh("docker", "buildx", "create", "--name", builder, "--driver", "docker-container", *opts)
    meta = WORK / f"build-{target}.json"
    sh(
        *("docker", "buildx", "build", "--builder", builder, "--progress", "plain", "-f", DOCKERFILE, "--target", target, "--push"),
        *("--platform", "linux/amd64,linux/arm64" if a.publish else "linux/amd64", "--provenance", "mode=max", "--sbom", "true"),
        *(x for k, v in args.items() for x in ("--build-arg", f"{k}={v}")),
        *(x for t in tags for x in ("-t", f"{repo}:{t}")),
        *("--metadata-file", str(meta), "."),
        cwd=tree,
    )
    digest = json.loads(meta.read_text())["containerimage.digest"]
    need(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), f"no digest for {target}")
    sign, verify = signing(a)
    sh("cosign", "sign", "--yes", *sign, f"{repo}@{digest}")
    verify_signature(f"{repo}@{digest}", verify, WORK / f"verify-{target}.json")
    print(f"published {repo}@{digest} ({', '.join(tags)})")
    return digest


def release_script(*args: str, root: Path = ROOT) -> str:
    return cap(sys.executable, str(root / "infrastructure/scripts/release.py"), *args)


def image_meta(a) -> dict[str, str]:
    version = a.version or ("" if ON_GITHUB else state().get("version", ""))
    revision = a.revision or cap("git", "rev-parse", "HEAD")
    lines = release_script("image-tags", "--version", version, "--revision", revision, "--namespace", registry(a)[1].split("/")[-1])
    return dict(x.split("=", 1) for x in lines.splitlines())


def release_tree(a) -> Path:
    """The tree being released: the bumped clone of this run, else the checkout."""
    tree = WORK / "release-tree"
    return tree if not ON_GITHUB and state().get("mode") == "bump" and tree.exists() else ROOT


@job("images.base", "build, push and sign the base image", needs=("release.publish",))
def images_base(a):
    m, hub = image_meta(a), registry(a)[1]
    login(a, "docker.io")
    args = {"VERSION": m["version"], "REVISION": m["revision"]}
    state(base_digest=buildx_push(a, "base", f"{hub}/ai-code-reviewers-base", m["tags"].split(), args, release_tree(a)))


def publish_image(a, target: str) -> None:
    (name, gated), m, hub, tree = IMAGES[target], image_meta(a), registry(a)[1], release_tree(a)
    digest = a.base_digest or state().get("base_digest", "")
    need(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "base digest missing: run images.base first or pass --base-digest")
    login(a, "docker.io")
    args = {"BASE": f"{hub}/ai-code-reviewers-base@{digest}", "VERSION": m["version"], "REVISION": m["revision"]}
    if gated:
        opts = [x for k, v in args.items() for x in ("--build-arg", f"{k}={v}")]
        sh("docker", "build", "-q", "-f", DOCKERFILE, "--target", target, *opts, "-t", f"acr-{target}:scan", ".", cwd=tree)
        scan(f"acr-{target}:scan", "image")
    buildx_push(a, target, f"{hub}/{name}", m["tags"].split(), args, tree)


for _t in IMAGES:
    job(f"images.{_t}", f"build{', scan' if IMAGES[_t][1] else ''}, push and sign {IMAGES[_t][0]}", needs=("images.base",), lock="release")(
        lambda a, t=_t: publish_image(a, t)
    )


# --- release.yml -------------------------------------------------------------------------


@job("release.plan", "decide the next version from CHANGELOG [Unreleased] or --bump, or take --version")
def release_plan(a):
    sha = cap("git", "rev-parse", "HEAD")
    state(sha=sha, mode="none", version="")
    if a.version:
        v = a.version.removeprefix("v")
        dev("release", "check", v)
        if not quiet("git", "rev-parse", "-q", "--verify", f"refs/tags/v{v}"):
            need(quiet("git", "merge-base", "--is-ancestor", sha, "origin/main"), f"{sha} is not on main")
            sh("git", *BOT, "tag", "-a", f"v{v}", "-m", f"v{v}", sha)
            push(a, ROOT, f"refs/tags/v{v}")
        state(mode="publish", version=v)
        return
    if a.head_sha and a.head_sha != sha:
        print(f"main moved past {a.head_sha}; the CI run for {sha} releases it")
        return
    labels = [f"release:{a.bump}"] if a.bump != "auto" else []
    if a.head_sha and not labels:
        pulls = github("GET", f"commits/{sha}/pulls") or [{}]
        labels = [x["name"] for x in pulls[0].get("labels", [])]
    plan = json.loads(release_script("plan", *(x for n in labels for x in ("--label", n))))
    print(json.dumps(plan))
    if not plan["next"]:
        return
    need(not quiet("git", "rev-parse", "-q", "--verify", f"refs/tags/v{plan['next']}"), f"v{plan['next']} already exists")
    state(mode="bump", version=plan["next"])


@job("release.bump", "write the version, re-test the bumped tree, push the release commit and tag", needs=("release.plan",))
def release_bump(a):
    version = a.version or state().get("version")
    if state().get("mode", "bump") != "bump" or not version:
        print("nothing to bump")
        return
    if a.publish and not ON_GITHUB:
        need(not cap("git", "status", "--porcelain"), "commit or stash your changes before publishing")
        need(cap("git", "rev-parse", "HEAD") == cap("git", "rev-parse", "origin/main"), "publish only from an up-to-date main")
    tree = WORK / "release-tree"
    shutil.rmtree(tree, ignore_errors=True)
    sh("git", "clone", "-q", "--no-hardlinks", str(ROOT), str(tree))
    print(release_script("apply", version, root=tree))
    dev("ci", root=tree)
    sh("git", *BOT, "commit", "-qam", f"Release {version}", cwd=tree)
    sh("git", *BOT, "tag", "-a", f"v{version}", "-m", f"v{version}", cwd=tree)
    push(a, tree, "HEAD:refs/heads/main", f"refs/tags/v{version}")
    state(mode="bump", version=version, sha=cap("git", "rev-parse", "HEAD", cwd=tree))


@job("release.publish", "scan gate, SBOM, signed reviewer image on GHCR, GitHub release", needs=("release.bump",))
def release_publish(a):
    version = (a.version or state().get("version", "")).removeprefix("v")
    if not version:
        print("nothing to release")
        return
    tree, image = release_tree(a), registry(a)[0]
    dev("release", "check", version, root=tree)
    if a.test:  # a hand-made tag; the automatic path tested the tree in release.bump
        dev("ci", root=tree)
    revision = cap("git", "rev-parse", "HEAD", cwd=tree)
    dev("build", "--image", "acr-reviewer:release", root=tree)
    scan("acr-reviewer:release", "image")
    scan("acr-reviewer:release", "sbom")
    login(a, "ghcr.io")
    digest = buildx_push(a, "reviewer", image, [version, "latest"], {"VERSION": version, "REVISION": revision}, tree)
    sbom, (sign, _) = ROOT / "out/security/sbom.cdx.json", signing(a)
    sh("cosign", "attest", "--yes", *sign, "--type", "cyclonedx", "--predicate", str(sbom), f"{image}@{digest}")
    check = f'--certificate-identity-regexp "^https://github.com/{REPO}/" --certificate-oidc-issuer {OIDC}'
    if not (a.publish and ON_GITHUB):
        check = "--key cosign.pub"
    ref = f"{image}@{digest}"
    notes = f"{release_script('notes', version, root=tree)}\n\n**Image:** `{ref}`\n\nVerify: `cosign verify {ref} {check}`\n"
    (WORK / "notes.md").write_text(notes)
    state(version=version, sha=revision, candidate=f"{image}:{version}")
    if not a.publish:
        print("GitHub release not created (no --publish); notes in out/pipeline/notes.md")
        return
    rel = github("POST", "releases", {"tag_name": f"v{version}", "name": f"v{version}", "body": notes})
    assets = [sbom, *([] if ON_GITHUB else [WORK / "keys/publish.pub"])]
    for f in assets:
        name = "cosign.pub" if f.suffix == ".pub" else f.name
        req = urllib.request.Request(f"{rel['upload_url'].split('{')[0]}?name={name}", method="POST", data=f.read_bytes())
        req.add_header("Authorization", f"Bearer {os.environ['GH_TOKEN']}")
        req.add_header("Content-Type", "application/octet-stream")
        urllib.request.urlopen(req, timeout=60).close()
    print(rel["html_url"])


# --- deploy.yml --------------------------------------------------------------------------


def published_versions() -> list[str]:
    """Released image versions on GHCR, newest first (the registry needs no login; the GitHub API limits anonymous calls)."""
    with urllib.request.urlopen(f"https://ghcr.io/token?scope=repository:{REPO}:pull", timeout=30) as r:
        token = json.load(r)["token"]
    req = urllib.request.Request(f"https://ghcr.io/v2/{REPO}/tags/list?n=1000", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        tags = [t for t in json.load(r)["tags"] if re.fullmatch(r"\d+\.\d+\.\d+", t)]
    return sorted(tags, key=lambda t: [int(x) for x in t.split(".")], reverse=True)


@job(
    "deploy.test", "previous release, then the candidate (--image), in a disposable environment", needs=("release.publish",), lock="compose"
)
def deploy_test(a):
    tags = published_versions()
    need(tags or a.image, "no published release to deploy; pass --image")
    candidate = a.image or state().get("candidate") or f"ghcr.io/{REPO}:{tags[0]}"
    older = [t for t in tags if not candidate.endswith(f":{t}")]
    if candidate.startswith("ghcr.io/") and not a.cosign_key:
        verify = ["--certificate-identity-regexp", f"(?i)^https://github.com/{REPO}/", "--certificate-oidc-issuer", OIDC]
    elif candidate.startswith("ghcr.io/"):
        verify = ["--key", a.cosign_key]
    else:
        verify = signing(a)[1] if candidate.startswith(LOCAL_REGISTRY) else None
    if verify is not None:  # refuse unsigned registry images; a locally built image has no signature
        sh("cosign", "verify", *verify, candidate, out=WORK / "verify-candidate.json")
    images = ([f"ghcr.io/{REPO}:{older[0]}"] if older else []) + [candidate]
    try:
        for image in images:
            if verify is not None or image != candidate:
                sh("docker", "pull", "-q", image)
            dev("deploy-test", "--image", image)
    finally:
        dev("teardown", ok=())


# --- runner ------------------------------------------------------------------------------

SETS = {
    "all": ["ci", "security.level1", "security.osv", "security.level2", "pages.build"],
    "release": ["release.plan", "release.bump", "release.publish", "images", "deploy", "pages"],
    "scheduled": ["scheduled.daily", "scheduled.weekly", "scheduled.monthly"],
}
SETS["full"] = ["all", "security.level3", "scheduled", "model-e2e", "release"]


def expand(target: str) -> list[str]:
    if target in SETS:
        return [j for t in SETS[target] for j in ([t] if t in JOBS else expand(t) if t != target else [])]
    if target in JOBS:
        return [target]
    found = [j for j in JOBS if j.startswith(f"{target}.")]
    if not found:
        raise SystemExit(f"unknown target {target!r}; see: pipeline --list")
    return found


def alone(name: str, running) -> bool:
    """Must `name` wait? Model jobs run by themselves: sharing the CPU makes model calls time out and degrades the review."""
    return bool(running) and "model" in {JOBS[n]["lock"] for n in (name, *running)}


def run_all(names: list[str], parallel: int, argv: list[str]) -> int:
    """Each job is its own process with its own log; a job waits for the jobs it needs that are part of this run."""
    WORK.mkdir(parents=True, exist_ok=True)
    locks = {j["lock"]: threading.Lock() for j in JOBS.values() if j["lock"]}
    done: dict[str, tuple[str, float]] = {}
    futures: dict[cf.Future, str] = {}

    def one(name: str) -> tuple[str, float]:
        with locks.get(JOBS[name]["lock"]) or threading.Lock():
            start = time.monotonic()
            print(f"  start  {name}\n", end="", flush=True)
            with (WORK / f"{name}.log").open("wb") as log:
                cmd = [sys.executable, "-u", __file__, "--inner", name, *argv]
                env = {**os.environ, "COVERAGE_FILE": f"/tmp/coverage-{name}"}  # noqa: S108 - private to this container
                rc = subprocess.run(cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT).returncode
            return ("pass" if rc == 0 else "FAIL", time.monotonic() - start)

    with cf.ThreadPoolExecutor(parallel) as pool:
        waiting = list(names)
        while waiting or futures:
            for n in list(waiting):
                needs = [d for d in JOBS[n]["needs"] if d in names]
                if any(done.get(d, ("pass",))[0] != "pass" for d in needs):
                    done[n] = ("skipped", 0.0)
                    print(f"  skip   {n} (a job it needs did not pass)", flush=True)
                    waiting.remove(n)
                elif all(d in done for d in needs) and not alone(n, futures.values()):
                    futures[pool.submit(one, n)] = n
                    waiting.remove(n)
            if futures:
                for f in cf.wait(futures, return_when=cf.FIRST_COMPLETED).done:
                    n = futures.pop(f)
                    done[n] = f.result()
                    print(f"  {done[n][0]:<6} {n} ({done[n][1]:.0f}s)", flush=True)
                    if done[n][0] == "FAIL":
                        tail = (WORK / f"{n}.log").read_text(errors="replace").splitlines()[-25:]
                        print("\n".join(f"    | {x}" for x in tail), flush=True)
    rows = [f"| `{n}` | {done[n][0]} | {done[n][1]:.0f}s | `out/pipeline/{n}.log` |" for n in names]
    table = "\n".join(["| Job | Result | Time | Log |", "|---|---|---|---|", *rows])
    (WORK / "summary.md").write_text(table + "\n")
    print(f"\n{table}")
    bad = [n for n in names if done[n][0] != "pass"]
    print(f"\nRESULT: {'PASS' if not bad else 'FAIL: ' + ', '.join(bad)}")
    return 1 if bad else 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="pipeline", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("targets", nargs="*")
    ap.add_argument("--list", action="store_true", help="list every job and set")
    ap.add_argument("--parallel", type=int, default=max(1, (os.cpu_count() or 2) // 2), help="jobs at once (default: half the CPUs)")
    ap.add_argument("--inner", help=argparse.SUPPRESS)
    ap.add_argument("--github", action="store_true", help="report to GitHub (PR comment, issues, SARIF)")
    ap.add_argument("--publish", action="store_true", help="really publish: images, release commit and tag, GitHub release, site")
    ap.add_argument("--base", default="", help="commit or branch to compare the change with (default origin/main)")
    ap.add_argument("--profile", default="patient", help="ci.review-*: review profile (GitHub uses balanced: same model, shorter limits)")
    ap.add_argument("--version", default="", help="release: publish this version instead of planning one")
    ap.add_argument("--bump", default="auto", choices=["auto", "patch", "minor", "major"])
    ap.add_argument("--head-sha", default="", help="release: the commit CI passed on; a newer main is left to its own run")
    ap.add_argument("--revision", default="", help="images: commit recorded in the image")
    ap.add_argument("--base-digest", default="", help="images: digest from images.base when it ran elsewhere")
    ap.add_argument("--test", action="store_true", help="release.publish: run ci on the tree first")
    ap.add_argument("--image", default="", help="deploy: candidate image")
    ap.add_argument("--cosign-key", default="", help="deploy: public key of a release signed outside GitHub")
    ap.add_argument("--model", default="", help="model-e2e: runtime ref")
    ap.add_argument("--select", default="all", help="model-matrix: all | small | changed | registry ids")
    ap.add_argument("--max-disk-mb", default="30000", help="model-matrix: skip larger models")
    ap.add_argument("--matrix-model", default="", help="model-matrix.evaluate: one planned model as JSON")
    return ap


HELPERS = ("acr-pipeline-registry", "llm-runtime")


def cleanup(before: set[str]) -> None:
    """Remove the helper containers this run started, not those another run or the user had already."""
    if not ON_GITHUB:  # a GitHub runner is thrown away anyway, and its later steps still use them
        for name in HELPERS:
            if name not in before:
                quiet("docker", "rm", "-f", "-v", name)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    a = parser().parse_args(argv)
    if a.inner:
        try:
            JOBS[a.inner]["fn"](a)
            return 0
        except JobFailed as e:
            print(f"\nFAILED {a.inner}: {e}", flush=True)
            return 1
    if a.list:
        for n, j in JOBS.items():
            print(f"  {n:<26} {j['help']}")
        print("\nSets: " + "; ".join(f"{k} = {' '.join(v)}" for k, v in SETS.items()))
        return 0
    if not quiet("git", "rev-parse", "HEAD"):
        print("no git history here: run from a full clone, not a linked worktree or a source archive", file=sys.stderr)
        return 2
    names = list(dict.fromkeys(j for t in (a.targets or ["all"]) for j in expand(t)))
    options = [x for x in argv if x not in a.targets]
    before = {n for n in HELPERS if quiet("docker", "inspect", n)}
    if len(names) == 1:  # one job (how the workflows call it): straight to the console
        WORK.mkdir(parents=True, exist_ok=True)
        try:
            return main(["--inner", names[0], *options])
        finally:
            cleanup(before)
    if "release.plan" in names or "images.base" in names:
        for p in ("state.json", "outputs.env"):
            (WORK / p).unlink(missing_ok=True)
        shutil.rmtree(WORK / "origin.git", ignore_errors=True)
    try:
        return run_all(names, max(1, a.parallel), options)
    finally:
        cleanup(before)


if __name__ == "__main__":
    sys.exit(main())
