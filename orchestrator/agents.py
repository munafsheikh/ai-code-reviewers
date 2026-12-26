"""Review agents: a named reviewer made of existing skills plus its own guidance for the model.

An agent is a folder with an ``agent.toml`` (and usually a ``prompt.md``). It adds no code and no
rules: it picks skills and says what to pay attention to. Agents come from the built-in ``agents/``,
the image's ``/usr/local/share/acr/agents.d``, ``$ACR_AGENTS_DIRS`` and the mounted
``/etc/acr/agents.d``; they add up, and an id that is already taken is reported and ignored.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

from orchestrator import config as cfg


class AgentError(ValueError):
    """The agent does not exist or cannot review anything."""


@dataclass
class Agent:
    id: str
    version: str
    description: str
    skills: list[str]
    prompt: str
    path: Path

    def guidance(self) -> tuple[str, str]:
        return f"agent:{self.id}", self.prompt


def manifests(root: Path | None = None) -> list[Path]:
    dirs = cfg.drop_in_dirs("agents", (root or cfg.home()) / "agents", "ACR_AGENTS_DIRS")
    return [mf for d in dirs for mf in sorted(d.rglob("agent.toml"))]


def load(root: Path | None = None) -> dict[str, Agent]:
    out: dict[str, Agent] = {}
    for mf in manifests(root):
        d = cfg.load_toml(mf)
        if d["id"] in out:
            cfg.report_collision("agent", d["id"], out[d["id"]].path, mf.parent)
            continue
        prompt = (mf.parent / d["prompt"]).read_text(encoding="utf-8").strip() if d.get("prompt") else ""
        out[d["id"]] = Agent(d["id"], d["version"], d["description"], d["skills"], prompt, mf.parent)
    return out


def get(name: str, root: Path | None = None) -> Agent:
    known = load(root)
    if name not in known:
        raise AgentError(f"unknown agent {name!r}; available: {', '.join(sorted(known)) or 'none'}")
    return known[name]


def select_skills(agent: Agent, skills: dict[str, cfg.Skill]) -> list[cfg.Skill]:
    """The agent's skills, wherever they come from. $ACR_SKILLS / --skills can narrow them, never widen them."""
    only = [x.strip() for x in os.environ.get("ACR_SKILLS", "").replace(" ", ",").split(",") if x.strip()]
    chosen = [
        s
        for s in cfg.select_skills(agent.skills, skills)
        if s.output != "legacy-severity" and (not only or any(fnmatch(s.id, p) for p in only))
    ]
    if not chosen:
        raise AgentError(f"agent {agent.id!r} selects no installed skill ({', '.join(agent.skills)})")
    return chosen
