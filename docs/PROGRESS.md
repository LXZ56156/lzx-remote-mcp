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
- [ ] **M6：V4 真机审计缺陷修复与媲美本地 Agent 极致优化（计划已落盘，详见 `docs/OPTIMIZATION_ROADMAP_V4.md`）**
  - **P0 待修复**：清理孤儿 `ssh.exe` + `tunnel_supervisor.pyw` 绑定 Windows Job Object 与单实例锁；补装 `pypdf`/`python-docx`/`openpyxl` 富文档依赖；修复 `shell_run(command='')` 轮询状态机与空 prompt 泄漏 `PS>`；`write_or_edit_file` 用内存 `compile()` 替代 `py_compile` 消除 `__pycache__` 污染。
  - **P1/P2 待升级**：异步化 `subprocess.run`、大文件流式切片、原子写 + 缩进自适应 + 内存上限、`read_image_fast` 直出 WebP 提速 3–4×、`call_subtool(steps=...)` 步骤间变量传递、`read_file(outline=True)` 轻量代码骨架、富文档分页、`status.ps1` 孤儿进程告警与本地 Git 初始化。
