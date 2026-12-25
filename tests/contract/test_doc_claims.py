"""The docs say what the project does: check every countable or nameable claim against the code."""

import re
import subprocess

import pytest

from orchestrator import config as cfg
from orchestrator.cli.main import build_parser
from tests.conftest import ROOT

DOCS = [
    p
    for p in subprocess.run(["git", "ls-files", "*.md"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    if not p.startswith(("docs/generated/", "benchmarks/")) and p not in ("CHANGELOG.md", "docs/development/phase-log.md")
]


def _text(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _choices(parser) -> dict:
    return parser._subparsers._group_actions[0].choices if parser._subparsers else {}  # noqa: SLF001


def _refs(pattern: str) -> set[tuple[str, str]]:
    return {(d, m) for d in DOCS for m in re.findall(pattern, _text(d))}


def test_every_documented_acr_command_exists():
    top = _choices(build_parser())
    missing = []
    for doc, (cmd, sub) in _refs(r"(?<![\w/:-])(?<!network )(?<!connect )(?<!connect acr )acr ([a-z][a-z-]*)(?: ([a-z][a-z-]*))?"):
        if cmd not in top:
            missing.append(f"{doc}: acr {cmd}")
            continue
        subs = _choices(top[cmd])
        positional = [a for a in top[cmd]._actions if a.choices and not a.option_strings]  # noqa: SLF001
        known = set(subs) | {c for a in positional for c in a.choices}
        if known and sub and not sub.startswith("-") and sub not in known:
            missing.append(f"{doc}: acr {cmd} {sub}")
    assert not missing, missing


def test_every_documented_dev_task_exists():
    tasks = set(re.findall(r'@task\("([^"]+)"', _text("infrastructure/tasks.py")))
    missing = sorted(f"{d}: dev {t}" for d, t in _refs(r"compose run --rm (?:-T )?dev ([a-z][a-z0-9-]*)") if t not in tasks)
    assert not missing, missing


def test_every_documented_compose_service_exists():
    services = set(re.findall(r"^  ([a-z][a-z0-9-]*):\s*$", _text("compose.yaml"), re.M))
    missing = sorted(f"{d}: {s}" for d, s in _refs(r"compose run --rm (?:-T )?(?:-v \S+ )?([a-z][a-z-]*)") if s not in services)
    assert not missing, missing


def test_model_and_profile_counts_in_readme():
    readme = _text("README.md")
    models = list((ROOT / "models/registry").glob("*.toml"))
    families = {cfg.load_toml(m)["family"] for m in models}
    m = re.search(r"Models: (\d+) manifests, (\d+) families", readme)
    assert m and (int(m.group(1)), int(m.group(2))) == (len(models), len(families))
    listed = re.search(r"Profiles `([^`]+)`", readme).group(1).split(" · ")
    assert sorted(listed) == sorted(p.name for p in (ROOT / "profiles").iterdir() if p.is_dir())


def test_readme_image_table_matches_dockerfile_and_publishing():
    readme = _text("README.md")
    stages = set(re.findall(r"^FROM \S+(?: \S+)? AS ([a-z-]+)", _text("infrastructure/docker/Dockerfile"), re.M))
    rows = re.findall(r"^\| `munafsheikh/(ai-code-reviewers[a-z-]*)` \| `([a-z-]+)` \|", readme, re.M)
    assert rows and {t for _, t in rows} <= stages
    published = set(re.findall(r'\("(ai-code-reviewers[a-z-]*)", (?:True|False)\)', _text("infrastructure/pipeline.py")))
    assert published and published | {"ai-code-reviewers-base"} == {r for r, _ in rows}, published - {r for r, _ in rows}


def test_readme_names_the_images_the_images_task_builds():
    built = re.search(r"def images\(a\):\s+for t in \(([^)]*)\)", _text("infrastructure/tasks.py")).group(1)
    built = re.findall(r'"([a-z-]+)"', built)
    claim = re.search(r"`docker compose run --rm dev images` builds ([^;]+);", _text("README.md")).group(1)
    assert sorted(re.findall(r"`([a-z-]+)`", claim)) == sorted(built)


@pytest.mark.parametrize("doc", ["docs/security/threat-model.md"])
def test_threat_model_names_tests_that_exist(doc):
    names = set()
    for row in re.findall(r"^\| T\d+ .*$", _text(doc), re.M):
        names |= set(re.findall(r"`(test_[a-z0-9_]+)`", row.split("|")[-2]))
    source = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "tests").rglob("*.py"))
    assert names
    assert not [n for n in sorted(names) if not re.search(rf"def {n}\b", source)]
