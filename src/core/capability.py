"""
Capabilities: optional behaviour an agent is given at construction, such as planning.

A capability can add always-on tools, a section to the prompt, notes to the
reasoning trail and updates for the client. Agent.execute() calls its hooks:

    bind         once per session, before the first prompt
    render       before every LLM call
    after_step   after each parsed LLM reply, and again once a tool has run
    on_handoff   at yield, before the trail reset and the history save

A hook that raises is reported as a `capability_error` trace event and the run goes
on, except for ChannelClosed (nobody is listening any more), which propagates.

A capability only ever sends `capability_update` messages, through notify(). It must
never send a "response": that hands the turn to the client.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from src.core.trace import safe_emit

if TYPE_CHECKING:
    from src.core.flow import Edge
    from src.core.memory import MemoryManager
    from src.core.session import AgentContext
    from src.core.trace import Tracer
    from src.runtime.channel import AsyncChannel
    from src.tools.common import Tool


@dataclass
class CapContext:
    """What one capability of one agent sees of the running session."""
    capability: str
    agent_name: str
    session_id: str
    storage_session_id: str
    working_dir: str
    memory_manager: MemoryManager
    channel: AsyncChannel
    tracer: Tracer
    agent_context: AgentContext = field(repr=False)

    @property
    def state(self) -> Any:
        """This capability's slot in AgentContext.data; None until it is set."""
        return self.agent_context.data.get(self.capability)

    @state.setter
    def state(self, value: Any) -> None:
        self.agent_context.data[self.capability] = value

    @property
    def iteration(self) -> int:
        """Parsed LLM replies of this agent so far in the session, across handoffs."""
        return self.agent_context.iteration


@dataclass
class StepInfo:
    action: str                             # tool_call | clarification | yield | error
    iteration: int
    tool_name: Optional[str] = None
    tool_args: Optional[Dict[str, Any]] = None
    tool_ran: bool = False                  # tool_call only: False when chosen, True once it has run
    yield_action: Optional[str] = None      # yield only: the route taken and what is handed over
    yield_output: Any = None


class Capability:
    name: str = ""                 # unique per agent, e.g. "planning"
    stable: bool = False           # True: the section rarely changes, so it goes before those that do

    def tools(self) -> List[Tool]:
        return []

    async def bind(self, cap_ctx: CapContext) -> None:
        """Once per session: load or create state."""

    def render(self, cap_ctx: CapContext) -> str:
        """Every iteration. Pure: state in, text out, no I/O."""
        return ""

    async def after_step(self, cap_ctx: CapContext, step: StepInfo) -> List[str]:
        """After each LLM step and each tool call. Returns [SYSTEM] lines for the trail."""
        return []

    async def on_handoff(self, cap_ctx: CapContext, edge: Edge) -> None:
        """Once at yield, before history is saved."""

    async def notify(self, cap_ctx: CapContext, event: str, data: dict) -> None:
        """Tell the client, and the trace under the same event name."""
        safe_emit(cap_ctx.tracer, event, agent=cap_ctx.agent_name, capability=self.name, data=data)
        await cap_ctx.channel.send_to_client({
            "message_type": "capability_update",
            "capability": self.name,
            "agent": cap_ctx.agent_name,
            "event": event,
            "data": data,
        })
