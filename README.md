# LZX Self-Hosted Remote MCP (`lzx-remote-mcp`)

面向 Windows 11 主机（LZX）与 Gemini 网页端官方 Custom MCP 连接器的高性能自托管远程控制与开发架构。

## 核心特性

- **零成本独享限额 HTTPS**：基于 `vps-do`（DigitalOcean SFO3，`24.199.121.61`）+ DuckDNS 免费二级域名 `https://lzx-mcp-hk.duckdns.org/mcp`（位于 Public Suffix List 独享 Let's Encrypt 限额，满足 Gemini 网页端强制 FQDN 校验）+ Nginx TCP 443 HTTP/2 + Certbot 自动签发/续签 90 天 ECDSA P-256 域名证书（禁用 HTTP/3 与现有 HY2 `UDP 443` 零冲突）。
- **零误报独立双 SSH 隧道 + 流量感知主动看门狗**：使用微软原生签名 OpenSSH 维护两条独立 TCP 隧道——主控隧道 (`-R 127.0.0.1:18080:127.0.0.1:8765 -L 127.0.0.1:18081:127.0.0.1:18081`) 与独立媒体流隧道 (`-R 127.0.0.1:18082:127.0.0.1:8765`)，彻底隔离大视频流与 MCP 控制面（杜绝队头阻塞）—— 配合 `vps-do` 受限隧道用户 `lzx-mcp-tunnel` 与 `sshd` 保活（`ClientAliveInterval 15`, `ClientAliveCountMax 2`）、无窗口 `pythonw.exe` 智能退避守护（Named Mutex 单实例锁 + 孤儿 `ssh.exe` 自动清理 + 公共 Win32 `KILL_ON_JOB_CLOSE` Job Object 托管 + 每 20s 流量感知主动看门狗：结合本地 `/healthz?detail=1` `tool_calls_total` 活跃流量守卫杜绝抖动误杀，区分 `HTTP 502/503/504` 快杀与出网超时 3 次阈值重试，触发 2s 自愈重连）。
- **图片提速 30–200 倍 + 原生音视频多模态直传**：全局 `ImageOptimizationMiddleware`（自动合并多 `TextContent` 块置于 `ImageContent` 之后，防止含截图管线或桌面无障碍树的前置文本在 Gemini 端丢失）与 `read_image_fast` 支持本地图片、`clipboard`（`Win+Shift+S` 剪贴板）、`screen`（直出 WebP 跳过 PNG 中转，支持 `crop=[x,y,w,h]` 越界校验与 `all_screens`）以及**本地音视频（`.mp4/.mov/.mkv/.webm/.mp3/.m4a/.wav` 等）**——`<12 MB` H.264+AAC 短片/音频 0 ms 无损直传，大素材走本机 `h264_nvenc`（回退 `libx264`）自适应档位代理转码（`balanced`/`fast`/`high`/`source`，支持 `start_sec`/`end_sec` 切片与 `audio_only=True`），经独立媒体 SSH 隧道（`-R 18082`）与 Nginx 零缓冲反代（`proxy_buffering off`）直出 10 分钟 TTL 零落盘流式短链 `https://lzx-mcp-hk.duckdns.org/m/<token>.<ext>`（上限 100 MB、VPS 零写盘、0 ms 预上传等待、0 字节视频走 MCP JSON-RPC）。
- **上下文极简 + 本地 Agent 级 V11 体验（精确暴露 8 个工具，节省 93%+ Token 且 100% 兼容 Gemini 安全策略）**：
  - **5 个高频直通工具**：
    - `shell_run`：持久 ConPTY（移除 `PSReadLine` + UTF-8 Base64 点源单行执行，多行/引号/here-string/局部变量零回显零丢行）+ **默认 `default` 会话按 MCP `session_id` 自动隔离**（多对话并发零串扰零排队，显式自定义 `session` 名仍支持跨对话共享）+ 默认 `15s` 同步等待（对齐 Gemini 客户端 20s 硬超时，超 15s 自动返回轮询句柄）+ `$LASTEXITCODE=$null` 安全兼容 + PowerShell `[Diagnostics.Stopwatch]` 精确计时 + 双缓冲增量 ANSI 清洗（含 `[78=>]` 序列，O(chunk) 与 2 MB 滚动轮询偏移完全对齐，轮询期间进程退出同步清理并返回 `exited: true`）+ `raw_stdin=True` 交互式 REPL（双分支回显剥离 + 空闲会话无前台命令拒绝防误写）+ 无锁零假超时 `interrupt=True` Ctrl+C 与 `close=True` 句柄零泄漏释放会话 + 活跃命令 `busy=True` 防串扰 + `Set-Location` 严格校验 + MCP `report_progress` 长命令心跳 + 可选凭据脱敏（`redact_secrets=False` 默认直出无拦截）+ RTK 风格 `compact=True` 输出降噪（覆盖 `pytest`/`unittest`/`Executing <Task>`/包安装/`git diff`/Lint）+ 30 分钟闲置 GC；
    - `read_file`：行号分页 + >1 MB 流式切片防 OOM（兼容 UTF-8 / UTF-16 BOM）+ UTF-16 LE/BE BOM 无损支持 + `start_line < 0` 反向 tail + `outline=True` `<5 ms` AST/正则/Markdown 代码大纲 + `paths=[...]` `asyncio.gather` 真并发批量读（单文件异常隔离 + 注水法预算再分配）+ 8 KB 二进制嗅探拦截 + 高效无拦截直读（可选 `redact_secrets=True` 按需脱敏）+ 递归目录树（附带 `git status`/提交/文档索引）+ 分页 `.pdf`/`.docx`/`.xlsx`（支持 `#Sheet!A1:D50` 锚点区间）抽取；
    - `write_or_edit_file`：原子 `os.replace` 写入（含 Windows `PermissionError` 指数退避重试）+ `mode="mkdir"` / `mode="move"`（`destination` 参数，自动捕获实际落盘路径同步迁移 CAS/Undo 键，支持移入已存在目录）+ 原生 `.xlsx` / `.xlsx#Sheet!A1:C5` 单元格区间写入 + LF/CRLF 与 UTF-8/UTF-16 BOM 原样保留（含 CRLF-safe `append`）+ 精确/缩进自适应空白容错匹配瀑布 + 原子批改 `edits` + CAS 并发告警/`strict_cas=True` 硬拦截 + 20 步 `mode="undo"` 一键回滚（含新建文件删除回滚）+ 3 行 unified diff 与零落盘 `.py`/`.json`/`.toml`/`.yaml`/`.js`/`.ps1`（UTF-8）AST 语法校验；
    - `search_files`：`rg`/`fd`/Python 三引擎统一支持 `ignore_case`、`context_lines=0..10`、动态 `--max-count`、`glob`、`include_hidden=True` 与 `literal=True`；
    - `read_image_fast`：全异步双模 WebP 读图（支持文件/`clipboard`/`screen`/`crop` 越界校验/`all_screens` + 损坏图片容错）+ **原生音视频多模态代理与短链直传**（`media_preset='balanced'|'fast'|'high'|'source'`、`<12 MB` 无损直传、NVENC/x264 代理转码、`start_sec`/`end_sec` 区间切片、`audio_only=True` 纯音轨、100 MB 独立隧道零落盘 `/m/` 流式直出）。
  - **3 个声明式子系统路由元工具**（`search`、`get_schema`、`call_subtool`）：子工具元数据常驻内存缓存（53 子工具，`get_schema` 实测 ~8 ms）；`call_subtool` 支持单工具调用与 `steps=[...]` 单次 RTT 本地多步管线（支持 `{"sleep_ms": N}` 等待步、`$steps[i].json.a.b[0]` / `$steps[i].re(pattern)` / `$prev.*` 防二次注入变量传递与每步 `report_progress`）；收纳启动并发预热的裁剪版 `codex-browser`（65 → 16，含 `codex_user_tabs` / `codex_claim_tab` / `codex_finalize` 完整标签接管释放闭环，后台静默不抢焦点）、后台静默全预热 + 无头自动授权与持久化（`CODEX_CUA_AUTO_APPROVE=1`）+ 60s Turn 超时 + MSIX 别名解析与过期 `screenshotId` 自愈的 `codex-cua`（14）以及 **零唤醒懒加载 + 自动 `session` 注入 + 15 分钟闲置自动回收的 `Serena`**（23 个 LSP 语义工具）；保留 `/healthz?detail=1` 匿名隐私隔离与脱敏持久化审计日志 `logs/audit.jsonl`（10 MB × 3 轮转）。
  - **会话与注解规范**：保留默认 Stateful Streamable HTTP 并配置 `session_idle_timeout=1800s` 自动回收闲置会话、`uvicorn` `timeout_keep_alive=120s`（高于 Caddy 上游 `keepalive 90s`，杜绝跨隧道临界 502），日志 `RotatingFileHandler` 仅在 `main()` 启动时挂载，与本地单元测试完全隔离；全部 5 个只读工具（`read_file`、`search_files`、`read_image_fast`、`search`、`get_schema`）均已标注标准 MCP `ToolAnnotations(readOnlyHint=True, destructiveHint=False)`，其余 3 个执行/写入工具均标注 `destructiveHint=False, openWorldHint=False` 减少不必要中断。
- **零黑框 + 零孤儿常驻运行**：全部后台任务通过 `pythonw.exe`（GUI 子系统）+ 全局子进程 `CREATE_NO_WINDOW` / `stdin=DEVNULL` 补丁 + 公共 Win32 `KILL_ON_JOB_CLOSE` Job Object（`gateway/win_job.py`）托管，强杀网关 100% 同步回收全部子进程，日志 10 MB 自动轮转。

## 目录结构

```text
D:\projects\lzx-remote-mcp\
├── AGENTS.md                        # Agent 入口规则、架构红线与文档索引
├── README.md                        # 项目总览（本文件）
├── .gitignore                       # 忽略 .secrets/、.venv/、bin/、logs/、临时文件
├── docs/
│   ├── ARCHITECTURE_V2.md           # 当前生产完整技术架构（V11 生产落地版）
│   ├── BENCHMARKS_2026-12-12.md     # LZX + 三台 VPS + 图片压缩 + V11 生产实测基线
│   ├── DEPLOYMENT_RUNBOOK.md        # zgo-hk & LZX 部署、无窗口守护与看门狗、验收与回滚手册
│   ├── MIGRATION_VPS_DO_PLAN.md     # zgo-hk → vps-do 边缘节点迁移方案、实测对比与生产切流验收实录（已完成）
│   ├── PROGRESS.md                  # 当前运行态总览、阶段进度与全量验收记录
│   └── archive/                     # 历史 V3–V8 深度审计与优化路线图归档（已全部闭环）
│       └── OPTIMIZATION_ROADMAP_V3.md .. V8.md
├── configs/
│   ├── zgo-hk/
│   │   ├── Caddyfile.template       # Caddy 6 天 IP 证书 + P-256 + 禁用 HTTP/3 + 短链图床模板
│   │   └── rathole-server.toml.template  # 备选隧道模板（主力已切原生 OpenSSH）
│   └── lzx/
│       ├── codex-browser-allowlist.json  # codex-browser 65 → 16 静态白名单（含 user_tabs/finalize）
│       ├── serena-tools-cache.json       # Serena 23 工具静态 Schema 缓存（零唤醒发现）
│       └── rathole-client.toml.template
├── gateway/                         # FastMCP 4.2.8 聚合网关源码
│   ├── config.py                    # 路径、密钥与子系统探测
│   ├── win_job.py                   # 公共 Win32 KILL_ON_JOB_CLOSE Job Object 子进程托管模块
│   ├── oauth_provider.py            # SQLite 持久化 OAuth 2.1 + Non-rotating + 防爆破限流
│   ├── image_middleware.py          # 全局 WebP 压缩 + /i/ 短链双模中间件与 64 KB 流式媒体上传
│   ├── media_pipeline.py            # 原生音视频 ffprobe 探测、无损直传与 NVENC/x264 自适应代理转码管线
│   ├── shell_pool.py                # 持久 ConPTY Shell 池（Stopwatch 计时、raw_stdin REPL、close、RTK 降噪、30m GC）
│   ├── core_tools.py                # 5 个高频直通工具（全异步 V7 读写/大纲/富文档/批改/检索/看图/.secrets 防护/二进制嗅探）+ ToolAnnotations
│   ├── lazy_serena.py               # Serena 零唤醒懒加载 + 自动 session 注入 + 15m 闲置回收
│   └── server.py                    # 主入口、53 子工具缓存、steps 变量管线、8 工具全量活跃度与 /healthz RSS/调用遥测
├── tests/
│   ├── test_v7_unit.py              # V7 核心逻辑本地单元测试套件（8/8 PASS）
│   ├── test_v8_unit.py              # V8–V16 核心逻辑、稳定性、并发会话隔离与报错遥测回归测试套件（25/25 PASS）
│   ├── test_v9_deep_sim.py          # V9–V10 安全/并发/边界与真机审计回归测试套件（15/15 PASS）
│   └── test_v14_media.py            # V17–V18 原生音视频直传、零落盘 /m/ 注册表、切片代理与工具集成测试套件（2/2 PASS）
├── scripts/                         # 运维、自启与端到端验收脚本
│   ├── install-autostart.ps1        # 注册无窗口 pythonw 计划任务（开机/登录自启）
│   ├── uninstall-autostart.ps1      # 卸载计划任务
│   ├── ssh_http_proxy.py            # OpenSSH HTTP CONNECT 轻量代理脚本（经 Clash 防自环）
│   ├── tunnel_supervisor.pyw        # 无窗口 OpenSSH 独立双隧道守护（主控 -R 18080/-L 18081 + 媒体 -R 18082 + 主动看门狗）
│   ├── error_report.py              # 真实网页端全链路报错一键复盘脚本（logs/errors.jsonl）
│   ├── status.ps1 / status.cmd      # 一键运维体检面板（支持 -CopyPasscode、本地健康检查与证书校验）
│   └── e2e_verify.py                # 公网 HTTPS 全链路自动化验收探针
└── .secrets/                        # 本地私密凭据与 SQLite OAuth 状态（不入 Git）
```

## 快速运维与接入

- **查看运行状态与证书有效期**：双击 `scripts\status.cmd` 或终端运行 `.\scripts\status.ps1`。
- **复制 OAuth 授权口令（不回显）**：运行 `.\scripts\status.cmd -CopyPasscode`（或 `.\scripts\status.ps1 -CopyPasscode`）。
- **Gemini 网页端接入**：打开 `https://gemini.google.com` → **Settings → Connected Apps → Custom apps**，填入 `https://lzx-mcp-hk.duckdns.org/mcp`，在授权确认页粘贴口令批准即可。
- **公网全链路自检**：运行 `.\gateway\.venv\Scripts\python.exe .\scripts\e2e_verify.py`（25/25 项）。
- **本地单元测试**：运行 `.\gateway\.venv\Scripts\python.exe -m unittest discover -s tests -v`（50/50 项，0 警告，零污染 `logs/gateway.log`）。
