# Use it from an AI agent (MCP)

MCP, the Model Context Protocol, is a common way for AI agents to use tools. The MCP image lets an
agent ask for a review while it works. Your agent's client starts the container and talks to it
directly. It opens no port and needs no network.

## Connect your client

Add this to your client's MCP configuration. The file differs between clients:

```json
{
  "mcpServers": {
    "code-reviewer": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "--read-only", "--network", "none",
               "munafsheikh/ai-code-reviewers-mcp:0.14.0"]
    }
  }
}
```

Then ask your agent something like: *"Review my changes against main with the code reviewer, and fix
what it finds."*

## The tools

| Tool | What it does |
|---|---|
| `review_diff` | Reviews a diff. Returns a verdict and findings. Takes an optional `agent` |
| `classify_diff` | Says what a change touches: documentation, tickets, database or tests |
| `list_agents` | Lists the reviewers you can name in `review_diff` |
| `list_skills` | Lists the installed skills and rules, including yours |

The agent sends the text of the diff. The container never sees your repository.

!!! warning "Your agent may send what it reads elsewhere"
    The review runs on your machine. If your agent uses a cloud model, that model sees the diff and
    the findings, because the agent does.

## Add your team's files

Mounts [add to what is in the image](customize.md#where-your-files-go):

```bash
docker run --rm -i --read-only --network none \
  -v "$PWD/skills.d:/etc/acr/skills.d:ro" \
  -v "$PWD/agents.d:/etc/acr/agents.d:ro" \
  -v "$PWD/mcp.d:/etc/acr/mcp.d:ro" \
  munafsheikh/ai-code-reviewers-mcp:0.14.0
```

To share one setup, build it into an image. This is the same Dockerfile as for
[your own reviewer](customize.md#your-own-image), on the MCP image:

```bash
docker build --build-arg REVIEWER_IMAGE=munafsheikh/ai-code-reviewers-mcp:0.14.0 \
  -t my-org/code-reviewer-mcp examples/custom-image
```

## Add a tool

A tool is a Python function in a file with a `TOOLS` list. Its name, type hints and docstring are
what the agent sees:

```python
# mcp.d/team_guidelines.py
from mcp_server import engine


def team_guidelines() -> str:
    """Return the team's review guidelines, to read before writing code."""
    return engine.team_instructions() or "No team guidelines are configured."


TOOLS = [team_guidelines]
```

- `mcp_server.engine` is what tools may use of the reviewer.
- Raise `engine.ToolError("...")` to tell the agent what went wrong. The text of any other error is hidden from it.
- Files that start with `_` are not loaded.
- A file that fails to load is reported on stderr. The other tools keep working.
- To check your files: add `--check` to the end of the `docker run` command above.

!!! warning "Tools are code"
    Skills and agents are only data. A tool file runs inside the container, so mount folders you trust.

A working example is in
[`examples/mcp`](https://github.com/munafsheikh/ai-code-reviewers/tree/main/examples/mcp).

## Use a local model

By default, reviews use rules only. To add the model, put the container on the model's internal
network and choose a profile:

```bash
docker run --rm -i --read-only --network acr \
  -e ACR_PROFILE=balanced -e ACR_MODEL_HOST=http://llm-runtime:11434 \
  munafsheikh/ai-code-reviewers-mcp:0.14.0
```

The operator sets the profile and the policy. The agent cannot change them. On a CPU a model review
can take minutes, so your client may need a longer timeout.
