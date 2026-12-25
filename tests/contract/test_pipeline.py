"""Every workflow is a thin caller of infrastructure/pipeline.py, so a local run does what GitHub does."""

import importlib.util
import re
import subprocess
import sys

import pytest

from tests.conftest import ROOT

yaml = pytest.importorskip("yaml")
spec = importlib.util.spec_from_file_location("pipeline", ROOT / "infrastructure/pipeline.py")
pipeline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pipeline)

WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))
CALL = re.compile(r"^docker compose run --rm -T dev pipeline (?P<target>\S+)(?P<args>.*)$")
# What only a GitHub runner needs: job outputs, the step summary, the cadence choice...
PLUMBING = re.compile(
    r"""^(\#.*|cat\ \S+\ >>\ "\$GITHUB_(OUTPUT|STEP_SUMMARY)"|tee\ -a\ "\$GITHUB_OUTPUT".*|echo\ "cadence=\$c"\ >>\ "\$GITHUB_OUTPUT"
    |case\ .*\ in|".*\)\ c=.*|esac)$""",
    re.X,
)
# ...and preparing its disk and memory, which must never happen on someone's own machine.
RUNNER_STEPS = {("images.yml", "free disk"), ("model-matrix.yml", "free disk"), ("model-matrix.yml", "add swap")}
# actions/github-script and third-party build, login, signing or scan actions would be logic a local run lacks.
USES = ("actions/checkout@", "actions/upload-artifact@", "actions/download-artifact@", "./.github/workflows/", "./integrations/github")
PAGES = ("actions/upload-pages-artifact@", "actions/deploy-pages@")  # Pages accepts a build only from its own actions


def _jobs():
    for f in WORKFLOWS:
        for name, j in yaml.safe_load(f.read_text())["jobs"].items():
            yield f.name, name, j


def _calls():
    for wf, name, j in _jobs():
        for s in j.get("steps", []):
            for line in s.get("run", "").splitlines():
                if m := CALL.match(line.strip()):
                    yield wf, name, m["target"].strip('"'), m["args"]


def test_workflow_steps_only_call_the_pipeline():
    setup = {(wf, s["name"][8:]) for wf, _, j in _jobs() for s in j.get("steps", []) if s.get("name", "").startswith("Runner: ")}
    assert {(wf, n[:9].strip()) for wf, n in setup} == {(wf, n) for wf, n in RUNNER_STEPS}
    stray = [
        f"{wf} {name}: {line.strip()}"
        for wf, name, j in _jobs()
        for s in j.get("steps", [])
        if not s.get("name", "").startswith("Runner: ")
        for line in s.get("run", "").splitlines()
        if line.strip() and not CALL.match(line.strip()) and not PLUMBING.match(line.strip())
    ]
    assert not stray, "move this into infrastructure/pipeline.py:\n" + "\n".join(stray)
    uses = [(wf, u) for wf, _, j in _jobs() for u in [j.get("uses"), *(s.get("uses") for s in j.get("steps", []))] if u]
    assert not [x for x in uses if not x[1].startswith(USES + (PAGES if x[0] == "pages.yml" else ()))]


def test_called_jobs_and_options_exist():
    options = {o for act in pipeline.parser()._actions for o in act.option_strings}  # noqa: SLF001
    for wf, name, target, args in _calls():
        targets = [target.replace("$TARGET", t) for t in pipeline.IMAGES] if "$TARGET" in target else [target]
        for t in targets:
            assert pipeline.expand(t), f"{wf} {name}: {t}"
        assert set(re.findall(r"--[a-z-]+", args)) <= options, f"{wf} {name}: {args}"


def test_every_job_is_reached_by_a_workflow():
    called = {
        j
        for _, _, t, _ in _calls()
        for x in ([t] if "$" not in t else [f"images.{i}" for i in pipeline.IMAGES])
        for j in pipeline.expand(x)
    }
    lanes = {j for j in pipeline.JOBS if j.startswith("ci.review-")}  # ci.yml runs these through the composite action
    assert set(pipeline.JOBS) - called == lanes | {"pages.deploy"}  # GitHub deploys the site with its own action


def test_review_lanes_and_images_match_the_workflows():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["review"]
    assert {x["lane"]: x["skills"] for x in ci["strategy"]["matrix"]["include"]} == pipeline.LANES
    step = next(s for s in ci["steps"] if s.get("uses") == "./integrations/github")["with"]
    assert (step["paths"], step["runtime-image"], step["profile"]) == (pipeline.LANE_PATHS, pipeline.OLLAMA, "balanced")
    images = yaml.safe_load((ROOT / ".github/workflows/images.yml").read_text())["jobs"]["images"]
    assert images["strategy"]["matrix"]["target"] == list(pipeline.IMAGES)


def test_action_steps_call_the_shared_script():
    steps = yaml.safe_load((ROOT / "integrations/github/action.yml").read_text())["runs"]["steps"]
    called = re.findall(r"acr-review\.sh\" (\w+)", " ".join(s.get("run", "") for s in steps))
    assert called == ["diff", "image", "runtime", "review", "comment", "stop"]


def test_jobs_only_need_known_jobs_and_sets_expand():
    for n, j in pipeline.JOBS.items():
        assert set(j["needs"]) <= set(pipeline.JOBS), n
    assert "ci.review-gate" in pipeline.expand("all") and not [j for j in pipeline.expand("all") if j.startswith(("release.", "images."))]
    assert set(pipeline.expand("full")) > set(pipeline.expand("release"))
    with pytest.raises(SystemExit):
        pipeline.expand("nonsense")


def test_nothing_is_published_without_the_flag(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "WORK", tmp_path)
    monkeypatch.setattr(pipeline, "cap", lambda *a, **k: "true")
    ran = []
    monkeypatch.setattr(pipeline, "sh", lambda *cmd, **k: ran.append(cmd) or 0)
    a = pipeline.parser().parse_args(["release"])
    assert all(x.startswith(pipeline.LOCAL_REGISTRY) for x in pipeline.registry(a))
    pipeline.login(a, "docker.io")
    pipeline.push(a, tmp_path, "HEAD:refs/heads/main")
    pipeline.issue(a, "t", "b", ["x"])
    assert not [c for c in ran if any("github.com" in x or "docker.io" in x for x in c)] and (tmp_path / "issue.md").exists()


def test_publishing_without_credentials_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "WORK", tmp_path)
    for v in ("GH_TOKEN", "DOCKERHUB_TOKEN", "DOCKERHUB_USERNAME", "COSIGN_PRIVATE_KEY", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    a = pipeline.parser().parse_args(["release", "--publish"])
    for call in (lambda: pipeline.login(a, "docker.io"), lambda: pipeline.push(a, tmp_path, "x"), lambda: pipeline.signing(a)):
        with pytest.raises(pipeline.JobFailed):
            call()


def test_runner_reports_failures_and_skips_dependents(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(pipeline, "WORK", tmp_path)
    codes = {"release.plan": 0, "release.bump": 1}
    real = subprocess.run

    def fake(cmd, **k):
        return real([sys.executable, "-c", f"raise SystemExit({codes[cmd[cmd.index('--inner') + 1]]})"], check=False)

    monkeypatch.setattr(pipeline.subprocess, "run", fake)
    assert pipeline.run_all(["release.plan", "release.bump", "release.publish"], 2, []) == 1
    assert "| `release.bump` | FAIL |" in (tmp_path / "summary.md").read_text() and "skip   release.publish" in capsys.readouterr().out


def test_cleanup_leaves_containers_that_were_already_there(monkeypatch):
    removed = []
    monkeypatch.setattr(pipeline, "ON_GITHUB", False)
    monkeypatch.setattr(pipeline, "quiet", lambda *c: removed.append(c[-1]) or True)
    pipeline.cleanup({"acr-pipeline-registry"})
    assert removed == ["llm-runtime"]


def test_model_jobs_run_alone():
    assert pipeline.alone("ci.review-code", ["ci.test"]) and pipeline.alone("ci.test", ["ci.review-code"])
    assert not pipeline.alone("ci.test", ["ci.container"]) and not pipeline.alone("ci.review-code", [])


def test_local_review_profile_differs_from_github_only_in_waiting_time():
    import tomllib

    p = tomllib.loads((ROOT / "profiles/patient/profile.toml").read_text())
    assert pipeline.parser().get_default("profile") == "patient" and p.pop("extends") == "balanced"
    assert set(p) == {"id", "description", "budget"} and set(p["budget"]) == {"call_timeout_s", "review_timeout_s"}


def test_signature_check_waits_for_the_registry_but_still_fails(monkeypatch, tmp_path):
    results = iter([10, 10, 0])
    monkeypatch.setattr(pipeline.time, "sleep", lambda s: None)
    monkeypatch.setattr(pipeline.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, next(results)))
    pipeline.verify_signature("repo@sha256:0", [], tmp_path / "v.json")
    assert next(results, None) is None  # stopped at the first success
    monkeypatch.setattr(pipeline.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 10))
    with pytest.raises(pipeline.JobFailed):
        pipeline.verify_signature("repo@sha256:0", [], tmp_path / "v.json")
