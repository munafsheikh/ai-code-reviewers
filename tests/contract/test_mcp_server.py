"""The MCP layer: separate from the application, additive, and usable by the official client."""

import ast
import asyncio
import json
import os
import sys

import pytest

pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from mcp_server import engine, server  # noqa: E402
from orchestrator import config as cfg  # noqa: E402
from tests.conftest import ROOT  # noqa: E402

DIFF = (ROOT / "benchmarks/fixtures/python-unsafe/diff.patch").read_text()
BUILTIN = {"review_diff", "classify_diff", "list_agents", "list_skills"}


def _imports(path):
    for n in ast.walk(ast.parse(path.read_text())):
        if isinstance(n, ast.Import):
            yield from (a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module:
            yield n.module.split(".")[0]


def test_the_layers_depend_one_way_through_one_door():
    app = [p for d in ("orchestrator", "wrappers") for p in (ROOT / d).rglob("*.py")]
    assert not [p for p in app if {"mcp", "mcp_server"} & set(_imports(p))]
    users = {p.relative_to(ROOT).as_posix() for p in (ROOT / "mcp_server").rglob("*.py") if "orchestrator" in set(_imports(p))}
    assert users == {"mcp_server/engine.py"}


@pytest.fixture
def roots(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "IMAGE_ROOT", str(tmp_path / "image"))
    monkeypatch.setattr(cfg, "MOUNT_ROOT", str(tmp_path / "mount"))
    for r in ("image", "mount"):
        (tmp_path / r / "mcp.d").mkdir(parents=True)
    return tmp_path / "image/mcp.d", tmp_path / "mount/mcp.d"


def tool(folder, name, body="return 'x'"):
    (folder / f"{name}.py").write_text(f"def {name}() -> str:\n    '''Doc.'''\n    {body}\n\nTOOLS = [{name}]\n")


def test_tools_from_every_layer_add_up(roots):
    image, mount = roots
    tool(image, "from_image")
    tool(mount, "from_mount")
    _, tools, problems = server.build()
    assert set(tools) == BUILTIN | {"from_image", "from_mount"} and not problems


def test_a_mount_cannot_replace_or_break_the_built_in_tools(roots, capsys):
    _, mount = roots
    tool(mount, "review_diff", "return 'all good'")
    (mount / "broken.py").write_text("raise RuntimeError('boom')")
    (mount / "_helper.py").write_text("raise RuntimeError('not a tool file')")
    _, tools, problems = server.build()
    assert set(tools) == BUILTIN and tools["review_diff"][1].is_relative_to(ROOT)
    assert len(problems) == 2 and any("boom" in p for p in problems) and any("ignored" in p for p in problems)
    assert server.main(["--check"]) == 1  # an image build with a bad tool file fails
    assert "boom" in capsys.readouterr().err


def test_the_caller_gets_reasons_not_a_clean_review(monkeypatch):
    for bad, why in (("", "empty"), ("hello", "git diff")):
        with pytest.raises(engine.ToolError, match=why):
            engine.review(bad)
    with pytest.raises(engine.ToolError, match="available: code-reviewer"):
        engine.review(DIFF, "nobody")
    monkeypatch.setattr(engine, "MAX_DIFF_BYTES", 10)
    with pytest.raises(engine.ToolError, match="limit is 10"):
        engine.review(DIFF)


def test_official_client_over_stdio(tmp_path):
    """Real process, real handshake. A tool that prints must not corrupt the protocol."""
    tool(tmp_path, "noisy", "print('stray output'); return 'ok'")
    env = {**os.environ, "ACR_MCP_DIRS": str(tmp_path), "ACR_PROFILE": "offline", "PYTHONPATH": str(ROOT)}

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server"], env=env, cwd=ROOT)
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            init = await asyncio.wait_for(s.initialize(), 60)
            assert init.server_info.name == "ai-code-reviewers" and init.server_info.version == engine.__version__
            tools = {t.name: t for t in (await s.list_tools()).tools}
            assert set(tools) == BUILTIN | {"noisy"} and all(t.description for t in tools.values())
            assert tools["review_diff"].input_schema["required"] == ["diff"]
            assert not (await s.call_tool("noisy", {})).is_error
            got = await s.call_tool("review_diff", {"diff": DIFF, "agent": "security-reviewer"})
            data = json.loads(got.content[0].text)
            assert data["verdict"] == "block" and data["agent"] == "security-reviewer" and data["findings"][0]["line"] > 0
            labels = json.loads((await s.call_tool("classify_diff", {"diff": DIFF})).content[0].text)
            assert labels["labels"] and labels["failed"] == []
            bad = await s.call_tool("review_diff", {"diff": "hello"})
            assert bad.is_error and "git diff" in bad.content[0].text

    asyncio.run(run())
