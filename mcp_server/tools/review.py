from typing import Any

from mcp_server import engine


def review_diff(diff: str, agent: str = "") -> dict[str, Any]:
    """Review a code change and return a verdict with findings.

    Args:
        diff: Unified diff text, for example the output of `git diff main...`.
        agent: Optional reviewer to use, from `list_agents` (for example `security-reviewer`). Default: every configured check.
    """
    return engine.review(diff, agent)


TOOLS = [review_diff]
