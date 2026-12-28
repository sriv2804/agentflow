"""Agent's context options: reset_trail_on_handoff, trail_keep, pin_user_request, max_history."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.agent import Agent
from src.core.flow import Edge, FlowContext
from src.core.memory import MemoryManager
from src.core.session import AgentContext
from src.tools.common import tool

TEMPLATE = (Path(__file__).parents[2] / "src/prompts/agent_base.md").read_text(encoding="utf-8")


@tool(name="echo", description="Repeat a word")
async def echo(word: str, _ctx=None) -> str:
    """
    Args:
        word: the word
    """
    return f"echo {word}"


@pytest.fixture(autouse=True)
def fake_stores(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.agent.SkillStore", MagicMock())
    monkeypatch.setattr("src.core.agent.FactStore", MagicMock())
    monkeypatch.setattr("src.core.agent.RecallStore", lambda *a, **k: MagicMock(append=AsyncMock()))
    (tmp_path / "config.yaml").write_text("storage:\n  working_dir: .agentflow\n")
    monkeypatch.chdir(tmp_path)


def make_agent(responses, **options):
    with patch("src.core.agent.LLM") as llm_cls, patch("src.core.agent.PromptReader") as reader:
        reader.read_prompt.return_value = TEMPLATE
        reader.read_execution_prompt.return_value = "Coordinate."
        llm_cls.return_value.invoke = AsyncMock(side_effect=responses)
        agent = Agent(agent_name="boss", model_name="test-model", tool_grps=[], always_on_tools=[echo],
                      execution_prompt_path=Path("/fake.md"), resolver="user", **options)
    agent.successors["worker"] = MagicMock(agent_name="worker", **{"get_description.return_value": "does the work"})
    return agent


def delegate(note):
    return json.dumps({"summary": note, "action": "yield", "yield_action": "worker", "yield_output": f"task: {note}"})


def finish(note="done"):
    return json.dumps({"summary": note, "action": "yield", "yield_action": "end", "yield_output": "answer"})


def ask(query):
    return json.dumps({"summary": "asking", "action": "clarification", "query": query})


def run(agent, ctx, sender, data, replies=()):
    session = MagicMock(session_id="s1")
    session.channel.send_to_client = AsyncMock()
    session.channel.receive_from_client = AsyncMock(side_effect=list(replies))
    flow_ctx = FlowContext.__new__(FlowContext)
    flow_ctx.flow_description = "A flow."
    return asyncio.run(agent.execute(session, ctx, flow_ctx, Edge(callee=sender, call_to="boss", data=data)))


def prompts(agent):
    return [c.args[0] for c in agent.llm.invoke.call_args_list]


def delegations(agent, count):
    """The user's request, then `count` handoffs each answered by the worker, then the final answer."""
    ctx = AgentContext(agent_id="boss")
    run(agent, ctx, "user", "ship it to Delhi")
    for i in range(1, count + 1):
        run(agent, ctx, "worker", f"result {i}")
    return ctx


# --- defaults ---------------------------------------------------------------

def test_default_prompt_matches_the_template_filled_as_before():
    agent = make_agent([
        json.dumps({"summary": "try", "action": "tool_call", "tool_name": "echo", "args": {"word": "hi"}}),
        delegate("step 1"), finish(),
    ])
    ctx = AgentContext(agent_id="boss")
    run(agent, ctx, "user", "ship it to Delhi")
    run(agent, ctx, "worker", "result 1")

    def expected(history, scratchpad, calls):
        return TEMPLATE.format(
            agent_name="boss", flow_description="A flow.",
            connected_agents_context='- "worker" -> worker: does the work\n'
            '- "end" -> finish and send your answer to the user', execution_prompt="Coordinate.",
            always_on_tools="NAME : echo\nDESCRIPTION : Repeat a word\nARGS:\n word (str) - the word\n\n",
            tool_group_summary="", max_loaded_groups=3, capability_sections="", summary="", conversation_history=history,
            scratchpad=scratchpad, tool_call_history=calls, recent_errors="None", working_memory="(empty)")

    request = "CONVERSATION_HISTORY:\nROLE : user CONTENT : ship it to Delhi\n"
    call = "TOOL: echo | ARGS: {'word': 'hi'} | RESULT: echo hi | ERROR: None\n"
    empty = "(empty — this is your first step)"
    assert prompts(agent) == [
        expected(request, empty, ""),
        expected(request,
                 "[REASONING TRAIL]\n----[THOUGHT] try----\n----[TOOL CALL] echo({'word': 'hi'}) -> echo hi----\n", call),
        expected(request + "ROLE : boss CONTENT : [to worker] task: step 1\n"
                 "ROLE : worker CONTENT : result 1\n", empty, call),
    ]


@pytest.mark.parametrize("option", ["trail_keep", "max_history"])
def test_sizes_below_one_are_rejected(option):
    with pytest.raises(ValueError, match=option):
        make_agent([], **{option: 0})


# --- the trail ----------------------------------------------------------------

def test_trail_is_reset_at_handoff_by_default():
    agent = make_agent([delegate("priced the paper"), finish()])
    delegations(agent, 1)
    assert "[THOUGHT] priced the paper" not in prompts(agent)[1]


def test_trail_is_kept_across_handoffs_when_asked():
    agent = make_agent([delegate("priced the paper"), delegate("priced the lamps"), finish()],
                       reset_trail_on_handoff=False)
    delegations(agent, 2)
    assert "----[THOUGHT] priced the paper----\n----[THOUGHT] priced the lamps----\n" in prompts(agent)[2]


def test_kept_trail_is_bounded_by_trail_keep():
    agent = make_agent([delegate(f"note {i}.") for i in range(6)] + [finish()],
                       reset_trail_on_handoff=False, trail_keep=3)
    delegations(agent, 6)
    last = prompts(agent)[-1]
    assert [i for i in range(6) if f"[THOUGHT] note {i}." in last] == [3, 4, 5]


def test_kept_trail_is_bounded_by_default():
    agent = make_agent([delegate(f"note {i}.") for i in range(30)] + [finish()], reset_trail_on_handoff=False)
    ctx = delegations(agent, 30)
    assert len(ctx.memory_manager.scratchpad.trail) == 20


# --- the pinned request ---------------------------------------------------------

PINNED = "CONVERSATION_HISTORY:\nROLE : user (current request) CONTENT : "


def test_request_is_evicted_by_default():
    agent = make_agent([delegate("next")] * 10 + [finish()])
    delegations(agent, 10)
    assert "Delhi" in prompts(agent)[9]
    assert "Delhi" not in prompts(agent)[10]


def test_pinned_request_survives_long_runs_and_is_shown_once():
    agent = make_agent([delegate("next")] * 20 + [finish()], pin_user_request=True)
    ctx = delegations(agent, 20)   # 40 more messages
    for prompt in prompts(agent):
        assert PINNED + "ship it to Delhi\n" in prompt
        assert prompt.count("Delhi") == 1
    assert len(ctx.memory_manager.conversation_history) <= 20


def test_new_request_replaces_the_pinned_one():
    agent = make_agent([finish(), finish()], pin_user_request=True)
    ctx = AgentContext(agent_id="boss")
    run(agent, ctx, "user", "first request")
    run(agent, ctx, "user", "second request")
    assert PINNED + "second request\n" in prompts(agent)[1]
    assert "first request" not in prompts(agent)[1]


def test_clarification_answer_does_not_replace_the_pinned_request():
    agent = make_agent([ask("which city?"), finish()], pin_user_request=True)
    run(agent, AgentContext(agent_id="boss"), "user", "ship it", replies=["Delhi"])
    assert PINNED + "ship it\n" in prompts(agent)[1]
    assert "ROLE : user CONTENT : Delhi\n" in prompts(agent)[1]


def test_worker_message_does_not_replace_the_pinned_request():
    agent = make_agent([delegate("next"), finish()], pin_user_request=True)
    ctx = delegations(agent, 1)
    assert ctx.memory_manager.pinned_request == "ship it to Delhi"


def test_pinned_request_survives_save_and_load(tmp_path):
    path = tmp_path / "history.json"
    saved = MemoryManager(pin_user_request=True)
    saved.start_user_request("ship it to Delhi")
    saved.append_msg("worker", "result 1")
    saved.save_history(path)

    resumed = MemoryManager(pin_user_request=True)
    resumed.load_history(path)
    assert resumed.pinned_request == "ship it to Delhi"
    assert resumed.get_messages() == saved.get_messages()

    # an agent that no longer pins still sees it, as an ordinary message
    unpinned = MemoryManager()
    unpinned.load_history(path)
    assert unpinned.conversation_history == [
        {"role": "user", "content": "ship it to Delhi"}, {"role": "worker", "content": "result 1"}]


def test_history_saved_without_pinning_loads_into_a_pinning_agent(tmp_path):
    path = tmp_path / "history.json"
    saved = MemoryManager()
    saved.append_msg("user", "old request")
    saved.save_history(path)
    resumed = MemoryManager(pin_user_request=True)
    resumed.load_history(path)
    assert resumed.pinned_request is None
    assert resumed.conversation_history == [{"role": "user", "content": "old request"}]


# --- history size -----------------------------------------------------------------

def test_max_history_moves_the_eviction_point():
    agent = make_agent([delegate("next")] * 20 + [finish()], max_history=40)
    delegations(agent, 20)
    assert "Delhi" in prompts(agent)[19]
    assert "Delhi" not in prompts(agent)[20]


def test_memory_pressure_scales_with_max_history():
    agent = make_agent([delegate("next")] * 14 + [finish()], max_history=40)
    delegations(agent, 14)
    # 70% of 40 is 28 messages; the history holds 2n + 1 when the n-th result arrives
    assert [n for n, p in enumerate(prompts(agent)) if "Memory pressure" in p] == [14]


def test_max_history_leaves_the_trail_length_alone():
    agent = make_agent([finish()], max_history=40)
    ctx = delegations(agent, 0)
    assert ctx.memory_manager.max_short_term == 40
    assert ctx.memory_manager.scratchpad.max_len == 20
