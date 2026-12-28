from __future__ import annotations
from typing import Any, Dict, Optional, List, TYPE_CHECKING
from dataclasses import dataclass
from pathlib import Path
import asyncio
import inspect
import json
import logging
import os
import re
import time
import yaml

from src.core.capability import Capability, CapContext, StepInfo
from src.core.memory import MemoryManager, DEFAULT_TRAIL_LEN
from src.tools.common import Tool, ToolCall, ToolManager, ToolContext, ToolGroup
from src.utils.llm import LLM, llm_settings
from src.utils.prompt import PromptReader
from src.core.flow import Edge, FlowContext
from src.core.skill_store import SkillStore
from src.core.recall_store import RecallStore
from src.core.fact_store import FactStore
from src.core.storage import get_working_memory_path, get_conversation_history_path
from src.core.trace import tracer_of, safe_emit
from src.runtime.channel import ChannelClosed

if TYPE_CHECKING:
    from src.core.session import SessionContext, AgentContext

logger = logging.getLogger("agentflow.agent")

@dataclass
class RuntimeState:
    should_yield: bool = False
    yield_action: str | None = None        # which edge to take on yield
    yield_output: Any = None               # data to pass to next agent

    pending_tool_call: bool = False
    tool_call: ToolCall | None = None      # populated by LLM response

    needs_clarification: bool = False
    clarification: str | None = None  # query
    
    irrecoverable_error: bool = False
    error_ctx: str | None = None


class _ConditionalTransition:
    def __init__(
        self,
        src: "Agent",
        action: str
    ):
        self.src = src
        self.action = action
    def __rshift__(self, other) -> "Agent":
       return self.src.next(other, self.action)
        
class Agent:
    def __init__(
        self,
        agent_name: str,
        tool_grps : List[ToolGroup],
        always_on_tools : List[Tool],
        execution_prompt_path : Path,
        resolver : str,
        model_name : Optional[str] = None,
        model_backend : Optional[str] = None,
        reset_trail_on_handoff : bool = True,
        trail_keep : Optional[int] = None,
        pin_user_request : bool = False,
        max_history : Optional[int] = None,
        description : str = "",
        capabilities : Optional[List[Capability]] = None
    ):
        self.agent_name = agent_name
        self.description = description   # one line, shown to the agents that can hand off to this one
        for option, value in (("trail_keep", trail_keep), ("max_history", max_history)):
            if value is not None and value < 1:
                raise ValueError(f"Agent '{agent_name}': {option} must be at least 1, got {value}")
        #context options, mainly for orchestrators: a worker starts each task afresh, but an
        #orchestrator is called again after every handoff and needs what it did before
        self.reset_trail_on_handoff = reset_trail_on_handoff
        self.trail_keep = trail_keep            # reasoning trail entries kept; None -> DEFAULT_TRAIL_LEN
        self.pin_user_request = pin_user_request  # never evict the user's current request
        self.max_history = max_history          # history messages kept; None -> MemoryManager's default

        with open("config.yaml") as f:
            config = yaml.safe_load(f)

        #config.yaml `llm` is the default for every agent; args passed here override it
        #so a flow can still mix models per agent
        llm_cfg = llm_settings(config)  # AGENTFLOW_MODEL_* env vars override config.yaml
        model_name = model_name or llm_cfg.get("model_name")
        if not model_name:
            raise ValueError(
                f"Agent '{agent_name}' has no model: set llm.model_name in config.yaml or pass model_name"
            )
        cfg_backend = llm_cfg.get("backend", "openai")
        backend = model_backend or cfg_backend
        #endpoint settings belong to the configured backend; an agent overriding
        #the backend falls back to that backend's own defaults
        same_backend = backend == cfg_backend
        self.llm = LLM(
            model_name = model_name,
            backend = backend,
            base_url = llm_cfg.get("base_url") if same_backend else None,
            api_key_env = llm_cfg.get("api_key_env") if same_backend else None,
        )
        self.tool_grps = tool_grps
        self.capabilities: Dict[str, Capability] = {}
        for cap in capabilities or []:
            if not cap.name or cap.name in self.capabilities:
                raise ValueError(f"Agent '{agent_name}': capability name '{cap.name}' is empty or used twice")
            self.capabilities[cap.name] = cap
        self._cap_ctxs: Dict[str, CapContext] = {}   # set by _bind_capabilities()
        self.always_on_tools = self._with_capability_tools(always_on_tools)
        self.prompt_template = PromptReader.read_prompt()
        self.execution_prompt = PromptReader.read_execution_prompt(execution_prompt_path)
        self.resolver = resolver
        self.successors: Dict[str | "Agent"] = {}

        storage_cfg = config.get("storage", {})
        self.working_dir = storage_cfg.get("working_dir", ".agentflow")
        self.tool_manager = ToolManager(tool_grps, self.always_on_tools)

        #storage is scoped to the runtime session id, which is only known once
        #execute() runs (flow builders don't receive it) -> bound in _bind_storage()
        self.session_id: Optional[str] = None
        self.skill_store: Optional[SkillStore] = None
        self.recall_store: Optional[RecallStore] = None
        self.fact_store: Optional[FactStore] = None
        self._persisted_working_memory = ""

    def _bind_storage(self, session_id: str) -> None:
        if self.session_id == session_id:
            return
        if self.session_id is not None:
            raise RuntimeError(
                f"Agent '{self.agent_name}' is already bound to session '{self.session_id}'"
            )
        self.session_id = session_id
        self.skill_store = SkillStore(self.agent_name, self.working_dir, session_id)
        self.recall_store = RecallStore(self.agent_name, self.working_dir, session_id)
        self.fact_store = FactStore(self.agent_name, self.working_dir, session_id)

        wm_path = get_working_memory_path(self.working_dir, session_id, self.agent_name)
        if wm_path.exists():
            with open(wm_path, "r") as f:
                self._persisted_working_memory = json.load(f).get("working_memory", "")

        
        
    def _with_capability_tools(self, always_on_tools: List[Tool]) -> List[Tool]:
        cap_tools = [t for cap in self.capabilities.values() for t in cap.tools()]
        taken = {t.name for t in always_on_tools} | {t.name for grp in self.tool_grps for t in grp.tools}
        for t in cap_tools:
            if t.name in taken:
                raise ValueError(f"Agent '{self.agent_name}': capability tool '{t.name}' clashes with another tool")
            taken.add(t.name)
        return [*always_on_tools, *cap_tools]

    async def _call_hook(self, cap: Capability, hook: str, *args) -> Any:
        """Run one capability hook. A failure is reported and returns None; ChannelClosed propagates."""
        cap_ctx = self._cap_ctxs[cap.name]
        try:
            result = getattr(cap, hook)(cap_ctx, *args)
            return await result if inspect.isawaitable(result) else result
        except ChannelClosed:
            raise
        except Exception as e:
            logger.exception("agent %s: capability %s failed in %s", self.agent_name, cap.name, hook)
            safe_emit(cap_ctx.tracer, "capability_error", agent=self.agent_name, capability=cap.name,
                      hook=hook, error=f"{type(e).__name__}: {e}")
            return None

    async def _bind_capabilities(self, session_context: SessionContext, agent_context: AgentContext) -> None:
        for cap in self.capabilities.values():
            if cap.name in self._cap_ctxs:
                continue
            self._cap_ctxs[cap.name] = CapContext(
                capability=cap.name,
                agent_name=self.agent_name,
                session_id=session_context.session_id,
                storage_session_id=self.session_id,
                working_dir=self.working_dir,
                memory_manager=agent_context.memory_manager,
                channel=session_context.channel,
                tracer=tracer_of(session_context),
                agent_context=agent_context,
            )
            await self._call_hook(cap, "bind")

    async def _render_capabilities(self) -> str:
        """Each capability's section in its own tag, stable ones first; "" when there are none."""
        sections = ""
        for cap in sorted(self.capabilities.values(), key=lambda c: not c.stable):
            text = await self._call_hook(cap, "render")
            if text:
                sections += f"\n<{cap.name}>\n{text}\n</{cap.name}>\n"
        return sections

    async def _after_step(self, step: StepInfo, scratchpad) -> None:
        for cap in self.capabilities.values():
            for line in await self._call_hook(cap, "after_step", step) or []:
                scratchpad.append_trail(line)

    def _handle_memory_pressure(self, agent_memory_manager: MemoryManager, scratchpad) -> None:
        if agent_memory_manager.should_trigger_memory_pressure():
            agent_memory_manager.mark_pressure_triggered()
            scratchpad.append_trail(
                "[SYSTEM] Memory pressure: conversation history is nearing capacity. "
                "Before continuing, use long_term_memory tools to: "
                "1) save important facts via fact_write "
                "2) update your working_memory via working_memory_update. "
                "Eviction will happen automatically after this window."
            )
        if agent_memory_manager.should_evict():
            agent_memory_manager.evict_oldest()
            agent_memory_manager.reset_memory_pressure()

    def next(self, dest_agent: "Agent", action: str = "default") -> "Agent":
        self.successors[action] = dest_agent
        return dest_agent
        
    def __rshift__(self, other) -> "Agent":
        return self.next(other)
    
    def __sub__(self, action: str) -> _ConditionalTransition:
        if not isinstance(action, str):
            raise TypeError("Action must be a string")
        return _ConditionalTransition(src=self, action=action)
        
    async def execute(
        self,
        session_context : SessionContext,
        agent_context : AgentContext,
        flow_context : FlowContext,
        input_edge : Edge
    )-> Edge:
        callee_agent, call_to, input_data = input_edge.callee, input_edge.call_to, input_edge.data
        self._bind_storage(session_context.session_id)
        agent_memory_manager = agent_context.memory_manager
        if agent_memory_manager is None:
            history_path = get_conversation_history_path(
                self.working_dir, self.session_id, self.agent_name
            )
            agent_memory_manager = MemoryManager(
                **({} if self.max_history is None else {"max_short_term": self.max_history}),
                working_memory=self._persisted_working_memory,
                history_path=history_path,
                #set apart from max_history, which would otherwise size the trail as well
                trail_len=DEFAULT_TRAIL_LEN if self.trail_keep is None else self.trail_keep,
                pin_user_request=self.pin_user_request
            )
            #resumed sessions pick up where they left off
            agent_memory_manager.load_history(history_path)
            agent_context.memory_manager = agent_memory_manager
        await self._bind_capabilities(session_context, agent_context)
        scratchpad = agent_memory_manager.scratchpad
        if callee_agent == "user":
            agent_memory_manager.start_user_request(input_data)
        else:
            agent_memory_manager.append_msg(role=callee_agent, content=input_data)
        self._handle_memory_pressure(agent_memory_manager, scratchpad)
        await self._recall(session_context, agent_context, role=callee_agent, content=input_data)
        tool_manager = self.tool_manager
        tool_manager.set_toolctx(
            self.skill_store,
            agent_memory_manager.scratchpad,
            self.tool_manager,
            recall_store=self.recall_store,
            fact_store=self.fact_store,
            session_id=session_context.session_id,
            memory_manager=agent_memory_manager,
            agent_name=self.agent_name,
            working_dir=self.working_dir,
            storage_session_id=self.session_id,
            mcp=getattr(session_context, "mcp", None),
            capabilities=self.capabilities,
            channel=session_context.channel
        )
        runtime_state = RuntimeState()
        channel = session_context.channel
        tracer = tracer_of(session_context)
        parse_errors = []
        while not runtime_state.should_yield and not runtime_state.irrecoverable_error:
            if runtime_state.pending_tool_call:
                tool_call = runtime_state.tool_call
                #need to put this under an try/except and feedback to agent
                await channel.send_to_client({
                    "message_type": "info",
                    "agent": self.agent_name,
                    "content": f"invoking tool : {tool_call.tool_name}"
                })
                tool_started = time.monotonic()
                result =  await tool_manager.execute_tool(tool_call)
                safe_emit(tracer, "tool_call", agent=self.agent_name, tool=tool_call.tool_name,
                          args=tool_call.args, output=tool_call.output,
                          error=str(tool_call.exception) if tool_call.exception else None,
                          latency_s=round(time.monotonic() - tool_started, 4))
                runtime_state.pending_tool_call = False
                tool_step = StepInfo(action="tool_call", iteration=agent_context.iteration,
                                     tool_name=tool_call.tool_name, tool_args=tool_call.args, tool_ran=True)
                if tool_call.exception:
                    scratchpad.append_trail(
                    f"[FAILED TOOL CALL] {tool_call.tool_name}({tool_call.args}) -> EXCEPTION : {tool_call.exception}"
                    )
                    #setting this so that the LLM can decide whether this as a 
                    #recoverable error or not
                    await self._after_step(tool_step, scratchpad)
                    continue
                scratchpad.append_trail(
                    f"[TOOL CALL] {tool_call.tool_name}({tool_call.args}) -> {result}"
                )
                await self._after_step(tool_step, scratchpad)
            elif runtime_state.needs_clarification:
                query = runtime_state.clarification
                agent_memory_manager.append_msg(role=self.agent_name, content=f"[to {self.resolver}] {query}")
                safe_emit(tracer, "clarification", agent=self.agent_name, to=self.resolver, query=query)
                if self.resolver == "user":
                        await channel.send_to_client(
                            {
                                "message_type": 'response',
                                "agent": self.agent_name,
                                'content': query
                            }
                        )
                        # the session may sit here for a long time: persist before pausing
                        await self._save_history(agent_memory_manager)
                        response_from_client = await channel.receive_from_client()
                        safe_emit(tracer, "user_message", agent=self.agent_name,
                                  content=response_from_client, initial=False)
                        agent_memory_manager.append_msg(role='user', content=response_from_client)
                        await self._save_history(agent_memory_manager)
                        await self._recall(session_context, agent_context, role="user", content=response_from_client)
                        self._handle_memory_pressure(agent_memory_manager, scratchpad)
                        runtime_state.needs_clarification = False
                else:
                    await self._save_history(agent_memory_manager)
                    return Edge(
                        callee=self.agent_name,
                        call_to = self.resolver,
                        data = query
                    )
            else:
                capability_sections = await self._render_capabilities()
                # print(f"--- SCRATCHPAD AT THIS STEP ---\n{scratchpad.get_scratchpad_str()}\n---")
                prompt_for_llm = self.prompt_template.format(
                    agent_name=self.agent_name,
                    flow_description=flow_context.flow_description,
                    connected_agents_context=self._routes_str(),
                    execution_prompt=self.execution_prompt,
                    always_on_tools=tool_manager.get_always_on_tools(),
                    tool_group_summary=tool_manager.get_group_summary(),
                    max_loaded_groups=scratchpad.max_tool_grps,
                    capability_sections=capability_sections,
                    summary=agent_memory_manager.summary,
                    conversation_history=agent_memory_manager.get_messages(),
                    scratchpad=scratchpad.get_scratchpad_str(),
                    tool_call_history=tool_manager.get_tool_call_history(),
                    recent_errors="\n".join(parse_errors) if parse_errors else "None",
                    working_memory=agent_memory_manager.working_memory or "(empty)"
                )
                # ---- LOGGING LLM PROMPT -----
                log_dir = Path(os.environ.get("AGENTFLOW_LOG_DIR") or "logs")
                log_dir.mkdir(parents=True, exist_ok=True)
                call_count = getattr(self, '_prompt_log_count', 0) + 1
                self._prompt_log_count = call_count
                log_file = log_dir / f"{self.agent_name}_prompt_{call_count}.txt"
                with open(log_file, "w") as f:
                    f.write(prompt_for_llm)
                # ---- END LOGGING ----
                
                llm_started = time.monotonic()
                try:
                    response_from_llm = await self.llm.invoke(prompt_for_llm)
                except Exception as e:
                    self._emit_llm_call(tracer, llm_started, parse_ok=False, error=f"{type(e).__name__}: {e}")
                    raise
                try:
                    parsed_llm_output = self.parse_llm_output(response_from_llm, tool_manager)
                except Exception as e:
                    self._emit_llm_call(tracer, llm_started, parse_ok=False, error=str(e))
                    #feed the error to the llm and prompt it again
                    parse_errors.append(str(e))
                    if len(parse_errors) > 3:
                        runtime_state.irrecoverable_error = True
                        runtime_state.error_ctx = f"Failed to parse LLM output after 3 attempts. Last error: {parse_errors[-1]}"
                    else:
                        #even the error should be added to the scratchpad only
                        error_msg =(
                            f"Your previous response could not be parsed. Error: {parse_errors[-1]}\n"
                            f"Your response was: {response_from_llm}\n"
                            f"Please respond with a valid JSON object as specified in the output format."
                        )
                        scratchpad.append_trail(error_msg)         
                    continue
                #we also need to properly format the LLM o/p and display the relevant parts to user
                runtime_state = RuntimeState(
                    **parsed_llm_output['runtime_state']
                )
                summary = parsed_llm_output.get("summary", "")
                self._emit_llm_call(tracer, llm_started, parse_ok=True, summary=summary,
                                    action=self._action_of(runtime_state))
                await self._recall(session_context, agent_context, role="agent", content=response_from_llm)
                scratchpad.append_trail(f"[THOUGHT] {summary}")
                await channel.send_to_client({
                    "message_type": "info",
                    "agent": self.agent_name,
                    "content": summary
                })
                agent_context.iteration += 1
                chosen_tool = runtime_state.tool_call
                await self._after_step(StepInfo(
                    action=self._action_of(runtime_state),
                    iteration=agent_context.iteration,
                    tool_name=chosen_tool.tool_name if chosen_tool else None,
                    tool_args=chosen_tool.args if chosen_tool else None,
                    yield_action=runtime_state.yield_action,
                    yield_output=runtime_state.yield_output
                ), scratchpad)
        if runtime_state.irrecoverable_error:
            # this path still sends a normal "done": the trace is how a client tells it from success
            safe_emit(tracer, "error", agent=self.agent_name, error=runtime_state.error_ctx)
            await self._save_history(agent_memory_manager)
            await channel.send_to_client({
                "message_type":  "done",
                "agent": self.agent_name,
                "content": f"Hit an internal error : {runtime_state.error_ctx}"
                }
            )
            return Edge(
                callee=self.agent_name,
                call_to = None,
                data = runtime_state.error_ctx
            )
        #record our own handoff so the conversation history holds both sides
        yield_target = (
            "user" if runtime_state.yield_action == "end"
            else self.successors[runtime_state.yield_action].agent_name
        )
        agent_memory_manager.append_msg(
            role=self.agent_name,
            content=f"[to {yield_target}] {runtime_state.yield_output}"
        )
        edge = Edge(
            callee = self.agent_name,
            call_to = runtime_state.yield_action,
            data = runtime_state.yield_output
        )
        for cap in self.capabilities.values():
            await self._call_hook(cap, "on_handoff", edge)
        if self.reset_trail_on_handoff:
            scratchpad.reset_trail()
        agent_memory_manager.update_summary()
        await self._save_history(agent_memory_manager)
        if runtime_state.yield_action == "end":
            safe_emit(tracer, "final", agent=self.agent_name, output=runtime_state.yield_output)
            await channel.send_to_client({
                "message_type": "done",
                "agent": self.agent_name,
                "content": runtime_state.yield_output
            })
        return edge
    
    def _emit_llm_call(self, tracer, started: float, parse_ok: bool, summary: str = None,
                       action: str = None, error: str = None) -> None:
        usage = getattr(self.llm, "last_usage", None)
        usage = usage if isinstance(usage, dict) else {}
        retries = getattr(self.llm, "last_retries", None)
        safe_emit(tracer, "llm_call", agent=self.agent_name,
                  latency_s=round(time.monotonic() - started, 4),
                  tokens_in=usage.get("tokens_in"), tokens_out=usage.get("tokens_out"),
                  retries=retries if isinstance(retries, int) else None,
                  parse_ok=parse_ok, action=action, summary=summary, error=error)

    @staticmethod
    def _action_of(state: RuntimeState) -> str:
        if state.pending_tool_call:
            return "tool_call"
        if state.needs_clarification:
            return "clarification"
        if state.should_yield:
            return "yield"
        return "error"

    async def _save_history(self, memory_manager: MemoryManager) -> None:
        """Persist this agent's conversation history (per turn, not only at session end)."""
        if memory_manager.history_path:
            await asyncio.to_thread(memory_manager.save_history, memory_manager.history_path)

    async def _recall(self, session_context: SessionContext, agent_context: AgentContext,
                      role: str, content: Any) -> None:
        await self.recall_store.append(
            session_id=session_context.session_id,
            turn_id=agent_context.recall_turn,
            role=role,
            content=content
        )
        agent_context.recall_turn += 1

    def parse_llm_output(self, llm_response: str, tool_manager: ToolManager) -> dict:
        """
        Parses the LLM's JSON response into a RuntimeState-compatible dict.
        Raises ValueError on invalid format — caller wraps in try/except.
        """
        # strip markdown code fences if present — gpt-4o and other models sometimes wrap JSON
        cleaned = llm_response.strip()
        match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', cleaned)
        if match:
            cleaned = match.group(1).strip()

        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as e:
            raise ValueError(f"LLM response is not valid JSON: {e}\nResponse was: {llm_response}")
        
        action = parsed.get("action")
        if not action:
            raise ValueError(f"Missing 'action' field in LLM response: {parsed}")
        
        summary = parsed.get("summary", "")
        
        # base state — all flags off
        base = {
            "should_yield": False,
            "yield_action": None,
            "yield_output": None,
            "pending_tool_call": False,
            "tool_call": None,
            "needs_clarification": False,
            "clarification": None,
            "irrecoverable_error": False,
            "error_ctx": None
        }
        
        if action == "tool_call":
            tool_name = parsed.get("tool_name")
            args = parsed.get("args", {})
            if not tool_name:
                raise ValueError("action is 'tool_call' but 'tool_name' is missing")
            if tool_name not in tool_manager.tool_dict:
                raise ValueError(f"Unknown tool '{tool_name}'. Available: {list(tool_manager.tool_dict.keys())}")
            return {"summary": summary, "runtime_state": {
                **base,
                "pending_tool_call": True,
                "tool_call": ToolCall(tool_name=tool_name, args=args)
            }}
        
        elif action == "clarification":
            query = parsed.get("query")
            if not query:
                raise ValueError("action is 'clarification' but 'query' is missing")
            return {"summary": summary, "runtime_state": {
                **base,
                "needs_clarification": True,
                "clarification": query
            }}
        
        elif action == "yield":
            yield_action = parsed.get("yield_action")
            yield_output = parsed.get("yield_output")
            if not yield_action:
                raise ValueError("action is 'yield' but 'yield_action' is missing")
            if yield_action != "end" and yield_action not in self.successors:
                raise ValueError(f"Unknown yield_action '{yield_action}'. Valid: {list(self.successors.keys())}")
            return {"summary": summary, "runtime_state": {
                **base,
                "should_yield": True,
                "yield_action": yield_action,
                "yield_output": yield_output
            }}
        
        elif action == "error":
            error_ctx = parsed.get("error_ctx", "Unknown error")
            return {"summary": summary, "runtime_state": {
                **base,
                "irrecoverable_error": True,
                "error_ctx": error_ctx
            }}
        else:
            raise ValueError(f"Unknown action '{action}'. Must be one of: tool_call, clarification, yield, error")
        
    def _routes_str(self) -> str:
        """The agents this one can hand off to, one per line, each with the yield_action that reaches it."""
        lines = []
        for action, dest in self.successors.items():
            description = dest.get_description()
            lines.append(f'- "{action}" -> {dest.agent_name}' + (f": {description}" if description else ""))
        if self.resolver == "user":
            #not listed for the others: a worker that yields "end" stops the whole flow
            lines.append('- "end" -> finish and send your answer to the user')
        return "\n".join(lines) if lines else "(none)"

    def get_description(self) -> str:
        return self.description

        