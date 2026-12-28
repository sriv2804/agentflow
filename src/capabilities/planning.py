"""
PlanningCapability: an explicit plan for an agent that splits work across others.

The LLM writes the plan and says when a step is done or failed, through its
tools. The code only moves the next step to in_progress, saves the plan and warns
when nothing advances. The plan is shown in every prompt, so it outlives history
eviction and trail resets.

How to plan is told by a strategy, a text file shown under the plan: "adaptive"
(the default: plan what you can see, add the rest later), "upfront" (the whole plan
at once), or a file of your own. It only guides the LLM; the tools' checks stay.

The plan is saved as plan.json in the session's storage folder, so one agent per
session can plan. A plan whose request was answered is not loaded again.
"""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Union

from src.core.agent import Agent
from src.core.capability import Capability, CapContext, StepInfo
from src.core.storage import get_session_dir
from src.tools.common import Tool, tool

MAX_STEPS = 8
STALL_AFTER = 10   # replies of the agent (handoffs, tool calls, questions) without a plan update
STALL_LINE = ("[SYSTEM] Possible stall: no plan update in the last {n} steps. If work is progressing, carry on; "
              "otherwise update or revise the plan.")
REPEAT_LINE = ("[SYSTEM] Possible stall: you already sent this same request to {to}. If that was intended, carry on; "
               "otherwise use the earlier result or revise the plan.")

STRATEGY_DIR = Path(__file__).parent.parent / "prompts" / "plan_strategies"
DEFAULT_STRATEGY = "adaptive"


def load_strategy(strategy: Union[str, Path]) -> str:
    """The text of a built-in strategy, given its name, or of your own, given a Path."""
    if isinstance(strategy, Path):
        path = strategy
        if not path.is_file():
            raise FileNotFoundError(f"Plan strategy file not found at: {path}")
    else:
        path = STRATEGY_DIR / f"{strategy}.md"
        built_in = sorted(p.stem for p in STRATEGY_DIR.glob("*.md"))
        if strategy not in built_in:
            raise ValueError(f"Unknown plan strategy '{strategy}'. Built in: {built_in}; pass a Path for your own")
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"Plan strategy file is empty: {path}")
    return text


@dataclass
class PlanStep:
    id: int
    desc: str
    owner: Optional[str]
    status: Literal["pending", "in_progress", "done", "failed"] = "pending"
    result: Optional[str] = None      # one line: what the step found, or why it failed
    note: str = ""


@dataclass
class PlanState:
    goal: str = ""
    steps: List[PlanStep] = field(default_factory=list)
    assumptions: List[str] = field(default_factory=list)
    revision: int = 0
    more_to_come: bool = False        # the LLM left out steps it can't know yet
    # harness only, never shown to the LLM as such
    last_status_change_iteration: int = 0
    handoffs: List[Dict[str, Any]] = field(default_factory=list)   # {step_id, to, iteration, task}
    stalled: bool = False             # the current stall was already reported
    answered: bool = False            # the agent yielded "end": this plan's request is over

    @property
    def current(self) -> Optional[PlanStep]:
        return next((s for s in self.steps if s.status == "in_progress"), None)

    @property
    def done(self) -> int:
        return sum(s.status == "done" for s in self.steps)

    def start_next(self) -> None:
        if self.current is None:
            step = next((s for s in self.steps if s.status == "pending"), None)
            if step:
                step.status = "in_progress"

    def public(self) -> Dict[str, Any]:
        """What clients see."""
        return {
            "goal": self.goal, "revision": self.revision, "done": self.done, "total": len(self.steps),
            "more_to_come": self.more_to_come,
            "current": self.current.id if self.current else None,
            "steps": [asdict(s) for s in self.steps],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> PlanState:
        return cls(**{**data, "steps": [PlanStep(**s) for s in data["steps"]]})


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def _flag(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"more_to_come must be true or false, got {value!r}")
    return value


def _parse_steps(steps: Any, first_id: int) -> List[PlanStep]:
    if not isinstance(steps, list) or not steps:
        raise ValueError("steps must be a non-empty list")
    if len(steps) > MAX_STEPS:
        raise ValueError(f"a plan has at most {MAX_STEPS} steps, got {len(steps)}: merge some into milestones")
    parsed = []
    for i, step in enumerate(steps):
        if isinstance(step, str):
            step = {"desc": step}
        desc = _one_line(step.get("desc")) if isinstance(step, dict) else ""
        if not desc:
            raise ValueError(f'step {i + 1} must be {{"desc": "<what>", "owner": "<agent name>"}}, got {step!r}')
        parsed.append(PlanStep(id=first_id + i, desc=desc, owner=_one_line(step.get("owner")) or None))
    return parsed


class PlanningCapability(Capability):
    name = "planning"

    def __init__(self, stall_after: int = STALL_AFTER, strategy: Union[str, Path] = DEFAULT_STRATEGY):
        self.rules = load_strategy(strategy)
        self.stall_after = stall_after
        self._ctx: Optional[CapContext] = None   # set by bind(); the tools below run on it

    # ---------- hooks ----------

    async def bind(self, cap_ctx: CapContext) -> None:
        self._ctx = cap_ctx
        cap_ctx.state = PlanState()
        path = self._path(cap_ctx)
        if not path.exists():
            return
        saved = PlanState.from_dict(json.loads(await asyncio.to_thread(path.read_text)))
        if not saved.answered:
            #iterations start again at 0 in a resumed session
            saved.last_status_change_iteration = cap_ctx.iteration
            cap_ctx.state = saved

    def render(self, cap_ctx: CapContext) -> str:
        plan: PlanState = cap_ctx.state
        if not plan.steps:
            return f"No plan yet.\n{self.rules}"
        lines = [f"Goal: {plan.goal}", f"Plan (revision {plan.revision}):"]
        lines += [f"  {_step_line(asdict(s))}" for s in plan.steps]
        if plan.assumptions:
            lines.append(f"Assumptions: {'; '.join(plan.assumptions)}")
        ago = cap_ctx.iteration - plan.last_status_change_iteration
        progress = f"{plan.done} of {len(plan.steps)} done" + (", more steps to come" if plan.more_to_come else "")
        lines.append(f"Progress: {progress}; last change {ago} step{'' if ago == 1 else 's'} ago")
        if plan.more_to_come and plan.done == len(plan.steps):
            lines.append("Every step so far is done: add the next ones with plan_add_steps, "
                         "or answer the user if nothing is left to do.")
        return "\n".join([*lines, self.rules])

    async def after_step(self, cap_ctx: CapContext, step: StepInfo) -> List[str]:
        plan: PlanState = cap_ctx.state
        unfinished = plan.more_to_come or plan.done < len(plan.steps)
        if not plan.steps or plan.stalled or not unfinished:
            return []
        if step.action == "yield" and step.yield_action == "end":
            return []
        idle = step.iteration - plan.last_status_change_iteration >= self.stall_after
        repeated = step.action == "yield" and any(
            h["to"] == step.yield_action and h["task"] == _task_key(step.yield_output) for h in plan.handoffs)
        if not (idle or repeated):
            return []
        plan.stalled = True
        await self._save(cap_ctx)
        await self.notify(cap_ctx, "plan_stalled", plan.public())
        return [REPEAT_LINE.format(to=step.yield_action) if repeated else STALL_LINE.format(n=self.stall_after)]

    async def on_handoff(self, cap_ctx: CapContext, edge) -> None:
        plan: PlanState = cap_ctx.state
        if not plan.steps:
            return
        if edge.call_to == "end":
            plan.answered = True
        else:
            plan.handoffs.append({"step_id": plan.current.id if plan.current else None, "to": edge.call_to,
                                  "iteration": cap_ctx.iteration, "task": _task_key(edge.data)})
        await self._save(cap_ctx)

    # ---------- storage ----------

    @staticmethod
    def _path(cap_ctx: CapContext) -> Path:
        return get_session_dir(cap_ctx.working_dir, cap_ctx.storage_session_id) / "plan.json"

    async def _save(self, cap_ctx: CapContext) -> None:
        def write(path: Path, text: str) -> None:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(text)
            os.replace(tmp, path)
        await asyncio.to_thread(write, self._path(cap_ctx), json.dumps(asdict(cap_ctx.state), indent=2))

    async def _changed(self, event: str, **extra: Any) -> str:
        """After a tool changed the plan: save it, tell the client, and sum it up for the LLM."""
        plan: PlanState = self._ctx.state
        plan.last_status_change_iteration = self._ctx.iteration
        plan.stalled = False
        await self._save(self._ctx)
        await self.notify(self._ctx, event, {**plan.public(), **extra})
        now = plan.current
        return (f"Plan saved, {plan.done} of {len(plan.steps)} done. "
                + (f"Now: step {now.id}, {now.desc}" if now else "No step is in progress."))

    # ---------- tools ----------

    def tools(self) -> List[Tool]:
        cap = self

        @tool(name="plan_create", description="Create your plan, before the first handoff. Refused if a plan exists.")
        async def plan_create(goal: str, steps: list, assumptions: list = None, more_to_come: bool = False,
                              _ctx=None) -> str:
            """
            Args:
                goal: what the user wants, in one line
                steps: 1 to 8 milestones in order, each {"desc": "<what>", "owner": "<agent that does it>"}
                assumptions: optional list of things you take for granted
                more_to_come: true if you left out later steps because they depend on results you don't have yet
            """
            plan: PlanState = cap._ctx.state
            if plan.steps:
                raise ValueError("a plan already exists: use plan_revise to change it")
            if not _one_line(goal):
                raise ValueError("goal is empty")
            if assumptions is not None and not isinstance(assumptions, list):
                raise ValueError("assumptions must be a list")
            plan = PlanState(goal=_one_line(goal), steps=_parse_steps(steps, first_id=1),
                             assumptions=[_one_line(a) for a in assumptions or []], more_to_come=_flag(more_to_come))
            plan.start_next()
            cap._ctx.state = plan
            return await cap._changed("plan_created")

        @tool(name="plan_update_step", description="Mark a step of your plan done or failed.")
        async def plan_update_step(step_id: int, status: str, result: str, note: str = "", _ctx=None) -> str:
            """
            Args:
                step_id: the step's number in the plan
                status: "done" or "failed"
                result: one line with the actual findings that later steps or the final answer need, such as
                    quantities, prices and names. Write "train 09:40, 2 seats left, $36", not "trains checked".
                    If the step failed, say why
                note: optional extra detail
            """
            plan: PlanState = cap._ctx.state
            step = next((s for s in plan.steps if str(s.id) == str(step_id)), None)
            if step is None:
                raise ValueError(f"no step {step_id}; steps are {[s.id for s in plan.steps]}")
            if status not in ("done", "failed"):
                raise ValueError(f'status must be "done" or "failed", got {status!r}')
            if step.status == "done":
                raise ValueError(f"step {step.id} is already done")
            if not _one_line(result):
                raise ValueError("result is empty: say in one line what the step found or why it failed")
            step.status, step.result, step.note = status, _one_line(result), _one_line(note)
            if status == "done":
                plan.start_next()
            return await cap._changed("plan_step_updated")

        @tool(name="plan_add_steps", description="Add steps to the end of your plan, once you know what comes next.")
        async def plan_add_steps(steps: list, more_to_come: bool = False, _ctx=None) -> str:
            """
            Args:
                steps: the new milestones, in the same form as in plan_create
                more_to_come: true if still more steps will follow later
            """
            plan: PlanState = cap._ctx.state
            if not plan.steps:
                raise ValueError("there is no plan yet: use plan_create")
            failed = [s.id for s in plan.steps if s.status == "failed"]
            if failed:
                raise ValueError(f"step {failed[0]} failed: use plan_revise to replace it")
            new_steps = _parse_steps(steps, first_id=max(s.id for s in plan.steps) + 1)
            if len(plan.steps) - plan.done + len(new_steps) > MAX_STEPS:
                raise ValueError(f"a plan has at most {MAX_STEPS} unfinished steps: merge some into milestones")
            plan.more_to_come = _flag(more_to_come)
            plan.steps += new_steps
            plan.start_next()
            return await cap._changed("plan_steps_added")

        @tool(name="plan_revise", description="Replace the steps of your plan that are not done yet.")
        async def plan_revise(steps: list, reason: str, more_to_come: bool = False, _ctx=None) -> str:
            """
            Args:
                steps: the new remaining milestones, in the same form as in plan_create; done steps are kept
                reason: one line, why the plan changes
                more_to_come: true if still more steps will follow later
            """
            plan: PlanState = cap._ctx.state
            if not plan.steps:
                raise ValueError("there is no plan yet: use plan_create")
            if not _one_line(reason):
                raise ValueError("reason is empty")
            #new ids, so a number never means two different steps
            new_steps = _parse_steps(steps, first_id=max(s.id for s in plan.steps) + 1)
            plan.more_to_come = _flag(more_to_come)
            plan.steps = [s for s in plan.steps if s.status == "done"] + new_steps
            plan.revision += 1
            plan.start_next()
            return await cap._changed("plan_revised", reason=_one_line(reason))

        return [plan_create, plan_update_step, plan_add_steps, plan_revise]


def _task_key(data: Any) -> str:
    return _one_line(data).lower()


def _step_line(step: Dict[str, Any]) -> str:
    """One step of the public plan, as shown in the prompt and in the TUI."""
    line = f"{step['id']}. [{step['status']}] {step['desc']}"
    if step["owner"]:
        line += f" ({step['owner']})"
    if step["result"]:
        line += f" -> {step['result']}"
    if step["note"]:
        line += f" (note: {step['note']})"
    return line


def describe_update(event: str, plan: Dict[str, Any]) -> str:
    """A capability_update of this capability as terminal text."""
    if event in ("plan_created", "plan_steps_added", "plan_revised"):
        title = f"Plan (revision {plan['revision']})" + (f": {plan['reason']}" if plan.get("reason") else "")
        more = ["  ... more steps to come"] if plan["more_to_come"] else []
        return "\n".join([f"{title}\n  Goal: {plan['goal']}", *(f"  {_step_line(s)}" for s in plan["steps"]), *more])
    current = next((i for i, s in enumerate(plan["steps"], 1) if s["id"] == plan["current"]), None)
    where = f"[plan {current or plan['done']}/{plan['total']}]"
    if event == "plan_stalled":
        return f"{where} warning: no progress on the plan"
    if current:
        step = plan["steps"][current - 1]
        return f"{where} now: {step['desc']}" + (f" ({step['owner']})" if step["owner"] else "")
    failed = [s for s in plan["steps"] if s["status"] == "failed"]
    if failed:
        return f"{where} step failed: {failed[-1]['desc']} -> {failed[-1]['result']}"
    return f"{where} " + ("steps so far done, more to come" if plan["more_to_come"] else "all steps done")


def planner_agent(*, plan_strategy: Union[str, Path] = DEFAULT_STRATEGY, **kw) -> Agent:
    """An Agent set up to plan and to keep the context that planning needs."""
    options = {"reset_trail_on_handoff": False, "trail_keep": 10, "pin_user_request": True, **kw}
    options["capabilities"] = [*(kw.get("capabilities") or []), PlanningCapability(strategy=plan_strategy)]
    return Agent(**options)
