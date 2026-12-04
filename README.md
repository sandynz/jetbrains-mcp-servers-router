# JetBrains MCP Servers Router

A single-file Python MCP server that routes tool calls to the correct JetBrains IDE based on the active project path.

> **简体中文**: [README_zh.md](README_zh.md)

---

## Problem

JetBrains IDEs (IntelliJ IDEA, PyCharm, RustRover, …) each expose a built-in MCP server, but the port is not fixed by IDE type. Each IDE instance automatically chooses from the candidate port range. When you work on multiple projects simultaneously, each project may be open in a different IDE, and your coding agent needs a way to know which MCP server owns the current project.

Most MCP tools exposed by JetBrains IDEs are shared, but individual IDEs may add a small number of IDE-specific tools (for example notebook tools in PyCharm or inspection tools in RustRover). Without this router you need one MCP entry per IDE in every coding agent configuration file, and you need to manage port and tool-list changes manually.

## Solution

The router exposes a **single stdio MCP endpoint**. On every tool call it:

1. Resolves the target project path (`projectPath` argument → `JBMCP_DEFAULT_PROJECT` env var → current working directory)
2. Looks up a file-based cache (`~/.jetbrains-mcp-router/cache.json`) for the IDE URL that owns that project
3. On a cache miss, **concurrently probes** candidate ports (default: 64342–64351), calls `get_repositories` on each responding IDE, and matches the project path
4. Forwards the call to the correct IDE's `/stream` endpoint, injecting the resolved `projectPath`

The **union** of all connected IDEs' tool lists is returned, so IDE-specific tools (e.g. `runNotebookCell` in PyCharm, `run_inspection_kts` in RustRover) are all visible to the coding agent.

The router uses its own HTTP client between the coding agent and the JetBrains IDE. Calling an IDE's `/stream` endpoint directly uses the caller's MCP timeout behavior. Calling through this router also needs a router-side HTTP read timeout, so long-running tools can override it per call.

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) — for zero-install execution
- JetBrains IDE 2025.2+ with the built-in MCP server enabled

## Enabling the JetBrains MCP Server

In your IDE: **Settings → Tools → MCP Server → Enable MCP Server**

The server starts on an automatically chosen port beginning at 64342.

## Quick Start

No installation needed. Run the router directly with `uv`:

```sh
uv run /path/to/jetbrains-mcp-servers-router/router.py
```

`uv` installs the required dependencies automatically on first run.

## Registering with Your Coding Agent

Use your coding agent's built-in `/mcp add` command (or equivalent) to register the router as a **stdio** MCP server. The command to provide is:

```
uv run /path/to/jetbrains-mcp-servers-router/router.py
```

Refer to your coding agent's documentation for the exact `/mcp add` syntax.

If you start another JetBrains IDE during development, or an IDE restart changes its MCP port, run `/mcp reload` (or the equivalent operation in your coding agent) to refresh the MCP tool list.

### Codex

Add the router to `~/.codex/config.toml` as a stdio MCP server:

```toml
[mcp_servers.jetbrains-mcp]
command = "uv"
args = ["run", "/path/to/jetbrains-mcp-servers-router/router.py"]
startup_timeout_sec = 600
tool_timeout_sec = 600
```

`startup_timeout_sec` controls how long Codex waits for the router to start, initialize, and return its tool list. `tool_timeout_sec` applies only after registration, to individual tool calls; it does not extend the startup timeout. Restart the Codex session after changing this configuration so its MCP tool catalog is rebuilt.

## Environment Variables

| Variable | Config key | Default | Description |
|----------|------------|---------|-------------|
| `JBMCP_PORT_START` | `portStart` | `64342` | First port to probe |
| `JBMCP_PORT_COUNT` | `portCount` | `10` | Number of consecutive ports to scan (at least 1) |
| `JBMCP_HOST` | `host` | `127.0.0.1` | IDE host |
| `JBMCP_CACHE` | `cachePath` | `~/.jetbrains-mcp-router/cache.json` | Route cache file path |
| `JBMCP_DEFAULT_PROJECT` | `defaultProject` | — | Fallback project path when CWD is unknown |
| `JBMCP_CONNECT_TIMEOUT` | `connectTimeout` | `1.5` | HTTP connect timeout in seconds |
| `JBMCP_READ_TIMEOUT` | `readTimeout` | `60` | Default HTTP read timeout in seconds; set to `0`, `none`, `off`, or `disabled` to disable |
| `JBMCP_WRITE_TIMEOUT` | `writeTimeout` | `10` | HTTP write timeout in seconds |
| `JBMCP_POOL_TIMEOUT` | `poolTimeout` | `5` | HTTP connection-pool timeout in seconds |
| `JBMCP_TIMEOUT_GRACE` | `timeoutGrace` | `5` | Extra seconds added when deriving router timeout from a tool's `timeout` argument |
| `JBMCP_PROBE_TIMEOUT` | `probeTimeout` | `10` | Read timeout in seconds for a single routing probe (`get_repositories`) and for `tools/list`; set to `0`, `none`, `off`, or `disabled` to disable, in which case `tools/list` goes by `JBMCP_READ_TIMEOUT` |
| `JBMCP_PROBE_BUDGET` | `probeBudget` | `60` | Seconds to keep retrying probes that time out or fail; set to `0`, `none`, `off`, or `disabled` to retry without limit |
| `JBMCP_DEBUG` | `debug` | `false` | Set to `1` to enable debug logging |
| `JBMCP_LOG_FILE` | `logFile` | `~/.jetbrains-mcp-router/router.log` | Log file path (logs go to stderr **and** the file); set to an empty string to disable file logging |
| `JBMCP_CONFIG` | — | `~/.jetbrains-mcp-router/config.json` | Config file path |
| `JBMCP_AUTO_DISCOVER_PORTS` | `autoDiscoverPorts` | `false` | Read the ports to probe from the installed IDEs' configuration instead of scanning the port range; see [Port Auto-Discovery](#port-auto-discovery) |
| `JBMCP_JETBRAINS_CONFIG_DIR` | `jetbrainsConfigDir` | — | Directory that holds the IDEs' configuration, for port auto-discovery (default: the platform's standard JetBrains directory) |
| `JBMCP_DENY_TOOLS` | `denyTools` | none | Tool names the router keeps from the client, comma-separated; see [Excluded Tools](#excluded-tools) |

## Config File

The same settings can be given in a JSON file, so they live with the router instead of being copied into every coding agent's environment. The file is `~/.jetbrains-mcp-router/config.json` unless `JBMCP_CONFIG` points elsewhere:

```json
{
  "portStart": 64342,
  "portCount": 10,
  "readTimeout": 120,
  "logFile": "/path/to/router.log"
}
```

- **Priority**: environment variable → config file → built-in default. A set environment variable always wins over the file, so it stays the quick way to override a single setting. Without a config file the router behaves exactly as if only environment variables existed.
- **Types**: the file is JSON, so each value must have the JSON type of the example above, not the text form used in an environment variable. `"portStart": "64342"` is rejected, and a setting that can be disabled takes `null` in the file where the environment variable takes `none` (`"readTimeout": null`).
- **Mistakes are reported, not fatal**: an unknown key or an invalid value is logged as a warning and that setting falls back to its default; a file that is not a valid JSON object is ignored altogether. The warnings are written once at startup, to stderr and to the log file. An invalid *environment variable* still stops the router, as before.
- **Paths** are used as given: `~` is not expanded, same as with the environment variables.

## Port Auto-Discovery

Off by default. When it is on, the router works out which ports to probe from the IDEs that are installed, instead of scanning `portStart` onwards for `portCount` ports.

`JBMCP_AUTO_DISCOVER_PORTS` switches it on when set to `1`, `true`, `yes` or `on`, and off when set to `0`, `false`, `no` or `off`. Like every other setting it wins over the config file, so it also turns auto-discovery off where the file has it on.

The default range of ten ports cannot reach every IDE. Each JetBrains product starts its built-in MCP server on a port of its own — 64342 for IntelliJ IDEA, then 20 per product: CLion 64362, DataGrip 64402, GoLand 64422, PhpStorm 64442, PyCharm 64462, Rider 64482, RubyMine 64502, RustRover 64522, WebStorm 64542. Only the first few of those lie in 64342–64351.

```json
{
  "autoDiscoverPorts": true
}
```

With it switched on, every time the router needs the ports (for a tool call it has to route, and for the tool list) it looks at the JetBrains configuration directory and takes:

- the default port of every installed IDE, **unless** the IDE's newest configuration version has its MCP server switched off explicitly (`enableMcpServer="false"` in `options/mcpServer.xml`);
- every port recorded in any of that IDE's versions, since an IDE that finds its default port taken moves to another one and records it there.

Reading the directory again each time is what lets the router follow an IDE to a new port without being restarted. A `portStart` or `portCount` that you set yourself (in the environment or in the config file) means you want exactly that range, so it is kept and auto-discovery is left out. A value in the file that is rejected (see [Config File](#config-file)) does not count: the default range is in force then, and auto-discovery stays on.

The configuration directory is the one JetBrains uses on the platform: `~/Library/Application Support/JetBrains` on macOS, `$XDG_CONFIG_HOME/JetBrains` (usually `~/.config/JetBrains`) on Linux, and `%APPDATA%\JetBrains` on Windows. Only macOS has been verified; use `jetbrainsConfigDir` if yours lives elsewhere.

## Excluded Tools

Some JetBrains tools are best kept out of an agent's hands — `execute_tool`, for one, runs terminal commands and run configurations inside the IDE. `denyTools` removes named tools on the router's side, so that no agent connected through it can use them:

```json
{
  "denyTools": ["execute_tool"]
}
```

An excluded tool is gone for the client in both directions: it is left out of the tool list, and calling it anyway is answered with an error (`isError: true`) that says it is excluded. The refusal comes before any routing, so such a call neither reaches an IDE nor makes the router look for one.

The list only applies to what the client sees and calls. The router's own requests to the IDEs — it asks `get_repositories` to find out which IDE has a project open — are not affected, so even listing `get_repositories` does not break routing.

Nothing is excluded unless you list it; in the environment the names are comma-separated (`JBMCP_DENY_TOOLS=execute_tool,another_tool`).

## Router Timeout

The router does not add router-specific arguments to JetBrains tool schemas.

When a JetBrains tool schema has a numeric `timeout` argument whose description clearly says it is measured in milliseconds, the router derives its HTTP read timeout from that original tool argument:

```text
router_read_timeout_seconds = timeout_milliseconds / 1000 + JBMCP_TIMEOUT_GRACE
```

For example, `execute_run_configuration(timeout=1200000)` gives the router a read timeout of `1200 + grace` seconds while forwarding the original `timeout=1200000` unchanged to the JetBrains IDE tool.

If a future JetBrains tool adds a `timeout` argument with unclear units or semantics, the router logs a warning and keeps using the default `JBMCP_READ_TIMEOUT` instead of deriving a read timeout from it.

## How Routing Works

1. **First call for a project** — the router probes all candidate ports concurrently, calls `get_repositories` on each responding IDE, and matches the normalized project path. The result is written to the cache.
2. **Subsequent calls** — the cache is checked first. If the cached IDE answers that it no longer has the project open (e.g. after a restart that changed the port), the entry is invalidated and rediscovery runs automatically.
3. **Tool list** — the union of all responding IDEs' tool lists is returned, making every IDE-specific tool available regardless of which IDE owns the current project.
4. **Tool results** — the IDE's `isError` flag and `structuredContent` are passed through unchanged, so an IDE-side failure (unknown tool, rejected `projectPath`) reaches the agent as a failed call instead of "success + error text". `text`, `image` and `resource` content blocks are forwarded as typed content; anything else is wrapped as a JSON text block.

### Probing a Busy IDE

Every routing probe (`get_repositories`) has its own short read timeout, `JBMCP_PROBE_TIMEOUT`, instead of the tool read timeout. One probe can end three ways:

| Answer | Meaning | What the router does |
|--------|---------|----------------------|
| The IDE accepts `projectPath` | The project is open there | Route to it |
| Connection refused, the IDE rejects `projectPath`, or HTTP 401 | No IDE on that port, or it does not have the project | Skip the port |
| Read timeout, a connection the IDE cuts, or HTTP 5xx | Inconclusive: the IDE may just be busy | Retry for up to `JBMCP_PROBE_BUDGET` |

Retrying is what keeps a slow IDE routable: an IDE that answers within the budget is routed as usual. If the budget runs out with no answer, the router does **not** treat the silence as "project closed". It keeps the cached entry and fails the call with an "IDE busy" error instead of re-scanning every port, so the agent can simply retry later.

An overloaded IDE does not only stop answering. It can go on to cut the connection as soon as it is made, to refuse connections, or to stop accepting them in time. A cut connection means that something is on the port, so it counts as inconclusive wherever it happens. Where the port is known to have an IDE behind it, a refused or unanswered connection counts as inconclusive as well, so the probe goes on retrying: after an earlier attempt of the same probe was inconclusive, and — everywhere but on Windows, where a port with nothing on it behaves that way — when the connection times out rather than being refused on a port the router already has a session with. Any other refused connection is a port with nothing on it, which is how an IDE that has quit is told from one that is busy. A probe that fails on a timeout or a cut connection warns of it once, when the budget runs out, and not on every attempt; an HTTP error status is logged as it comes.

The timeout covers one whole attempt, the session handshake included: an endpoint that stalls during the handshake costs one timeout, not two. `tools/list` uses the same timeout, since it is sent to every candidate port; with the probe timeout disabled, it goes by `JBMCP_READ_TIMEOUT`.

A port that answers `401` is an IDE's restricted endpoint (it needs an auth token). It is skipped quietly.

## Cache

The route cache lives at `~/.jetbrains-mcp-router/cache.json` (override with `JBMCP_CACHE`). It maps normalized project paths to IDE URLs. Each cached entry is validated on use — stale entries are replaced automatically.

Several coding agents can run the router at the same time, one process each, and all of them share that file. A process therefore never overwrites the file with its own view of the routes. Instead it takes a lock (the sibling `cache.json.lock` file), applies just the route it learned or forgot to whatever the file holds at that moment, and swaps the result in atomically: the new content is written to a temporary file next to the cache, which then replaces it. Routes another process stored stay, and a route another process dropped is not brought back by a process that still remembers it. A damaged cache file is treated as empty and rewritten on the next change. Waiting for the lock does not hold up the router's other requests.

## License

[Apache License 2.0](LICENSE)
