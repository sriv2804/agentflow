"""
MCP servers as tool groups. The server is a tiny in-process one, driven by the real
Agent loop and run_on_channel with a scripted LLM; no network and no model, except
for one stdio subprocess and one HTTP server on a loopback port.
"""
import asyncio
import json
import secrets
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import uvicorn
from mcp import Client
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from src.core import mcp_session
from src.core.flow import AgentsFlow, FlowContext
from src.core.mcp_session import McpConnections, McpServerConfig, McpToolError, mcp_server_config
from src.core.trace import RecordingTracer
from src.runtime import run_context
from src.tools.common import ToolContext, ToolManager
from src.tools.load_tool_group import load_tool_group
from src.tools.mcp_group import MAX_OBSERVATION_CHARS, McpToolGroup, compact_schema

CFG = McpServerConfig(name="tiny", command=("unused",), description="A tiny test server", timeout_s=5)


def tiny_server(**kwargs) -> MCPServer:
    server = MCPServer("tiny", instructions="Add before you shout.", **kwargs)

    @server.tool()
    def add(a: int, b: int = 1) -> str:
        """Add two
        numbers."""
        return str(a + b)

    @server.tool()
    def shout(mode: Literal["loud", "quiet"]) -> str:
        """Always fails in a way the caller can fix."""
        raise ToolError(f"mode '{mode}' is not supported; use add")

    @server.tool()
    async def slow() -> str:
        """Never finishes in time."""
        await asyncio.sleep(30)
        return "late"

    @server.tool()
    def big() -> str:
        """Returns too much."""
        return "x" * (MAX_OBSERVATION_CHARS + 500)

    return server


@pytest.fixture
def opened(monkeypatch):
    """Serve every config from the in-process server; the list records each connection made."""
    made = []

    def make_client(cfg):
        made.append(cfg.name)
        return Client(tiny_server())
    monkeypatch.setattr(mcp_session, "make_client", make_client)
    return made


def with_group(scenario, cfg=CFG):
    """Run `scenario(manager, ctx, call)` against a fresh group, closing the connections afterwards."""
    async def main():
        manager = ToolManager([McpToolGroup(cfg)], [load_tool_group])
        ctx = ToolContext(scratchpad=MagicMock(), tool_manager=manager, mcp=McpConnections())
        manager.tool_context = ctx

        async def call(tool, **args):
            return await manager.tool_dict[tool](**args, _ctx=ctx)
        try:
            return await scenario(manager, ctx, call)
        finally:
            await ctx.mcp.close()
    return asyncio.run(main())


# ---------- loading ----------

def test_nothing_is_fetched_or_shown_before_the_group_is_loaded(opened):
    async def scenario(manager, ctx, call):
        summary = manager.get_group_summary()
        assert "[tiny] -> A tiny test server" in summary and "add" not in summary
        assert opened == [] and "tiny.add" not in manager.tool_dict
    with_group(scenario)


def test_load_registers_prefixed_tools_and_renders_their_schema(opened):
    async def scenario(manager, ctx, call):
        message = await call("load_tool_group", group_name="tiny")
        assert "tiny.add" in message and "tiny.add" in manager.tool_dict
        name, rendered = ctx.scratchpad.load_group.call_args.args
        assert name == "tiny"
        assert "NAME : tiny.add\nDESCRIPTION : Add two numbers.\n" in rendered
        assert " a (integer, required)" in rendered and " b (integer, default 1)" in rendered
        assert " mode (one of loud|quiet, required)" in rendered
        assert "Add before you shout." in rendered  # the server's own instructions
    with_group(scenario)


def test_unknown_group_lists_the_available_ones(opened):
    async def scenario(manager, ctx, call):
        assert "Available: ['tiny']" in await call("load_tool_group", group_name="nope")
    with_group(scenario)


def test_compact_schema_shapes():
    text = compact_schema({
        "properties": {
            "when": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None, "description": "ISO\n time"},
            "ids": {"type": "array", "items": {"type": "integer"}},
            "kind": {"$ref": "#/$defs/Kind"},
        },
        "required": ["kind"], "$defs": {"Kind": {"enum": ["a", "b"]}},
    })
    assert text.splitlines() == [
        " when (string, optional) - ISO time",
        " ids (list of integer, optional)",
        " kind (one of a|b, required)",
    ]
    assert compact_schema({}) == "(no arguments)"


# ---------- calling ----------

def test_call_returns_the_text_and_reuses_one_connection(opened):
    async def scenario(manager, ctx, call):
        await call("load_tool_group", group_name="tiny")
        assert await call("tiny.add", a=2, b=3) == "5"
        assert await call("tiny.add", a=2) == "3"
        assert opened == ["tiny"]
    with_group(scenario)


def test_error_results_carry_the_servers_message(opened):
    async def scenario(manager, ctx, call):
        await call("load_tool_group", group_name="tiny")
        with pytest.raises(McpToolError, match="mode 'loud' is not supported; use add"):
            await call("tiny.shout", mode="loud")
        with pytest.raises(McpToolError, match="(?s)a.*integer"):  # rejected by the server's schema check
            await call("tiny.add", a="two")
        assert await call("tiny.add", a=1) == "2" and opened == ["tiny"]
    with_group(scenario)


def test_long_results_are_capped(opened):
    async def scenario(manager, ctx, call):
        await call("load_tool_group", group_name="tiny")
        text = await call("tiny.big")
        assert text.startswith("x" * MAX_OBSERVATION_CHARS + "\n\n[truncated to the first")
        assert len(text) < MAX_OBSERVATION_CHARS + 200
    with_group(scenario)


def test_timeout_is_reported_and_the_connection_survives(opened):
    async def scenario(manager, ctx, call):
        await call("load_tool_group", group_name="tiny")
        started = time.monotonic()
        with pytest.raises(McpToolError, match=r"tiny\.slow timed out after 0\.3s"):
            await call("tiny.slow")
        assert time.monotonic() - started < 3
        assert await call("tiny.add", a=1) == "2" and opened == ["tiny"]
    with_group(scenario, McpServerConfig(name="tiny", command=("unused",), timeout_s=0.3))


# ---------- unavailable servers ----------

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("cfg", [
    McpServerConfig(name="tiny", command=("no-such-program-xyz",), timeout_s=5),
    McpServerConfig(name="tiny", command=(sys.executable, "-c", "pass"), timeout_s=5),  # exits at once
    McpServerConfig(name="tiny", command=(sys.executable, "-c", "import time; time.sleep(60)"), timeout_s=0.5),
    McpServerConfig(name="tiny", transport="http", url=f"http://127.0.0.1:{free_port()}/mcp", timeout_s=5),
    McpServerConfig(name="tiny", transport="http", url="http://127.0.0.1:1/mcp", token_env="TINY_UNSET_TOKEN"),
], ids=["missing-program", "exits", "never-answers", "refused", "token-env-unset"])
def test_unavailable_server_is_a_readable_error(cfg):
    async def scenario(manager, ctx, call):
        with pytest.raises(McpToolError, match="MCP server 'tiny' is unavailable: .+"):
            await call("load_tool_group", group_name="tiny")
    with_group(scenario, cfg)


STDIO_SERVER = """
import os
from mcp.server.mcpserver import MCPServer
server = MCPServer("tiny")

@server.tool()
def pid() -> str:
    return str(os.getpid())

@server.tool()
def key() -> str:
    return os.environ.get("AGENTFLOW_API_KEY", "not visible")

@server.tool()
def die() -> str:
    os._exit(1)

server.run("stdio")
"""


def test_stdio_server_crash_reconnects_and_close_ends_the_process(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTFLOW_API_KEY", "fake-key-for-test")
    (tmp_path / "server.py").write_text(STDIO_SERVER)
    cfg = McpServerConfig(name="tiny", command=(sys.executable, "server.py"), cwd=str(tmp_path), timeout_s=20)

    async def scenario(manager, ctx, call):
        await call("load_tool_group", group_name="tiny")
        first = await call("tiny.pid")
        assert await call("tiny.key") == "not visible"  # agentflow's secrets stay out of the child
        with pytest.raises(McpToolError, match="'tiny' is unavailable"):
            await call("tiny.die")
        second = await call("tiny.pid")
        assert second != first
        return int(second)

    pid = with_group(scenario, cfg)
    import os
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


# ---------- http with a bearer token ----------

def test_http_sends_the_token_and_never_shows_it(monkeypatch):
    token = secrets.token_urlsafe(24)

    class Verifier:
        async def verify_token(self, given):
            ok = secrets.compare_digest(given, token)
            return AccessToken(token="redacted", client_id="t", scopes=[]) if ok else None

    port = free_port()
    server = tiny_server(token_verifier=Verifier(),
                         auth=AuthSettings(issuer_url=f"http://127.0.0.1:{port}", resource_server_url=None))
    web = uvicorn.Server(uvicorn.Config(server.streamable_http_app(host="127.0.0.1"), host="127.0.0.1",
                                        port=port, log_level="error"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not web.started and time.monotonic() < deadline:
        time.sleep(0.02)
    cfg = McpServerConfig(name="tiny", transport="http", url=f"http://127.0.0.1:{port}/mcp",
                          token_env="TINY_TOKEN", timeout_s=5)

    async def works(manager, ctx, call):
        await call("load_tool_group", group_name="tiny")
        assert await call("tiny.add", a=4) == "5"

    async def rejected(manager, ctx, call):
        with pytest.raises(McpToolError, match="'tiny' is unavailable") as e:
            await call("load_tool_group", group_name="tiny")
        shown = "wrong-token" in str(e.value)
        assert not shown
    try:
        monkeypatch.setenv("TINY_TOKEN", token)
        with_group(works, cfg)
        monkeypatch.setenv("TINY_TOKEN", "wrong-token")
        with_group(rejected, cfg)
    finally:
        web.should_exit = True
        thread.join(10)


# ---------- the whole agent loop ----------

def action(tool_name, **args):
    return json.dumps({"summary": "s", "action": "tool_call", "tool_name": tool_name, "args": args})


def yield_to(target, output="ok"):
    return json.dumps({"summary": "s", "action": "yield", "yield_action": target, "yield_output": output})


@pytest.fixture
def run_agents(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.agent.SkillStore", MagicMock())
    monkeypatch.setattr("src.core.agent.FactStore", MagicMock())
    monkeypatch.setattr("src.core.agent.RecallStore", lambda *a, **k: MagicMock(append=AsyncMock()))
    (tmp_path / "config.yaml").write_text("storage:\n  working_dir: .agentflow\n")
    monkeypatch.setenv("AGENTFLOW_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.chdir(tmp_path)
    prompts, sessions = [], []

    real_session = run_context.SessionContext

    def session(*a, **k):
        sessions.append(real_session(*a, **k))
        return sessions[-1]
    monkeypatch.setattr(run_context, "SessionContext", session)

    def make(name, script):
        from src.core.agent import Agent
        script = list(script)
        with patch("src.core.agent.LLM"), patch("src.core.agent.PromptReader") as reader:
            reader.read_prompt.return_value = "{tool_group_summary}\n{scratchpad}"
            reader.read_execution_prompt.return_value = ""
            agent = Agent(agent_name=name, model_name="m", tool_grps=[McpToolGroup(CFG)],
                          always_on_tools=[load_tool_group], execution_prompt_path=Path("p.md"), resolver="user")

        async def invoke(prompt):
            prompts.append(prompt)
            step = script.pop(0)
            return await step() if callable(step) else step
        agent.llm.invoke = invoke
        return agent

    def run(*agents, cancel_when=None):
        flow = AgentsFlow(start_agent=agents[0], list_of_agents=list(agents))
        monkeypatch.setattr(run_context, "get_flow", lambda name: (flow, FlowContext(flow)))
        channel = MagicMock(send_to_client=AsyncMock(), receive_from_client=AsyncMock(return_value="hi"))
        tracer = RecordingTracer()

        async def main():
            task = asyncio.create_task(run_context.run_on_channel(
                run_context.AgentRunContext(session_id="s1", channel=channel, tracer=tracer)))
            if cancel_when:
                await asyncio.wait_for(cancel_when.wait(), 5)
                assert sessions[-1].mcp._open["tiny"].is_open
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await task
            assert sessions[-1].mcp._open == {}
            assert all(t.done() for t in sessions[-1].mcp._closing) and sessions[-1].mcp._closing
        asyncio.run(main())
        return prompts, tracer.events
    return make, run


def test_agent_loads_calls_sees_errors_and_recovers(opened, run_agents):
    make, run = run_agents
    prompts, events = run(make("solo", [
        action("load_tool_group", group_name="tiny"),
        action("tiny.shout", mode="loud"),
        action("tiny.add", a=20, b=22),
        yield_to("end", "42"),
    ]))
    assert "tiny.add" not in prompts[0]           # on demand: nothing before the load
    assert "NAME : tiny.add" in prompts[1]
    assert "[FAILED TOOL CALL] tiny.shout" in prompts[2] and "is not supported; use add" in prompts[2]
    assert "[TOOL CALL] tiny.add({'a': 20, 'b': 22}) -> 42" in prompts[3]
    errors = [e["error"] for e in events if e["type"] == "tool_call"]
    assert errors[0] is None and "use add" in errors[1] and errors[2] is None


def test_agents_of_one_session_share_the_connection(opened, run_agents):
    make, run = run_agents
    first = make("first", [action("load_tool_group", group_name="tiny"), yield_to("next")])
    second = make("second", [action("load_tool_group", group_name="tiny"), action("tiny.add", a=1), yield_to("end")])
    first - "next" >> second
    run(first, second)
    assert opened == ["tiny"]


def test_cancelled_session_closes_the_connection(opened, run_agents):
    make, run = run_agents
    waiting = asyncio.Event()

    async def hang():
        waiting.set()
        await asyncio.sleep(60)
    run(make("solo", [action("load_tool_group", group_name="tiny"), hang]), cancel_when=waiting)


# ---------- config ----------

def test_config_is_read_from_yaml(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("mcp_servers:\n  a: {transport: stdio, command: [python, -m, a], cwd: ../a}\n"
                    "  b: {transport: http, url: 'http://localhost:1/mcp', token_env: B_TOKEN}\n")
    a, b = mcp_server_config("a", str(path)), mcp_server_config("b", str(path))
    assert list(a.command) == ["python", "-m", "a"] and a.cwd == "../a" and a.timeout_s == 30
    assert b.url == "http://localhost:1/mcp" and b.token_env == "B_TOKEN"
    with pytest.raises(ValueError, match=r"No MCP server 'c'.*\['a', 'b'\]"):
        mcp_server_config("c", str(path))


@pytest.mark.parametrize("raw, message", [
    ({"command": "python -m x"}, "command must be a list"),
    ({}, "command must be a list"),
    ({"transport": "http"}, "url is required"),
    ({"transport": "ws", "url": "x"}, "must be 'stdio' or 'http'"),
    ({"command": ["x"], "token": "x"}, "unknown keys"),
])
def test_bad_config_is_rejected(raw, message):
    with pytest.raises(ValueError, match=message):
        McpServerConfig.parse("x", raw)
