from typing import Any

from mcp_server import engine


def classify_diff(diff: str) -> dict[str, Any]:
    """Say what a change touches (documentation, tickets, database, tests) without reviewing it. Rules only, no model.

    Args:
        diff: Unified diff text, for example the output of `git diff main...`.
    """
    return engine.classify(diff)


TOOLS = [classify_diff]
