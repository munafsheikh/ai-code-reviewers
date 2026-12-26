"""A team's own MCP tool. Mounted at /etc/acr/mcp.d, it is added to the built-in tools."""

from mcp_server import engine


def team_guidelines() -> str:
    """Return the team's review guidelines, to read before writing code."""
    return engine.team_instructions() or "No team guidelines are configured."


TOOLS = [team_guidelines]
