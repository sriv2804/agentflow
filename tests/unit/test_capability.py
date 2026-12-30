"""The capability hooks in Agent.execute(), with dummy capabilities."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.agent import Agent
from src.core.capability import Capability
from src.core.flow import Edge
from src.core.session import AgentContext
from src.core.trace import RecordingTracer
from src.runtime.channel import ChannelClosed
from src.tools.common import ToolCall, ToolContext, ToolManager, tool

TEMPLATE = (Path(__file__).parents[2] / "src/prompts/agent_base.md").read_text(encoding="utf-8")


@tool(name="ping", description="Ping")
async def ping(_ctx=None) -> str:
    return f"pong for {sorted(_ctx.capabilities)}, channel {'set' if _ctx.channel else 'missing'}"


class Dummy(Capability):
    """Records its hooks; `fail` names the ones that raise, with `error`."""

    def __init__(self, name="dummy", stable=False, fail=(), error=None, tools=()):
        self.name, self.stable, self.fail = name, stable, fail
        self.error = error or RuntimeError("boom")
        self._tools, self.calls = list(tools), []

    def _hit(self, hook, *info):
        self.calls.append((hook, *info))
        if hook in self.fail:
            raise self.error

    def tools(self):
        return self._tools

    async def bind(self, cap_ctx):
        cap_ctx.state = {"n": 0}
        self._hit("bind")

    def render(self, cap_ctx):
        self._hit("render")
        return f"{self.name} at {cap_ctx.iteration}"

    async def after_step(self, cap_ctx, step):
        cap_ctx.state["n"] += 1
        self._hit("after_step", step.action, step.tool_name, step.tool_ran, step.iteration)
        return [f"[SYSTEM] {self.name} note {cap_ctx.state['n']}"]

    async def on_handoff(self, cap_ctx, edge):
        self._hit("on_handoff", edge.call_to, edge.data, len(cap_ctx.memory_manager.scratchpad.trail) > 0,
                  cap_ctx.memory_manager.history_path.exists())

    def hooks(self, name):
        return [c[1:] for c in self.calls if c[0] == name]


@pytest.fixture(autouse=True)
def fake_stores(tmp_path, monkeypatch):
    for store in ("SkillStore", "FactStore"):
        monkeypatch.setattr(f"src.core.agent.{store}", MagicMock())
    monkeypatch.setattr("src.core.agent.RecallStore", lambda *a, **k: MagicMock(append=AsyncMock()))
    (tmp_path / "config.yaml").write_text("storage:\n  working_dir: .agentflow\n")
    monkeypatch.chdir(tmp_path)


def make_agent(responses, capabilities=None, always_on_tools=(), **options):
    with patch("src.core.agent.LLM") as llm_cls, patch("src.core.agent.PromptReader") as reader:
        reader.read_prompt.return_value = TEMPLATE
        reader.read_execution_prompt.return_value = ""
        llm_cls.return_value.invoke = AsyncMock(side_effect=list(responses))
        agent = Agent(agent_name="boss", model_name="m", tool_grps=[], always_on_tools=list(always_on_tools),
                      execution_prompt_path=Path("/x.md"), resolver="user", capabilities=capabilities, **options)
    agent.successors["worker"] = MagicMock(agent_name="worker", **{"get_description.return_value": ""})
    return agent


def reply(action, summary="s", **fields):
    return json.dumps({"summary": summary, "action": action, **fields})


PING = reply("tool_call", tool_name="ping", args={})
DELEGATE = reply("yield", yield_action="worker", yield_output="do it")
END = reply("yield", yield_action="end", yield_output="answer")


def run(agent, visits=1, session_id="s1"):
    tracer = RecordingTracer()
    session = MagicMock(session_id=session_id, tracer=tracer)
    session.channel.send_to_client = AsyncMock()

    async def go():
        context = AgentContext("boss")
        for i in range(visits):
            await agent.execute(session, context, MagicMock(flow_description=""),
                                Edge("user" if i == 0 else "worker", "boss", f"m{i}"))
    asyncio.run(go())
    return [c.args[0] for c in agent.llm.invoke.call_args_list], tracer.events, session.channel


def test_no_capabilities_leaves_no_trace_in_the_prompt():
    class Silent(Capability):
        name = "silent"

    absent = run(make_agent([END]), session_id="a")[0]
    assert absent == run(make_agent([END], capabilities=[]), session_id="b")[0]
    assert absent == run(make_agent([END], capabilities=[Silent()]), session_id="c")[0]
    assert "</tool_groups>\n\n<memory>" in absent[0]


def test_sections_sit_between_tool_groups_and_memory_stable_first():
    caps = [Dummy("changing"), Dummy("fixed", stable=True)]
    prompt = run(make_agent([END], caps))[0][0]
    assert ("</tool_groups>\n\n<fixed>\nfixed at 0\n</fixed>\n\n<changing>\nchanging at 0\n</changing>\n\n<memory>"
            in prompt)


def test_after_step_runs_after_each_reply_and_each_tool_and_its_lines_reach_the_trail():
    cap = Dummy()
    prompts, _, _ = run(make_agent([PING, END], [cap], [ping]))
    assert cap.hooks("after_step") == [
        ("tool_call", "ping", False, 1), ("tool_call", "ping", True, 1), ("yield", None, False, 2)]
    trail = prompts[1][prompts[1].index("[REASONING TRAIL]"):]
    assert trail.index("[THOUGHT] s") < trail.index("dummy note 1") < trail.index("[TOOL CALL] ping") \
        < trail.index("dummy note 2")


def test_after_step_also_runs_when_the_tool_failed():
    cap = Dummy()
    run(make_agent([reply("tool_call", tool_name="ping", args={"bad": 1}), END], [cap], [ping]))
    assert ("tool_call", "ping", True, 1) in cap.hooks("after_step")


def test_bind_once_and_on_handoff_once_per_yield_before_reset_and_save():
    cap = Dummy()
    run(make_agent([DELEGATE, END], [cap]), visits=2)
    assert len(cap.hooks("bind")) == 1
    # (route, data, trail still there, history already on disk from an earlier visit)
    assert cap.hooks("on_handoff") == [("worker", "do it", True, False), ("end", "answer", True, True)]


def test_iterations_count_across_handoffs():
    cap = Dummy()
    prompts, _, _ = run(make_agent([DELEGATE, END], [cap]), visits=2)
    assert "dummy at 0" in prompts[0] and "dummy at 1" in prompts[1]


@pytest.mark.parametrize("hook", ["bind", "render", "after_step", "on_handoff"])
def test_failing_hook_is_reported_and_the_run_continues(hook):
    broken, healthy = Dummy("broken", fail=(hook,)), Dummy("healthy")
    prompts, events, _ = run(make_agent([END], [broken, healthy]))
    errors = [e for e in events if e["type"] == "capability_error"]
    assert [(e["agent"], e["capability"], e["hook"], e["error"]) for e in errors] == [
        ("boss", "broken", hook, "RuntimeError: boom")]
    assert events[-1]["type"] == "final"
    assert "healthy at 0" in prompts[0] and healthy.hooks(hook)


@pytest.mark.parametrize("hook", ["bind", "render", "after_step", "on_handoff"])
def test_channel_closed_in_a_hook_propagates(hook):
    with pytest.raises(ChannelClosed):
        run(make_agent([END], [Dummy(fail=(hook,), error=ChannelClosed("shutdown"))]))


def test_channel_closed_and_cancellation_in_a_tool_propagate():
    for error in (ChannelClosed("shutdown"), asyncio.CancelledError()):
        @tool(name="gone", description="")
        async def gone(_ctx=None):
            raise error
        manager = ToolManager([], [gone], ToolContext())
        with pytest.raises(type(error)):
            asyncio.run(manager.execute_tool(ToolCall("gone", {})))
        assert len(manager.tool_call_list) == 1


def test_capability_tools_are_always_on_and_see_the_capabilities_and_channel():
    cap = Dummy(tools=[ping])
    given = []
    agent = make_agent([PING, END], [cap], given)
    prompts, _, _ = run(agent)
    assert "NAME : ping" in prompts[0]
    assert "pong for ['dummy'], channel set" in prompts[1]
    assert given == []


def test_notify_reaches_the_client_and_the_trace():
    class Notifier(Dummy):
        async def on_handoff(self, cap_ctx, edge):
            await self.notify(cap_ctx, "thing_done", {"x": 1})

    _, events, channel = run(make_agent([DELEGATE], [Notifier()]))
    assert channel.send_to_client.call_args.args[0] == {
        "message_type": "capability_update", "capability": "dummy", "agent": "boss",
        "event": "thing_done", "data": {"x": 1}}
    event = [e for e in events if e["type"] == "thing_done"][0]
    assert (event["agent"], event["capability"], event["data"]) == ("boss", "dummy", {"x": 1})


def test_duplicate_names_are_rejected():
    with pytest.raises(ValueError, match="used twice"):
        make_agent([], [Dummy("a"), Dummy("a")])
    with pytest.raises(ValueError, match="'ping' clashes"):
        make_agent([], [Dummy(tools=[ping])], [ping])
    with pytest.raises(ValueError, match="'ping' clashes"):
        make_agent([], [Dummy("a", tools=[ping]), Dummy("b", tools=[ping])])
