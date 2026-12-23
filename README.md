# JetBrains MCP Servers Router

[![CI](https://github.com/sandynz/jetbrains-mcp-servers-router/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/sandynz/jetbrains-mcp-servers-router/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/jetbrains-mcp-servers-router)](https://pypi.org/project/jetbrains-mcp-servers-router/)
[![PyPI download statistics](https://img.shields.io/badge/downloads-PyPI%20Stats-blue)](https://pypistats.org/packages/jetbrains-mcp-servers-router)
[![Official MCP Registry version](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fregistry.modelcontextprotocol.io%2Fv0.1%2Fservers%2Fio.github.sandynz%252Fjetbrains-mcp-servers-router%2Fversions%2Flatest&query=%24.server.version&label=MCP%20Registry&color=blue&prefix=v)](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.sandynz%2Fjetbrains-mcp-servers-router/versions/latest)

A lightweight, single-file MCP router for JetBrains IDEs. Configure one stdio entry in your coding agent to route tool calls by project path.

The router discovers running IDEs by probing local ports without reading or changing IDE configuration files. You choose which IDEs to start and which projects to open. Once the built-in MCP servers are enabled, the router normally needs no additional settings.

> **简体中文**: [README_zh.md](https://github.com/sandynz/jetbrains-mcp-servers-router/blob/main/README_zh.md)

---

## Problem

JetBrains IDEs (IntelliJ IDEA, PyCharm, RustRover, …) each expose a built-in MCP server. The actual port can vary by IDE, version, and previous launches. When you work on multiple projects simultaneously, each project may be open in a different IDE, and your coding agent needs a way to know which MCP server owns the current project.

Most MCP tools exposed by JetBrains IDEs are shared, but individual IDEs may add a small number of IDE-specific tools (for example notebook tools in PyCharm or inspection tools in RustRover). Without this router you need one MCP entry per IDE in every coding agent configuration file, and you need to manage port and tool-list changes manually.

## Solution

```mermaid
flowchart LR
    A["Claude Code / Codex"] -->|stdio| R["JetBrains MCP Servers Router"]
    R -->|/work/api| I["IntelliJ IDEA"]
    R -->|/work/data| P["PyCharm"]
    R -->|/work/cli| T["RustRover"]
```

For example, a call with `projectPath=/work/data` goes only to PyCharm.

The router exposes a **single stdio MCP endpoint**. On every tool call it:

1. Resolves the target project path (`projectPath` argument → `JBMCP_DEFAULT_PROJECT` env var → current working directory)
2. Looks up a file-based cache (`~/.jetbrains-mcp-servers-router/cache.json`) for the IDE URL that owns that project
3. On a cache miss, checks connected IDEs with `get_repositories` before probing the remaining candidate ports (default 64342–64561)
4. Forwards the call to the correct IDE's `/stream` endpoint, injecting the resolved `projectPath`

The **union** of all connected IDEs' tool lists is returned, so IDE-specific tools (e.g. `runNotebookCell` in PyCharm, `run_inspection_kts` in RustRover) are all visible to the coding agent.

The router uses its own HTTP client between the coding agent and the JetBrains IDE. Calling an IDE's `/stream` endpoint directly uses the caller's MCP timeout behavior. Calling through this router also needs a router-side HTTP read timeout, so long-running tools can override it per call.

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) — for zero-install execution
- JetBrains IDE 2025.2+ with the built-in MCP server enabled

## Enabling the JetBrains MCP Server

In your IDE: **Settings → Tools → MCP Server → Enable MCP Server**

The router covers both the original starting port and the newer product-specific starting ports by default.

## Quick Start

Run the latest PyPI release from any project directory:

```sh
uvx jetbrains-mcp-servers-router
```

To run a local checkout, use the repository root:

```sh
uvx --from . jetbrains-mcp-servers-router
```

Single-file execution with `uv run /path/to/jetbrains-mcp-servers-router/router.py` also works.
The server waits for MCP messages on stdio, so an idle terminal is expected.

## Registering with Your Coding Agent

The examples use the PyPI release. For a local checkout, replace the argument list with
`["--from", "/absolute/path/to/jetbrains-mcp-servers-router", "jetbrains-mcp-servers-router"]`.
Use an absolute checkout path so the client can start the router from any project directory.

```json
{
  "mcpServers": {
    "jetbrains-mcp": {
      "command": "uvx",
      "args": ["jetbrains-mcp-servers-router"]
    }
  }
}
```

### Claude Code

Register once at user scope for all projects. Run `/mcp` inside Claude Code to check the connection.

```sh
claude mcp add --transport stdio --scope user jetbrains-mcp -- uvx jetbrains-mcp-servers-router
```

### Codex

```sh
codex mcp add jetbrains-mcp -- uvx jetbrains-mcp-servers-router
```

Alternatively, edit `~/.codex/config.toml` to customize the startup and tool timeouts:

```toml
[mcp_servers.jetbrains-mcp]
command = "uvx"
args = ["jetbrains-mcp-servers-router"]
startup_timeout_sec = 600
tool_timeout_sec = 600
```

`startup_timeout_sec` controls how long Codex waits for the router to start, initialize, and return its tool list. `tool_timeout_sec` applies only after registration, to individual tool calls; it does not extend the startup timeout. Restart the Codex session after changing this configuration so its MCP tool catalog is rebuilt.

If you start another IDE or an IDE restarts on a different port, reconnect the MCP server or restart your client to refresh the tool list.

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `JBMCP_PORT_START` | `64342` | First port to probe |
| `JBMCP_PORT_COUNT` | `220` | Number of consecutive ports to scan |
| `JBMCP_HOST` | `127.0.0.1` | IDE host |
| `JBMCP_CACHE` | `~/.jetbrains-mcp-servers-router/cache.json` | Route cache file path |
| `JBMCP_DEFAULT_PROJECT` | — | Fallback project path when CWD is unknown |
| `JBMCP_CONNECT_TIMEOUT` | `1.5` | HTTP connect timeout in seconds |
| `JBMCP_READ_TIMEOUT` | `60` | Default HTTP read timeout in seconds; set to `0`, `none`, `off`, or `disabled` to disable |
| `JBMCP_PROBE_TIMEOUT` | `10` | HTTP read timeout in seconds for routing probes (`get_repositories`) and their handshake; set to `0`, `none`, `off`, or `disabled` to disable |
| `JBMCP_WRITE_TIMEOUT` | `10` | HTTP write timeout in seconds |
| `JBMCP_POOL_TIMEOUT` | `5` | HTTP connection-pool timeout in seconds |
| `JBMCP_TIMEOUT_GRACE` | `5` | Extra seconds added when deriving router timeout from a tool's `timeout` argument |
| `JBMCP_DEBUG` | — | Set to `1` to enable debug logging |
| `JBMCP_LOG_FILE` | `~/.jetbrains-mcp-servers-router/router.log` | Defaults to the cache directory. Set to an empty string to disable file logging and keep stderr output. |

## Router Timeout

The router does not add router-specific arguments to JetBrains tool schemas.

When a JetBrains tool schema has a numeric `timeout` argument whose description clearly says it is measured in milliseconds, the router derives its HTTP read timeout from that original tool argument:

```text
router_read_timeout_seconds = timeout_milliseconds / 1000 + JBMCP_TIMEOUT_GRACE
```

For example, `execute_run_configuration(timeout=1200000)` gives the router a read timeout of `1200 + grace` seconds while forwarding the original `timeout=1200000` unchanged to the JetBrains IDE tool.

If a future JetBrains tool adds a `timeout` argument with unclear units or semantics, the router logs a warning and keeps using the default `JBMCP_READ_TIMEOUT` instead of deriving a read timeout from it.

Each successful tool list refresh recalculates timeout units from the returned definitions. If any IDE reports an unclear `timeout` unit for a shared tool, the router uses the default read timeout. Millisecond conversion resumes after a successful refresh without the conflicting definition. A failed refresh preserves the last valid classification.

## How Routing Works

1. **Tool list** — `tools/list` checks all candidate ports and combines the tools from responding IDEs.
2. **Project routing** — Each lookup validates the cached IDE first, then checks IDEs with established MCP sessions, then the remaining ports. Within each group, the first match in configured port order wins. Each port is checked once per lookup.
3. **Concurrent calls** — Overlapping requests for the same project share one lookup. Tool calls still run independently. Once the lookup finishes, the next request validates the route again.
4. **Invalidation** — An explicit project rejection invalidates the mapping. If the IDE is temporarily unavailable and no other IDE confirms ownership, the router keeps the mapping and returns an error without forwarding the call.

### Starting in a subdirectory

Suppose PyCharm opens `/work/api` and your agent starts the router in `/work/api/src`. With no `projectPath` or `JBMCP_DEFAULT_PROJECT`, the router passes `/work/api/src` to the IDE for both validation and the tool call. The IDE decides whether to accept it. The router does not walk up the directory tree. If the IDE rejects the subdirectory, specify the project root explicitly.

### Tools with the same name

The first definition in configured port order supplies the description and input schema. If another IDE reports a different `inputSchema`, set `JBMCP_DEBUG=1` to see the tool name and both ports. Schema differences do not change project routing or rename tools.

## Cache and logs

The route cache lives at `~/.jetbrains-mcp-servers-router/cache.json` (override with `JBMCP_CACHE`). It maps normalized project paths to IDE URLs. Each cached entry is validated on use — stale entries are replaced automatically.

When you set `JBMCP_CACHE`, `router.log` follows the cache file into its directory unless you set `JBMCP_LOG_FILE` separately. On upgrade, the router rebuilds the cache as needed. It leaves files in the previous default directory (`~/.jetbrains-mcp-router/`) in place.

When a mapping changes, the router locks a sibling file (`cache.json.lock` by default), merges that change into the latest cache and atomically replaces it using a temporary file in the same directory. If the lock is busy for 0.5 seconds or persistence fails, routing continues with the in-memory cache. Set `JBMCP_DEBUG=1` to see the route source, probe count, shared lookups and separate routing and tool timings on stderr.

## License

[Apache License 2.0](https://github.com/sandynz/jetbrains-mcp-servers-router/blob/main/LICENSE)

<!-- mcp-name: io.github.sandynz/jetbrains-mcp-servers-router -->
