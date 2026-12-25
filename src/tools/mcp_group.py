"""An MCP server as a tool group: its tools are fetched when the agent loads the group."""
import json
from typing import Any, Dict

from src.core.mcp_session import McpServerConfig, McpToolError, mcp_server_config
from src.tools.common import Tool, ToolContext, ToolGroup

# about the size of web_fetch's 3000-word cap; counted in characters because JSON has few spaces
MAX_OBSERVATION_CHARS = 20_000


def mcp_tool_group(server_name: str) -> "McpToolGroup":
    """The tool group for `mcp_servers.<server_name>` in config.yaml. Does not contact the server."""
    return McpToolGroup(mcp_server_config(server_name))


class McpToolGroup(ToolGroup):
    def __init__(self, cfg: McpServerConfig):
        super().__init__(
            name=cfg.name,
            description=cfg.description or f"Tools of the '{cfg.name}' MCP server",
            tools=[],
            instructions="",
        )
        self.cfg = cfg

    def summary_tools(self) -> str:
        return "(tools are listed once the group is loaded)"

    async def load(self, _ctx: ToolContext) -> None:
        tools, instructions = await _connections(_ctx).list_tools(self.cfg)
        self.tools = [McpTool(self.cfg, t) for t in tools]
        self.instructions = instructions + "\n"
        self.schema = None  # rendered again from the fresh list


class McpTool(Tool):
    """Forwards the agent's args to `tools/call`. The server validates them, not agentflow."""

    def __init__(self, cfg: McpServerConfig, spec: Any):
        self.cfg = cfg
        self.remote_name = spec.name
        self.name = f"{cfg.name}.{spec.name}"
        self.description = " ".join((spec.description or "").split())
        self.args_schema = compact_schema(spec.input_schema or {})
        self.is_cmd = False

    async def __call__(self, /, *, _ctx: ToolContext = None, **args) -> str:
        result = await _connections(_ctx).call_tool(self.cfg, self.remote_name, args)
        text = _cap(_render(result))
        if result.is_error:
            # raised like any failing tool: the message becomes the [FAILED TOOL CALL] observation
            raise McpToolError(text or f"{self.name} failed without a message")
        return text or "(empty result)"


def _connections(_ctx: ToolContext):
    if _ctx is None or _ctx.mcp is None:
        raise McpToolError("MCP tools need a running agentflow session")
    return _ctx.mcp


def _render(result: Any) -> str:
    parts = [c.text if c.type == "text" else f"[{c.type} content omitted]" for c in result.content]
    if not parts and result.structured_content is not None:
        return json.dumps(result.structured_content)
    return "\n".join(parts)


def _cap(text: str) -> str:
    if len(text) <= MAX_OBSERVATION_CHARS:
        return text
    return (text[:MAX_OBSERVATION_CHARS]
            + f"\n\n[truncated to the first {MAX_OBSERVATION_CHARS} of {len(text)} characters; ask for less data]")


def compact_schema(schema: Dict[str, Any]) -> str:
    """JSON Schema as one ` name (type, ...) - description` line per argument, like local tools."""
    required = schema.get("required") or []
    lines = []
    for name, prop in (schema.get("properties") or {}).items():
        if name in required:
            note = "required"
        elif prop.get("default") is not None:
            note = f"default {json.dumps(prop['default'])}"
        else:
            note = "optional"
        line = f" {name} ({_type(prop, schema)}, {note})"
        if prop.get("description"):
            line += f" - {' '.join(prop['description'].split())}"
        lines.append(line)
    return "\n".join(lines) if lines else "(no arguments)"


def _type(prop: Dict[str, Any], root: Dict[str, Any]) -> str:
    if "$ref" in prop:
        prop = (root.get("$defs") or {}).get(prop["$ref"].rsplit("/", 1)[-1], {})
    if "enum" in prop:
        return "one of " + "|".join(str(v) for v in prop["enum"])
    if "anyOf" in prop:
        options = [_type(p, root) for p in prop["anyOf"] if p.get("type") != "null"]
        return " or ".join(dict.fromkeys(options)) or "any"
    if prop.get("type") == "array":
        return f"list of {_type(prop.get('items') or {}, root)}"
    kind = prop.get("type", "any")
    return "|".join(kind) if isinstance(kind, list) else kind
