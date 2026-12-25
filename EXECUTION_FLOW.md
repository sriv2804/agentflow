# One request, end to end: an agent using an MCP server

The user asks the `host_diagnosis` flow, "Why was the host slow around 3 am?"

1. **The session starts.** agentflow builds the flow with one agent, `diagnostician`. Its config names an MCP server, `osmetrics`, but nothing has been started or contacted yet.
2. **The first prompt is small.** The model sees the question, its role, and one line saying a tool group called `osmetrics` exists and what it is about. No tool names, no schemas.
3. **The model asks for the group.** It replies with a JSON action: call `load_tool_group` with `osmetrics`.
4. **agentflow connects.** It starts the server as a child process (or connects over HTTP with a bearer token) and asks for its tool list, using the official MCP SDK.
5. **The tools become agent tools.** Each is registered under a prefixed name, such as `osmetrics.detect_cpu_hog`. Descriptions and a compact view of the arguments go into the agent's scratchpad, so the next prompt includes them.
6. **The model calls a tool.** It writes an action with a tool name and arguments. agentflow forwards the arguments to the server unchanged, and the server checks and runs them.
7. **The result becomes the observation.** The server's text is added to the scratchpad and the model reads it on its next turn. If the call failed, timed out or the server is down, the observation says so in words the model can act on.
8. **The loop repeats.** The model picks the next tool from what it just learned, over the same connection, until it has enough evidence.
9. **The model answers.** It yields to `end`, and the user gets the diagnosis.
10. **The session closes.** History is saved, the MCP connection is closed and the child process ends. The same happens if the user cancels or agentflow shuts down.

## The pieces

```
 ┌───────────────────────────── agentflow session ─────────────────────────────┐
 │  Agent (ReAct loop) ──action──▶ ToolManager ──▶ MCP tool group              │
 │     ▲        │                                      │                       │
 │     │        └── prompt ──▶ LLM (Ollama)            ▼                       │
 │     └── observation (scratchpad) ◀──────── McpConnections (SDK client)      │
 └─────────────────────────────────────────────────────┬───────────────────────┘
                                   stdio pipes  ─or─  HTTP + bearer token
                                             ┌─────────▼──────────┐
                                             │ osmetrics server   │
                                             │  └─ metrics (CSV)  │
                                             └────────────────────┘
```

## Where things happen

- **Loading on demand:** `src/tools/load_tool_group.py` asks the group to load; `src/tools/mcp_group.py` turns the server's list into tools.
- **Auth:** `src/core/mcp_session.py` reads the token from the env var named in the config, and the SDK attaches it to each request. The token never appears in the config, a prompt or an error.
- **Aggregation and caps:** the server aggregates its own data. `src/tools/mcp_group.py` also caps any result at 20,000 characters.
- **Error handling:** `src/core/mcp_session.py` turns every failure into a short message, and `src/core/agent.py` shows it to the model as a failed tool call.
- **Timeouts:** `src/core/mcp_session.py` bounds connecting and every call, 30 seconds by default (`timeout_s`).
- **Closing:** `src/runtime/run_context.py` closes the connections when the session ends, however it ends.
