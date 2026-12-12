# 项目进度跟踪（`lzx-remote-mcp`）

最后更新：2026-12-12

## 里程碑总览

- [x] **M0：现状排查与实测基准（2026-12-12）**
  - 完成 LZX 本机运行时、三台 VPS（`zgo-hk`、`vps-do`、`huawei-app`）带宽/延迟/端口盘点与 8.98 MB 真实 PNG 压缩实测。
  - 完成本地已有 `codex-cua` / `codex-browser` 与开源方案对比，确认直接复用本地王牌组件。
  - 锁定零域名（`zgo-hk` Let's Encrypt 6 天 IP 证书）、免装 Cargo/Go、混合直通 + `CodeMode`（~10 工具防爆上下文）最终 v2.1 架构。
  - 已同步更新 Google Doc《LZX 自托管最强 Remote MCP 架构与部署方案》并建立本地项目文档体系与配置模板。
- [x] **M1：`zgo-hk` 边缘节点部署（2026-12-12 实测通过）**
  - 备份 UFW 规则并放行 `80/tcp`、`443/tcp`（禁用 Caddy HTTP/3 彻底避开 UDP 443，HY2 零影响）。
  - 安装预编译 Caddy v2.11.9，自动签发 Let's Encrypt 6 天 `shortlived` IP 证书（`Issuer: Let's Encrypt YE1`、`ECDSA P-256 / prime256v1`、IP SAN `38.175.199.237`，`openssl s_client -verify_return_error` 通过）。
  - 部署 `/_img_upload/` 鉴权上传服务（`lzx-img-upload.service`，仅监听 `127.0.0.1:18081`）+ `/i/` 静态短链图床 + `lzx-mcp-images-cleanup.timer`（每 5 分钟清理超过 10 分钟的临时图）。
  - 配置 `/etc/ssh/sshd_config.d/99-lzx-tunnel.conf`（`ClientAliveInterval 15`, `ClientAliveCountMax 2`）防断线重连撞 `18080` 僵尸端口。
  - `hysteria-server`、`hy2-dnsmasq`、`caddy`、`lzx-img-upload`、`lzx-mcp-images-cleanup.timer` 全部 `active`。
- [x] **M2：LZX FastMCP 4.2.8 聚合网关开发（2026-12-12 实测通过）**
  - 基于本机 `uv` + `Python 3.13.12` 初始化独立环境 `gateway/`（`fastmcp[code-mode] 4.2.8`、`pywinpty`、`pillow`、`httpx[http2]`、`uvicorn`）。
  - 实现持久化 SQLite OAuth 2.1 + PKCE (`S256`) + DCR 提供器（`gateway/oauth_provider.py`），严格 **Non-rotating Refresh Token**，附带口令保护 `/oauth/consent` 授权确认页（单 IP 5 次错口令/10 分钟 `429` 防爆破限流 + 过期 token 自动清理）。
  - 实现 6 个高频直通原子工具（`shell_run` 持久 ConPTY + `interrupt=True` Ctrl+C + `$LASTEXITCODE` 归零 + 输出截断、`read_file` 单行防爆、`write_or_edit_file` 原子批改 `edits` + 改后自动校验、`search_files`、`read_image_fast` 支持文件/`clipboard`/`screen` 双模 WebP、`run_python_batch`）+ `CodeMode` 折叠 3 个元工具（`search`、`get_schema`、`execute`），对外总暴露精确为 **9 个工具**，全部 5 个只读工具已标注标准 MCP `ToolAnnotations(readOnlyHint=True, destructiveHint=False)`。
  - 实现全局 `ImageOptimizationMiddleware`（剥离 `structuredContent` 冗余 Base64 + WebP 压缩 + 10 分钟 `/i/` 短链双模输出）与 `lifespan` 优雅关闭资源回收。
- [x] **M3：本地组件集成与无窗口常驻守护（2026-12-12 实测通过）**
  - 常驻池化挂载裁剪版 `codex-browser`（65 → 14 核心工具，`CODEX_BRIDGE_NO_AUTO_FOREGROUND=1`）与 `codex-cua`（14 工具）。
  - 通过 `uv tool install --python 3.13` 零编译安装 `serena`（`claude-code` 上下文 + `tools` 接口，自动剔除 6 个冗余文件/Shell 工具，保留 23 个 LSP 语义导航/重构/记忆工具），并以 **静态 Schema 缓存零唤醒 + 按需懒启动 + 15 分钟（900s）闲置自动回收** 挂载进 `CodeMode`（`serena_*`）。
  - 因 Windows Defender 对 `rathole.exe` 触发常见误报，隧道切换为微软原生签名 `ssh.exe -N -T -R 127.0.0.1:18080:127.0.0.1:8765 zgo-hk`（由 `scripts/tunnel_supervisor.pyw` 托管，内置 `CREATE_NO_WINDOW`、2s→15s 指数退避与 10 MB 日志轮转，关闭 `2333/tcp` 进一步收敛攻击面）。
  - 注册无窗口 `pythonw.exe` 用户态计划任务 `LZX-RemoteMCP-Gateway` 与 `LZX-RemoteMCP-Tunnel`（网关内置全局子进程 `CREATE_NO_WINDOW` 补丁与 10 MB `RotatingFileHandler`，全部进程 `MainWindowHandle = 0` 零黑框）；提供一键体检脚本 `scripts/status.ps1` / `scripts/status.cmd`（支持 `-CopyPasscode`）。
- [x] **M4：端到端公网链路与 Gemini 网页端接入验收（2026-12-12 全项通过）**
  - 因 Gemini 网页端表单校验禁止裸 IP URL，已切换为 DuckDNS 独享限额域名 `https://lzx-mcp-hk.duckdns.org/mcp`（Let's Encrypt 90 天 ECDSA P-256 域名证书，有效期至 2027-03-12）；本机图床上传仍直连 `https://38.175.199.237/_img_upload/` 绕开代理回环。
  - 根据 Gemini 网页端安全策略实测反馈（拦截 `execute(code=...)` 与 `run_python_batch(code=...)`），已移除 `run_python_batch` 并将 `CodeMode` 沙箱执行器替换为声明式白名单路由 `call_subtool(tool_name, arguments)`，对外精确暴露 **8 个工具**（5 直通 + 3 发现/分发元工具，5 个只读工具均标 `ToolAnnotations`）。
  - 经 `scripts/e2e_verify.py` 全量验收通过：OAuth 2.1 Non-rotating、8 工具握手、ConPTY 持久化/6s 长命令/`interrupt=True`/输出截断、原子批改、`read_image_fast`（256ms WebP + HTTP `200` 短链 + `screen` 截屏）、`call_subtool` 调 `codex-cua`/`codex-browser`/懒加载 `Serena`、`/revoke` HTTP `200`。
- [x] **M5：V3 深度体检修复与本地 Agent 级极致优化（2026-12-12 本地全量实测通过，详见 `docs/OPTIMIZATION_ROADMAP_V3.md`）**
  - **P0 已修复并验收**：
    - `gateway/shell_pool.py`：移除 `PSReadLine`、空 prompt + init sentinel、UTF-8 Base64 点源单行执行（100% 支持多行/引号/here-string/局部变量持久化）、拼接式 marker + 增强 `ANSI_ESCAPE_RE`/控制字符/OSC 标题清洗，实测零回显、零标题残留、零丢行。
    - `gateway/core_tools.py`：`search_files` 在 `rg`/`fd`/Python 三分支统一支持 `glob`、`include_hidden=True`（跳过 `.git`）与 `literal=True`。
    - `gateway/server.py`：子工具元数据与路由表内存缓存（51 子工具，`get_schema` 含 HTTP 往返 11.1ms，`refresh=True` 按需重载）。
  - **P1/P2 已落地并验收**：
    - `write_or_edit_file`：原样保留 LF/CRLF 与 UTF-8 BOM、精确优先 + 唯一空白容错匹配瀑布、失败返回 `closest_match` diff、Observed-File CAS 并发告警、20 步 `mode="undo"` 字节级回滚、扩展 `.js/.mjs`/`.yaml/.yml` 校验与 3 行上下文 unified diff（单行超 300 字符截断）。
    - `read_file`：支持 `start_line < 0` 反向 tail（大文件尾部分块读）、`paths=[...]` 单次 RTT 批量读、递归目录树（`depth=1..6`）+ 项目根目录上下文一键感知（`git status -sb`/最近 3 条 commit/`AGENTS.md` 等），以及 `.pdf/.docx/.xlsx` 富文档抽取（缺失依赖时给出清晰提示）。
    - `gateway/lazy_serena.py`：冷启动自动调用 `initial_instructions` 提取并缓存 `session_id`，自动向 `activate_project` 等工具透明注入 `session`。
    - `gateway/server.py`：保留默认 Stateful Streamable HTTP 并显式配置 `session_idle_timeout=1800.0`；`call_subtool` 新增 `steps=[...]` 单次 RTT 本地批处理管线。
    - `gateway/shell_pool.py`：`shell_run` 新增 `compact=True` RTK 风格输出降噪（折叠冗余 `PASSED` 噪音，保留 `FAILED`/`Error`/`Traceback` 上下文）。
  - **P3 运维加固与 E2E 验收**：
    - ConPTY 会话池 30 分钟闲置自动 GC；`/healthz` 与 `scripts/status.ps1` 接入 `cached_subtools`、`conpty` 与 `serena.session_ready` 状态展示；`scripts/tunnel_supervisor.pyw` 针对 `18080` 僵尸端口转发失败自动跳至 ≥5s 智能退避。
    - 扩充后的 `scripts/e2e_verify.py` 全量通过（8 工具预算不变，公网 `https://lzx-mcp-hk.duckdns.org/healthz` 200 OK）。
  - **云端技能已同步**：已完成云端 `local-agent-workflow` 技能更新，主力切换为 Lzx Remote MCP V3 全能力（DC 保留为应急冷备）。
- [x] **M6：V4 真机审计缺陷修复与媲美本地 Agent 极致优化（2026-12-12 全量落地并公网深度压测通过，详见 `docs/OPTIMIZATION_ROADMAP_V4.md`）**
  - **P0 全部修复并验收**：
    - `scripts/tunnel_supervisor.pyw`：接入 Win32 `CreateJobObjectW` + `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`、Named Mutex 单实例锁与启动前孤儿 `ssh.exe` 自动清理；实测自动清理孤儿 PID `35228`，连续重启 3 次始终仅存 1 个 `ssh.exe`，零端口冲突。
    - `gateway/pyproject.toml`：零编译补装 `pypdf 7.3.1`、`python-docx 1.2.0`、`openpyxl 3.1.5`。
    - `gateway/shell_pool.py`：`PersistentConPTYSession` 持久化活跃命令状态机，`command=""` 轮询干净剥离 marker、更新 `cwd` 并返回 `running=False, exit_code=0`；`prompt` 改为单空格彻底消除 `PS>` 泄漏。
    - `gateway/core_tools.py`：`.py` 语法校验改为纯内存 `compile()`，彻底消除 `__pycache__` 磁盘污染。
  - **P1/P2 全部升级并深度压测优化**：
    - 全面异步化 `_gather_project_context` 与 `_run_quick_verify` 子进程调用；`read_file` >1 MB 文件改用 `itertools.islice` 流式切片防 OOM；`write_or_edit_file` 实现同目录临时文件 `os.replace` 原子写、缩进自适应容错编辑、LRU/32 MB 内存封顶及 `strict_cas=True` 硬拦截。
    - `read_image_fast` 直出 WebP 跳过 PNG 中转，并在公网实战压测中进一步消除无 EXIF 内存图 12 MB 拷贝 + 切换 `BILINEAR + method=1`，本地编码耗时从 **217 ms 降至 60–64 ms**（提速 3.4–3.6×，支持 `crop=[x,y,w,h]` 与 `all_screens`）。
    - `search_files` 统一排除 `.git`/`__pycache__`/`node_modules`/`.venv`；`call_subtool(steps=...)` 修复 `stop_on_error=False` 部分成功错误语义，支持 `$steps[i].text` / `$steps[i].json.a.b[0]` / `$prev.json.xxx` 原生类型变量传递，并自动附带非 JSON 输出的 `json_keys` 提示。
    - `read_file` 新增 `<5 ms` 轻量 `outline=True` 代码骨架视图（`.py` AST + `.ts/.js/.go/.rs/.ps1` 正则）及 `.pdf`/`.xlsx` 分页读取。
  - **P3 运维加固与公网 24 项深度模拟验收**：
    - `scripts/status.ps1` 增加根实例唯一性、孤儿 `ssh.exe` 识别与近 5 分钟 `tunnel.log` 端口转发健康检测。
    - 初始化本地 Git 仓库（严格忽略 `.secrets/`、`logs/`、`.venv/`）；扩充 `scripts/e2e_verify.py` 17 项全过；另通过公网入口 `https://lzx-mcp-hk.duckdns.org/mcp` 完成 24 项网页端深度模拟压测（并发 5 路读 636 ms、中文/Here-String、双轮询、并发会话零阻塞 673 ms、CUA 2 步变量管线 104.9 ms、Serena 2 步 LSP 管线），**0 缺陷通过**。
- [x] **M7：V5 终极优化全量落地与公网多轮深度模拟审计通过（2026-12-12，详见 `docs/OPTIMIZATION_ROADMAP_V5.md`）**
  - **P0/P1 全部落地并验收**：
    - `configs/lzx/codex-browser-allowlist.json`：补齐 `codex_user_tabs` 与深度审计发现缺失的 `codex_finalize`（浏览器子工具 14 → 16，总缓存子工具 53，对外顶层严格维持 8 工具），完整打通用户 Edge 标签接管与释放闭环。
    - `gateway/win_job.py`：抽取公共 Win32 `KILL_ON_JOB_CLOSE` Job Object 模块并接入 `gateway/server.py` 与 `scripts/tunnel_supervisor.pyw`；强杀网关实测 `codex-browser-bridge.exe`/`node.exe`/`serena.exe`/`pwsh.exe`/`OpenConsole.exe` **0 残留（100% 同步回收）**。
    - `gateway/shell_pool.py`：内置 PowerShell `[Diagnostics.Stopwatch]` 精确计时（2.5s 命令空等 4s 后轮询实测 `2517.0 ms`）、新增 `close=True` 无重建释放会话、`raw_stdin=True` 交互式 REPL（`python -i` 与 `Read-Host` 实测通过）。
    - `gateway/core_tools.py`：`mode="append"` 实现 CRLF/LF 自适应规范化 + ≤1 MB 原子写 + 完整 `undo`；全量异步卸载磁盘读写、目录树、PIL 裁剪与语法校验并加 `_STATE_LOCK` 保护（5 路并发 `read_image_fast(crop)` 下 `/healthz` 仅 **8.1 ms**）。
  - **P2/P3 全部落地并验收**：
    - `search_files` 统一 `rg`/`fd`/Python 三分支 `ignore_case`、新增 `context_lines=0..10`、取消 `--max-count 10` 硬限制；`.secrets` 加入 `TREE_SKIP_DIRS` 全链路防泄密；`docs_present` 增补 `GEMINI.md`/`docs/PROGRESS.md`/`.agent/rules`。
    - `.docx` 支持块分页（`total_blocks`/`start_block`/`end_block`/`has_more`）；`.xlsx` 支持 `#Sheet` / `#Sheet!A1:D50` / `#'Sales Data'!A1:C2` 锚点精准区域读取；`outline=True` 扩展 `.c/.h/.cpp/.hpp` 与 `.md`（跳过 fenced code block）；RTK 降噪扩展至包安装、`git diff` 与编译/Lint 诊断。
  - **公网深度模拟审计额外挖出并根治的 4 个深层问题**：
    1. 修复 `pythonw.exe` 无控制台下 `create_subprocess_exec` 缺失 `stdin=DEVNULL` 间歇性触发 `[WinError 6] 句柄无效` 的严重隐患（`core_tools.py` + `server.py` 双重兜底）。
    2. 发现 `desktop_computer_use_status` 仅预热 Node 壳未拉起 `@oai/sky` 原生二进制，升级后台静默预热为 `desktop_list_windows`，公网首次桌面调用由 **7295 ms → 306 ms**，`call_subtool` 2 步管线由 **6377 ms → 78.2 ms**。
    3. 补齐 `codex_finalize` 白名单，闭合接管用户标签后的释放路径。
    4. 为 `call_subtool(steps=...)` 新增 `$prev.num` / `$prev.int` 提取语法，单 RTT 3 步浏览器管线（`create_tab` → `evaluate` → `close_tab`）实测 **316 ms**。
  - **全量回归**：公网 `https://lzx-mcp-hk.duckdns.org` 全量 `scripts/e2e_verify.py` 20 项 100% 通过，30 项深度压测全部达标。
- [x] **M8：V6 深度审计修复与延迟/并发极致优化全量落地（2026-12-12，详见 `docs/OPTIMIZATION_ROADMAP_V6.md`）**
  - **P0/P1 全部落地并验收**：
    - `gateway/core_tools.py`：修复 `_reindent_replacement` 在 `old_text`/`new_text` 基准缩进不一致时破坏代码缩进的 P0 缺陷，并为 `_atomic_write_bytes` 新增 5 次 Windows `PermissionError` 指数退避重试。
    - `gateway/shell_pool.py`：补齐 `ANSI_ESCAPE_RE` DECSC/DECRC (`\x1b[78=>]`) 与 `raw_stdin` 首行 PyREPL 逐字回显剥离；补齐 `raw_stdin` 无前台子进程时的安全校验、`close=True` 锁保护、`active_polled_offset` 增量轮询与 `30s` REPL 等待上限。
    - `gateway/server.py`：`browser_proxy` 统一改为 `Client(StdioTransport(..., keep_alive=True))` 持久会话；新增 `codex-cua` 条件后台保活及 `/healthz` `cua_last_active_sec`；实测确认 Gemini 网页端跨轮复用 Stateful 会话 >11 分钟，保留 `session_idle_timeout=1800s`。
    - `gateway/image_middleware.py`：`httpx.Limits` 启用 `keepalive_expiry=180.0`，双模读图 + 短链上传端到端降至 **127 ms**。
  - **P2 与回归验收**：
    - `gateway/oauth_provider.py`：启用 SQLite WAL 模式、`busy_timeout=5000`、60s Token 内存缓存与 `asyncio.to_thread` 异步卸载。
    - `scripts/e2e_verify.py` 新增 V6 回归项（5c）并主动清理 `e2e` 会话，公网全量 21 项 **100% PASS**（`get_schema` **8.7 ms**、CUA 2 步变量管线 **49.5 ms**、双模读图 **127 ms**、`conpty_active=0`），并同步更新 `local-agent-workflow` 技能。
- [x] **M9：V7 深度审计修复与并发/安全/观测性全量加固（2026-12-12 全量单测 8/8 + 公网 E2E 22/22 PASS）**
  - **P0 致命缺陷修复**：
    - `gateway/core_tools.py`：补齐缺失的 `import time`，彻底消除 Windows `PermissionError` 指数退避重试分支的 `NameError` 崩溃风险。
    - `gateway/shell_pool.py`：修复 `$LASTEXITCODE = $null` 时 PowerShell 退出码拼入空字符串导致 `end_re` 失配卡死超时的缺陷（改为安全判断 `$LASTEXITCODE` 与 `$__lzx_ok`，并放宽 `end_re` 为 `(-?\d*)`）。
    - `gateway/shell_pool.py`：`interrupt=True` 在 `sess._lock.locked()` 时绕过锁直接注入 `\x03` 立即打断前台进程；`close=True` 立即移出池并关闭，不再死等长命令锁释放。
  - **P1/P2 并发、安全、性能与观测性升级**：
    - `gateway/shell_pool.py`：`ConPTYShellPool.get_or_create()` 增加 `asyncio.Lock` 消除并发首次建会话重复 `pwsh.exe` 竞态；`command=""` 轮询改为仅在新增分片时清洗 ANSI 并引入 2 MB `active_captured` 滚动封顶与 `active_polled_clean_offset`；抽取 `_strip_raw_stdin_echo()` 统一覆盖 `raw_stdin=True` 完成与运行中双分支。
    - `gateway/core_tools.py`：新增 `_is_blocked_secret_path()` 拦截 `read_file`/`write_or_edit_file` 直读/写 `.secrets/`；新增 `_is_probably_binary()` 8 KB 二进制嗅探（兼容 UTF-16 BOM 与中文 UTF-8）；`read_file(paths=[...])` 升级为 `asyncio.gather` 真并发读；新增 `get_core_tools_stats()` 暴露内存占用统计。
    - `gateway/server.py`：新增 `_GatewayActivityMiddleware` 覆盖全部 8 工具更新 `last_gateway_activity_at`（修复长编码期间 CUA 条件保活误判），并记录 `tool_call_counts`/`tool_errors_total`；`/healthz` 新增 `uptime_sec`、`process_rss_mb`（Win64 `argtypes`/`restype` 精确绑定）、`tool_calls_total`、`tool_errors_total`、`core_tools`；修正 `53` 子工具注释与 `scripts/status.ps1` 展示。
  - **测试体系与回归验收**：
    - 新增本地单元测试套件 `tests/test_v7_unit.py`（8/8 PASS，覆盖 `PermissionError` 重试、二进制嗅探、`.secrets` 防护、缩进容错、REPL 回显剥离、并发 `get_or_create`、`$LASTEXITCODE=$null`、Win64 RSS 采样）。
    - `scripts/e2e_verify.py` 新增 `5d` V7 专项回归与 `/healthz` V7 遥测断言，公网 `https://lzx-mcp-hk.duckdns.org` 全量 **22/22 PASS**；同步更新 `README.md` 与 `local-agent-workflow` 技能。
