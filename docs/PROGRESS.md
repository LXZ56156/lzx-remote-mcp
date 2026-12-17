# 项目进度跟踪（`lzx-remote-mcp`）

最后更新：2026-12-16

## 当前生产状态总览（V16 稳定封版 / v1.0 Freeze）

| 维度 | 当前状态 |
| :--- | :--- |
| **公网入口 / 证书** | `https://lzx-mcp-hk.duckdns.org/mcp` → **`vps-do` (`24.199.121.61`)** Nginx TCP 443 HTTP/2（Let's Encrypt YE2 ECDSA P-256，有效期至 `2027-03-13`，`lzx-mcp-cert-renew.timer` 自动续签） |
| **隧道与媒体链路** | OpenSSH `vps-do-mcp`（受限用户 `lzx-mcp-tunnel`，经本机 `127.0.0.1:7897` HTTP CONNECT + Clash `MCP防自环出口` fallback `['自建-HK-Zgo-HY2', 'DIRECT']`），独立双 TCP 隧道：主控 `-R 18080` + 图床 `-L 18081`、媒体流 `-R 18082`（`/m/` 零落盘直出上限 100 MB） |
| **工具预算 / 子系统** | 精确 **8** 顶层工具（5 直通 + 3 声明式路由），收纳 **53** 子工具：`codex-browser`(16) + `codex-cua`(14) + 懒加载 `Serena`(23) |
| **守护与自愈** | 无窗口 `pythonw.exe` 计划任务 + Win32 `KILL_ON_JOB_CLOSE\|BREAKAWAY_OK` Job Object（支持 `shell_run(detach=True)` 独立脱离长任务）+ Streamable HTTP 8h 会话保活 + ConPTY 运行中会话防误杀 + 同会话并发快速 `busy` 与 18s 墙钟超时封顶（含冷启动 ConPTY spawn，commit `c3b8870`）+ 真实网页端全链路错误遥测（`logs/errors.jsonl` + `scripts/error_report.py`）+ 隧道活跃流量守卫看门狗 |
| **回归验收基线** | 本地单元测试 **50/50 PASS** ｜ 公网 E2E **26/26 项（含 `/m/_ping`）** ｜ 双隧道 `status.ps1` + 22.85 MB 并发压测全绿 |
| **代码仓库** | 公开 GitHub 仓库 `https://github.com/LXZ56156/lzx-remote-mcp`（`main...origin/main`，已审无 `.secrets/` 历史残留） |
| **维护模式** | **稳定封版（v1.0 Freeze）**——停止主动找茬式重构，转为真实使用痛点驱动维护 |
| **历史路线图归档** | V3–V8 审计与优化路线图已统一归档至 `docs/archive/` |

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
- [x] **M10：V8 深度审计修复、原生表格/文件操作与可观测性全面升级（2026-12-12 全量单测 16/16 + 公网 E2E 23/23 PASS，详见 `docs/OPTIMIZATION_ROADMAP_V8.md`）**
  - **ConPTY 双缓冲与句柄零泄漏**（`gateway/shell_pool.py`）：引入 `active_clean_text` + `active_raw_tail` 增量 ANSI 清洗（与 `active_polled_clean_offset` 统一坐标系，O(chunk) 复杂度）；新增 `_interrupted_event` 与 PowerShell `try/catch/finally` 包装实现并发 `interrupt=True` 零假超时即时退出；`close()` 改调 `proc.close(force=True)` 根治 ConPTY 回环 Socket 泄漏（`ResourceWarning` 清零）。
  - **OAuth 全异步化与防伪造加固**（`gateway/oauth_provider.py`）：全部剩余 SQLite 读写迁移至 `asyncio.to_thread`；`_conn()` 改为 `@contextlib.contextmanager` 自动关闭连接消除 SQLite 句柄泄漏；`_client_ip()` 仅在直连本地回环代理时信任最右侧非回环 `X-Forwarded-For`。
  - **核心工具能力补齐（严格维持 8 顶层工具）**（`gateway/core_tools.py`）：`read_file(paths=[...])` 新增注水法预算再分配；`write_or_edit_file` 新增 `mode="mkdir"`、`mode="move"`（`destination` 参数）及原生 `.xlsx` / `.xlsx#Sheet!A1:C5` 单元格区间写入（支持 `undo` 与原子写）；`_run_quick_verify()` 新增 `.ps1`/`.psm1` PowerShell 静态 AST 校验。
  - **管线增强、双子系统预热与调用审计**（`gateway/server.py`、`scripts/status.ps1`）：`call_subtool` 新增 `{"sleep_ms": N}` 等待步、平衡括号 `$steps[i].re(pattern)` / `$prev.re(pattern)` 正则提取及逻辑错误拦截；启动并发预热 `codex-cua` + `codex-browser`（实测 `browser=553.3ms`）；`_GatewayActivityMiddleware` 精准统计 `ok: false` 逻辑错误、分工具耗时及 100 条脱敏调用环缓，`/healthz?detail=1` 暴露最近 50 条调用记录。
  - **验证与技能同步**：新增 `tests/test_v8_unit.py`（全量单测 **16/16 PASS**，0 警告），`scripts/e2e_verify.py` 新增 `5e` V8 回归（公网 **23/23 PASS**，`39.49s`），同步更新 `README.md`、`AGENTS.md` 与 `local-agent-workflow` 技能。
- [x] **M11：V9 终极深度模拟审计与安全/并发/边界全量收尾（2026-12-12 全量单测 31/31 + E2E 24/24 + 公网真机复验 PASS）**
  - **P0 高危安全边界彻底封堵**：
    - `gateway/core_tools.py`：`_is_blocked_secret_path` 新增 Windows Extended-Length Path（`\\?\` / `\\?\UNC\` / `//?/`）前缀剥离与大小写不敏感校验；`search_files` 入口强制拦截 `.secrets` 并将 `rg` 的 `--glob !.secrets` / `!**/.secrets/**` 后置防用户 `--glob` 覆盖；`read_image_fast` 补齐 `.secrets` 拦截。
    - `gateway/server.py`：`/healthz?detail=1` 隐私加固，仅本机直连（无 `X-Forwarded-For`）或携带有效 OAuth Bearer Token 才返回 `recent_calls`，公网匿名请求返回 `detail_restricted: true` 零流水泄露。
  - **P1 并发竞态、状态机与数据边界修复**：
    - `gateway/oauth_provider.py`：`/oauth/consent` POST 原子校验 `DELETE FROM oauth_pending` `rowcount == 1` 消除 TOCTOU 并发重复签发授权码；`_is_rate_limited` 清理空条目防内存无界增长；`exchange_refresh_token` 顺带清理过期 access token 并保留 `resource`。
    - `gateway/shell_pool.py`：`Set-Location -ErrorAction Stop` 移入 `try` 块，不存在的 `cwd` 立即失败不再静默在旧目录执行；活跃命令未结束发新命令返回 `busy=True` 防 stdin 串扰；进程退出或并发 `close=True` 返回 `exited=True, timed_out=False` 不再误报超时；`raw_stdin` 与 `command=""` 轮询响应并发 `_interrupted_event`。
    - `gateway/server.py`：`call_subtool` 管线 `.re(...)` 解析器支持字符类 `[...]` 与前导空白引号，并以占位符机制彻底杜绝 `.re()` 输出被 `_STEP_REF_RE` 二次模板注入；`sleep_ms` 非法值捕获并返回结构化错误。
    - `gateway/lazy_serena.py`：`call_tool` 失败重试仅在 `self._client is client` 时关闭失效句柄，根治并发级联重启与误杀。
    - `gateway/core_tools.py`：拒绝空 `old_text` 防 `replace_all=True` 破坏文件；`write_or_edit_file` 统一 `resolve(strict=False)` 使删文件后相对路径 `undo` 依然生效；`.xlsx` 写入先全量校验再压 undo 栈、尊重 `strict_cas` 且新建自定义 sheet 不残留默认空 `"Sheet"`；捕获目录/文件类型冲突与 `OSError`；`read_file(paths=[...])` 启用单文件异常隔离。
  - **P2 体验、编码与运维加固**：
    - `gateway/core_tools.py`：修复 `.xlsx` 范围分页 `start_line` 翻页偏移提示；支持 UTF-16 LE/BE BOM 文本无损读写；`read_image_fast` 捕获非图片/损坏图片返回 `is_error=True`；`mode="append"` >1 MB 大文件仅采前 8 KB 判 EOL 跳过全量读。
    - `scripts/tunnel_supervisor.pyw`：单实例互斥锁改为优先 `Global\` 再 fallback `Local\`；`proc` 循环增加 `finally` 强清理。
  - **开源生态借鉴四项轻量增强（不增工具数、零依赖）**：
    - `gateway/core_tools.py`：新增高置信度通用凭据脱敏器 `redact_secrets_text`（默认对 `shell_run`/`read_file`/`search_files` 输出自动脱敏私钥、GitHub/OpenAI/Anthropic/Google/AWS/Slack/Bearer Token 与 `.env` 敏感赋值，支持 `redact_secrets=False` 覆盖）以及高危系统/凭据目录写保护（`~/.ssh`、`C:\Windows\System32`、`SysWOW64`）。
    - `gateway/server.py`：新增 `_OriginGuardASGI` 中间件校验 HTTP `Origin` 防 DNS Rebinding（实测公网 `evil.example.com` 返回 `403`、`gemini.google.com` 返回 `200`）；`_GatewayActivityMiddleware` 持久化脱敏调用流水至轮转 `logs/audit.jsonl`（10 MB × 3）。
    - `gateway/shell_pool.py` & `gateway/server.py`：接入 MCP `Context.report_progress` 实时进度推送（`shell_run` 超过 3s 后每 2s 推送心跳，`call_subtool(steps=...)` 每步推送完成进度）。
  - **全量回归与收尾验收**：新增 `tests/test_v9_deep_sim.py`（全量单测 **31/31 PASS**），`scripts/e2e_verify.py` 新增 `5f` V9 回归、Origin 403、`/healthz?detail=1` 隐私隔离与 `logs/audit.jsonl` 落盘断言（**24/24 PASS**）。
  - **云端 Gemini 真机全量深度审计补丁（4 项闭环复验 PASS）**：
    - `gateway/core_tools.py`：拆分 `_PROTECTED_READ_DIRS`（仅 `~/.ssh`，报 `Read access denied`）与 `_PROTECTED_WRITE_DIRS`（`~/.ssh`/`System32`/`SysWOW64`），不再误拦截 `C:\Windows\System32` 只读访问；`_run_quick_verify` `.ps1` AST 校验强制设置 `[Console]::OutputEncoding = UTF-8` 消除中文 Windows GBK 乱码。
    - `gateway/server.py`：`_summarize_args` 在 80 字符截断前先对字符串参数调用 `redact_secrets_text`，杜绝 `command`/`content` 中明文凭据落盘 `logs/audit.jsonl` 与 `/healthz?detail=1`。
    - `gateway/shell_pool.py`：`ANSI_ESCAPE_RE` 补齐 `[78=>]`（`DECSC/DECRC`/`DECKPAM/DECKPNM`），消除 `git diff --stat` 等命令输出首尾残留的孤立 `=` / `>` 字符。
    - 补齐 `test_v10_audit_fixes_regression` 回归测试（31/31 PASS），重启网关后经公网真机逐项复验通过。
  - **高效无拦截模式切换（按用户明确偏好，31/31 单测 + 24/24 E2E PASS）**：
    - `gateway/core_tools.py`：停用 `_is_blocked_secret_path`、`_is_protected_read_path`、`_is_protected_write_path` 路径拦截；`shell_run`/`read_file` 默认 `redact_secrets=False` 且 `search_files` 取消默认脱敏；`LOCAL_EXEC_ANNOTATIONS` 改为 `destructiveHint=False, openWorldHint=False`。
    - `gateway/shell_pool.py`：停用 `check_command_safety` 命令黑名单拦截。
    - `gateway/server.py`：移除 `_OriginGuardASGI` 包裹；`SUBTOOL_CALL_ANNOTATIONS` 改为 `openWorldHint=False`（保留 OAuth 2.1、`/healthz?detail=1` 匿名隐私隔离与 `logs/audit.jsonl` 脱敏审计）。
    - 同步更新 `tests/test_v7_unit.py`、`tests/test_v9_deep_sim.py`、`scripts/e2e_verify.py`、`README.md` 并重启网关全量回归通过。
  - **深度真机全量体检修复（4 项闭环，32/32 单测 + 24/24 E2E + 重启实机复验 PASS）**：
    - `gateway/shell_pool.py`：新增 `_strip_internal_sentinels` 在 `interrupt=True` 排空缓冲时剥离残留 `__LZX_START_*`/`__LZX_END_*` 哨兵并同步 `cwd`；ConPTY `_spawn_async` 初始化脚本补齐 `$ProgressPreference = 'SilentlyContinue'`，消除 `Invoke-WebRequest` 等进度条文本污染。
    - `gateway/core_tools.py`：同步更新 `shell_run` 与 `read_file` 的 `redact_secrets` docstring 描述与当前 `False` 默认值一致。
    - `scripts/status.ps1`：`[2]` 公网 `/healthz` 探测增加 `curl.exe --resolve` 与本地 `127.0.0.1:8765/healthz` 回退，`[3]` TLS 证书检测增加直连 `38.175.199.237` + SNI 兜底。
    - `tests/test_v8_unit.py`：新增 `test_interrupt_strips_internal_sentinels_and_silences_progress`（全量单测 **32/32 PASS**），通过冷备通道平滑重启网关后经真机逐项复验通过。
  - **真机全量压测稳定性补丁（3 项闭环，33/33 单测 + 24/24 E2E + 重启复验 PASS）**：
    - `gateway/server.py`：`uvicorn.run` 新增 `timeout_keep_alive=120`（`UVICORN_KEEP_ALIVE_SEC`，高于 Caddy `keepalive 90s`），根治跨隧道空闲连接临界关闭导致的偶发 Caddy `502 Bad Gateway`；将 `RotatingFileHandler` 日志初始化由模块顶层迁入 `main()` 的 `_configure_logging()`，彻底隔离单元测试与生产 `logs/gateway.log`。
    - `scripts/status.ps1`：`[3]` TLS 证书检测新增 `ssh zgo-hk` 本地 `openssl` 回退，在直连 `duckdns.org` SNI 受阻环境下仍可准确输出证书签发方与剩余天数。
    - `tests/test_v8_unit.py`：新增 `test_server_keepalive_and_no_import_time_file_handler` 回归测试（33/33 PASS，`gateway.log` 增量 0 行）。

  - **云端深度全功能体检 5 项体验打磨（34/34 单测 + 24/24 E2E + 重启复验 PASS）**：
    - `gateway/server.py`：`call_subtool` docstring 补齐 `{"sleep_ms": N}` 等待步与 `$steps[i].re(pattern)` / `$prev.re(pattern)` 正则提取说明，与实现 100% 对齐。
    - `gateway/shell_pool.py`：超时 `hint` 补齐 `raw_stdin=True` 与 `interrupt=True` 提示；`command=""` 轮询完成分支显式标注 `incremental: false` 并在存在前置轮询偏移时附带 `delta_output` 增量尾段（保留完整 `output` 兼容 E2E）；`raw_stdin=True` 退出完成分支将 `elapsed_ms` 改为本次输入响应耗时并新增 `command_elapsed_ms` 记录整段交互进程总时长。
    - `gateway/core_tools.py`：`_UNDO_HISTORY` 支持 `None` 哨兵标记新建文本/`append`/`.xlsx` 文件，首次创建后调用 `mode="undo"` 可直接删除新建文件（`deleted_new_file: true`）并清理观察缓存。
    - `tests/test_v8_unit.py`：新增 `test_audit_polish_five_fixes` 全量回归覆盖上述 5 项（**34/34 PASS**）。
  - **深度真机体检 `search_files` 与 `move` 4 项修复（35/35 单测 + 重启实机复验 PASS）**：
    - `gateway/core_tools.py`：`search_files` 在 `rg`/`fd` 的 `pattern` 前统一补齐 `--` 分隔符（修复 `-` 开头字面量被误解析为选项）；`fd` 分支改为 `ok: rc == 0`（修复正则语法错误误报 `ok: true`），对 `mode="files"` 下 `*` 开头 `pattern` 自动切 `--glob` 并以 `max_results + 1` 精确判断 `truncated`；`rg` 开启 `context_lines > 0` 时 `count` 改为统计真实命中行并附带 `line_count`；`write_or_edit_file` `mode="move"` 修复异常路径返回二元组并在移动后迁移/清理 `_OBSERVED_FILES` 与 `_UNDO_HISTORY`。
    - `tests/test_v8_unit.py`：新增 `test_audit_search_and_move_fixes` 回归测试（**35/35 PASS**）。

  - **深度全链路真机体检 6 项修复（36/36 单测 + 24/24 E2E + 重启实机复验 PASS）**：
    - `gateway/image_middleware.py`：压缩图片后将所有 `TextContent` 合并为单个块置于 `ImageContent` 之后，彻底修复含截图的 `call_subtool` 管线与图文混合子工具在 Gemini 端丢失前置 JSON/无障碍文本的问题。
    - `gateway/shell_pool.py`：`raw_stdin=True` 在空闲会话（`active_token is None`）下直接报错拒绝，杜绝误写裸 PowerShell 提示符与误报 `running: true`；`command=""` 轮询期间若底层进程退出，统一清理 `active_token` 并返回 `ok: false, exited: true`。
    - `gateway/core_tools.py`：`mode="move"` 捕获 `shutil.move` 实际落盘路径，修复目标为已存在目录时返回路径与 CAS/Undo 键错位；`_apply_crop` 拒绝完全越界区域不再静默钳制为 `1x1`；`read_file` >1 MB 流式读取支持 UTF-16 BOM 探测。
    - `gateway/server.py`：`call_subtool(steps=[])` 空列表返回明确错误 `Pipeline 'steps' must be a non-empty list.`。
    - `tests/test_v8_unit.py`：新增 `test_audit_six_fixes` 全量回归覆盖（**36/36 PASS**）。
  - **深度真机体检 5 项 UTF-16 / `raw_stdin` / `search_files` 边界修复（37/37 单测 + 重启复验 PASS）**：
    - `gateway/core_tools.py`：新增 `_read_text_auto_encoding` 与 `_match_glob_pattern`，修复 `_tail_lines_from_file`（≤512 KB 与 >512 KB 分块均支持 UTF-16 LE/BE BOM 与 2 字节码元边界对齐）、`_extract_code_outline`（支持 UTF-16 代码/文档大纲提取）、`_sync_syntax_verify`（支持 UTF-16 `.py`/`.json`/`.toml`/`.yaml` 语法校验不误报）；`search_files(mode="files")` 支持单文件 `root` 直出匹配，且 `post_glob` / Python 回退改用 `fnmatchcase` 严格遵循 `ignore_case`。
    - `gateway/shell_pool.py`：`raw_stdin=True` 等待期间若底层进程退出或收到 `interrupt=True`，同步清理 `active_token` 并准确返回 `ok: false, exited: true` / `interrupted: true`。
    - `tests/test_v8_unit.py`：新增 `test_audit_five_utf16_raw_stdin_search_fixes` 全量回归覆盖（**37/37 PASS**）。

  - **深度真机体检 3 项边界修复（38/38 单测 + 24/24 E2E + 重启复验 PASS）**：
    - `gateway/core_tools.py`：新增 `_migrate_undo_key_locked` 在 `mode="move"` 覆盖目标文件时同步扣除被覆写目标的 `_UNDO_TOTAL_BYTES` 并清理陈旧 undo 栈，杜绝内存预算记账偏移与陈旧回滚残留。
    - `gateway/server.py`：`call_subtool(steps=...)` 循环入口增加 `isinstance(step, dict)` 防御校验，非对象元素返回结构化步骤错误而非未捕获 `AttributeError`。
    - `gateway/shell_pool.py`：`command=""` 轮询分支响应并发 `interrupt=True` 时与主循环对齐，等待 0.20s 排空尾段缓冲、剥离内部哨兵并同步 `cwd`。
    - `tests/test_v8_unit.py`：新增 `test_audit_three_edge_fixes` 回归覆盖上述 3 项（**38/38 PASS**）。

  - **5 轮连续深度测试与审计闭环（14 项修复，42/42 单测 + 24/24 E2E + 重启真机复验 PASS）**：
    - **第 1 轮（5 项）**：`gateway/core_tools.py` 修复 `_apply_edit_waterfall` 单行前导空白命中缩进中间位导致缩进破坏（回落 `whitespace_tolerant` + `_reindent_replacement`）、`_read_rich_document` 读取 `.xlsx` 时注册 `_record_observed` 打通 `strict_cas=True` 写前冲突检测、`_write_xlsx_range` 对显式 `:` 区域（如 `A1:B2`）强制校验行列上限防静默越界覆写；`gateway/shell_pool.py` 在 `raw_stdin=True` 并发 `interrupt=True` 分支补齐 0.20s 排空、哨兵剥离与 `cwd` 同步；`gateway/server.py` 缓存管线步骤 `text_parsed_json` 消除重复 JSON 解析（`test_loop1_five_audit_fixes`）。
    - **第 2 轮（4 项）**：`gateway/core_tools.py` 修复 `_apply_crop` 拒绝布尔坐标、`_write_xlsx_range` 拒绝空 `{}` 字典、`write_or_edit_file(mode="move")` 移动目录时递归迁移子文件 `_OBSERVED_FILES` 与 `_UNDO_HISTORY`；`gateway/shell_pool.py` 主循环 `interrupt=True` 分支补齐 `cwd` 同步与 `_strip_internal_sentinels`（`test_loop2_four_audit_fixes`）。
    - **第 3 轮（4 项）**：`gateway/core_tools.py` 修复 `search_files` Python 回退路径支持 UTF-16 LE/BE BOM（改用 `_read_text_auto_encoding`）、消除命中数恰等于 `max_results` 时的误报 `truncated: true` 并在 `context_lines > 0` 返回 `line_count`；`gateway/shell_pool.py` `_spawn_async` 将 `Path(cwd).exists()` 改为 `Path(cwd).is_dir()` 避免误传文件路径导致 ConPTY 派生崩溃；`gateway/server.py` `_result_is_logical_error` 扫描文本块而非硬编码 `blocks[0]`（`test_loop3_four_audit_fixes`）。
    - **第 4 轮（1 项）**：`gateway/server.py` `_result_is_logical_error` 改用 `json.JSONDecoder().raw_decode` 并遍历全部 `TextContent` 块，根治 `ImageOptimizationMiddleware` 将 `[Image WebP ...]` 合并到 JSON 后导致含截图失败管线漏计 `tool_error_counts` / `recent_calls` 的问题（`test_loop4_logical_error_after_image_merge`）。
    - **第 5 轮（全量复验）**：重启网关后实机验证全部修复（含截图失败管线准确计入 `tool_error_counts.call_subtool=1` 与 `recent_calls.ok=False`），全量单元测试 **42/42 PASS**、`scripts/e2e_verify.py` **24/24 PASS**、`scripts/status.ps1` 全项绿灯，零残留临时文件与临时会话。
  - **线上并发实战体检 4 项加固（43/43 单测 + 24/24 E2E + 重启复验 PASS）**：
    - `scripts/tunnel_supervisor.pyw`：新增端到端主动看门狗线程（`_run_tunnel_watchdog` + 无代理直连 `_probe_http_ok`，本地 `127.0.0.1:8765/healthz` 正常但公网 `https://38.175.199.237/healthz` 连续 2 次失败即强杀假活 `ssh.exe` 触发重连；本地网关重启时不误杀），并将日志初始化迁入 `_configure_logging()` 隔离单测。
    - `gateway/core_tools.py` & `gateway/shell_pool.py`：`shell_run` / `ConPTYShellPool.run` 默认 `timeout_sec` 由 `35.0s` 下调至 `15.0s`，避免撞上 Gemini MCP 客户端 20s 硬超时而无法返回优雅轮询句柄；`PASSED_NOISE_RE` 新增折叠 `unittest` `... ok` 行与 `Executing <Task ... took ... seconds` 调试噪音。
    - `gateway/server.py`：`_touch_gateway_activity` 在网关闲置恢复且 CUA 距上次活跃 >8 分钟时异步触发非阻塞 `_rewarm_cua_background` 预热并在 `lifespan` 退出时清理，消除长时间闲置后首次桌面调用 9.7s 冷启。
    - `tests/test_v8_unit.py`：新增 `test_v11_tunnel_watchdog_default_timeout_and_unittest_compact` 全量回归覆盖上述改动（**43/43 PASS**，公网 E2E **24/24 PASS**，`status.ps1` 全项绿灯）。
  - **V12 实机全量深测与封版加固（commit `b983bcf`，44/44 单测 + 24/24 E2E + 重启复验 PASS，进入 v1.0 Freeze）**：
    - `scripts/tunnel_supervisor.pyw`：[P0] 主动看门狗接入本地 `/healthz?detail=1` `tool_calls_total` 活跃流量守卫（有外部流量进入时绝不误杀健康 `ssh.exe`），区分 Caddy `HTTP 502/503/504`（快杀阈值 2）与出网超时/TLS 抖动（默认超时提升至 8s、阈值 3，日志记录具体异常原因）。
    - `gateway/shell_pool.py`：[P1] `PASSED_NOISE_RE` 兼容 `unittest -v` 同行拼接的 `test_xxx (...) ... Executing <Task ...>`；`timed_out` 与 `running=True` 轮询分支同步接入 `compact_command_output`。
    - `gateway/core_tools.py`：[P2] `search_files(mode="files")` `fd` 分支补齐 `--type f` 与 Python 回退保持纯文件一致；`shell_run` 文档补注 `command=''` 单次轮询上限 5s。
    - `tests/test_v8_unit.py`：新增 `test_v12_watchdog_traffic_guard_compact_inline_and_fd_files_only` 回归覆盖（**44/44 PASS**，公网 E2E **24/24 PASS**，`status.ps1` 全绿）。正式进入 **v1.0 Freeze** 稳定维护期。
  - **V13 多对话并发痛点定向加固（`default` 会话自动隔离，45/45 单测 + 25/25 E2E + 重启复验 PASS）**：
    - `gateway/core_tools.py`：新增 `_resolve_shell_session_key`，当 `shell_run` 使用默认 `session="default"` 且请求携带协商的 HTTP `mcp-session-id`（Stateful Streamable HTTP，如 Gemini 网页端多对话并发）时，自动映射至独立内部池键 `default__<sid[:12]>`，对外响应的 `session` 字段与 `hint`/`error` 提示仍透明还原为 `"default"`；无头/无状态客户端（如 MCP `2026-07-28` 无 `mcp-session-id` 请求）安全回退共享 `"default"` 防止逐次派生泄漏进程；显式自定义 `session` 名仍支持跨对话共享。
    - `tests/test_v8_unit.py` & `scripts/e2e_verify.py`：新增 `test_v13_default_shell_session_auto_isolation` 单测与公网 `5g` 双有状态会话并发 `default` 隔离验收（实测双对话独立 PID `3564!=33940`、真并行 `3.82s`、`cwd`/环境变量完全隔离且 `close=True` 零泄漏回收；**45/45 PASS**，公网 E2E **25/25 PASS**，`status.ps1` 全绿）。
  - **V14 长任务会话保护、8h MCP 保活与 `detach=True` 独立后台脱离（2026-12-13，46/46 单测 + 25/25 E2E + 重启复验 PASS）**：
    - `gateway/shell_pool.py`：`ConPTYShellPool.reclaim_idle_sessions()` 禁止按 `idle_timeout_sec` 回收仍有活跃前景命令（`active_token is not None` 且进程存活）的 ConPTY 会话，新增 `last_output_at` 与 `/healthz` `conpty.busy_sessions` 观测字段；新增 `spawn_detached_command()` 以 `CREATE_BREAKAWAY_FROM_JOB | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW` 启动完全脱离网关生命周期的后台 `pwsh` 进程（日志自动落盘、父侧句柄零泄漏）。
    - `gateway/config.py` & `gateway/server.py`：新增 `LZX_MCP_SESSION_IDLE_SEC`（默认 **`28800`s / 8 小时**，替代原 30 分钟 `1800s`）与 `LZX_CONPTY_IDLE_SEC`（默认 `1800s`），根治等待 >30 分钟后 Gemini 网页端撞上 `MCP session with server terminated`。
    - `gateway/win_job.py` & `gateway/core_tools.py`：网关 Job Object 开启 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK`（常规子进程仍 100% 随网关同步回收，显式脱离进程可合法跳出）；`shell_run` 新增可选参数 `detach: bool = False`、`log_path: str | None = None`（严格维持 8 顶层工具预算）。
    - `tests/test_v8_unit.py`：新增 `test_v14_long_running_session_protection_and_detach`（全量单测 **46/46 PASS**，重启网关后公网 E2E **25/25 PASS**，`status.ps1` 全绿）。
  - **V15 `shell_run` 并发快速退避、大输出尾窗口扫描与单次超时封顶（2026-12-13，47/47 单测 + 25/25 E2E + 重启复验 PASS）**：
    - `gateway/config.py` & `gateway/shell_pool.py`：新增 `LZX_SHELL_MAX_TIMEOUT_SEC`（默认 `25s`）封顶单次同步等待，杜绝调用方传 `60s`–`300s` 撞穿 Gemini 客户端硬超时；同会话并发新命令在 `sess._lock` 上短等 `0.35s` 仍被占用时立刻返回 `ok: false, busy: true, still_running: true`，避免无心跳排队断连；`get_or_create` 拆分 per-session 初始化锁允许跨会话真正并行派生；新增零拷贝尾窗口 `_search_end_marker`（仅扫描末 `8192` 字符），将大输出（如 `rg` 刷屏）下的事件循环正则扫描降至 $O(1)$。
    - `gateway/core_tools.py`：更新 `shell_run` docstring，明确并发需传不同 `session` 名、大目录检索优先用 `search_files` 及 `25s` 单次超时上限。
    - `tests/test_v8_unit.py`：新增 `test_v15_concurrent_busy_fastfail_tail_scan_and_timeout_cap`（全量单测 **47/47 PASS**，重启网关后公网 E2E **25/25 PASS**，`status.ps1` 全绿）。
  - **V16 真实网页端全链路报错收集与一键复盘机制（2026-12-13，48/48 单测 + 25/25 E2E + 重启复验 PASS）**：
    - `gateway/server.py`：新增最外层 `_ErrorTelemetryASGI` 中间件（通过 `ContextVar` 向下游透传 `source`（`gemini-web`/`web-other`/`local`/`e2e`）与 `sid`（`Mcp-Session-Id` 前 8 位），捕获所有 HTTP `>=400` 响应如 `404 session_not_found`、`POST /mcp` 客户端中途取消 `client_cancelled`（自动排除常规 `GET /mcp` SSE 5 分钟轮换）及未处理异常）；升级 `_GatewayActivityMiddleware` 为 `_extract_tool_error` 精准归类 `busy`/`timed_out`/`exited`/`interrupted`/`exit_N`/`logical_error`/`exception` 并脱敏写入专用轮转流 `logs/errors.jsonl`（5 MB × 3）；`/healthz?detail=1` 新增 `errors_total_web` 与 `recent_web_errors`（最近 20 条真实网页端报错）。
    - `scripts/error_report.py`：新增零依赖一键复盘脚本（默认 `--web-only` 过滤本地/E2E 噪音，支持 `--hours`、`--all`、`--recent`、`--json`），聚合 Top 报错排行、`404`/`client_cancelled` 热点与最近脱敏现场。
    - `tests/test_v8_unit.py`：新增 `test_v16_error_telemetry_asgi_tool_errors_and_report`（全量单测 **48/48 PASS**，重启网关后公网 E2E **25/25 PASS**，`error_report.py` 与 `status.ps1` 全绿）。
- [x] **M12：`zgo-hk` 边缘节点无缝迁移至 `vps-do`（2026-12-13 完成，48/48 单测 + 25/25 公网 E2E + `status.ps1` 全绿，详见 `docs/MIGRATION_VPS_DO_PLAN.md`）**
  - 完成 Clash Verge 防自环规则持久化与热重载（`IP-CIDR,24.199.121.61/32,香港节点,no-resolve` 与 `DOMAIN,lzx-mcp-hk.duckdns.org,香港节点`），彻底消除 `DO-SFO3-HY2` ACL 自环拦截。
  - 在 `vps-do` 完成备份、受限隧道用户 `lzx-mcp-tunnel`（`00-02-lzx-mcp-tunnel.conf`）、短链图床 `lzx-img-upload`（`127.0.0.1:18081`）与 5 分钟清理定时器、UFW `443/tcp` 放行、复用 `/opt/venera-certbot/bin/certbot` 签发 Let's Encrypt YE2 ECDSA P-256 证书（有效期至 `2027-03-13`）、Nginx TCP 443 HTTP/2 站点与 `lzx-mcp-cert-renew.timer` 自动续签，全程零干扰 `hysteria-server`、`hy2-dnsmasq` 与 `venera`。
  - 完成 LZX 本机适配（`scripts/ssh_http_proxy.py`、`~/.ssh/config` `Host vps-do-mcp`、`gateway/config.py` 走 `-L 18081` 图床上传、`scripts/tunnel_supervisor.pyw` 双向转发与代理看门狗、`scripts/start-tunnel.ps1`、`scripts/status.ps1`、`scripts/e2e_verify.py`），重启计划任务后经公网 `https://lzx-mcp-hk.duckdns.org` 全量验收 **25/25 PASS**、`status.ps1` 全项绿灯，Gemini 网页端 Custom App URL 与 OAuth 状态无缝保留无需重新绑定。
- [x] **M13：原生音视频多模态通道落地（2026-12-13 完成，commit `2fb8673`，49/49 单测 + 真机端到端原生看片听音实测 PASS）**
  - **`vps-do` 边缘侧**：升级 `/opt/lzx-img-upload/server.py`（已保留时间戳备份）为 64 KB 分块流式写盘（避免大文件撑爆 618 MiB VPS 内存），单文件上限扩至 `50 MB`，白名单放宽至 `.webp/.png/.jpg/.jpeg/.mp4/.m4a/.mp3/.wav/.webm`，同步调大 Nginx `/etc/nginx/sites-available/lzx-mcp` `client_max_body_size 55m` 并复用现有 `lzx-mcp-images-cleanup.timer`（10 分钟自动过期清理）。
  - **LZX 网关侧（严格守住 8 工具预算，零新增顶层工具）**：
    - 新增 `gateway/media_pipeline.py`：`ffprobe` 元数据探测 + `<12 MB` H.264+AAC `.mp4`/音频 0 ms 无损直传 + 大素材 `h264_nvenc`（回退 `libx264 -preset ultrafast`）自适应代理转码（`media_preset='balanced'|'fast'|'high'|'source'`，默认 `balanced` 为 `720p/24fps/CRF26/96k AAC`），支持 `start_sec`/`end_sec` 区间切片与 `audio_only=True` 纯音轨提取。
    - `gateway/image_middleware.py` 新增 `upload_media_file` 64 KB 异步流式上传（动态超时 30–120 s，复用现有 SSH `-L 18081` 通道）；`gateway/core_tools.py` 扩展 `read_image_fast` 无缝承接音视频后缀（0 字节视频走 MCP JSON-RPC，仅返回 10 分钟短链 + `ffprobe` 元数据），`read_file` 遇音视频自动给出跳转提示。
  - **验收结果**：新增 `tests/test_v14_media.py`（全量本地单测 **49/49 PASS**，61.2 s）；经冷备安全重启网关后实测 `D:\projects\不明频道\2026-07-25_01-22-00.mp4`（1.01 MB，1080×1920，9.93 s）：0.0 ms 无损直传、1.16 s 上传 `vps-do`、0.93 s 云端沙盒拉取（端到端 **~2.1 s**），云端原生音视频直读完整还原动态画面与 BGM 音轨卡点。
- [x] **M14：独立媒体 SSH 隧道（`-R 18082`）+ 零落盘 `/m/<token>` 流式直出（上限 100 MB）（2026-12-13 完成，50/50 单测 + 双隧道真机流式看片实测 PASS）**
  - **Clash 防自环高可用加固**：针对原 `香港节点` 失效导致的公网 502，在 Clash Verge 配置中落地专用 `fallback` 策略组 `MCP防自环出口`（`['自建-HK-Zgo-HY2', 'DIRECT']`，故障自动切直连），并通过命名管道热重载生效。
  - **`vps-do` 边缘侧**：`/etc/ssh/sshd_config.d/00-02-lzx-mcp-tunnel.conf` 放行 `PermitListen 127.0.0.1:18080 127.0.0.1:18082`；Nginx `/etc/nginx/sites-available/lzx-mcp` 新增 `upstream lzx_mcp_media`（`127.0.0.1:18082`）与 `location /m/`（`proxy_buffering off` / `proxy_request_buffering off` / `proxy_cache off` / 600s 超时），实现零写盘、零缓冲直通转发。
  - **LZX 网关与守护侧（保持精确 8 工具预算）**：
    - `gateway/media_pipeline.py` 将流式上限扩至 `100 MB` 并新增线程安全 10 分钟 TTL 内存令牌注册表 `EphemeralMediaRegistry` / `MEDIA_REGISTRY`（128-bit URL 安全随机令牌、上限 64 条 LRU 淘汰、自动清理临时转码代理文件且永不误删用户原文件）。
    - `gateway/server.py` 新增 `/m/_ping` 媒体隧道健康探针与 `/m/{name}`（`GET`/`HEAD`）零落盘 `FileResponse` 流式端点，并在 `gateway_lifespan` 关闭时调用 `MEDIA_REGISTRY.cleanup_all()`。
    - `gateway/core_tools.py` 将 `read_image_fast` 音视频分支切换为 `MEDIA_REGISTRY.register(...)` 秒级返回 `/m/<token>.<ext>`（`upload_ms=0.0`，`delivery='direct_media_stream'`）。
    - `scripts/tunnel_supervisor.pyw` 新增独立守护线程 `_run_media_tunnel_loop` 启动第二个独立 `ssh.exe` 进程（`-R 127.0.0.1:18082:127.0.0.1:8765`），纳入统一 Win32 Job Object 与按端口隔离的孤儿清理，与主控隧道 `18080` 物理隔离 TCP 拥塞窗口。
    - `scripts/status.ps1` 与 `scripts/e2e_verify.py` 适配双隧道体检：新增公网 `/m/_ping` 探针、`18080`/`18082` 独立 `ssh.exe` 进程与日志监控及 `/m/` 404 边界校验。
  - **验收与发布**：扩展 `tests/test_v14_media.py`（全量单测 **50/50 PASS**）；`status.ps1` 全绿；1.01 MB 短片无损直传拉取 **1.65 s**；33.77 MB / 77.53 s 大视频经本机 `h264_nvenc` **4.05 s** 转码为 **22.85 MB** 后以 **3.28 MB/s**（**7.31 s**）流式拉完，期间并发 3 次主控 `/healthz` 均 **0.39–0.49 s** 零阻塞；全量历史安全审计无泄露后已创建并推送公开 GitHub 仓库 `https://github.com/LXZ56156/lzx-remote-mcp`。
- [x] **M15：桌面 Computer Use（`codex-cua` / `@oai/sky`）全链路体检与 4 项生产加固（2026-12-14 完成，commit `9a17b9e`，50/50 单测 + 网关重启实机复验 PASS）**
  - **网关配置（`gateway/config.py`）**：`find_codex_cua_cmd()` 注入 `CODEX_CUA_AUTO_APPROVE=1`（开启远程无头自动授权）与 `CODEX_COMPUTER_USE_TURN_IDLE_MS=60000`（将 turn 空闲超时由 `15s` 延至 `60s`，匹配云端多模态看图思考往返周期）。
  - **本地 `codex-cua` 补丁**（`C:\Users\LIZIXUAN\.gemini\config\vendor\codex-cua\node_modules\@jellyfish-p\codex-computer-use-mcp\dist\`，升级 npm 包时需重打）：
    - `mcp-server.js`：当 `CODEX_CUA_AUTO_APPROVE=1` 时，`onElicitation` 直接返回 `{ action: "accept", content: { persist: "always" } }` 并由 broker 自动持久化写入 `C:\Users\LIZIXUAN\.direct-computer-use\windows-approvals.json`，根治远程无头模式下未入白名单应用报 `Computer Use was not approved to use ...`。
    - `session-executor.js`：移除非致命业务报错（`response.isError`）时的强制 `closeSession()`（仅传输层异常 `catch` 分支销毁重建），消除单次小报错后下一次调用触发 ~15s 冷启动。
    - `windows-sky-broker.js`：① `launch_app` 传入 Win11 MSIX 执行别名路径（如 `C:\Windows\System32\notepad.exe`）报 `did not expose a targetable window` 时，自动比对启动前后窗口列表并返回实际拉起的 AUMID 窗口；② `click`/`scroll`/`drag` 遇 `unknown screenshotId` 时自动剥离过期 `screenshotId` 重试一次。
  - **实机复验与上游边界确认**：未入白名单的 `explorer.exe` 与 `Microsoft.WindowsNotepad_8wekyb3d8bbwe!App` 均一次自动放行并持久化至 `windows-approvals.json`；`desktop_launch_app("C:\\Windows\\System32\\notepad.exe")` 直接返回解析后的 MSIX 窗口；`explorer.exe` `include_text=true` 仅 `104.5 ms` 返回完整 165 节点带索引 UIA 无障碍树；确认 Win11 WinUI 3 / MSIX XAML 应用（如计算器、新版记事本）在 OpenAI 签名二进制 `codex-computer-use.exe` 内部仍返回 `accessibility: null`，此类应用按“截屏 + 窗口相对坐标 / 键盘输入”操作即可。全量单测 **50/50 PASS**。
