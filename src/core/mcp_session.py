"""
MCP client side of agentflow: config for the servers in config.yaml and the
connections one agentflow session holds to them.

The protocol is entirely the official SDK's (mcp.Client). This module decides
when a connection is opened and closed, bounds every call with a timeout, and
turns failures into short messages an agent can act on.
"""
import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from mcp import Client, MCPError, StdioServerParameters
from mcp.client.oauth import BearerAuth
from mcp.shared.exceptions import ConnectionClosedError

logger = logging.getLogger("agentflow.mcp")

DEFAULT_TIMEOUT = 30.0


class McpToolError(Exception):
    """A failed MCP call. The message is written for the model: it becomes the observation."""


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    transport: str = "stdio"             # "stdio" or "http"
    command: tuple = ()                  # stdio: program and its arguments
    cwd: Optional[str] = None            # stdio: directory to start the server in
    url: Optional[str] = None            # http
    token_env: Optional[str] = None      # http: name of the env var holding the bearer token
    description: str = ""                # shown to the model before the group is loaded
    timeout_s: float = DEFAULT_TIMEOUT   # bound on connecting and on each call

    @classmethod
    def parse(cls, name: str, raw: Any) -> "McpServerConfig":
        where = f"mcp_servers.{name}"
        if not isinstance(raw, dict):
            raise ValueError(f"{where} must be a mapping")
        known = set(cls.__dataclass_fields__) - {"name"}
        unknown = set(raw) - known
        if unknown:
            raise ValueError(f"{where}: unknown keys {sorted(unknown)}; expected some of {sorted(known)}")
        cfg = cls(name=name, **{**raw, "command": raw.get("command") or ()})
        if cfg.transport not in ("stdio", "http"):
            raise ValueError(f"{where}.transport must be 'stdio' or 'http', got {cfg.transport!r}")
        if cfg.transport == "stdio" and (not cfg.command or not isinstance(cfg.command, (list, tuple))):
            raise ValueError(f"{where}.command must be a list, e.g. [\"python\", \"-m\", \"my_server\"]")
        if cfg.transport == "http" and not cfg.url:
            raise ValueError(f"{where}.url is required when transport is 'http'")
        return cfg


def mcp_server_config(name: str, config_path: str = "config.yaml") -> McpServerConfig:
    """The `mcp_servers.<name>` entry of config.yaml."""
    with open(Path(config_path)) as f:
        servers = (yaml.safe_load(f) or {}).get("mcp_servers") or {}
    if name not in servers:
        raise ValueError(f"No MCP server '{name}' in {config_path}. Configured: {sorted(servers)}")
    return McpServerConfig.parse(name, servers[name])


def make_client(cfg: McpServerConfig) -> Client:
    if cfg.transport == "http":
        auth = None
        if cfg.token_env:
            token = os.environ.get(cfg.token_env)
            if not token:
                raise McpToolError(f"the environment variable {cfg.token_env} (bearer token) is not set")
            auth = BearerAuth(token)
        return Client(cfg.url, auth=auth, keep_open_on_network_error=True)
    # the SDK passes the child only a small safe set of env vars, so agentflow's own keys are not leaked
    command, *args = [str(part) for part in cfg.command]
    return Client(StdioServerParameters(command=command, args=args, cwd=cfg.cwd))


def _reason(exc: BaseException) -> str:
    """Short text for an exception; the SDK's task groups wrap the real one in ExceptionGroups."""
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return str(exc) or type(exc).__name__


class McpConnection:
    """
    One open client. A dedicated task enters and exits the SDK client, because its
    task groups must be closed by the task that opened them; that also keeps a
    crashing transport from cancelling the agent's task.
    """

    def __init__(self, cfg: McpServerConfig):
        self.cfg = cfg
        self.client: Optional[Client] = None
        self._stop = asyncio.Event()
        self._task: Optional[asyncio.Task] = None

    async def open(self) -> None:
        ready = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._own_client(ready))
        try:
            async with asyncio.timeout(self.cfg.timeout_s):
                await ready
        except BaseException:
            self._task.cancel()
            raise

    async def _own_client(self, ready: asyncio.Future) -> None:
        try:
            async with make_client(self.cfg) as client:
                self.client = client
                if not ready.done():
                    ready.set_result(None)
                await self._stop.wait()
        except Exception as e:
            if not ready.done():
                ready.set_exception(e)
            else:
                logger.warning("MCP server '%s': connection ended: %s", self.cfg.name, _reason(e))
        finally:
            self.client = None

    @property
    def is_open(self) -> bool:
        return self.client is not None and not self._stop.is_set()

    async def close(self) -> None:
        self._stop.set()
        if self._task:
            await asyncio.wait([self._task])


class McpConnections:
    """The MCP connections of one agentflow session: at most one per server, opened on first use."""

    def __init__(self):
        self._open: Dict[str, McpConnection] = {}
        self._closing: List[asyncio.Task] = []

    async def _client(self, cfg: McpServerConfig) -> Client:
        conn = self._open.get(cfg.name)
        if conn is None or not conn.is_open:
            self._drop(cfg.name)
            conn = McpConnection(cfg)
            await conn.open()
            self._open[cfg.name] = conn
        return conn.client

    def _drop(self, name: str) -> None:
        """Forget a broken connection, so the next use reconnects; close it in the background."""
        conn = self._open.pop(name, None)
        if conn is not None:
            self._closing.append(asyncio.create_task(conn.close()))

    async def _request(self, cfg: McpServerConfig, what: str, send) -> Any:
        """Run `send(client)`, connecting first if needed, with every failure as an McpToolError."""
        try:
            client = await self._client(cfg)
        except TimeoutError:
            raise McpToolError(self._unavailable(cfg, f"no connection within {cfg.timeout_s:g}s")) from None
        except Exception as e:
            raise McpToolError(self._unavailable(cfg, _reason(e))) from None
        try:
            async with asyncio.timeout(cfg.timeout_s):
                return await send(client)
        except TimeoutError:
            raise McpToolError(
                f"{what} timed out after {cfg.timeout_s:g}s. The server may be busy: "
                f"try a smaller request, or answer with what you have."
            ) from None
        except ConnectionClosedError as e:
            self._drop(cfg.name)
            raise McpToolError(self._unavailable(cfg, _reason(e))) from None
        except MCPError as e:  # the server answered with a protocol error; the connection is fine
            raise McpToolError(f"{what} was rejected by the server: {_reason(e)}") from None
        except Exception as e:
            self._drop(cfg.name)
            raise McpToolError(self._unavailable(cfg, _reason(e))) from None

    @staticmethod
    def _unavailable(cfg: McpServerConfig, reason: str) -> str:
        return (f"MCP server '{cfg.name}' is unavailable: {reason}. You may try once more; if it still "
                f"fails, tell the user that '{cfg.name}' is down instead of guessing its data.")

    async def list_tools(self, cfg: McpServerConfig) -> tuple[list, str]:
        """(all tools, the server's own instructions)"""
        async def send(client: Client):
            tools, cursor = [], None
            while True:
                page = await client.list_tools(cursor=cursor)
                tools += page.tools
                cursor = page.next_cursor
                if not cursor:
                    return tools, client.instructions or ""
        return await self._request(cfg, f"Listing the tools of '{cfg.name}'", send)

    async def call_tool(self, cfg: McpServerConfig, tool_name: str, args: Dict[str, Any]):
        return await self._request(
            cfg, f"{cfg.name}.{tool_name}", lambda client: client.call_tool(tool_name, args)
        )

    async def close(self) -> None:
        for name in list(self._open):
            self._drop(name)
        if self._closing:
            await asyncio.wait(self._closing)
