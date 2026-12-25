"""
Run the host_diagnosis flow once and save what happened as markdown:

    python -m examples.host_diagnosis.demo [--query "..."] [--out docs/host_diagnosis_transcript.md]
"""
import argparse
import asyncio
import json
import uuid
from pathlib import Path

import yaml
from dotenv import load_dotenv

from src.core.trace import RecordingTracer
from src.runtime.channel import AsyncChannel
from src.runtime.run_context import AgentRunContext, run_on_channel
from src.utils.llm import llm_settings

QUESTION = "Why was the host slow around 3 am?"
MAX_SHOWN = 1500  # characters of one observation shown in the transcript


async def run(query: str) -> list[dict]:
    channel, tracer = AsyncChannel(), RecordingTracer()
    channel.client_loop = channel.agent_loop = asyncio.get_running_loop()
    await channel.send_to_agent(query)
    await run_on_channel(AgentRunContext(
        session_id=str(uuid.uuid4()), channel=channel, flow_name="host_diagnosis", tracer=tracer))
    return tracer.events


def render(query: str, events: list[dict], model: str) -> str:
    out = ["# Host diagnosis: a recorded run", "",
           f"One unedited run of `examples/host_diagnosis` with `{model}`, written by "
           f"`python -m examples.host_diagnosis.demo`. Observations longer than {MAX_SHOWN} characters "
           "are shortened here; the agent saw them in full.", "",
           f"**User:** {query}", ""]
    step = 0
    for e in events:
        if e["type"] == "llm_call":
            step += 1
            out += [f"## Step {step} ({e['latency_s']:.0f}s, {e['tokens_in']} tokens in)", ""]
            out += [f"**Thought:** {e['summary']}" if e["parse_ok"] else f"**Unusable model reply:** {e['error']}", ""]
        elif e["type"] == "tool_call":
            text = str(e["error"] or e["output"])
            if len(text) > MAX_SHOWN:
                text = text[:MAX_SHOWN] + f" … ({len(text)} characters)"
            out += [f"**Action:** `{e['tool']}({json.dumps(e['args'])})`", "",
                    "**Error observation:**" if e["error"] else "**Observation:**", "", "```", text, "```", ""]
        elif e["type"] == "clarification":
            out += [f"**Question to the user:** {e['query']}", ""]
        elif e["type"] in ("final", "error"):
            out += ["## Answer" if e["type"] == "final" else "## Failed", "", str(e.get("output") or e.get("error")), ""]
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--query", default=QUESTION)
    parser.add_argument("--out", type=Path, default=Path("docs/host_diagnosis_transcript.md"))
    args = parser.parse_args()
    load_dotenv()
    model = llm_settings(yaml.safe_load(Path("config.yaml").read_text())).get("model_name")
    events = asyncio.run(run(args.query))
    args.out.write_text(render(args.query, events, model))
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
