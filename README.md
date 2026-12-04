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
3. On a cache miss, **concurrently probes** candidate ports (default: 64342–64351), calls `get_repositories` on each responding IDE, and matches the project path; if no IDE has the project open, it can start the IDE that opened it before and wait (see [Auto-Open](#auto-open), off by default)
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

No installation, and no first run by hand: put the command below into your coding agent's MCP configuration and let the agent start the router. `uv` installs the dependencies the first time it does.

```sh
uv run /path/to/jetbrains-mcp-servers-router/router.py
```

That first start is the slow one, as it downloads the dependencies. On a slow network it can outlast the agent's timeout for starting an MCP server. Then, and only then, run the command once yourself beforehand; all that does is to get the dependencies into `uv`'s cache. Run by hand, the router waits for MCP messages on stdin: end it with Ctrl+C.

### Without a Network

Once the router has been started online, `--offline` keeps later starts from needing the network at all:

```sh
uv run --offline /path/to/jetbrains-mcp-servers-router/router.py
```

It is not the default, and it depends on that first start: where the dependencies are not in `uv`'s cache yet, or no longer are, the router does not start with it.

## Registering with Your Coding Agent

Use your coding agent's built-in `/mcp add` command (or equivalent) to register the router as a **stdio** MCP server. The command to provide is:

```
uv run /path/to/jetbrains-mcp-servers-router/router.py
```

That is all: the command goes straight into the agent's configuration, and nothing has to be run before it. The first time the agent starts the router, `uv` fetches the dependencies (see [Quick Start](#quick-start) for a slow network).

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
| `JBMCP_AUTO_OPEN` | `autoOpen` | `false` | Start an IDE for a project that it opened before but does not have open now; needs `openCommands` in the config file; see [Auto-Open](#auto-open) |
| `JBMCP_OPEN_TIMEOUT` | `openTimeout` | `150` | Seconds to wait for a started IDE to open the project |
| `JBMCP_OPEN_SETTLE_SECONDS` | `openSettleSeconds` | `5` | Extra seconds to let a started IDE load the project after it opened it; set to `0`, `none`, `off`, or `disabled` to not wait |
| `JBMCP_TOOLS_CACHE` | `toolsCachePath` | `~/.jetbrains-mcp-router/tools.json` | File that keeps the last tool list, for when no IDE is running; see [How Routing Works](#how-routing-works) |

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
- **File only**: `openCommands`, the commands that start the IDEs, and `ideForProject`, which chooses the IDE for a project, hold objects. There is no environment variable for them; see [Auto-Open](#auto-open).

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

## Auto-Open

Off by default. With it on, "no IDE has this project open" is not the end of a call: when an IDE has opened the project before, the router starts that IDE, waits until the project is open, and only then forwards the call. The waiting happens in the router, so the agent makes one call and gets its result.

`JBMCP_AUTO_OPEN` switches it on from the environment with `1`, `true`, `yes` or `on`, and off with `0`, `false`, `no` or `off`. Like every other setting it wins over the config file, so it also turns Auto-Open off where the file has it on.

The router cannot guess how to start an IDE, so the commands go in the config file:

```json
{
  "autoOpen": true,
  "openCommands": {
    "GoLand": ["open", "-g", "-na", "/path/to/GoLand.app/Contents/MacOS/goland", "--args"],
    "PyCharm": ["/path/to/pycharm.sh", "{project}"]
  }
}
```

- **The command** is run as given, not through a shell. The project directory is passed as one argument: it replaces an argument written as `{project}`, and otherwise it is appended, which is what `open … --args` on macOS and a bare executable elsewhere expect. On macOS, `-g` keeps the IDE from coming to the foreground.
- **Only projects an IDE knows.** The router goes by the IDEs' recent projects. Nothing is ever started for a directory that no IDE has opened before: that still gets the "No JetBrains IDE found" error at once. Entries hidden from the IDE's welcome screen, the IDEs' internal entries, and directories that are gone do not count.
- **The project root is opened**, not the path the call asked for: a call for a folder inside a project opens the project the folder belongs to, since handing an IDE a folder would make a new project out of it.
- **Which IDE**, when more than one opened the project: the one that `ideForProject` names for it, else one that is already running, else the one that used it most recently.

  ```json
  { "ideForProject": { "/path/to/project": "GoLand" } }
  ```

  The names are those of the IDEs' configuration directories: `IntelliJIdea`, `CLion`, `DataGrip`, `GoLand`, `PhpStorm`, `PyCharm`, `Rider`, `RubyMine`, `RustRover`, `WebStorm`.
- **The wait** lasts up to `openTimeout` (150 s). It is not the probe budget: an IDE that has just been started is slow and answers wrongly for a while, so rejections and timeouts do not count against it. Only that IDE's ports are asked, and its settings are read again every few seconds, because an IDE that finds its default port taken moves to another one. Once it has the project, the router waits `openSettleSeconds` more (5 s) to let it load. That is no promise that indexing is done, so the call that opened the project gets an extra text block at the end of its content, saying the project was just opened and results may be incomplete. The IDE's own blocks and `structuredContent` are passed on untouched.
- **The client is then told** that the tool list changed, since the new IDE may bring tools of its own. Whether a client fetches the list again is up to the client.
- **A first start with no IDE at all** needs a tool to begin with, and a client takes its tool list when it connects. That list comes from the IDEs or, with none running, from the last time one answered. Where no IDE has answered yet there is no such list, so with Auto-Open on the router offers one tool of its own in its place, `open_project`. It takes `projectPath` and does for the project what the call you wanted would have: the IDE that opened the project before is started, and once it has the project, the IDE's tools take the place of `open_project` and the client is told to fetch the list again. The tool you wanted can be called after that. The stand-in is offered only while no IDE answers and no list is kept; with Auto-Open off, taking the tool list fails with "No JetBrains IDE found" instead.
- **When it does not work**, the call fails with an error that says why. Either the IDE did not open the project in time — usually a dialog is waiting in it, such as the one asking to trust the project — or the launcher exited with an error status. The IDE is started once per call, and concurrent calls for the same project share that one start. An IDE with no command under `openCommands`, or with its MCP server switched off, is not started at all, and the error says so. With Auto-Open off, the "No JetBrains IDE found" error names the IDE that opened the project last.

The project has to be trusted by the IDE, or the IDE asks instead of opening. A call that opens a project takes as long as the opening did and then the tool's own time, so with Auto-Open on, the client's timeout for a tool call has to allow for `openTimeout` plus `openSettleSeconds`: 215 s with the defaults.

Auto-Open does not need port auto-discovery. Before starting an IDE, the router asks that IDE's own ports, so a project the IDE has open on a port outside the scanned range is routed to, not opened again. That asking gets the probe budget, and an IDE that stays inconclusive is taken for busy rather than for closed: nothing is started, and the call fails with the "IDE busy" error described under [Probing a Busy IDE](#probing-a-busy-ide).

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
3. **Tool list** — the union of all responding IDEs' tool lists is returned, making every IDE-specific tool available regardless of which IDE owns the current project. When not one IDE responds, the union from the last time one did stands in, filtered by the current `denyTools`. That is what lets a client start before any IDE is running: it gets a tool list, and its first call can be the one that starts an IDE (see [Auto-Open](#auto-open)). With no IDE responding and no kept list there is nothing to offer from the IDEs: with Auto-Open on, the router's own `open_project` stands in (see [Auto-Open](#auto-open)); with it off, the error is "No JetBrains IDE found".
4. **Project not open** — with Auto-Open on, a project that an IDE opened before is opened again by starting that IDE, and the call is forwarded once the IDE has it.
5. **Tool results** — the IDE's `isError` flag and `structuredContent` are passed through unchanged, so an IDE-side failure (unknown tool, rejected `projectPath`) reaches the agent as a failed call instead of "success + error text". `text`, `image` and `resource` content blocks are forwarded as typed content; anything else is wrapped as a JSON text block.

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

The last tool list is kept the same way, in `~/.jetbrains-mcp-router/tools.json` (override with `JBMCP_TOOLS_CACHE`): under the same kind of lock file, written to a temporary file and renamed into place. When every IDE that is there gave its list, it is written whole, as it is one complete list rather than a route at a time, so the last process to get one wins. An IDE that is there but did not answer in time may hold tools of its own, so a list taken without it is not written over the file: under the lock it is merged into what the file holds at that moment, the tools the IDEs gave now winning and every other kept. What is kept is the unfiltered union, and `denyTools` is applied when the list is given out, so a tool denied later is left out of the kept list as well. A missing or damaged file counts as no list.

## License

[Apache License 2.0](LICENSE)
