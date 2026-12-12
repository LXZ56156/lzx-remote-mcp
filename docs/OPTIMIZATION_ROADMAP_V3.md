# LZX Remote MCP 深度体检报告与 V3 极致优化路线图

> 生成日期：2026-12-12  
> 适用项目：`D:\projects\lzx-remote-mcp`  
> 调研基线：本机 8 工具 + 3 子系统实测、Desktop Commander Remote MCP v0.3.5 同机对比、2025–2026 主流开源 Coding Agent / MCP 架构深度调研。

---

## 1. 全网开源方案调研与取长补短（调整原方案的关键依据）

在落地修复与升级前，调研了 2025–2026 年代表性开源项目与官方最佳实践，提炼出 6 项可直接复用的工程模式，并**纠正了原初步方案中的 1 项潜在踩坑**：

| 调研对象 / 来源 | 核心亮点与实测结论 | 对 LZX Remote MCP 的取舍与吸收 |
| :--- | :--- | :--- |
| **`TiM00R/powershell-terminal-mcp`**<br>(`pywinpty` + `pwsh` 持久 ConPTY) | 1. 覆盖 `prompt` 用**不可见 OSC 转义序列**发射完成标记与退出码，彻底隔离命令回显与真实 stdout；<br>2. 针对 `pytest` 等长输出内置面向 LLM 的智能摘要过滤。 | **全盘吸收**：修复 `shell_pool.py` 的 PSReadLine 回显污染与多行吞行；在 `shell_run` 增加按命令类型的轻量输出摘要器（默认保留失败堆栈，支持 `raw=True` 取全量）。 |
| **`rtk-ai/rtk` (Rust Token Killer)**<br>与 **`context-mode`** | 核心哲学：**"Suppress successful output, surface failures"**；通过过滤/分组/去重/截断将 `git status`/`git log`/`pytest`/`vitest` 输出压减 70–99%；2026 基准同时提示不可对需精确内容的输出盲目压缩。 | **选择性吸收（零编译 Python 实现）**：不在 LZX 装 Rust/Cargo，在 `shell_pool.py` 内置轻量 Python 过滤器，仅对 `pytest`/`git status`/`npm`/`vitest` 折叠冗余成功行，且始终保留 `Error`/`Traceback`/`FAILED` 上下文与原始输出开关。 |
| **`Claude Code Edit` + `Aider` + `Codex apply_patch` + `dsh-tool-edit` + `codemcp`** | 1. **Aider 实测**：关闭空白/缩进容错匹配会导致编辑失败率暴增 **9 倍**；<br>2. **Claude Code 纪律**：多处匹配必须**严格拒绝**，防止静默误改；<br>3. **`dsh-tool-edit` CAS 快照**：`read_file` 记录 `mtime + hash`，写入前校验防并发覆盖；<br>4. **`codemcp` 回滚安全**：改前保留快照支持一键撤销。 | **四合一融合进 `write_or_edit_file`**：<br>- 严格精确匹配优先 → 仅在唯一命中时降级到空白容错匹配，多处命中一律拒绝并返回 `difflib` 字符级 diff；<br>- 内存记录已读文件 `mtime_ns + sha256[:8]` 做 CAS 冲突预警；<br>- 保留最近 20 次编辑前原文环状快照，支持一键回滚。 |
| **`googleads/google-ads-mcp` (Google 官方)**<br>与 **FastMCP 4.2.x 文档** | **关键纠偏**：明确警告 **不要在共享端点盲目开启 `stateless_http=True`**，因为这会移除 legacy GET SSE 通道并破坏部分 MCP 2025 客户端兼容；正确做法是**保留默认 Stateful Streamable HTTP**，配合 FastMCP 4.2 的 `session_idle_timeout` 自动回收闲置会话，并关闭无用的 `listChanged` / `subscriptions/listen`。 | **直接修正原 P1 方案**：放弃盲切 `stateless_http=True`，改为配置 `session_idle_timeout` + 禁用无用的变更订阅通道，既消除会话堆积，又 100% 兼容 Gemini Web 2025/2026 双协议栈。 |
| **`oraios/serena` (2026 新版)** | 新版 `activate_project` 等工具强制要求 `session` 参数（需先调用 `initial_instructions` 获取会话 ID），导致远程 Agent 首次调用额外多走 1 轮 RTT 且易报错。 | **网关侧透明托管**：`LazySerenaManager` 在冷启动 Serena 子进程后，内部自动调用一次 `initial_instructions` 提取并缓存 `session_id`，后续 `serena_*` 调用未显式传 `session` 时自动注入。 |
| **MCP `2025-11-25` Tasks 规范** | 引入实验性 `tasks/get` 异步长任务轮询状态机，但目前各云端客户端（含 Gemini Web）支持度尚未统一。 | **务实渐进**：当前继续用 `shell_run`（35s 同步 + 自动转后台）与 `call_subtool(steps=[...])` 本地批处理管线压榨 RTT，待 Gemini Web 正式支持 MCP Tasks 后再平滑接入。 |

---

## 2. Lzx Remote Mcp vs Desktop Commander Remote Mcp 实测对比

| 维度 | Lzx Remote Mcp（自托管） | Desktop Commander Remote Mcp（v0.3.5） | 结论与差距 |
| :--- | :--- | :--- | :--- |
| **月度配额与成本** | **无上限**（仅耗自有 `zgo-hk` VPS 带宽） | 固定配额（实测当月仅剩 **44%**） | Lzx 完胜 |
| **长命令执行** | 35s 默认同步等待（上限 300s），实测 4s 命令 **1 次完成** | 远程硬截断 **3 秒**，实测 4s 命令被迫转后台轮询 | Lzx 完胜 |
| **Shell 持久态** | 命名 ConPTY 会话，保留 `cwd`/环境变量/`venv` + Ctrl+C | 需手动维护 PID + `interact_with_process` | Lzx 架构领先（修完 P0-1 后完胜） |
| **看图与截屏** | WebP 压缩 + 10 分钟 HTTPS 短链，实测全屏 580KB→60KB 仅 **437ms** | 原图 Base64 裸传（8MB PNG 膨胀至 23.4MB 超限），无截屏/剪贴板直读 | Lzx 降维打击（30–200×） |
| **浏览器 / 桌面 / LSP** | `codex-browser`（Edge 真实登录态 1ms 管道）+ `codex-cua` + 懒加载 `Serena` | 无 | Lzx 独有王牌 |
| **文件与富文档能力** | 原子批改 `edits` + 改后语法/git 校验；缺反向 tail、批量多文件读、PDF/DOCX/XLSX 抽取 | 支持 `offset=-N` 反向读尾、`read_multiple_files`、深度目录树、PDF/DOCX/XLSX 原生读写、失败字符 diff | **DC 当前更成熟，V3 重点补齐反超** |
| **工具上下文占用** | **8 个工具**（5 直通 + 3 元工具折叠 51 子工具） | **30+ 工具**，高上下文占用 | Lzx 完胜 |

---

## 3. 深度实测发现的全部待修复 Bug 与优化清单

> 所有任务严格遵守 `AGENTS.md` 红线：**对外暴露工具数维持 8 个不变**（不靠堆工具数量，通过复合参数与网关内部编排升级）、**零编译原则**、**HY2 零干扰**。

### 阶段一：P0 紧急止血（直接消除实测 Bug）

- [x] **P0-1：彻底重构 `shell_run` ConPTY 隔离与多行执行**（`gateway/shell_pool.py`）
  - **实测问题**：PSReadLine 每次重绘 8–10 帧命令回显污染 `output`；多行命令第一行输出被静默吞掉；OSC 窗口标题 `0;C:\Program Files\PowerShell\7\pwsh.EXE` 残留进输出。
  - **改造要点**：
    1. 会话初始化时执行 `Remove-Module PSReadLine -ErrorAction SilentlyContinue` 并设置纯空 prompt；
    2. 将用户命令 UTF-8 Base64 编码后通过单行 `& ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('...'))))` 执行，100% 支持多行脚本、引号与 here-string；
    3. 借鉴 `powershell-terminal-mcp`，使用不可见 OSC 序列或拼接式动态 marker（`Write-Output ('__LZX_START_' + '{token}__')`）彻底杜绝回显误匹配；
    4. 增强 `ANSI_ESCAPE_RE` 彻底清除 OSC 标题（`\x1b]0;...\x07` / `\x1b]...\x1b\\`）及残留控制字符。
  - **验收标准**：单行/多行/含引号/`$env:` 持久化/4s 长命令/`exit_code != 0` 输出 100% 干净零回显、零标题残留、零丢行。

- [x] **P0-2：修复 `search_files(mode="files")` 忽略 `glob` 与隐藏文件不可见**（`gateway/core_tools.py`）
  - **实测问题**：`mode="files"` 传 `glob="*.py"` 仍返回 `pyproject.toml` 和 `uv.lock`；`.secrets`、`.gitignore` 无法被检索。
  - **改造要点**：
    1. `fd` 分支补上 `if glob: cmd.extend(["--glob", glob])`；
    2. 新增 `include_hidden: bool = False`（`rg` 传 `--hidden --glob '!.git'`，`fd` 传 `--hidden --exclude .git`）；
    3. 同步更新 `rg` 的 `--fixed-strings` 开关（`literal: bool = False`），避免搜代码特殊符号时手动转义正则。
  - **验收标准**：`search_files(mode="files", glob="*.py")` 仅返回 `.py` 文件；`include_hidden=True` 可见 `.gitignore`。

- [x] **P0-3：子工具元数据与路由表内存缓存**（`gateway/server.py`）
  - **实测问题**：每次 `search` / `get_schema` / `call_subtool` 都重复调用 `await sub_hub.list_tools()` 跨 stdio 轮询全部代理。
  - **改造要点**：启动后（或首次查询时）构建 `dict[str, ToolMeta]` 内存缓存，支持 `refresh: bool = False` 按需重载；`call_subtool` 校验走 O(1) 字典查找。
  - **验收标准**：连续调用 `search` / `get_schema` 延迟降至 <5ms，不再触发代理重复 `list_tools`。

### 阶段二：P1 原子能力满配与 IDE 级编辑闭环（补齐并超越 Desktop Commander）

- [x] **P1-1：`write_or_edit_file` 升级为工业级编辑闭环**（`gateway/core_tools.py`）
  - **改造要点**：
    1. **换行符与 BOM 保护**：读写时自动探测原文件 `\r\n` vs `\n` 及 UTF-8 BOM，使用 `newline=""` 原样写回，杜绝污染 LF 仓库 `git diff`；
    2. **Aider/Claude Code 融合匹配瀑布**：严格精确匹配 → 仅在唯一命中时降级到忽略行首尾空白漂移匹配；多处命中一律拒绝；匹配失败时用 `difflib` 返回最接近片段行号与字符级 diff；
    3. **Observed-File CAS 保护 + 轻量 Undo 快照**：与 `read_file` 共享内存快照表（`mtime_ns + sha256[:8]`），检测外部并发修改并告警；写入前缓存最近 20 次修改前原文，支持 `mode="undo"` 一键回滚；
    4. **强校验升级**：`_run_quick_verify` 扩展支持 `.js/.mjs`（`node --check`）、`.yaml/.yml`（如有 `yaml`），并直接返回精简 3 行上下文 unified diff。

- [x] **P1-2：`read_file` 升级为全能批量/反向/树形/富文档读取器**（`gateway/core_tools.py`）
  - **改造要点（零新增顶层工具）**：
    1. **反向读取（tail）**：支持 `start_line < 0`（如 `start_line=-50` 读取最后 50 行），大文件采用从尾向前分块读取；
    2. **单次 RTT 批量读**：新增可选参数 `paths: list[str] | None = None`，一次调用读取多个文件并按总 `max_chars` 预算均分防爆；
    3. **深度目录树**：当 `path` 为目录时，支持 `depth: int = 2` 输出带 `[DIR]`/`[FILE]` 标记的目录树（自动跳过 `.git`、`node_modules`、`.venv`、`__pycache__`，单子目录超 100 项自动折叠提示），并在 docstring 中明确写出；
    4. **富文档文本抽取**：对 `.pdf` / `.docx` / `.xlsx`（如本地 Python 已有 `pypdf`/`python-docx`/`openpyxl`）自动抽取结构化文本/表格摘要，缺失依赖时给出清晰提示。

- [x] **P1-3：Serena LSP `session` 透明自动托管**（`gateway/lazy_serena.py`）
  - **实测问题**：首次调用 `serena_activate_project` 因缺少隐藏必填字段 `session` 报错。
  - **改造要点**：在 `LazySerenaManager._ensure_started_locked()` 启动 Serena 后，内部自动调用一次 `initial_instructions` 正则提取 `session_id` 并缓存；后续 `call_tool` 若目标工具 Schema 要求 `session` 且调用方未传，自动注入缓存的 `session_id`。

- [x] **P1-4：StreamableHTTP 会话优雅回收（按 Google 官方经验纠偏）**（`gateway/server.py`）
  - **实测问题**：`gateway.log` 显示短时间新建大量会话，且网关重启后旧 Session ID 触发 404。
  - **改造要点**：**保留默认 Stateful Streamable HTTP（不盲开 `stateless_http=True`）**，通过 FastMCP 4.2 `http_app` 配置合理的 `session_idle_timeout` 自动回收过期会话，并确认关闭无用的 `listChanged` / `subscriptions/listen` 避免空挂 SSE 流。

### 阶段三：P2 消除远程 RTT 与智能输出降噪（逼近本地 Agent 0 延迟体感）

- [x] **P2-1：`call_subtool` 支持本地批处理管线 `steps`**（`gateway/server.py`）
  - **改造要点**：在 `call_subtool` 增加可选参数 `steps: list[dict[str, Any]] | None = None` 与 `stop_on_error: bool = True`，允许单次远程 RTT 在本机毫秒级串行执行多步子工具（如「浏览器导航 → 等元素 → 截屏」或「Serena 激活 → 查符号 → 找引用」），将 3–4 轮对话压成 1 轮。

- [x] **P2-2：`shell_run` 内置 RTK 风格智能输出降噪**（`gateway/shell_pool.py`）
  - **改造要点**：新增 `compact: bool = True` 参数，借鉴 `rtk-ai/rtk`「压制成功噪音、突出失败信号」哲学：
    - 当输出触发截断或匹配 `pytest` / `vitest` / `git status` / `npm run build` 模式时，优先保留 `FAILED`、`Error`、`Traceback`、`AssertionError` 及其上下文，折叠冗长的 `PASSED` 列表与进度条；
    - 保留 `compact=False` 开关确保需要逐字原始输出时零信息损失。

- [x] **P2-3：项目上下文一键感知（内化 `pack_project.py` 思路）**（`gateway/core_tools.py`）
  - **改造要点**：`read_file` 读取含 `.git` 的项目根目录时，可选附带 `git status -sb`、最近 3 条 commit 及 `AGENTS.md`/`README.md` 存在标识，让 Agent 进入项目第 1 轮即可建立完整上下文。

### 阶段四：P3 生产级运维加固与工作流切换

- [x] **P3-1：ConPTY 会话池闲置 GC 与 `/healthz` 增强**（`gateway/shell_pool.py`、`gateway/server.py`、`scripts/status.ps1`）
  - 为闲置超过 30 分钟的命名 ConPTY 会话增加自动回收，防止僵尸 `pwsh.exe` 累积；
  - `/healthz` 补充返回活跃 ConPTY 会话数、子工具缓存数、Serena 状态，接入 `status.ps1` 一键自检。

- [x] **P3-2：OpenSSH 隧道僵尸端口智能退避**（`scripts/tunnel_supervisor.pyw`）
  - 检测到 `remote port forwarding failed for listen port 18080` 时首次退避直接跳至 5s（配合服务端 `ClientAliveInterval 15` 等待旧端口释放），减少 `tunnel.log` 刷屏。

- [ ] **P3-3：同步刷新 Gemini 连接指令与个人工作流技能**（本地 `e2e_verify.py` 扩充与全量验收已完成；待在 Gemini 网页端刷新连接并切换云端 `local-agent-workflow` 技能）
  - 在 Gemini 网页端刷新 Lzx Remote Mcp 连接，清除旧缓存指令中残留的 `run_python_batch` / `execute` 描述；
  - 将 `e2e_verify.py` 扩充覆盖 P0–P2 新用例（多行 ConPTY、无回显断言、`fd --glob`、LF/CRLF 保留、Serena 自动 session、批处理管线）；
  - 全量验收通过后，更新个人技能 `local-agent-workflow`，将默认主力正式从 Desktop Commander 切换为 Lzx Remote Mcp（DC 保留为应急冷备）。
