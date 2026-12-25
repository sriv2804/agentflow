from pathlib import Path
from typing import Tuple

from src.core.agent import Agent
from src.core.flow import AgentsFlow, FlowContext
from src.flows.registry import register_flow
from src.tools.load_tool_group import load_tool_group
from src.tools.mcp_group import mcp_tool_group

PROMPTS_DIR = Path(__file__).parent / "prompts"


def build_host_diagnosis_flow() -> Tuple[AgentsFlow, FlowContext]:
    diagnostician = Agent(
        agent_name="diagnostician",
        tool_grps=[mcp_tool_group("osmetrics")],
        always_on_tools=[load_tool_group],
        execution_prompt_path=PROMPTS_DIR / "diagnostician.md",
        resolver="user",
    )
    flow = AgentsFlow(start_agent=diagnostician, list_of_agents=[diagnostician])
    flow_ctx = FlowContext(
        flow=flow,
        flow_description="Host diagnosis flow: a single agent answers questions about a host's performance "
                         "from the metrics served by the osmetrics MCP server.",
    )
    return flow, flow_ctx


register_flow("host_diagnosis", build_host_diagnosis_flow)
