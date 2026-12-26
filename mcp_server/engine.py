"""The one doorway from MCP tools to the application. Tools import from here, never from `orchestrator`."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from orchestrator import __version__, agents
from orchestrator import config as cfg
from orchestrator.engine import classifiers, instructions
from orchestrator.engine.review import run_review

MAX_DIFF_BYTES = int(os.environ.get("ACR_MAX_BODY_BYTES", str(2 * 1024 * 1024)))
FINDING_FIELDS = ("rule_id", "severity", "confidence", "kind", "title", "explanation", "evidence", "remediation")

__all__ = ["ToolError", "__version__", "classify", "list_agents", "list_skills", "review", "team_instructions", "tool_dirs"]


def tool_dirs(builtin: Path) -> list[Path]:
    return cfg.drop_in_dirs("mcp", builtin, "ACR_MCP_DIRS")


def _checked(diff: str) -> str:
    size = len(diff.encode("utf-8", errors="replace"))
    if not diff.strip():
        raise ToolError("the diff is empty: pass the output of `git diff`")
    if size > MAX_DIFF_BYTES:
        raise ToolError(f"the diff is {size} bytes, the limit is {MAX_DIFF_BYTES}: review it in parts")
    if not any(f.path for f in classifiers.parse_change(diff)):
        raise ToolError("this is not a unified diff: pass the output of `git diff`")
    return diff


def review(diff: str, agent: str = "") -> dict[str, Any]:
    """Review with the operator's profile ($ACR_PROFILE); the caller chooses the agent, never the profile or policy."""
    _checked(diff)
    try:
        chosen = agents.get(agent) if agent else None
        r = run_review(diff, os.environ.get("ACR_PROFILE") or "offline", os.environ.get("ACR_POLICY") or None, agent=chosen)
    except agents.AgentError as e:  # a ToolError's text reaches the caller; any other exception's does not
        raise ToolError(str(e)) from e
    run = r["run"]
    return {
        "verdict": r["gate"]["status"],
        "reasons": r["gate"]["reasons"],
        "summary": r["summary"],
        "findings": [
            {"path": f["location"]["path"], "line": f["location"]["start_line"], **{k: f[k] for k in FINDING_FIELDS}} for f in r["findings"]
        ],
        "agent": agent or None,
        "profile": run["profile"],
        "degraded": run["degraded"],
        "problems": run["infrastructure_errors"],
        "files_skipped": run["source"]["files_skipped"],
        "hidden_findings": run["confidence"]["hidden_by_severity"],
    }


def classify(diff: str) -> dict[str, Any]:
    doc = classifiers.run_suite(_checked(diff))
    return {"labels": doc["labels"], "failed": [c["id"] for c in doc["classifiers"] if c["status"] == "failed"]}


def list_agents() -> list[dict[str, Any]]:
    return [{"id": a.id, "description": a.description, "skills": a.skills} for a in agents.load().values()]


def list_skills() -> list[dict[str, Any]]:
    return [
        {"id": s.id, "category": s.category, "description": s.description, "languages": s.languages, "rules": [r["id"] for r in s.rules]}
        for s in cfg.load_skills().values()
    ]


def team_instructions() -> str:
    return instructions.load().text
