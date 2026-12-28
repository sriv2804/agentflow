"""PlanningCapability: tools, plan card, stall warning, storage, client updates and the TUI."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.capabilities.planning import REPEAT_LINE, STALL_AFTER, STALL_LINE, PlanningCapability, describe_update, planner_agent
from src.core.capability import CapContext, StepInfo
from src.core.flow import Edge
from src.core.session import AgentContext
from src.core.trace import RecordingTracer
from src.runtime.channel import ChannelClosed

STEPS = [{"desc": "check stock", "owner": "inventory_agent"}, {"desc": "get prices", "owner": "pricing_agent"},
         {"desc": "quote shipping", "owner": "shipping_agent"}]


STALLED = [STALL_LINE.format(n=STALL_AFTER)]


class Session:
    """The capability bound to a fake session; tools are called the way ToolManager does."""

    def __init__(self, tmp_path, **options):
        self.cap = PlanningCapability(**options)
        self.agent_ctx = AgentContext("boss")
        self.channel = MagicMock(send_to_client=AsyncMock())
        self.tracer = RecordingTracer()
        self.ctx = CapContext("planning", "boss", "s1", "s1", str(tmp_path), None, self.channel, self.tracer,
                              self.agent_ctx)
        asyncio.run(self.cap.bind(self.ctx))
        self.tools = {t.name: t for t in self.cap.tools()}

    def call(self, name, **args):
        return asyncio.run(self.tools[name](**args, _ctx=None))

    def step(self, action="tool_call", **info):
        """One LLM step; returns the trail lines."""
        self.agent_ctx.iteration += 1
        return asyncio.run(self.cap.after_step(self.ctx, StepInfo(action, self.agent_ctx.iteration, **info)))

    def hand_off(self, to, data):
        lines = self.step("yield", yield_action=to, yield_output=data)
        asyncio.run(self.cap.on_handoff(self.ctx, Edge("boss", to, data)))
        return lines

    @property
    def statuses(self):
        return [s.status for s in self.ctx.state.steps]

    @property
    def updates(self):
        return [c.args[0] for c in self.channel.send_to_client.call_args_list]


@pytest.fixture
def s(tmp_path):
    return Session(tmp_path)


@pytest.fixture
def planned(s):
    s.call("plan_create", goal="quote the order", steps=STEPS)
    return s


# --- tools -----------------------------------------------------------------------

def test_create_starts_the_first_step(planned):
    assert planned.statuses == ["in_progress", "pending", "pending"]


def test_steps_may_be_plain_strings(s):
    s.call("plan_create", goal="g", steps=["look", "answer"])
    assert [(x.desc, x.owner) for x in s.ctx.state.steps] == [("look", None), ("answer", None)]


@pytest.mark.parametrize("args, message", [
    ({"goal": "g", "steps": [f"s{i}" for i in range(9)]}, "at most 8"),
    ({"goal": "g", "steps": []}, "non-empty"),
    ({"goal": "g", "steps": "check stock"}, "non-empty list"),
    ({"goal": "g", "steps": [{"owner": "x"}]}, "step 1 must be"),
    ({"goal": " ", "steps": ["a"]}, "goal is empty"),
    ({"goal": "g", "steps": ["a"], "assumptions": "none"}, "assumptions must be a list"),
])
def test_create_rejects_bad_input_and_changes_nothing(s, args, message):
    with pytest.raises(ValueError, match=message):
        s.call("plan_create", **args)
    assert not s.ctx.state.steps and not s.updates


def test_create_is_refused_when_a_plan_exists(planned):
    with pytest.raises(ValueError, match="already exists"):
        planned.call("plan_create", goal="other", steps=["a"])
    assert planned.ctx.state.goal == "quote the order"


def test_done_starts_the_next_step(planned):
    planned.call("plan_update_step", step_id=1, status="done", result="40\n in stock")
    assert planned.statuses == ["done", "in_progress", "pending"]
    assert planned.ctx.state.steps[0].result == "40 in stock"


def test_failed_starts_nothing(planned):
    planned.call("plan_update_step", step_id="1", status="failed", result="unknown item")
    assert planned.statuses == ["failed", "pending", "pending"]


def test_finishing_a_later_step_leaves_the_current_one(planned):
    planned.call("plan_update_step", step_id=3, status="done", result="$9")
    assert planned.statuses == ["in_progress", "pending", "done"]


@pytest.mark.parametrize("args, message", [
    ({"step_id": 9, "status": "done", "result": "r"}, "no step 9"),
    ({"step_id": 1, "status": "in_progress", "result": "r"}, "status must be"),
    ({"step_id": 1, "status": "done", "result": " "}, "result is empty"),
])
def test_update_rejects_bad_input(planned, args, message):
    with pytest.raises(ValueError, match=message):
        planned.call("plan_update_step", **args)
    assert planned.statuses == ["in_progress", "pending", "pending"]


def test_the_llm_is_told_to_record_actual_findings(planned):
    schema = planned.tools["plan_update_step"].args_schema
    assert "actual findings" in schema and 'not "trains checked"' in schema


def test_a_done_step_cannot_be_changed(planned):
    planned.call("plan_update_step", step_id=1, status="done", result="r")
    with pytest.raises(ValueError, match="already done"):
        planned.call("plan_update_step", step_id=1, status="failed", result="r")


def test_revise_keeps_done_steps_and_starts_the_first_new_one(planned):
    planned.call("plan_update_step", step_id=1, status="done", result="r")
    planned.call("plan_update_step", step_id=2, status="failed", result="no price")
    planned.call("plan_revise", steps=["find a substitute", "price it"], reason="item not sold")
    assert [(x.id, x.desc, x.status) for x in planned.ctx.state.steps] == [
        (1, "check stock", "done"), (4, "find a substitute", "in_progress"), (5, "price it", "pending")]
    assert planned.ctx.state.revision == 1
    assert planned.updates[-1]["data"]["reason"] == "item not sold"


def test_revise_needs_a_reason(planned):
    with pytest.raises(ValueError, match="reason is empty"):
        planned.call("plan_revise", steps=["a"], reason="")


def test_revise_without_a_plan(tmp_path):
    with pytest.raises(ValueError, match="no plan yet"):
        Session(tmp_path).call("plan_revise", steps=["a"], reason="r")


# --- the card ----------------------------------------------------------------------

def test_card(s):
    assert s.cap.render(s.ctx).startswith("No plan yet.\nRules: create the plan before")
    s.call("plan_create", goal="quote the order", steps=STEPS, assumptions=["one delivery"])
    s.call("plan_update_step", step_id=1, status="done", result="40 left", note="substitute used")
    s.step()
    assert s.cap.render(s.ctx).split("\nRules:")[0] == (
        "Goal: quote the order\n"
        "Plan (revision 0):\n"
        "  1. [done] check stock (inventory_agent) -> 40 left (note: substitute used)\n"
        "  2. [in_progress] get prices (pricing_agent)\n"
        "  3. [pending] quote shipping (shipping_agent)\n"
        "Assumptions: one delivery\n"
        "Progress: 1 of 3 done; last change 1 step ago")


# --- strategies and partial plans ---------------------------------------------------

def test_built_in_strategies_and_your_own_file(tmp_path):
    assert "3-6 milestones" in PlanningCapability(strategy="upfront").rules
    assert PlanningCapability().rules == PlanningCapability(strategy="adaptive").rules
    mine = tmp_path / "mine.md"
    mine.write_text("Plan {one} step at a time.\n")
    s = Session(tmp_path, strategy=mine)
    assert s.cap.render(s.ctx) == "No plan yet.\nPlan {one} step at a time."


def test_bad_strategies_are_rejected(tmp_path):
    with pytest.raises(ValueError, match=r"Unknown plan strategy 'x'. Built in: \['adaptive', 'upfront'\]"):
        PlanningCapability(strategy="x")
    with pytest.raises(FileNotFoundError):
        PlanningCapability(strategy=tmp_path / "missing.md")
    (tmp_path / "empty.md").write_text(" \n")
    with pytest.raises(ValueError, match="empty"):
        PlanningCapability(strategy=tmp_path / "empty.md")


def test_partial_plan_grows_without_a_revision(s):
    s.call("plan_create", goal="g", steps=["check stock"], more_to_come=True)
    assert "Progress: 0 of 1 done, more steps to come;" in s.cap.render(s.ctx)
    assert "Every step so far is done" not in s.cap.render(s.ctx)
    s.call("plan_update_step", step_id=1, status="done", result="lamps out, use lights")
    assert "Every step so far is done: add the next ones" in s.cap.render(s.ctx)
    assert describe_update(s.updates[-1]["event"], s.updates[-1]["data"]).endswith("more to come")

    s.call("plan_add_steps", steps=["price lights", "ship"])
    plan = s.ctx.state
    assert [(x.id, x.status) for x in plan.steps] == [(1, "done"), (2, "in_progress"), (3, "pending")]
    assert (plan.revision, plan.more_to_come) == (0, False)
    assert s.updates[-1]["event"] == "plan_steps_added"
    assert "more steps to come" not in s.cap.render(s.ctx)


def test_added_steps_wait_for_the_current_one(planned):
    planned.call("plan_add_steps", steps=["wrap up"])
    assert planned.statuses == ["in_progress", "pending", "pending", "pending"]


def test_add_steps_rejects_bad_input(planned, tmp_path):
    with pytest.raises(ValueError, match="no plan yet"):
        Session(tmp_path / "other").call("plan_add_steps", steps=["a"])
    with pytest.raises(ValueError, match="at most 8 unfinished"):
        planned.call("plan_add_steps", steps=[f"s{i}" for i in range(6)])
    with pytest.raises(ValueError, match="more_to_come must be"):
        planned.call("plan_add_steps", steps=["a"], more_to_come="yes")
    planned.call("plan_update_step", step_id=1, status="failed", result="r")
    with pytest.raises(ValueError, match="step 1 failed: use plan_revise"):
        planned.call("plan_add_steps", steps=["a"])
    assert planned.statuses == ["failed", "pending", "pending"]


def test_unfinished_partial_plan_can_stall(s):
    s.call("plan_create", goal="g", steps=["a"], more_to_come=True)
    s.call("plan_update_step", step_id=1, status="done", result="r")
    assert [s.step() for _ in range(10)][-1] == STALLED


# --- stalls ------------------------------------------------------------------------

def test_stall_fires_once_after_ten_idle_replies(planned):
    lines = [planned.step() for _ in range(25)]
    assert lines == [[]] * 9 + [STALLED] + [[]] * 15
    assert "no plan update in the last 10 steps" in STALLED[0]
    assert [u["event"] for u in planned.updates].count("plan_stalled") == 1


def test_a_status_change_allows_a_new_stall(planned):
    [planned.step() for _ in range(10)]
    planned.call("plan_update_step", step_id=1, status="done", result="r")
    assert [planned.step() for _ in range(10)] == [[]] * 9 + [STALLED]


def test_questions_to_the_user_count_until_the_plan_changes(planned):
    assert [planned.step("clarification") for _ in range(10)] == [[]] * 9 + [STALLED]


def test_handoffs_with_new_requests_count_too(planned):
    assert [planned.hand_off("inventory_agent", f"Check item {i}") for i in range(10)] == [[]] * 9 + [STALLED]


def test_same_subtask_to_the_same_agent_is_a_stall(tmp_path):
    s = Session(tmp_path, stall_after=100)
    s.call("plan_create", goal="g", steps=STEPS)
    assert s.hand_off("inventory_agent", "Check pens") == []
    assert s.hand_off("inventory_agent", "Check paper") == []
    assert s.hand_off("pricing_agent", "Check pens") == []
    assert s.hand_off("inventory_agent", " check  PENS ") == [REPEAT_LINE.format(to="inventory_agent")]


def test_no_stall_without_a_plan_or_when_all_is_done(s):
    assert [s.step() for _ in range(12)] == [[]] * 12
    s.call("plan_create", goal="g", steps=["a"])
    s.call("plan_update_step", step_id=1, status="done", result="r")
    assert [s.step() for _ in range(12)] == [[]] * 12


# --- storage -----------------------------------------------------------------------

def test_plan_survives_a_restart(planned, tmp_path):
    planned.call("plan_update_step", step_id=1, status="done", result="r")
    [planned.step() for _ in range(3)]
    planned.hand_off("pricing_agent", "Price pens")
    saved = json.loads((tmp_path / "s1" / "plan.json").read_text())
    assert saved["handoffs"] == [{"step_id": 2, "to": "pricing_agent", "iteration": 4, "task": "price pens"}]

    resumed = Session(tmp_path)
    assert resumed.ctx.state.steps == planned.ctx.state.steps
    assert resumed.ctx.state.handoffs == planned.ctx.state.handoffs
    assert "last change 0 steps ago" in resumed.cap.render(resumed.ctx)


def test_answered_plan_is_not_loaded_for_the_next_request(planned, tmp_path):
    planned.hand_off("end", "here is your quote")
    resumed = Session(tmp_path)
    assert "No plan yet" in resumed.cap.render(resumed.ctx)
    resumed.call("plan_create", goal="next request", steps=["a"])


def test_unreadable_plan_file_leaves_a_usable_state(planned, tmp_path):
    (tmp_path / "s1" / "plan.json").write_text("{broken")
    cap = PlanningCapability()
    with pytest.raises(ValueError):   # execute() reports it as capability_error
        asyncio.run(cap.bind(planned.ctx))
    assert "No plan yet" in cap.render(planned.ctx)


# --- client updates ----------------------------------------------------------------

def test_updates_carry_the_whole_plan(planned):
    planned.call("plan_update_step", step_id=1, status="done", result="40 left")
    assert [u["event"] for u in planned.updates] == ["plan_created", "plan_step_updated"]
    update = planned.updates[1]
    assert (update["message_type"], update["capability"], update["agent"]) == ("capability_update", "planning", "boss")
    data = json.loads(json.dumps(update["data"]))   # what the SSE stream does
    assert {k: v for k, v in data.items() if k != "steps"} == {
        "goal": "quote the order", "revision": 0, "done": 1, "total": 3, "more_to_come": False, "current": 2}
    assert data["steps"][0] == {"id": 1, "desc": "check stock", "owner": "inventory_agent", "status": "done",
                                "result": "40 left", "note": ""}
    assert [e["type"] for e in planned.tracer.events] == ["plan_created", "plan_step_updated"]


def test_terminal_text(planned):
    def last():
        return describe_update(planned.updates[-1]["event"], planned.updates[-1]["data"])
    assert last().splitlines()[:3] == ["Plan (revision 0)", "  Goal: quote the order",
                                       "  1. [in_progress] check stock (inventory_agent)"]
    planned.call("plan_update_step", step_id=1, status="done", result="r")
    assert last() == "[plan 2/3] now: get prices (pricing_agent)"
    [planned.step() for _ in range(10)]
    assert last() == "[plan 2/3] warning: no progress on the plan"
    planned.call("plan_update_step", step_id=2, status="failed", result="no price")
    assert last() == "[plan 1/3] step failed: get prices -> no price"
    planned.call("plan_revise", steps=["give up"], reason="not sold")
    assert last().startswith("Plan (revision 1): not sold")
    planned.call("plan_update_step", step_id=4, status="done", result="r")
    assert last() == "[plan 2/2] all steps done"


def test_tui_prints_updates_and_goes_on(planned, capsys):
    from src.tui.tui import converse
    planned.call("plan_update_step", step_id=1, status="done", result="r")
    messages = [*planned.updates, {"message_type": "capability_update", "capability": "other", "event": "x"},
                {"message_type": "done", "agent": "boss", "content": "the quote"}]
    channel = MagicMock(send_to_agent=AsyncMock(), receive_from_agent=AsyncMock(side_effect=messages))
    assert asyncio.run(converse(channel, "hi", {}, "s1")) == 0
    out = capsys.readouterr().out
    assert "1. [in_progress] check stock" in out and "[plan 2/3] now: get prices" in out and "the quote" in out
    assert channel.send_to_agent.await_count == 1   # an update never asks for an answer


# --- in an agent ---------------------------------------------------------------------

def make_planner(tmp_path, monkeypatch, responses, **kw):
    for store in ("SkillStore", "FactStore"):
        monkeypatch.setattr(f"src.core.agent.{store}", MagicMock())
    monkeypatch.setattr("src.core.agent.RecallStore", lambda *a, **k: MagicMock(append=AsyncMock()))
    template = (Path(__file__).parents[2] / "src/prompts/agent_base.md").read_text(encoding="utf-8")
    (tmp_path / "config.yaml").write_text("storage:\n  working_dir: .agentflow\n")
    monkeypatch.chdir(tmp_path)
    with patch("src.core.agent.LLM") as llm_cls, patch("src.core.agent.PromptReader") as reader:
        reader.read_prompt.return_value, reader.read_execution_prompt.return_value = template, ""
        llm_cls.return_value.invoke = AsyncMock(side_effect=[json.dumps(r) for r in responses])
        return planner_agent(agent_name="boss", model_name="m", tool_grps=[], always_on_tools=[],
                             execution_prompt_path=Path("/x.md"), resolver="user", **kw)


def tool_call(name, **args):
    return {"summary": name, "action": "tool_call", "tool_name": name, "args": args}


def test_planner_agent_runs_a_plan_end_to_end(tmp_path, monkeypatch):
    agent = make_planner(tmp_path, monkeypatch, [
        tool_call("plan_create", goal="quote", steps=STEPS[:1]),
        tool_call("plan_create", goal="again", steps=["x"]),
        tool_call("plan_update_step", step_id=1, status="done", result="40 left"),
        {"summary": "ok", "action": "yield", "yield_action": "end", "yield_output": "done"}])
    session = MagicMock(session_id="s1", tracer=RecordingTracer())
    session.channel.send_to_client = AsyncMock()
    asyncio.run(agent.execute(session, AgentContext("boss"), MagicMock(flow_description=""),
                              Edge("user", "boss", "quote it")))
    prompts = [c.args[0] for c in agent.llm.invoke.call_args_list]
    assert "<planning>\nNo plan yet." in prompts[0]
    assert "1. [in_progress] check stock (inventory_agent)" in prompts[1]
    assert "EXCEPTION : a plan already exists" in prompts[2]
    assert "1. [done] check stock (inventory_agent) -> 40 left" in prompts[3]
    assert (agent.reset_trail_on_handoff, agent.trail_keep, agent.pin_user_request) == (False, 10, True)


def test_planner_agent_takes_a_strategy(tmp_path, monkeypatch):
    agent = make_planner(tmp_path, monkeypatch, [], plan_strategy="upfront")
    assert "3-6 milestones" in agent.capabilities["planning"].rules


def test_planner_agent_options_can_be_overridden(tmp_path, monkeypatch):
    assert make_planner(tmp_path, monkeypatch, [], trail_keep=5).trail_keep == 5


def test_closed_channel_ends_the_run_from_inside_a_plan_tool(tmp_path, monkeypatch):
    agent = make_planner(tmp_path, monkeypatch, [tool_call("plan_create", goal="g", steps=["a"])])
    session = MagicMock(session_id="s1", tracer=RecordingTracer())

    async def send(msg):
        if msg["message_type"] == "capability_update":
            raise ChannelClosed("shutdown")
    session.channel.send_to_client = send
    with pytest.raises(ChannelClosed):
        asyncio.run(agent.execute(session, AgentContext("boss"), MagicMock(flow_description=""),
                                  Edge("user", "boss", "quote it")))
