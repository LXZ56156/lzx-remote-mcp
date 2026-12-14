# AGENTS.md — LZX Remote MCP Project Rules

> 任何进入 `D:\projects\lzx-remote-mcp` 工作的 Agent（Gemini / Claude Code / Codex / Antigravity）必须先阅读本文件与 `docs/PROGRESS.md`，严格遵守以下架构红线与工程纪律。

## 1. 项目定位与唯一真相源

- **项目目标**：在 Windows 11 主机（LZX）与自有边缘 VPS（`vps-do`，`24.199.121.61`，已从 `zgo-hk` 无缝迁移）上构建**零域名、零编译、低延迟、图片提速 30–200 倍、原生音视频多模态直传、本地 Agent 级操控体验**的自托管 Remote MCP 体系，完整替代商业版 Desktop Commander Remote MCP。
- **文档体系索引**：
  - `docs/ARCHITECTURE_V2.md`：当前生产落地架构文档（V11 生产版，与 Google Doc《LZX 自托管最强 Remote MCP 架构与部署方案》同步）。
  - `docs/BENCHMARKS_2026-12-12.md`：LZX 本机、三台 VPS、真实图片压缩与最新 V11 生产全链路实测基线。
  - `docs/DEPLOYMENT_RUNBOOK.md`：`zgo-hk` 与 LZX 分步部署、无窗口守护与主动看门狗、验收与回滚操作手册。
  - `docs/MIGRATION_VPS_DO_PLAN.md`：`zgo-hk` → `vps-do` 边缘节点迁移方案、实测对比与生产切流验收实录（已完成）。
  - `docs/PROGRESS.md`：当前运行态总览、里程碑进度与历次全量验收记录。
  - `docs/archive/OPTIMIZATION_ROADMAP_V3.md` ～ `V8.md`：历史 V3–V8 深度审计与优化路线图归档（均已闭环）。
  - `configs/`：服务端与客户端配置模板（不含明文密钥）。

## 2. 不可违背的架构红线（Hard Constraints）

1. **零成本独享域名策略**：不买付费域名；主力入口使用 `vps-do` (`24.199.121.61`) + DuckDNS 免费二级域名 `https://lzx-mcp-hk.duckdns.org/mcp`（PSL 独享 Let's Encrypt 限额，满足 Gemini 网页端强制 FQDN 表单校验，Nginx TCP 443 HTTP/2 + Certbot 自动签发/续签 90 天 ECDSA P-256 证书）；本机图床上传经 OpenSSH 正向转发 `-L 127.0.0.1:18081:127.0.0.1:18081` 走 `http://127.0.0.1:18081/_img_upload/` 绕开公网直连与代理回环。严禁改用易撞限额的 `sslip.io` / `nip.io` 或晚高峰抖动的 Cloudflare Tunnel 作为主力。
2. **零编译原则**：不在 LZX 安装 Cargo / Rustup / Go / MSVC Build Tools；所有 Rust/Go 组件（`rathole`、Rust 文件 MCP 等）一律使用官方预编译 Windows x64 二进制；Python 组件使用本机已有 `uv 0.10.9` + `Python 3.13.12`。
3. **复用本地已有王牌组件**：
   - 桌面操控直接复用本地 `codex-cua`（`@jellyfish-p/codex-computer-use-mcp`，底层 `@oai/sky`），不另装 `windows-mcp-server` / `Windows-MCP`。
   - 浏览器自动化直接复用本地 `codex-browser`（Edge 真实登录态 + 全程真后台 `CODEX_BRIDGE_NO_AUTO_FOREGROUND=1`）+ `agent-browser`（隔离兜底），不另装 `Playwright MCP`。
4. **65+ 工具上下文防爆与 Gemini 安全策略兼容**：严禁将 `codex-browser`（65 工具）或 `codex-cua`（14 工具）裸暴露给 Gemini 网页端，且**禁止暴露接收任意 `code` 字符串执行代码的工具**（如 `execute(code=...)` / `run_python_batch(code=...)`，会被 Gemini 平台安全策略拦截）。必须经过 **白名单裁剪（`codex-browser` 65→16，见 `configs/lzx/codex-browser-allowlist.json`）+ 5 个高频直通工具 + 3 个声明式发现/路由元工具（`search`、`get_schema`、`call_subtool`）**，对外总暴露精确控制在 **8 个工具**。
5. **Gemini Web 协议硬约束**：
   - 仅使用 Streamable HTTP（MCP `2025-03-26` 至 `2025-11-25`）；
   - TLS 必须 `key_type p256`（完整证书链，公网 IPv4）；
   - OAuth 2.1 + PKCE (`S256`) + DCR，**Refresh Token 绝对禁止轮换（Non-rotating）**；
   - 媒体传输必须走 **图片 WebP 1280/1536px 压缩 + 剥离 `structuredContent` 重复 + `/i/` 10 分钟临时短链双模输出**；音视频走 **0 字节经 JSON-RPC、`<12 MB` 无损直传 / NVENC+x264 自适应代理转码（默认 `720p/24fps/CRF26/96k AAC`）+ 独立媒体隧道（`-R 18082`）零落盘 `/m/<token>` 流式直出（上限 100 MB，VPS 零落盘、不占主隧道 `18080`）**。
6. **生产代理零干扰**：`zgo-hk` 与 `vps-do` 上现有的 `hysteria-server`（UDP 443）和 `hy2-dnsmasq`（`127.0.0.1:5353`）**禁止改动、重启或占用其端口**；MCP 仅使用隔离的 TCP 80/443（Caddy 禁用 HTTP/3 `protocols h1 h2`）与原生 OpenSSH 独立双反向隧道（控制面 `127.0.0.1:18080` + 媒体流 `127.0.0.1:18082`，无额外公网隧道端口）。
7. **安全与密钥纪律**：
   - 本地网关仅绑定 `127.0.0.1:8765`，VPS 映射端口仅绑定 `127.0.0.1:18080` / `127.0.0.1:18082`，严禁 `0.0.0.0` 无鉴权裸奔；
   - 所有 Token、OAuth 客户端密钥、证书路径敏感信息一律存放于 `.secrets/`（已在 `.gitignore` 忽略），严禁写入 `docs/`、`configs/` 或打印到对话日志。
   - 严禁使用 `npx` 拉起本地 MCP 子进程；全部由网关常驻池化启动。

## 3. 工程执行规范

- 改动 VPS 防火墙、systemd 服务或 Windows 服务前，先备份现有配置并保留明确回滚命令。
- 每次功能开发或部署节点完成后，必须先跑本地单元测试（`tests/test_v7_unit.py` + `tests/test_v8_unit.py` + `tests/test_v9_deep_sim.py` + `tests/test_v14_media.py`）与公网验收探针（`scripts/e2e_verify.py`：TLS P-256 校验、OAuth 发现端点、`/mcp` 握手、ConPTY 会话持久性、WebP 双模看图延迟与 `/healthz` 遥测）并记录实测结果，再更新 `docs/PROGRESS.md`。
- 始终使用简体中文撰写文档与汇报，保留技术术语与路径原文。
