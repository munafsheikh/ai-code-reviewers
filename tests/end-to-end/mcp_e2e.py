#!/usr/bin/env python3
"""The MCP image as a client sees it: official SDK client, hardened container, no network.

Builds the image, a team image on top of it (examples/custom-image) and mounts more on top of that
(examples/mcp), then checks that all three sources are there at once.
"""

import asyncio
import json
import subprocess
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[2]
IMAGE, TEAM = "acr-mcp:e2e", "acr-mcp-team:e2e"
HARD = ["--read-only", "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true"]
MOUNTS = [x for d in ("mcp.d", "skills.d", "agents.d", "instructions.d") for x in ("-v", f"{ROOT}/examples/mcp/{d}:/etc/acr/{d}:ro")]
UNSAFE = (ROOT / "benchmarks/fixtures/python-unsafe/diff.patch").read_text()
DIFF = UNSAFE.rstrip("\n") + "\n--- a/pay.py\n+++ b/pay.py\n@@ -0,0 +1,2 @@\n+total = float(amount)\n+print(total)\n"


def build() -> None:
    def docker(*args: str) -> None:
        subprocess.run(["docker", "build", "-q", *args], cwd=ROOT, check=True)

    docker("-f", "infrastructure/docker/Dockerfile", "--target", "mcp", "-t", IMAGE, ".")
    docker("--build-arg", f"REVIEWER_IMAGE={IMAGE}", "-t", TEAM, "examples/custom-image")


async def session(image: str, mounts: list[str], use) -> None:
    server = StdioServerParameters(command="docker", args=["run", "--rm", "-i", *HARD, *mounts, image])
    async with stdio_client(server) as (r, w), ClientSession(r, w) as s:
        await asyncio.wait_for(s.initialize(), 60)
        await use(s)


async def call(s: ClientSession, name: str, **args):
    r = await s.call_tool(name, args)
    text = "".join(getattr(c, "text", "") for c in r.content)
    assert not r.is_error, text
    data = r.structured_content or json.loads(text)
    return data["result"] if set(data) == {"result"} else data


async def main() -> None:
    builtin = {"review_diff", "classify_diff", "list_agents", "list_skills"}

    async def plain(s):
        assert {t.name for t in (await s.list_tools()).tools} == builtin
        got = await call(s, "review_diff", diff=DIFF)
        assert got["verdict"] == "block" and got["findings"], got
        assert "MON-001" not in {f["rule_id"] for f in got["findings"]}
        bad = await s.call_tool("review_diff", {"diff": "hello"})
        assert bad.is_error and "git diff" in bad.content[0].text, "a non-diff must be an error that says what to pass"

    async def layered(s):
        assert {t.name for t in (await s.list_tools()).tools} == builtin | {"team_guidelines"}
        skills = {x["id"] for x in await call(s, "list_skills")}
        assert {"security.injection", "team.money", "team.logging"} <= skills, skills  # built-in, image, mount
        assert {"security-reviewer", "payments-reviewer"} <= {x["id"] for x in await call(s, "list_agents")}
        guide = await call(s, "team_guidelines")
        assert "logger" in guide and len(guide.splitlines()) > 1, guide  # the image's instructions and the mounted ones
        got = await call(s, "review_diff", diff=DIFF, agent="payments-reviewer")  # a mounted agent using an image skill
        assert {"MON-001", "LOG-001"} <= {f["rule_id"] for f in got["findings"]}, got

    await session(IMAGE, [], plain)
    await session(TEAM, MOUNTS, layered)
    print("mcp e2e passed")


if __name__ == "__main__":
    build()
    asyncio.run(main())
