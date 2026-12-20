# JetBrains MCP Servers Router

[![CI](https://github.com/sandynz/jetbrains-mcp-servers-router/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/sandynz/jetbrains-mcp-servers-router/actions/workflows/ci.yml)
[![PyPI 版本](https://img.shields.io/pypi/v/jetbrains-mcp-servers-router)](https://pypi.org/project/jetbrains-mcp-servers-router/)
[![PyPI 下载统计](https://img.shields.io/badge/downloads-PyPI%20Stats-blue)](https://pypistats.org/packages/jetbrains-mcp-servers-router)
[![MCP 官方注册中心版本](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fregistry.modelcontextprotocol.io%2Fv0.1%2Fservers%2Fio.github.sandynz%252Fjetbrains-mcp-servers-router%2Fversions%2Flatest&query=%24.server.version&label=MCP%20Registry&color=blue&prefix=v)](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.sandynz%2Fjetbrains-mcp-servers-router/versions/latest)

轻量级单文件 MCP 路由器。只需在编程助手中配置一个 stdio 入口，就能按项目路径将工具调用转发给对应的 JetBrains IDE。

路由器只连接已运行的 IDE，通过探测本地端口发现服务，无需读取或修改 IDE 配置文件。你决定何时启动 IDE、打开哪些项目。启用 IDE 内置的 MCP Server 后，通常无需额外配置路由器。

> **English README**: [README.md](README.md)

---

## 背景

JetBrains IDE（IntelliJ IDEA、PyCharm、RustRover 等）各自运行内置 MCP Server，实际端口可能因 IDE 类型、版本和上次启动时的选择而异。同时开发多个项目时，每个项目可能在不同的 IDE 中打开，coding agent 需要知道应该使用哪个 MCP Server。

各 JetBrains IDE 暴露的 MCP tool 大部分相同，但不同 IDE 仍可能提供少量专属工具（例如 PyCharm 的 notebook 相关工具、RustRover 的检查工具）。没有路由器时，需要在每个 coding agent 的配置里为每个 IDE 单独配置一条 MCP 条目，并手动处理端口和工具列表变化。

## 解决方案

```mermaid
flowchart LR
    A["Claude Code / Codex"] -->|stdio| R["JetBrains MCP Servers Router"]
    R -->|/work/api| I["IntelliJ IDEA"]
    R -->|/work/data| P["PyCharm"]
    R -->|/work/cli| T["RustRover"]
```

例如，传入 `projectPath=/work/data` 时，路由器只将这次工具调用转发给 PyCharm。

路由器提供**单一 stdio MCP 入口**。每次工具调用时：

1. 解析目标项目路径：`projectPath` 参数 → `JBMCP_DEFAULT_PROJECT` 环境变量 → 当前工作目录（CWD）
2. 查找文件缓存（`~/.jetbrains-mcp-servers-router/cache.json`），找出该项目对应的 IDE URL
3. 缓存未命中时，**并发探测**候选端口（默认 64342–64561），对每个响应的 IDE 调用 `get_repositories` 并匹配项目路径
4. 将工具调用转发到正确 IDE 的 `/stream` 端点，同时注入解析后的 `projectPath`

路由器返回所有已连接 IDE 工具列表的**并集**，因此各 IDE 的专属工具（如 PyCharm 的 `runNotebookCell`、RustRover 的 `run_inspection_kts`）全部对 coding agent 可见。

路由器位于 coding agent 和 JetBrains IDE 之间，会使用自己的 HTTP client 转发到 IDE 的 `/stream`。如果直接调用 IDE 的 `/stream`，超时行为由调用方 MCP 客户端决定；通过本路由器调用时，还会受到路由器侧 HTTP read timeout 的影响，因此长耗时工具需要支持按次覆盖。

## 环境要求

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)（免安装执行）
- JetBrains IDE 2025.2+，且已启用内置 MCP Server

## 启用 JetBrains MCP Server

在 IDE 中：**Settings → Tools → MCP Server → Enable MCP Server**

路由器的默认范围覆盖旧版的起始端口和新版按 IDE 类型分配的起始端口。

## 快速开始

在任意项目目录通过 PyPI 运行最新版：

```sh
uvx jetbrains-mcp-servers-router
```

如需运行本地源码，在仓库根目录执行：

```sh
uvx --from . jetbrains-mcp-servers-router
```

也可以继续用 `uv run /path/to/jetbrains-mcp-servers-router/router.py` 运行单文件版本。
路由器启动后会等待客户端通过 stdio 发送 MCP 消息，终端没有提示符是正常的。

## 在 Coding Agent 中注册

以下示例使用 PyPI 版本。使用本地仓库时，将参数列表替换为
`["--from", "/absolute/path/to/jetbrains-mcp-servers-router", "jetbrains-mcp-servers-router"]`。
请使用仓库的绝对路径，以便客户端在不同项目目录中启动路由器。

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

使用 `user` 作用域注册一次，即可在所有项目中使用。在 Claude Code 中输入 `/mcp` 查看连接状态。

```sh
claude mcp add --transport stdio --scope user jetbrains-mcp -- uvx jetbrains-mcp-servers-router
```

### Codex

```sh
codex mcp add jetbrains-mcp -- uvx jetbrains-mcp-servers-router
```

也可以直接编辑 `~/.codex/config.toml`，按需设置启动和工具调用的超时时间：

```toml
[mcp_servers.jetbrains-mcp]
command = "uvx"
args = ["jetbrains-mcp-servers-router"]
startup_timeout_sec = 600
tool_timeout_sec = 600
```

`startup_timeout_sec` 控制 Codex 等待路由器启动、初始化并返回工具列表的时长。`tool_timeout_sec` 仅作用于注册完成后的单次工具调用，不能延长启动超时。修改此配置后需要重启 Codex session，才能重新建立 MCP 工具目录。

如果你又启动了一个 IDE，或 IDE 重启后端口发生变化，请重新连接 MCP 服务或重启客户端以刷新工具列表。

## 环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `JBMCP_PORT_START` | `64342` | 探测起始端口 |
| `JBMCP_PORT_COUNT` | `220` | 连续探测的端口数量 |
| `JBMCP_HOST` | `127.0.0.1` | IDE 主机地址 |
| `JBMCP_CACHE` | `~/.jetbrains-mcp-servers-router/cache.json` | 路由缓存文件路径 |
| `JBMCP_DEFAULT_PROJECT` | — | CWD 未知时的兜底项目路径 |
| `JBMCP_CONNECT_TIMEOUT` | `1.5` | HTTP 连接超时时间，单位秒 |
| `JBMCP_READ_TIMEOUT` | `60` | 默认 HTTP 读取超时时间，单位秒；设为 `0`、`none`、`off` 或 `disabled` 可禁用 |
| `JBMCP_WRITE_TIMEOUT` | `10` | HTTP 写入超时时间，单位秒 |
| `JBMCP_POOL_TIMEOUT` | `5` | HTTP 连接池超时时间，单位秒 |
| `JBMCP_TIMEOUT_GRACE` | `5` | 从 tool 的 `timeout` 参数推导 router timeout 时额外增加的秒数 |
| `JBMCP_DEBUG` | — | 设为 `1` 开启 debug 日志 |
| `JBMCP_LOG_FILE` | `~/.jetbrains-mcp-servers-router/router.log` | 默认与缓存文件同目录。设为空字符串可关闭文件日志，保留 stderr 输出。 |

## Router Timeout

路由器不会给 JetBrains tool schema 添加 router 私有参数。

当 JetBrains tool schema 本身包含数字类型的 `timeout` 参数，并且描述明确说明单位是毫秒时，路由器会从这个原生 tool 参数推导 HTTP read timeout：

```text
router_read_timeout_seconds = timeout_milliseconds / 1000 + JBMCP_TIMEOUT_GRACE
```

例如 `execute_run_configuration(timeout=1200000)` 会让 router read timeout 使用 `1200 + grace` 秒，同时原始 `timeout=1200000` 会原样转发给 JetBrains IDE tool。

如果未来 JetBrains 新增 tool，并且它的 `timeout` 参数单位或语义不清，路由器会写 warning 日志，并继续使用默认的 `JBMCP_READ_TIMEOUT`，不会用这个字段推导 read timeout。

## 路由机制

1. **首次调用某项目** — 并发探测所有候选端口，对每个响应的 IDE 调用 `get_repositories`，匹配归一化后的项目路径，结果写入缓存。
2. **后续调用** — 优先查缓存。若缓存中的 IDE 已不再包含该项目（如 IDE 重启后端口发生变化），则自动失效并重新发现。
3. **工具列表** — 返回所有响应 IDE 的工具并集，IDE 专属工具全部可用。

## 缓存与日志

路由缓存默认存储在 `~/.jetbrains-mcp-servers-router/cache.json`（可用 `JBMCP_CACHE` 覆盖）。格式为归一化项目路径 → IDE URL 的映射。每次使用时会校验缓存有效性，过期条目自动替换。

自定义 `JBMCP_CACHE` 后，`router.log` 默认跟随缓存文件所在目录。可通过 `JBMCP_LOG_FILE` 单独指定日志路径。升级后，路由器会按需重建缓存，旧目录 `~/.jetbrains-mcp-router/` 中的文件不会自动迁移或删除。

## 许可证

[Apache License 2.0](LICENSE)
