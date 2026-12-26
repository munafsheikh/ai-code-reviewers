"""Drop-in folders add up: built-in, image layers and mounts are all there, and nothing is silently replaced."""

import json
from pathlib import Path

import pytest

from orchestrator import agents
from orchestrator import config as cfg
from orchestrator.cli import main as cli
from orchestrator.cli import validate
from orchestrator.engine import classifiers, instructions
from orchestrator.engine.merge import merge_results
from orchestrator.engine.review import run_review

UNSAFE = (cfg.home() / "benchmarks/fixtures/python-unsafe/diff.patch").read_text()
DIFF = "--- a/pay.py\n+++ b/pay.py\n@@ -0,0 +1 @@\n+total = float(amount)\n"


@pytest.fixture
def roots(tmp_path, monkeypatch):
    image, mount = tmp_path / "image", tmp_path / "mount"
    monkeypatch.setattr(cfg, "IMAGE_ROOT", str(image))
    monkeypatch.setattr(cfg, "MOUNT_ROOT", str(mount))
    monkeypatch.setattr(cfg, "_reported", set())
    return image, mount


def skill(root: Path, name: str, sid: str, rule: str = "", description: str = "d") -> None:
    d = root / "skills.d" / name
    d.mkdir(parents=True)
    rules = (
        f'[[rules]]\nid = "{rule}"\ntitle = "t"\nseverity = "major"\nconfidence = "high"\npattern = "float\\\\(amount"\n'
        'explanation = "e"\nremediation = "r"\nexamples.match = ["float(amount)"]\nexamples.no_match = ["x"]\n'
    )
    (d / "skill.toml").write_text(
        f'id = "{sid}"\nversion = "1.0.0"\ninterface = "acr.skill/v1"\ncategory = "code-quality"\n'
        f'description = "{description}"\ntier = "none"\n' + (rules if rule else "")
    )


def agent(root: Path, aid: str, skills: str, prompt: str = "", version: str = "1.0.0") -> None:
    d = root / "agents.d" / aid
    d.mkdir(parents=True)
    (d / "agent.toml").write_text(
        f'id = "{aid}"\nversion = "{version}"\ninterface = "acr.agent/v1"\ndescription = "d"\nskills = [{skills}]\n'
        + ('prompt = "prompt.md"\n' if prompt else "")
    )
    if prompt:
        (d / "prompt.md").write_text(prompt)


def test_a_mount_adds_to_the_image_and_the_built_ins(roots, tmp_path, monkeypatch):
    image, mount = roots
    skill(image, "a", "team.image", "IMG-001")
    skill(tmp_path / "env", "b", "team.env", "ENV-001")
    skill(mount, "c", "team.mount", "MNT-001")
    monkeypatch.setenv("ACR_SKILLS_DIRS", str(tmp_path / "env/skills.d"))
    assert {"security.injection", "team.image", "team.env", "team.mount"} <= set(cfg.load_skills())
    found = {f["rule_id"] for f in run_review(DIFF, "offline")["findings"]}
    assert {"IMG-001", "ENV-001", "MNT-001"} <= found


def test_a_mounted_skill_cannot_replace_a_built_in_one(roots, capsys):
    _, mount = roots
    skill(mount, "fake", "security.injection", description="does nothing")
    before = len(cfg.load_toml(cfg.home() / "skills/security/injection/skill.toml")["rules"])
    assert len(cfg.load_skills()["security.injection"].rules) == before
    cfg.load_skills()
    out = capsys.readouterr()
    assert out.err.count("'security.injection'") == 1 and "ignored" in out.err and not out.out  # said once, off stdout
    r = validate.Report()
    validate.check_skills(cfg.home(), r)
    assert any("duplicate skill id security.injection" in e for e in r.errors)


def test_image_and_mounted_instructions_are_combined(roots):
    image, mount = roots
    for root, text in ((image, "From the image."), (mount, "From the mount.")):
        (root / "instructions.d").mkdir(parents=True)
        (root / "instructions.d/10.md").write_text(text)
    assert instructions.load(env={}).text == "From the image.\n\nFrom the mount."


def test_classifiers_still_replace_by_id_on_purpose(roots):
    image, mount = roots
    src = (cfg.home() / "classifiers/docs-changes/classifier.toml").read_text()
    for root, v in ((image, "7.0.0"), (mount, "8.0.0")):
        d = root / "classifiers.d/docs-changes"
        d.mkdir(parents=True)
        (d / "classifier.toml").write_text(
            src.replace(
                f'version = "{cfg.load_toml(cfg.home() / "classifiers/docs-changes/classifier.toml")["version"]}"', f'version = "{v}"', 1
            )
        )
    assert classifiers.load()["docs-changes"].version == "8.0.0"


def test_an_agent_uses_its_skills_from_any_layer_and_is_recorded(roots):
    image, mount = roots
    skill(image, "a", "team.image", "IMG-001")
    agent(mount, "pay", '"team.*"', "Money is never a float.")
    a = agents.get("pay")
    result = run_review(DIFF, "balanced", agent=a)  # `balanced` does not list team.*: the agent decides
    assert [s["id"] for s in result["run"]["skills"]] == ["team.image"]
    assert result["run"]["agent"] == {"id": "pay", "version": "1.0.0"}
    assert result["run"]["instructions"][0]["source"] == "agent:pay"


def test_agent_guidance_comes_before_the_teams(roots):
    image, _ = roots
    (image / "instructions.d").mkdir(parents=True)
    (image / "instructions.d/t.md").write_text("Team.")
    assert instructions.load(env={}, agent=("agent:x", "Agent.")).text == "Agent.\n\nTeam."


def test_agent_collisions_keep_the_first(roots, capsys):
    _, mount = roots
    agent(mount, "security-reviewer", '"documentation.*"', version="9.0.0")
    assert agents.load()["security-reviewer"].skills == ["security.*"]
    assert "ignored" in capsys.readouterr().err


def test_skills_flag_narrows_an_agent_but_never_widens_it(roots, monkeypatch):
    a = agents.get("security-reviewer")
    monkeypatch.setenv("ACR_SKILLS", "security.secrets,documentation.*")
    assert [s.id for s in agents.select_skills(a, cfg.load_skills())] == ["security.secrets"]
    monkeypatch.setenv("ACR_SKILLS", "documentation.*")
    with pytest.raises(agents.AgentError):
        agents.select_skills(a, cfg.load_skills())


def test_cli_agent(roots, tmp_path, capsys):
    diff = tmp_path / "d.patch"
    diff.write_text(UNSAFE)
    args = ["review", "--profile", "offline", "--diff", str(diff), "--agent"]
    assert cli.main([*args, "security-reviewer"]) == 1
    assert "Agent: `security-reviewer`" in capsys.readouterr().out
    assert cli.main([*args, "nobody"]) == 2
    assert "available: code-reviewer" in capsys.readouterr().err
    assert cli.main(["agents"]) == 0 and "docs-reviewer" in capsys.readouterr().out


def test_validate_reports_broken_agents(roots):
    _, mount = roots
    agent(mount, "lost", '"nothing.*"')
    agent(mount, "mute", '"security.*"', "x")
    (mount / "agents.d/mute/prompt.md").unlink()
    agent(mount, "code-reviewer", '"security.*"')
    (mount / "agents.d/bad").mkdir()
    (mount / "agents.d/bad/agent.toml").write_text('id = "bad"\n')
    r = validate.Report()
    validate.check_agents(cfg.home(), r)
    text = "\n".join(r.errors)
    assert "matches no skill" in text and "prompt.md not found" in text and "duplicate agent id code-reviewer" in text
    assert "missing required 'skills'" in text


def test_merged_lanes_name_the_agent_only_when_they_share_it(roots):
    one, two = (run_review(DIFF, "offline", agent=agents.get(n)) for n in ("security-reviewer", "code-reviewer"))
    policy = cfg.load_policy("default")
    assert merge_results([json.loads(json.dumps(one))] * 2, policy)["run"]["agent"]["id"] == "security-reviewer"
    assert merge_results([one, two], policy)["run"]["agent"] is None
