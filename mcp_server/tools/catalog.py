from typing import Any

from mcp_server import engine


def list_agents() -> list[dict[str, Any]]:
    """List the reviewers that `review_diff` accepts as `agent`, and when to use each."""
    return engine.list_agents()


def list_skills() -> list[dict[str, Any]]:
    """List the installed review skills and their rules, including the team's own."""
    return engine.list_skills()


TOOLS = [list_agents, list_skills]
