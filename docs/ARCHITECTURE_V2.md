# LZX 自托管最强 Remote MCP 架构与部署方案（V11 生产落地版）

> 更新日期：2026-12-12  
> 同步文档：Google Doc《LZX 自托管最强 Remote MCP 架构与部署方案》  
> 本地项目根目录：`D:\projects\lzx-remote-mcp`

## 1. 现状诊断与实测瓶颈（2026-12-12 实测采集）

通过在 LZX（Windows 11）与三台自有 VPS（`zgo-hk`、`vps-do`、`huawei-app`）运行实测基准，定位了当前 Desktop Commander Remote MCP「图片传太慢 + 网页端执行迟缓」的五大根因：

1. **云中转多跳 + 同步截断触发多轮推理（网页端慢主因）**：官方链路为 `Gemini 美西云端 → mcp.desktopcommander.app 中转 → LZX 本机代理 → stdio DC`。实测中即便仅启动轻量后台脚本也会触发 5 秒中转截断并返回 `call_id`，强迫 Gemini 网页端额外消耗一整轮大模型推理调用 `get_tool_result`。同时当月额度已消耗 **5,562 / 10,000 次**（其中 `start_process` 1,701 次、`read_process_output` 928 次、`read_file` 1,216 次、`edit_block` 962 次）。
2. **原图未压缩 + DC 双重 Base64 膨胀（图片慢主因）**：Desktop Commander 开启 `McpUiPreviews` (`showMCPUi`) 时存在已知缺陷（[DesktopCommanderMCP #521](https://github.com/wonderwhy-er/DesktopCommanderMCP/issues/521)），`read_file` 读图会把完整 Base64 同时塞入 `content` 与 `structuredContent.imageData`。在 LZX 实测读取一张真实 2048×3072 PNG（**8,975.8 KB**），线上实际传输高达 **23,929.5 KB（~23.4 MB）**，直接突破 Gemini 20 MB 内联上限。
3. **旧方案 `npx` 启动与工具声明膨胀**：Windows 11 上 `npx` 触发 npm 解析与 Defender 扫描导致 50–120 秒冷启动（[DesktopCommanderMCP #883](https://github.com/wonderwhy-er/DesktopCommanderMCP/issues/883)）；如果把 `codex-browser`（65 工具）+ `codex-cua`（14 工具）+ Serena + 文件/Shell 共 100+ 工具裸接远程，开局就会吃掉 30,000–40,000 tokens 并触发 Gemini 100 工具上限。
4. **旧方案穿透选型（华为云广州 3 Mbps / Cloudflare Tunnel）实测淘汰**：
   - **华为云广州 (`110.41.87.36`)**：出站实测仅 **0.71 MB/s**，TCP 443 被 SSH 占用，且访问 Google/Gemini HTTPS 返回 `code=000`（直连不可达）。
   - **Cloudflare Named Tunnel**：大陆晚高峰抖动剧烈，`cloudflared` 默认 QUIC 存在吞吐倒退（[cloudflared #895](https://github.com/cloudflare/cloudflared/issues/895)）且不支持原生 SOCKS5 代理（[cloudflared #1025](https://github.com/cloudflare/cloudflared/issues/1025)），非企业版还有 125 秒 SSE 超时限制。
5. **Gemini 网页端官方 Custom MCP 协议硬要求（2026 年底规范）**：
   - 仅支持 **Streamable HTTP**（MCP `2025-03-26` 至 `2025-11-25`），强制公网 **IPv4 HTTPS**、完整证书链且密钥为 RSA 或 ECDSA **P-256**（P-384/P-521 会触发 503）。
   - 原生走 **OAuth 2.1 + PKCE (`S256`) + DCR (RFC 7591)**，[Google 官方 OAuth 规范](https://developers.google.com/connected-apps/mcp/oauth)明确要求 **Refresh Token 绝对禁止轮换（Non-rotating）**。
   - 2026 年 11 月底确认的 Gemini Web Bug（[Gemini Community #479529077](https://support.google.com/gemini/thread/479529077/bug-custom-mcp-imagecontent-is-received-by-mcp-agent-but-dropped-before-reaching-the-model?hl=en)）会在部分会话中丢弃内联 `ImageContent`，必须采用**压缩内联 + 短链 HTTPS 图床双模输出**。

## 2. 实测基准数据摘要（完整数据见 `BENCHMARKS_2026-12-12.md`）

| 节点 | 硬件余量 | 80/443 TCP 状态 | LZX→VPS 上传 (3MB) | VPS→LZX 下载 (3MB) | 到 Google / Gemini TTFB | 定位 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`zgo-hk` (`38.175.199.237`, 香港)** | 1C / 609 MB RAM / 8.0 GB Disk | **TCP 80 & 443 完全空闲**（仅 HY2 占 UDP 443） | **0.73 s (4.10 MB/s)** | **1.18 s (2.54 MB/s)** | **64.9–76.6 ms** / 116.8–129.0 ms | **主力首选边缘入口** |
| **`vps-do` (`24.199.121.61`, 美西 SFO3)** | 1C / 600 MB RAM / 19 GB Disk | TCP 443 空闲；Nginx 占 80/8443（已有 Venera IP 证书） | 5.50 s (0.55 MB/s，需走 HY2 隧道) | 6.01 s (0.50 MB/s) | **58.4–63.1 ms** / 91.0–93.0 ms | **美西高备/现成证书备选** |
| **`huawei-app` (`110.41.87.36`, 广州)** | 2C / 1,012 MB RAM / 23 GB Disk | TCP 443 被 SSH 占用；Nginx 占 80 | 0.93 s (3.21 MB/s) | 4.24 s (**0.71 MB/s**) | **不可达 (`code=000`)** | **淘汰（仅作国内远控中继）** |

- **真实图片压缩基准**（样本：LZX 本地 `2048×3072` PNG，8,975.8 KB）：原版 DC 线上发 **23,929.5 KB**；经 Pillow `1536px WebP q=80` 压至 **127.6 KB**（缩减 **99.3%**，经 `zgo-hk` 传输 **~41 ms**）；`1280px WebP q=78` 压至 **82.4 KB**（缩减 **99.5%**，传输 **~27 ms**）。
- **工具链决策**：LZX 已具备 `Node 24.18.0`、`Python 3.13.12`、`uv 0.10.9`、`Pillow 12.2.0`、`rg`/`fd`，**不安装 Cargo / Go 工具链**（避免 C 盘白占 6–10 GB，全部采用预编译 `.exe`；仅按需在 Node 24 装轻量 `sharp` 把转码压至 35–70 ms）。

## 3. 本地已有 GUI / 浏览器方案对比与复用决策

| 能力领域 | **最终采用：本地已有方案** | 淘汰的通用开源替代 | 胜出理由 |
| :--- | :--- | :--- | :--- |
| **桌面 Computer Use** | **`codex-cua`** (`@jellyfish-p/codex-computer-use-mcp` v0.6.2) | `windows-mcp-server` / `Windows-MCP` | 底层直调 OpenAI 官方原生 `@oai/sky` (`codex-computer-use.exe`)，仅 14 工具，支持 Win32/Explorer 等窗口的无障碍树索引定位（WinUI 3 / MSIX 壳应用回退截图坐标）；网关注入 `CODEX_CUA_AUTO_APPROVE=1` 与 `60s` turn 超时，配合本地补丁实现无头自动授权持久化、MSIX `.exe` 别名解析、过期 `screenshotId` 自愈与非致命错误热会话保持；接入网关 WebP 中间件解决远程截图慢 |
| **浏览器自动化** | **`codex-browser`**（主力）+ **`agent-browser`**（Edge 隔离兜底） | `Playwright MCP` | 原生复用日常 Edge 真实登录态与扩展，全程真后台静默（`CODEX_BRIDGE_NO_AUTO_FOREGROUND=1` 不抢焦点），`codex_screenshot` 原生支持 `webp`/`jpeg` |

## 4. 65+ 工具上下文防爆策略（三层组合拳）

1. **静态白名单裁剪（`codex-browser` 65 → 16）**：白名单见 `configs/lzx/codex-browser-allowlist.json`（含 `codex_user_tabs` / `codex_claim_tab` / `codex_finalize` 完整用户标签接管与释放闭环），屏蔽 ~49 个重复或冷门工具。
2. **声明式发现与本地批处理路由（兼容 Gemini 安全策略）**：将 `codex-browser`（16）+ `codex-cua`（14）+ 懒加载 `Serena`（23）共 **53 个子工具**收纳在网关内部，元数据常驻内存缓存，对外仅暴露固定 **3 个声明式元工具**（`search`、`get_schema`、`call_subtool`）；完全移除接收任意 `code` 字符串的工具（避免 Gemini 平台安全拦截），并通过 `call_subtool(steps=[...])` 在单次 RTT 内本机串行执行多步子工具（支持 `{"sleep_ms": N}` 等待步与 `$steps[i].json.a.b[0]` / `$steps[i].re(pattern)` / `$prev.num` 变量传递）。
3. **混合直通策略**：日常 90% 高频操作由 **5 个直通原子工具**（`shell_run`、`read_file`、`write_or_edit_file`、`search_files`、`read_image_fast`）零检索延迟承接，对外总暴露精确控制在 **8 个工具（相比裸接 100+ 工具节省 93%+ 上下文）**。

## 5. 最终四层架构总览（V11 生产已落地）

- **L4 边缘与零成本独享 HTTPS**：香港 **`zgo-hk` (`38.175.199.237`)** + **DuckDNS 免费二级域名 `lzx-mcp-hk.duckdns.org`**（PSL 独享 Let's Encrypt 限额，满足 Gemini 网页端强制 FQDN 校验）+ **Caddy v2.11.9**（自动签发 90 天 Let's Encrypt 域名证书 + `key_type p256` + `protocols h1 h2` 禁用 HTTP/3 彻底避开 HY2 `UDP 443` + `flush_interval -1` + `read_timeout 0` + `encode zstd gzip` + `/i/*` 短链图床与 `/_img_upload/*` 鉴权上传服务 + `systemd timer` 每 5 分钟自动清理超过 10 分钟图片）+ **Windows 原生 OpenSSH 反向隧道**（`ssh.exe -N -T -R 127.0.0.1:18080:127.0.0.1:8765 zgo-hk`，配合 `zgo-hk` `ClientAliveInterval 15`/`ClientAliveCountMax 2` 保活与 `tunnel_supervisor.pyw` 守护：Named Mutex 单实例锁、Win32 `KILL_ON_JOB_CLOSE` Job Object、孤儿 `ssh.exe` 自动清理、智能退避及每 20s 端到端主动看门狗——本地网关正常但公网 `https://38.175.199.237/healthz` 连续 2 次失败即强杀假活 `ssh.exe` 触发 2s 自愈重连）。端点：`https://lzx-mcp-hk.duckdns.org/mcp`。
- **L3 图片极速双模中间件**：统一拦截所有工具返回的图像，剥离 `structuredContent` 冗余 Base64，自动合并多 `TextContent` 块置于 `ImageContent` 之后防丢文本，按 EXIF 旋正并压为 `1280/1536px WebP q=78–80`（编码低至 **21–64 ms**），通过 `trust_env=False` + HTTP/2 `keepalive_expiry=180s` 直连 `https://38.175.199.237/_img_upload/`（绕开本机代理回环），对外返回 10 分钟临时短链 `https://lzx-mcp-hk.duckdns.org/i/<id>.webp`；直通 `read_image_fast` 额外支持 `path="clipboard"`（Windows 剪贴板）与 `path="screen"`（直出 WebP 跳过 PNG 中转，支持 `crop=[x,y,w,h]` 越界校验与 `all_screens`）。
- **L2 聚合网关与鉴权**：LZX 本机 `uv` 托管 **FastMCP 4.2.8**（`pythonw.exe` 无窗口常驻运行，仅绑定 `127.0.0.1:8765`，内置全局子进程 `CREATE_NO_WINDOW` / `stdin=DEVNULL` 补丁、Win32 `KILL_ON_JOB_CLOSE` Job Object、`uvicorn` `timeout_keep_alive=120s`、10 MB 日志轮转、持久化审计 `logs/audit.jsonl` 与 `lifespan` 优雅关闭），保留默认 **Stateful Streamable HTTP** 并显式配置 `session_idle_timeout=1800s`；实现 SQLite WAL 全异步 OAuth 2.1 + PKCE (`S256`) + DCR（严格 Non-rotating Refresh Token + 60s Token 缓存 + `/oauth/consent` 防爆破限流）、**5 个高频直通工具 + 3 个声明式白名单路由元工具（53 子工具内存缓存 + `steps` 本地变量管线）= 精确 8 工具**，全部 5 个只读工具标注标准 MCP `ToolAnnotations(readOnlyHint=True, destructiveHint=False)`；`/healthz?detail=1` 暴露 `uptime_sec`、`process_rss_mb`、调用/逻辑错误统计、延迟、`cached_subtools`、`conpty` 与 `serena` 运行态。
- **L1 本地 Agent 级执行能力（V11 满配）**：
  - **持久化有状态 ConPTY Shell（`pywinpty`）**：命名 `pwsh.exe` 会话池（30 分钟闲置自动 GC），移除 `PSReadLine` 并设 `$ProgressPreference='SilentlyContinue'`，UTF-8 Base64 点源单行执行，跨轮保留目录/venv/环境变量/局部变量；默认 **15s** 同步等待（对齐 Gemini 客户端 20s 硬超时，上限 300s），内置 `[Diagnostics.Stopwatch]` 精确计时、双缓冲增量 ANSI 清洗（含 2 MB 滚动偏移对齐与 `delta_output`）、`raw_stdin=True` 交互式 REPL（双分支回显剥离）、无锁零假超时 `interrupt=True`、句柄零泄漏 `close=True` 与 RTK 风格 `compact=True` 输出降噪（覆盖 `pytest`/`unittest`/`Executing <Task>`/包安装/`git diff`/Lint）。
  - **工业级文件读写、批改与检索**：
    - `read_file`：行号分页 + >1 MB 流式切片 + UTF-16 LE/BE BOM 支持 + `start_line < 0` 反向 tail + `<5 ms` `outline=True` 代码/Markdown 骨架 + `paths=[...]` `asyncio.gather` 真并发批量读（注水法预算再分配）+ 8 KB 二进制嗅探 + 递归目录树（附 `git status`/提交/文档索引）+ 分页 `.pdf`/`.docx`/`.xlsx`（支持 `#Sheet!A1:D50` 锚点区间）；
    - `write_or_edit_file`：同目录临时文件原子 `os.replace`（含 Windows `PermissionError` 指数退避重试）+ `mode="mkdir"` / `mode="move"` + 原生 `.xlsx#Sheet!A1:C5` 单元格区间写 + LF/CRLF 与 UTF-8/UTF-16 BOM 原样保留（含 CRLF-safe `append`）+ 精确/缩进自适应空白容错匹配瀑布 + 原子批改 `edits` + CAS 并发告警/`strict_cas=True` + 20 步 `mode="undo"` 一键回滚 + 3 行 unified diff 及零落盘 `.py`/`.json`/`.toml`/`.yaml`/`.js`/`.ps1` AST 语法校验；
    - `search_files`：`rg`/`fd`/Python 三引擎统一支持 `ignore_case`、`context_lines=0..10`、`glob`、`include_hidden=True` 与 `literal=True`。
  - **语义代码 + 桌面 + 浏览器（全部收纳进声明式子系统路由）**：**零唤醒懒加载 + 自动 `session` 注入 + 15 分钟闲置回收的 `Serena`**（23 工具）+ 启动并发预热的持久化 **`codex-browser`**（65 → 16，真后台不抢焦点）+ 启动预热 + 条件保活 + 闲置唤醒异步再预热的 **`codex-cua`**（14 工具）。

## 6. 安全红线

- 本地网关仅绑定 `127.0.0.1:8765`，`zgo-hk` 映射端口仅绑定 `127.0.0.1:18080`。
- 100% 走 Gemini 官方 Custom MCP 协议，严禁 Cookie 劫持或逆向脚本。
- `zgo-hk` 与 `vps-do` 现有 `hysteria-server`（UDP 443）与 `hy2-dnsmasq`（127.0.0.1:5353）零改动。
- 详细部署步骤与验收回滚见 `docs/DEPLOYMENT_RUNBOOK.md`。
