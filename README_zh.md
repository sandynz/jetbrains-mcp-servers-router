# JetBrains MCP Servers Router

根据当前项目路径，自动将 MCP 工具调用路由到正确的 JetBrains IDE。

> **English README**: [README.md](README.md)

---

## 背景

JetBrains IDE（IntelliJ IDEA、PyCharm、RustRover 等）各自运行内置 MCP Server，但端口号并不是按 IDE 类型固定分配的，而是从候选端口中自动选择。同时开发多个项目时，每个项目可能在不同的 IDE 中打开，coding agent 需要知道应该使用哪个 MCP Server。

各 JetBrains IDE 暴露的 MCP tool 大部分相同，但不同 IDE 仍可能提供少量专属工具（例如 PyCharm 的 notebook 相关工具、RustRover 的检查工具）。没有路由器时，需要在每个 coding agent 的配置里为每个 IDE 单独配置一条 MCP 条目，并手动处理端口和工具列表变化。

## 解决方案

路由器提供**单一 stdio MCP 入口**。每次工具调用时：

1. 解析目标项目路径：`projectPath` 参数 → `JBMCP_DEFAULT_PROJECT` 环境变量 → 当前工作目录（CWD）
2. 查找文件缓存（`~/.jetbrains-mcp-router/cache.json`），找出该项目对应的 IDE URL
3. 缓存未命中时，**并发探测**候选端口（默认 64342–64351），对每个响应的 IDE 调用 `get_repositories` 并匹配项目路径；若没有 IDE 打开该项目，可以启动以前打开过它的 IDE 并等待（见[自动打开](#自动打开)，默认关闭）
4. 将工具调用转发到正确 IDE 的 `/stream` 端点，同时注入解析后的 `projectPath`

路由器返回所有已连接 IDE 工具列表的**并集**，因此各 IDE 的专属工具（如 PyCharm 的 `runNotebookCell`、RustRover 的 `run_inspection_kts`）全部对 coding agent 可见。

路由器位于 coding agent 和 JetBrains IDE 之间，会使用自己的 HTTP client 转发到 IDE 的 `/stream`。如果直接调用 IDE 的 `/stream`，超时行为由调用方 MCP 客户端决定；通过本路由器调用时，还会受到路由器侧 HTTP read timeout 的影响，因此长耗时工具需要支持按次覆盖。

## 环境要求

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)（免安装执行）
- JetBrains IDE 2025.2+，且已启用内置 MCP Server

## 启用 JetBrains MCP Server

在 IDE 中：**Settings → Tools → MCP Server → Enable MCP Server**

Server 启动后自动占用从 64342 开始的端口。

## 快速开始

无需安装，也不必先手动运行：把下面这条命令填进 coding agent 的 MCP 配置，让 agent 来启动路由器。第一次启动时 `uv` 会自动安装依赖。

```sh
uv run /path/to/jetbrains-mcp-servers-router/router.py
```

第一次启动最慢，因为要下载依赖。网络较慢时，它可能超出 agent 启动 MCP server 的超时；只有在这种情况下，才需要事先自己运行一次这条命令，它的作用只是把依赖放进 `uv` 的缓存。手动运行时，路由器会停在那里等待 stdin 上的 MCP 消息，按 Ctrl+C 结束即可。

### 无网络时启动

路由器在线启动过一次之后，可以让之后的启动完全不依赖网络：

```sh
uv run --offline /path/to/jetbrains-mcp-servers-router/router.py
```

这不是默认做法，而且依赖前一次在线启动：依赖不在 `uv` 的缓存里时（还没下载过，或已被清理），路由器无法以这种方式启动。

## 在 Coding Agent 中注册

使用 coding agent 内置的 `/mcp add` 命令（或等效操作），以 **stdio** 方式添加路由器。命令填写：

```
uv run /path/to/jetbrains-mcp-servers-router/router.py
```

就这样即可：这条命令直接写进 agent 的配置，之前不需要先运行什么。agent 第一次启动路由器时，`uv` 会拉取依赖（网络较慢时见[快速开始](#快速开始)）。

具体的 `/mcp add` 语法请参考你所使用的 coding agent 文档。

如果开发过程中额外启动了新的 JetBrains IDE，或者某个 IDE 重启后 MCP 端口发生变化，可以在 coding agent 中执行 `/mcp reload`（或等效操作）刷新 MCP tool 列表。

### Codex

在 `~/.codex/config.toml` 中将路由器配置为 stdio MCP Server：

```toml
[mcp_servers.jetbrains-mcp]
command = "uv"
args = ["run", "/path/to/jetbrains-mcp-servers-router/router.py"]
startup_timeout_sec = 600
tool_timeout_sec = 600
```

`startup_timeout_sec` 控制 Codex 等待路由器启动、初始化并返回工具列表的时长。`tool_timeout_sec` 仅作用于注册完成后的单次工具调用，不能延长启动超时。修改此配置后需要重启 Codex session，才能重新建立 MCP 工具目录。

## 环境变量

| 变量 | 配置键 | 默认值 | 说明 |
|------|--------|--------|------|
| `JBMCP_PORT_START` | `portStart` | `64342` | 探测起始端口 |
| `JBMCP_PORT_COUNT` | `portCount` | `10` | 连续探测的端口数量（至少为 1） |
| `JBMCP_HOST` | `host` | `127.0.0.1` | IDE 主机地址 |
| `JBMCP_CACHE` | `cachePath` | `~/.jetbrains-mcp-router/cache.json` | 路由缓存文件路径 |
| `JBMCP_DEFAULT_PROJECT` | `defaultProject` | — | CWD 未知时的兜底项目路径 |
| `JBMCP_CONNECT_TIMEOUT` | `connectTimeout` | `1.5` | HTTP 连接超时时间，单位秒 |
| `JBMCP_READ_TIMEOUT` | `readTimeout` | `60` | 默认 HTTP 读取超时时间，单位秒；设为 `0`、`none`、`off` 或 `disabled` 可禁用 |
| `JBMCP_WRITE_TIMEOUT` | `writeTimeout` | `10` | HTTP 写入超时时间，单位秒 |
| `JBMCP_POOL_TIMEOUT` | `poolTimeout` | `5` | HTTP 连接池超时时间，单位秒 |
| `JBMCP_TIMEOUT_GRACE` | `timeoutGrace` | `5` | 从 tool 的 `timeout` 参数推导 router timeout 时额外增加的秒数 |
| `JBMCP_PROBE_TIMEOUT` | `probeTimeout` | `10` | 单次路由探测（`get_repositories`）和 `tools/list` 的读取超时时间，单位秒；设为 `0`、`none`、`off` 或 `disabled` 可禁用，禁用后 `tools/list` 按 `JBMCP_READ_TIMEOUT` 处理 |
| `JBMCP_PROBE_BUDGET` | `probeBudget` | `60` | 探测超时或失败时的重试总时长，单位秒；设为 `0`、`none`、`off` 或 `disabled` 则不限时长 |
| `JBMCP_DEBUG` | `debug` | `false` | 设为 `1` 开启 debug 日志 |
| `JBMCP_LOG_FILE` | `logFile` | `~/.jetbrains-mcp-router/router.log` | 日志文件路径（同时写入 stderr 和文件）；设为空字符串可关闭文件日志 |
| `JBMCP_CONFIG` | — | `~/.jetbrains-mcp-router/config.json` | 配置文件路径 |
| `JBMCP_AUTO_DISCOVER_PORTS` | `autoDiscoverPorts` | `false` | 从已安装 IDE 的配置中读取要探测的端口，而不是扫描端口范围；见[端口自动发现](#端口自动发现) |
| `JBMCP_JETBRAINS_CONFIG_DIR` | `jetbrainsConfigDir` | — | IDE 配置所在目录，供端口自动发现使用（默认：当前平台的标准 JetBrains 目录） |
| `JBMCP_DENY_TOOLS` | `denyTools` | 无 | 路由器不对客户端开放的工具名，逗号分隔；见[工具排除](#工具排除) |
| `JBMCP_AUTO_OPEN` | `autoOpen` | `false` | 为以前打开过、当前没打开的项目启动 IDE；需要在配置文件里写 `openCommands`；见[自动打开](#自动打开) |
| `JBMCP_OPEN_TIMEOUT` | `openTimeout` | `150` | 等待启动后的 IDE 打开项目的秒数 |
| `JBMCP_OPEN_SETTLE_SECONDS` | `openSettleSeconds` | `5` | IDE 打开项目之后，再让它加载项目的时间，单位秒；设为 `0`、`none`、`off` 或 `disabled` 则不等待 |
| `JBMCP_TOOLS_CACHE` | `toolsCachePath` | `~/.jetbrains-mcp-router/tools.json` | 保存最近一次工具列表的文件，供没有 IDE 在运行时使用；见[路由机制](#路由机制) |

## 配置文件

同样的设置也可以写在一个 JSON 文件里，让配置跟着路由器走，而不用复制到每个 coding agent 的环境变量中。除非 `JBMCP_CONFIG` 另有指定，文件位于 `~/.jetbrains-mcp-router/config.json`：

```json
{
  "portStart": 64342,
  "portCount": 10,
  "readTimeout": 120,
  "logFile": "/path/to/router.log"
}
```

- **优先级**：环境变量 → 配置文件 → 内置默认值。已设置的环境变量始终优先于配置文件，因此它仍是临时覆盖单个设置的快捷方式。没有配置文件时，路由器的行为与只有环境变量时完全一致。
- **类型**：文件是 JSON，每个值都必须使用与上面示例相同的 JSON 类型，而不是环境变量里的文本写法。`"portStart": "64342"` 会被拒绝；可以禁用的设置，在配置文件里写 `null`，对应环境变量里的 `none`（如 `"readTimeout": null`）。
- **写错只告警、不中断**：未知键或无效值会记录一条 warning，该设置回落到默认值；整个文件不是合法的 JSON 对象时，文件被忽略。这些 warning 在启动时输出一次，写入 stderr 和日志文件。无效的**环境变量**仍会和以前一样让路由器启动失败。
- **路径**按原样使用，不展开 `~`，与环境变量的行为一致。
- **仅限配置文件**：`openCommands`（启动各 IDE 的命令）和 `ideForProject`（为项目指定 IDE）的值是对象，没有对应的环境变量；见[自动打开](#自动打开)。

## 端口自动发现

默认关闭。开启后，路由器根据本机安装了哪些 IDE 来确定要探测的端口，而不是从 `portStart` 起连续扫描 `portCount` 个。

`JBMCP_AUTO_DISCOVER_PORTS` 设为 `1`、`true`、`yes` 或 `on` 时开启，设为 `0`、`false`、`no` 或 `off` 时关闭。与其他设置一样，环境变量优先于配置文件，所以配置文件里开着时，也可以用它关闭。

默认的 10 个连续端口覆盖不到所有 IDE。JetBrains 各产品的内置 MCP Server 各用一个端口：IntelliJ IDEA 是 64342，之后每个产品递增 20，即 CLion 64362、DataGrip 64402、GoLand 64422、PhpStorm 64442、PyCharm 64462、Rider 64482、RubyMine 64502、RustRover 64522、WebStorm 64542。其中只有前几个落在 64342–64351 之内。

```json
{
  "autoDiscoverPorts": true
}
```

开启后，路由器每次需要端口时（为工具调用路由、获取工具列表），都会查看 JetBrains 配置目录并取：

- 每个已安装 IDE 的默认端口，**除非**该 IDE 最新版本号的配置目录明确关闭了 MCP Server（`options/mcpServer.xml` 里有 `enableMcpServer="false"`）；
- 该 IDE 任一版本的设置里记录过的端口，因为 IDE 发现默认端口被占用时会改用别的端口，并把新端口记录下来。

每次重新读取目录，路由器才能在不重启的情况下跟上 IDE 的端口变化。如果你自己设置了 `portStart` 或 `portCount`（环境变量或配置文件），说明你就是要这个范围，路由器会保留它并不再做自动发现。配置文件里被拒绝的值（见[配置文件](#配置文件)）不算数：此时生效的是默认范围，自动发现保持开启。

配置目录就是 JetBrains 在各平台使用的那个：macOS 上是 `~/Library/Application Support/JetBrains`，Linux 上是 `$XDG_CONFIG_HOME/JetBrains`（通常是 `~/.config/JetBrains`），Windows 上是 `%APPDATA%\JetBrains`。目前只在 macOS 上验证过；如果你的目录不在那里，用 `jetbrainsConfigDir` 指定。

## 工具排除

有些 JetBrains 工具最好别交到 agent 手里，比如 `execute_tool` 会在 IDE 里执行终端命令和运行配置。`denyTools` 在路由器这一侧把指定工具去掉，经路由器接入的任何 agent 都用不了它们：

```json
{
  "denyTools": ["execute_tool"]
}
```

被排除的工具对客户端来说两个方向都不存在：工具列表里没有它，硬要调用会得到一个报错（`isError: true`），说明它已被排除。拒绝发生在任何路由之前，所以这种调用既到不了 IDE，也不会让路由器去找 IDE。

这份列表只作用于客户端看得到、调得到的东西。路由器自己发给 IDE 的请求不受影响——它靠 `get_repositories` 判断哪个 IDE 打开了项目——所以即使把 `get_repositories` 列进去，路由也照常工作。

不配置就不排除任何工具；用环境变量时工具名以逗号分隔（`JBMCP_DENY_TOOLS=execute_tool,another_tool`）。

## 自动打开

默认关闭。开启后，「没有 IDE 打开这个项目」不再意味着调用失败：只要某个 IDE 以前打开过该项目，路由器就启动这个 IDE，等它把项目打开后再转发调用。等待发生在路由器里，agent 只发一次调用、拿到一次结果。

`JBMCP_AUTO_OPEN` 设为 `1`、`true`、`yes` 或 `on` 时从环境变量开启，设为 `0`、`false`、`no` 或 `off` 时关闭。与其他设置一样，环境变量优先于配置文件，所以配置文件里开着时，也可以用它关闭。

路由器无从推断该怎么启动 IDE，所以启动命令要写在配置文件里：

```json
{
  "autoOpen": true,
  "openCommands": {
    "GoLand": ["open", "-g", "-na", "/path/to/GoLand.app/Contents/MacOS/goland", "--args"],
    "PyCharm": ["/path/to/pycharm.sh", "{project}"]
  }
}
```

- **命令**按原样执行，不经过 shell。项目目录作为独立的一个参数传入：替换写成 `{project}` 的那个参数；没有这个占位符时追加在末尾，macOS 上的 `open … --args` 和其他平台上的可执行文件都是这种用法。macOS 上的 `-g` 让 IDE 不抢到前台。
- **只处理 IDE 认识的项目。** 依据是各 IDE 的最近项目列表。从没被任何 IDE 打开过的目录不会被启动任何东西，仍然直接得到「No JetBrains IDE found」错误。IDE 欢迎页里隐藏的条目、IDE 的内部条目，以及已经不存在的目录都不算。
- **打开的是项目根目录**，不是调用时给的那个路径：调用的是项目里的子目录时，打开的是它所属的项目——把子目录交给 IDE 会让它新开一个项目。
- **选哪个 IDE**（多个 IDE 都打开过时）：`ideForProject` 为该项目指定的那个；否则是当前正在运行的那个；否则是最近用过的那个。

  ```json
  { "ideForProject": { "/path/to/project": "GoLand" } }
  ```

  名称即各 IDE 配置目录的名字：`IntelliJIdea`、`CLion`、`DataGrip`、`GoLand`、`PhpStorm`、`PyCharm`、`Rider`、`RubyMine`、`RustRover`、`WebStorm`。
- **等待**最长 `openTimeout`（150 秒），不受探测总预算约束：刚启动的 IDE 响应慢、还会答错，所以这段时间里的拒绝和超时都不算数。只询问这个 IDE 自己的端口，并每隔几秒重读它的设置，因为 IDE 发现默认端口被占用时会换一个端口。它打开项目之后，路由器再等 `openSettleSeconds`（5 秒）让它加载。这不代表索引已经完成，所以打开项目的那次调用会在 `content` 末尾多出一个独立的文本块，说明项目刚打开、结果可能不完整。IDE 自己返回的各个内容块和 `structuredContent` 原样透传。
- **随后通知客户端**工具列表已变更，因为新启动的 IDE 可能带来自己的专属工具。客户端是否重新拉取列表由客户端决定。
- **一个 IDE 都没运行的首次启动**需要先有一个工具可调，而客户端是在连接时取工具列表的。这份列表来自各 IDE；没有 IDE 运行时，来自最近一次有 IDE 应答时的那份。如果一个 IDE 都还没应答过，就没有这样的列表，此时开启自动打开的路由器会拿出自己唯一的一个工具 `open_project` 来顶上。它接收 `projectPath`，为该项目做的事正是你想调的那个工具调用会做的：启动以前打开过该项目的 IDE，等它打开项目；随后 IDE 的工具取代 `open_project`，并通知客户端重新拉取列表，之后就可以调用想要的工具了。这个工具只在没有 IDE 应答、也没有保存过列表时出现；自动打开关闭时，取工具列表仍然报「No JetBrains IDE found」。
- **失败时**，调用以报错结束，并说明原因：要么 IDE 没在时限内打开项目——通常是 IDE 里弹了对话框在等人，比如询问是否信任该项目；要么启动命令以非零状态退出。每次调用只启动一次 IDE，同一项目的并发调用共用这一次启动。`openCommands` 里没有命令的 IDE、或内置 MCP Server 被显式关闭的 IDE，根本不会启动，错误信息会说明原因。自动打开关闭时，「No JetBrains IDE found」错误会指出最近是哪个 IDE 打开过该项目。

项目必须已被该 IDE 信任，否则 IDE 会弹窗询问而不打开。打开项目的那次调用，耗时是打开过程的时长再加上工具自身的耗时，所以开启自动打开后，客户端的单次工具调用超时必须容得下 `openTimeout` 加 `openSettleSeconds`，默认共 215 秒。

自动打开不依赖端口自动发现。启动 IDE 之前，路由器会先直接询问这个 IDE 自己的端口，所以项目若正开在该 IDE 上、只是端口不在扫描范围内，会被直接路由过去，而不会再次启动。这次询问受探测时限约束；IDE 始终给不出确定答复时，按「繁忙」而不是「已关闭」处理：不启动任何东西，调用以[探测繁忙的 IDE](#探测繁忙的-ide)一节所说的「IDE 繁忙」错误失败。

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
2. **后续调用** — 优先查缓存。若缓存中的 IDE 明确答复已不再包含该项目（如 IDE 重启后端口发生变化），则自动失效并重新发现。
3. **工具列表** — 返回所有响应 IDE 的工具并集，IDE 专属工具全部可用。一个 IDE 都不响应时，用最近一次拿到的并集顶上，并按当前的 `denyTools` 过滤。客户端因此可以在任何 IDE 启动之前就开始工作：它能拿到工具列表，第一次调用就可以是启动 IDE 的那一次（见[自动打开](#自动打开)）。没有 IDE 响应、也没有保存过列表时，就拿不出任何 IDE 的工具：开启自动打开时，由路由器自己的 `open_project` 顶上（见[自动打开](#自动打开)）；关闭时，报「No JetBrains IDE found」。
4. **项目未打开** — 开启自动打开后，以前打开过的项目会被重新打开：路由器启动对应的 IDE，等它打开项目后转发调用。
5. **工具结果** — IDE 返回的 `isError` 标志和 `structuredContent` 原样透传，IDE 侧的失败（工具不存在、`projectPath` 被拒绝）会以调用失败的形式到达 agent，而不是"成功 + 错误文本"。`text`、`image`、`resource` 内容块按原类型转发，其余类型整体包装为 JSON 文本块。

### 探测繁忙的 IDE

每次路由探测（`get_repositories`）都使用自己较短的读取超时 `JBMCP_PROBE_TIMEOUT`，而不是工具调用的读取超时。一次探测有三种结果：

| 应答 | 含义 | 路由器的处理 |
|------|------|-------------|
| IDE 接受 `projectPath` | 项目在该 IDE 中打开 | 路由到它 |
| 连接被拒、IDE 拒绝 `projectPath`、HTTP 401 | 该端口没有 IDE，或它没有打开该项目 | 跳过该端口 |
| 读取超时、连接被 IDE 断开、HTTP 5xx | 不确定：IDE 可能只是繁忙 | 在 `JBMCP_PROBE_BUDGET` 时限内重试 |

重试是为了让响应慢的 IDE 仍可被路由：只要在时限内应答，就照常路由。若时限耗尽仍无应答，路由器**不会**把沉默当作"项目已关闭"，而是保留缓存条目，并以「IDE 繁忙」错误让本次调用失败，不重新扫描全部端口，agent 稍后重试即可。

过载的 IDE 不只是不再应答，还可能进一步一建立连接就断开、拒绝连接，或来不及接受连接。连接被断开说明端口上有东西，所以不论在哪个端口、哪种平台上，这都按「不确定」处理。只要已知端口背后有 IDE，连接被拒或连接超时同样按「不确定」处理，探测继续重试：一是同一次探测此前已有一次结果不确定；二是在 Windows 以外的平台上，路由器已与其建立会话的端口出现连接超时而不是被拒（Windows 上空端口也是这种表现，所以那里不算）。除此之外的连接被拒都表示端口上没有东西，已退出的 IDE 与繁忙的 IDE 正是靠这一点区分的。因读取超时或连接被断开而失败的探测，只在时限耗尽时告警一次，而不是每次尝试都告警；HTTP 错误状态码则是每次出现都记录一条。

该超时覆盖一次完整的尝试，包含会话握手：端点在握手阶段卡住时只消耗一次超时，而不是两次。`tools/list` 也使用同一超时，因为它会被发到每个候选端口；探测超时禁用后，`tools/list` 按 `JBMCP_READ_TIMEOUT` 处理。

返回 `401` 的端口是 IDE 的受限端点（需要授权 token），会被静默跳过。

## 缓存说明

路由缓存默认存储在 `~/.jetbrains-mcp-router/cache.json`（可用 `JBMCP_CACHE` 覆盖）。格式为归一化项目路径 → IDE URL 的映射。每次使用时会校验缓存有效性，过期条目自动替换。

多个 coding agent 可以同时运行路由器，各自一个进程，它们共用这一个缓存文件。因此进程从不用自己内存里的路由去覆盖整个文件，而是先加锁（同目录下的 `cache.json.lock` 文件），只把本次新学到或忘掉的那一条路由应用到文件当时的内容上，再原子地换入：新内容先写到缓存旁边的临时文件，再由它替换缓存文件。别的进程存下的路由会保留；别的进程已丢弃的路由，不会被仍然记得它的进程带回来。缓存文件损坏时按空处理，在下次变更时重写。等待锁期间，路由器的其他请求不受阻塞。

最近一次的工具列表以同样的方式保存在 `~/.jetbrains-mcp-router/tools.json`（可用 `JBMCP_TOOLS_CACHE` 覆盖）：同样有锁文件，同样先写临时文件再改名换入。在运行的每个 IDE 都给出了自己的列表时，它整份写入，因为这是一份完整的列表而不是一条条路由，所以最后拿到列表的进程说了算。某个 IDE 在运行却没在时限内应答时，它可能有专属工具，所以缺了它的这份列表不会直接覆盖文件：而是在锁内并入文件当时的内容，各 IDE 这次给出的工具优先，其余保留。保存的是未过滤的并集，`denyTools` 在列表交出去时才应用，所以之后新排除的工具同样不会从保存的列表里透出去。文件不存在或损坏时视为没有列表。

## 许可证

[Apache License 2.0](LICENSE)
