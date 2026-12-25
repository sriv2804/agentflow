from pathlib import Path
from typing import Tuple

from examples.multi_step_delegation.tools import check_stock, get_price, quote_shipping
from src.core.agent import Agent
from src.core.flow import AgentsFlow, FlowContext
from src.flows.registry import register_flow

PROMPTS_DIR = Path(__file__).parent / "prompts"


def build_multi_step_delegation_flow() -> Tuple[AgentsFlow, FlowContext]:
    orchestrator = Agent(
        agent_name="orchestrator",
        tool_grps=[],
        always_on_tools=[],
        execution_prompt_path=PROMPTS_DIR / "orchestrator.md",
        resolver="user",
    )
    workers = [
        Agent(
            agent_name=name,
            tool_grps=[],
            always_on_tools=[worker_tool],
            execution_prompt_path=PROMPTS_DIR / f"{name}.md",
            resolver="orchestrator",
        )
        for name, worker_tool in (
            ("inventory_agent", check_stock),
            ("pricing_agent", get_price),
            ("shipping_agent", quote_shipping),
        )
    ]
    # delegate with yield_action="<worker>"; workers hand back with yield_action="orchestrator"
    for worker in workers:
        orchestrator - worker.agent_name >> worker
        worker - "orchestrator" >> orchestrator

    flow = AgentsFlow(start_agent=orchestrator, list_of_agents=[orchestrator, *workers])
    flow_ctx = FlowContext(
        flow=flow,
        flow_description="Office supplies order flow: the orchestrator splits the user's order into steps, "
                         "delegates them to inventory_agent (stock), pricing_agent (prices) and shipping_agent "
                         "(delivery cost), and combines the results into one quote.",
    )
    return flow, flow_ctx


register_flow("multi_step_delegation", build_multi_step_delegation_flow)
