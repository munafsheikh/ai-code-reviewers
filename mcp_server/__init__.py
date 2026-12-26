"""MCP server for ai-code-reviewers: a separate layer on top of the application.

`orchestrator` never imports this package, and only `mcp_server.engine` imports `orchestrator`, so
either side can change without the other. The MCP SDK is this layer's dependency alone.
"""
