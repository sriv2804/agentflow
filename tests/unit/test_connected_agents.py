"""The "Connected Agents" section of the prompt: the routes an agent can take, from its first turn."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.agent import Agent
from src.core.flow import AgentsFlow, Edge, FlowContext
from src.core.session import AgentContext

TEMPLATE = (Path(__file__).parents[2] / "src/prompts/agent_base.md").read_text(encoding="utf-8")


def make_agent(name, resolver, description="", responses=()):
    with patch("src.core.agent.LLM") as llm_cls, patch("src.core.agent.PromptReader") as reader:
        reader.read_prompt.return_value = TEMPLATE
        reader.read_execution_prompt.return_value = ""
        llm_cls.return_value.invoke = AsyncMock(side_effect=list(responses))
        return Agent(agent_name=name, model_name="m", tool_grps=[], always_on_tools=[],
                     execution_prompt_path=Path("/x.md"), resolver=resolver, description=description)


def test_routes_show_the_yield_action_and_not_only_the_agent_name():
    boss, worker = make_agent("orchestrator", "user"), make_agent("researcher", "orchestrator", "researches one tool")
    boss - "research" >> worker
    worker - "orchestrator" >> boss
    assert boss._routes_str() == ('- "research" -> researcher: researches one tool\n'
                                  '- "end" -> finish and send your answer to the user')
    # no description, so none is shown; and a worker isn't offered "end"
    assert worker._routes_str() == '- "orchestrator" -> orchestrator'


def test_default_route_is_listed():
    boss, worker = make_agent("orchestrator", "user"), make_agent("researcher", "orchestrator")
    boss >> worker
    assert '- "default" -> researcher' in boss._routes_str()


def test_agent_without_routes():
    assert make_agent("solo", "user")._routes_str() == '- "end" -> finish and send your answer to the user'
    assert make_agent("solo", "other")._routes_str() == "(none)"


def test_first_prompt_lists_every_route(tmp_path, monkeypatch):
    for store in ("SkillStore", "FactStore"):
        monkeypatch.setattr(f"src.core.agent.{store}", MagicMock())
    monkeypatch.setattr("src.core.agent.RecallStore", lambda *a, **k: MagicMock(append=AsyncMock()))
    (tmp_path / "config.yaml").write_text("storage:\n  working_dir: .agentflow\n")
    monkeypatch.chdir(tmp_path)
    done = json.dumps({"summary": "s", "action": "yield", "yield_action": "end", "yield_output": "o"})
    boss = make_agent("orchestrator", "user", responses=[done])
    writer = make_agent("writer", "orchestrator", "writes the report")
    boss - "research" >> make_agent("researcher", "orchestrator", "researches one tool")
    boss - "write" >> writer
    session = MagicMock(session_id="s1")
    session.channel.send_to_client = AsyncMock()
    flow_ctx = FlowContext(AgentsFlow(boss, [boss, writer]), "A flow.")
    asyncio.run(boss.execute(session, AgentContext("orchestrator"), flow_ctx, Edge("user", "orchestrator", "hi")))

    prompt = boss.llm.invoke.call_args.args[0]
    assert ('## Connected Agents\n- "research" -> researcher: researches one tool\n'
            '- "write" -> writer: writes the report\n- "end" -> ') in prompt
    assert "bound method" not in prompt


@pytest.mark.parametrize("flow_name", ["multi_step_delegation", "competitive_analysis"])
def test_example_flows_describe_every_agent(flow_name):
    from src.flows.registry import get_flow
    flow, _ = get_flow(flow_name)
    for agent in flow.get_agents_list():
        assert agent.description, agent.agent_name
