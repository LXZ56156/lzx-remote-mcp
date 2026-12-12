# LZX Self-Hosted Remote MCP (`lzx-remote-mcp`)

面向 Windows 11 主机（LZX）与 Gemini 网页端官方 Custom MCP 连接器的高性能自托管远程控制与开发架构。

## 核心特性

- **零成本独享限额 HTTPS**：基于香港 `zgo-hk` (`38.175.199.237`) + DuckDNS 免费二级域名 `https://lzx-mcp-hk.duckdns.org/mcp`（位于 Public Suffix List 独享 Let's Encrypt 限额，满足 Gemini 网页端强制 FQDN 校验）+ Caddy v2.11.9 自动签发 90 天 ECDSA P-256 域名证书（禁用 HTTP/3 与现有 HY2 `UDP 443` 零冲突）。
- **零误报原生反向隧道**：使用微软原生签名 OpenSSH (`ssh.exe -N -T -R 127.0.0.1:18080:127.0.0.1:8765 zgo-hk`) 配合 `zgo-hk` `sshd` 保活（`ClientAliveInterval 15`, `ClientAliveCountMax 2`）与无窗口 `pythonw.exe` 智能退避守护（检测 `18080` 僵尸端口冲突自动 ≥5s 退避），规避 Defender 对第三方穿透工具的误报并关闭多余公网端口。
- **图片提速 30–200 倍 + 剪贴板/桌面对话直达**：全局 `ImageOptimizationMiddleware` 与 `read_image_fast` 支持本地图片、`clipboard`（`Win+Shift+S` 剪贴板）与 `screen`（一键截屏），压缩为 WebP 后直连 `38.175.199.237` 上传（绕开本机代理回环，实测 **256–314 ms**），对外返回 10 分钟 TTL `https://lzx-mcp-hk.duckdns.org/i/<id>.webp` 临时短链（`systemd timer` 每 5 分钟自动清理）。
- **上下文极简 + 本地 Agent 级 V3 体验（精确暴露 8 个工具，节省 93%+ Token 且 100% 兼容 Gemini 安全策略）**：
  - **5 个高频直通工具**：
    - `shell_run`：持久 ConPTY（移除 `PSReadLine` + UTF-8 Base64 点源单行执行，多行/引号/here-string/局部变量零回显零丢行）+ `interrupt=True` Ctrl+C 保留现场 + RTK 风格 `compact=True` 输出降噪 + 30 分钟闲置会话 GC；
    - `read_file`：行号分页 + `start_line < 0` 反向 tail + `paths=[...]` 单次 RTT 批量读 + 递归目录树（含 `.git`/项目上下文一键感知）+ `.pdf`/`.docx`/`.xlsx` 富文档抽取；
    - `write_or_edit_file`：LF/CRLF 与 UTF-8 BOM 原样保留 + 精确/空白容错匹配瀑布（多处命中严格拒绝，失败返回 `closest_match` diff）+ 原子批改 `edits` + CAS 并发告警 + 20 步 `mode="undo"` 一键回滚 + 3 行 unified diff 与 `.py`/`.json`/`.toml`/`.yaml`/`.js` 语法校验；
    - `search_files`：`rg`/`fd`/Python 三引擎统一支持 `glob`、`include_hidden=True` 与 `literal=True`；
    - `read_image_fast`：双模 WebP + 短链读图（支持文件/`clipboard`/`screen`）。
  - **3 个声明式子系统路由元工具**（`search`、`get_schema`、`call_subtool`）：子工具元数据常驻内存缓存（51 子工具，`get_schema` 实测 ~11 ms）；`call_subtool` 支持单工具调用与 `steps=[...]` 单次 RTT 本地多步批处理管线；收纳裁剪版 `codex-browser`（65 → 14，后台静默不抢焦点）、`codex-cua`（14）以及 **零唤醒懒加载 + 自动 `session` 注入 + 15 分钟闲置自动回收的 `Serena`**（23 个 LSP 语义工具）。
  - **会话与注解规范**：保留默认 Stateful Streamable HTTP 并配置 `session_idle_timeout=1800s` 自动回收闲置会话；全部 5 个只读工具（`read_file`、`search_files`、`read_image_fast`、`search`、`get_schema`）均已标注标准 MCP `ToolAnnotations(readOnlyHint=True, destructiveHint=False)`。
- **零黑框常驻运行**：全部后台任务通过 `pythonw.exe`（GUI 子系统）+ 全局子进程 `CREATE_NO_WINDOW` 补丁托管，无可见终端窗口，日志 10 MB 自动轮转。

## 目录结构

```text
D:\projects\lzx-remote-mcp\
├── AGENTS.md                        # Agent 入口规则、架构红线与文档索引
├── README.md                        # 项目总览（本文件）
├── .gitignore                       # 忽略 .secrets/、.venv/、bin/、logs/、临时文件
├── docs/
│   ├── ARCHITECTURE_V2.md           # 完整技术架构（v3.0 生产落地版）
│   ├── BENCHMARKS_2026-12-12.md     # LZX + 三台 VPS + 图片压缩实测基线
│   ├── DEPLOYMENT_RUNBOOK.md        # zgo-hk & LZX 部署、无窗口托管、验收与回滚手册
│   ├── OPTIMIZATION_ROADMAP_V3.md   # V3 深度体检、开源调研取长补短与优化路线图
│   ├── OPTIMIZATION_ROADMAP_V4.md   # V3 真机审计 Bug 清单、DC 对比与 V4 极致优化路线图
│   └── PROGRESS.md                  # 阶段进度与全量验收记录
├── configs/
│   ├── zgo-hk/
│   │   ├── Caddyfile.template       # Caddy 6 天 IP 证书 + P-256 + 禁用 HTTP/3 + 短链图床模板
│   │   └── rathole-server.toml.template  # 备选隧道模板（主力已切原生 OpenSSH）
│   └── lzx/
│       ├── codex-browser-allowlist.json  # codex-browser 65 → 14 静态白名单
│       ├── serena-tools-cache.json       # Serena 23 工具静态 Schema 缓存（零唤醒发现）
│       └── rathole-client.toml.template
├── gateway/                         # FastMCP 4.2.8 聚合网关源码
│   ├── config.py                    # 路径、密钥与子系统探测
│   ├── oauth_provider.py            # SQLite 持久化 OAuth 2.1 + Non-rotating + 防爆破限流
│   ├── image_middleware.py          # 全局 WebP 压缩 + /i/ 短链双模中间件
│   ├── shell_pool.py                # 持久 ConPTY Shell 池（Base64 多行隔离、RTK 降噪、30m GC）
│   ├── core_tools.py                # 5 个高频直通工具（V3 全能读写/批改/检索/看图）+ ToolAnnotations
│   ├── lazy_serena.py               # Serena 零唤醒懒加载 + 自动 session 注入 + 15m 闲置回收
│   └── server.py                    # 主入口、子工具缓存、steps 批处理管线、1800s 会话回收与 /healthz
├── scripts/                         # 运维、自启与端到端验收脚本
│   ├── install-autostart.ps1        # 注册无窗口 pythonw 计划任务（开机/登录自启）
│   ├── uninstall-autostart.ps1      # 卸载计划任务
│   ├── tunnel_supervisor.pyw        # 无窗口 OpenSSH 反向隧道守护（指数退避 + 日志轮转）
│   ├── status.ps1 / status.cmd      # 一键运维体检面板（支持 -CopyPasscode 安全复制口令）
│   └── e2e_verify.py                # 公网 HTTPS 全链路自动化验收探针
└── .secrets/                        # 本地私密凭据与 SQLite OAuth 状态（不入 Git）
```

## 快速运维与接入

- **查看运行状态与证书有效期**：双击 `scripts\status.cmd` 或终端运行 `.\scripts\status.ps1`。
- **复制 OAuth 授权口令（不回显）**：运行 `.\scripts\status.cmd -CopyPasscode`（或 `.\scripts\status.ps1 -CopyPasscode`）。
- **Gemini 网页端接入**：打开 `https://gemini.google.com` → **Settings → Connected Apps → Custom apps**，填入 `https://lzx-mcp-hk.duckdns.org/mcp`，在授权确认页粘贴口令批准即可。
- **公网全链路自检**：运行 `.\gateway\.venv\Scripts\python.exe .\scripts\e2e_verify.py`。
