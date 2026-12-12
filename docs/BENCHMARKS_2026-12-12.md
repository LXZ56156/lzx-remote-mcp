# 实测基线数据记录（2026-12-12）

采集时间：2026-12-12 00:46–00:48（北京时间）  
采集方式：LZX 本地实测脚本 + 三台 VPS 并行 SSH 采集 + 本地真实大图压测。

## 1. 三台 VPS 资源与网络性能对比

| 指标 | `zgo-hk` (`38.175.199.237`) | `vps-do` (`24.199.121.61`) | `huawei-app` (`110.41.87.36`) |
| :--- | :--- | :--- | :--- |
| **主机名 / OS** | `zgo-hk-01` / Ubuntu 24.04.5 LTS | `vless-sfo3-01` / Ubuntu 24.04.4 LTS | `shared-app-host-01` / Ubuntu 24.04.4 LTS |
| **CPU / 内存余量** | 1 vCPU / 609 MB 可用（总 913 MB） | 1 vCPU / 600 MB 可用（总 961 MB） | 2 vCPU / 1,012 MB 可用（总 1,775 MB） |
| **磁盘余量** | 8.0 GB 可用（总 9.3 GB） | 19 GB 可用（总 24 GB） | 23 GB 可用（总 40 GB） |
| **TCP 80 / 443 状态** | **完全空闲**（HY2 仅占 UDP 443） | TCP 443 空闲；Nginx 占 80/8443 | TCP 443 被 SSH 占用；Nginx 占 80 |
| **现有证书** | 无（待 Caddy 签发 6 天 IP 证书） | `/etc/letsencrypt/live/venera`（6 天 IP 证书） | 无 |
| **LZX → VPS 上传 (3 MB)** | **0.73 s (4.10 MB/s)** | 5.50 s (0.55 MB/s) | 0.93 s (3.21 MB/s) |
| **VPS → LZX 下载 (3 MB)** | **1.18 s (2.54 MB/s)** | 6.01 s (0.50 MB/s) | 4.24 s (**0.71 MB/s**) |
| **到 Google API (`generativelanguage`)** | TCP 5.0–18.6 ms / TLS 45.9–55.8 ms / **TTFB 64.9–76.6 ms** | TCP 2.1–3.9 ms / TLS 38.3–42.6 ms / **TTFB 58.4–63.1 ms** | **`code=000`（不可达）** |
| **到 Gemini (`gemini.google.com`)** | TCP 20.9–35.6 ms / TLS 50.9–77.5 ms / **TTFB 116.8–129.0 ms** | TCP 1.9–2.8 ms / TLS 37.4–40.0 ms / **TTFB 91.0–93.0 ms** | **`code=000`（不可达）** |

## 2. LZX 本机软件环境与现有 MCP 状态

- **已就绪运行时**：`Node.js v24.18.0`、`Python 3.13.12`、`uv 0.10.9` / `uvx`、`Pillow 12.2.0`、`aiohttp 3.14.1`、`rg 15.2.0`、`fd 10.4.2`、`rclone 1.76.0`、`tailscale`、`ssh`。
- **代理监听**：Clash Verge 混合代理监听 `127.0.0.1:7897`。
- **未安装（按决策免装编译器）**：`cargo`、`rustc`、`go`、`frpc`、`rathole`、`cloudflared`、`caddy`、`nssm`、`fastmcp`、`uvicorn`、`orjson`、`pywinpty`。
- **商业版 Desktop Commander 现状**：版本 `v0.3.5`，当月调用已达 **5,562 / 10,000 次**（`start_process` 1,701、`read_process_output` 928、`read_file` 1,216、`edit_block` 962）；`McpUiPreviews` (`showMCPUi`) 处于开启状态。
- **本地已有 GUI / 浏览器 MCP**：
  - `codex-cua`：`@jellyfish-p/codex-computer-use-mcp` v0.6.2，14 工具，底层 `@oai/sky` (`codex-computer-use.exe`)。
  - `codex-browser`：65 工具，ChatGPT 桌面端 + Edge 扩展桥接，已配置 `CODEX_BRIDGE_NO_AUTO_FOREGROUND=1`。

## 3. LZX 真实图片压缩基准（Ryzen 7 7840H，Pillow 12.2.0）

样本：LZX 本地真实 `2048×3072` PNG，原始大小 **8,975.8 KB**。

| 方案 | 输出体积 | Base64 线上传输 | 本地转码耗时 | 相比原版 DC 缩减 | 经 `zgo-hk` (4.10 MB/s) 传输耗时 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 原版 DC `read_file`（含 `structuredContent` 重复） | 8,975.8 KB | **23,929.5 KB** | 0 ms | 基线（超 20 MB 上限） | ~5.8 s |
| Pillow `1536px WebP q=80` | **127.6 KB** | **170.1 KB** | 558.3 ms | **-99.3%（140×）** | **~41 ms** |
| Pillow `1280px WebP q=78` | **82.4 KB** | **109.8 KB** | 340.1 ms | **-99.5%（218×）** | **~27 ms** |

## 4. V7 生产实测与公网 E2E 基准（2026-12-12 13:36）

采集入口：`https://lzx-mcp-hk.duckdns.org`（公网 HTTPS 全链路，`scripts/e2e_verify.py` 22/22 PASS + `tests/test_v7_unit.py` 8/8 PASS）。

| 测试项 | 实测结果 | 说明 |
| :--- | :--- | :--- |
| 本地单元测试（`tests/test_v7_unit.py`） | **8/8 PASS（1.957 s）** | 覆盖 `PermissionError` 重试、二进制嗅探、`.secrets/` 防护、缩进容错、REPL 回显、并发 `get_or_create`、`$LASTEXITCODE=$null`、Win64 RSS |
| 公网全链路 E2E（`scripts/e2e_verify.py`） | **22/22 PASS（60.47 s）** | 包含 `5d` V7 回归项与 `/healthz` 遥测断言 |
| V7 `$LASTEXITCODE = $null`（含冷建会话） | **1,461 ms（exit_code=0）** | 零卡死、零超时，同步通过二进制与 `.secrets/` 拦截验证 |
| ConPTY 6s 长命令 / Stopwatch 精确轮询 | **6.20 s / 2,520.0 ms** | 空等 4s 后轮询仍精确还原 2.5s 命令真实执行耗时 |
| `read_image_fast(screen)` 桌面对话直达 | **52.7 KB WebP / 650 ms** | 直出 WebP 跳过 PNG 中转 |
| `read_image_fast` 双模读图 + 短链上传 | **9.4 KB WebP / 334 ms** | 短链 `/i/<id>.webp` 公网 HTTP `200` |
| `get_schema`（内存缓存命中） | **208.8 ms（含公网 RTT）** | 53 子工具全量内存缓存 |
| `call_subtool` CUA 变量传递 / 2 步 CUA+Browser 管线 | **73.1 ms / 450.3 ms** | 单次 RTT 串联多步子工具调用 |
| 重启后 `/healthz` 实时遥测 | **RSS `101.4 MB`，`conpty_active=0`** | `gateway.server` / `tunnel_supervisor` / `ssh.exe` 均 1 实例，孤儿 `0` |

## 5. V11 生产实测与主动看门狗验证基线（2026-12-12 20:55–21:08）

采集入口：`https://lzx-mcp-hk.duckdns.org/mcp`（公网 HTTPS 全链路，本地单测 **43/43 PASS** + 公网 E2E **24/24 PASS**）。

| 测试项 | 实测结果 | 说明 |
| :--- | :--- | :--- |
| 本地单元测试（`tests/` 全量） | **43/43 PASS（48.51 s）** | `test_v7_unit` (8) + `test_v8_unit` (20) + `test_v9_deep_sim` (15)，零日志污染 |
| 公网全链路 E2E（`scripts/e2e_verify.py`） | **24/24 PASS（39.36 s）** | 覆盖 OAuth/ConPTY/文件/看图/Browser/CUA/Serena/V6–V9 回归与 `/healthz` |
| `read_image_fast(screen, crop=[0,0,800,500])` | **26.8 KB WebP（编码 21.3 ms + 上传 215.1 ms）** | 1171.9 KB 原图压至 26.8 KB，直连图床短链 HTTP 200 |
| `browser_*` 3 步 / 4 步变量管线 | **279.9 ms / 323.2 ms** | 单 RTT 完成 `create_tab` → `sleep_ms` → `$steps[0].re(...)` / `$prev.num` → `evaluate` → `close_tab` |
| `desktop_*` 2 步管线（热态） | **60.0 ms** | `$prev.json.windows[0].id` 原生整数传参；长闲置唤醒后后台异步再预热 |
| `serena_*` 2 步 LSP 管线（冷启） | **6.28 s** | 自动拉起 Serena、注入 `session`、激活项目并解析 `gateway/win_job.py` 符号 |
| `get_schema`（内存缓存） | **11.0 ms** | 53 子工具常驻内存缓存 |
| 隧道主动看门狗实战自愈（21:08） | **2s 自动重连恢复** | 真实捕获假活 `ssh.exe`（PID 5288），连续 2 次探测失败后自动强杀并重连成功 |
| 重启后 `/healthz` 实时遥测 | **RSS `18.2 MB`，`conpty_active=0`** | `gateway.server` / `tunnel_supervisor` / `ssh.exe` 均 1 实例，孤儿 `0` |
