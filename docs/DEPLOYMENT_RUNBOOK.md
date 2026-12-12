# 部署、托管、验收与回滚手册（`zgo-hk` + LZX 生产落地版）

## 阶段 1：`zgo-hk` (`38.175.199.237`) 边缘节点部署

> 操作前注意：严禁触碰现有的 `hysteria-server`（UDP 443）与 `hy2-dnsmasq`（`127.0.0.1:5353`）。

1. **放行防火墙端口**（已先备份至 `/root/backups/lzx-mcp-predeploy/`）：
   - 放行 `80/tcp`（ACME HTTP-01 验证）与 `443/tcp`（Caddy HTTPS 入口）；因改用原生 OpenSSH 反向隧道，无需额外放行 `2333/tcp`。
2. **部署预编译 `caddy` v2.11.9（Linux amd64）**：
   - 使用 `configs/zgo-hk/Caddyfile.template` 写入 `/etc/caddy/Caddyfile`，全局配置 `key_type p256` 与 `protocols h1 h2`（**禁用 HTTP/3，确保不争抢 HY2 的 UDP 443**）。
   - 对外主站为 `https://lzx-mcp-hk.duckdns.org`（自动签发 90 天 Let's Encrypt ECDSA P-256 域名证书），同时保留 `https://38.175.199.237` 仅供本机直连上传 `/_img_upload/*`（绕开代理回环）。
3. **配置 10 分钟短链图床与自动清理**：
   - `/opt/lzx-img-upload/server.py`（`lzx-img-upload.service`，仅监听 `127.0.0.1:18081`）验证 Bearer Token 后原子写入 `/var/www/mcp-images/`；Caddy 将 `/_img_upload/*` 反代至 `127.0.0.1:18081`，将 `/i/*` 作为静态短链对外提供。
   - 使用 `lzx-mcp-images-cleanup.timer` + `lzx-mcp-images-cleanup.service` 每 5 分钟清理超过 10 分钟的临时图片。
4. **配置 `sshd` 保活防僵尸端口**：
   - `/etc/ssh/sshd_config.d/99-lzx-tunnel.conf` 设置 `ClientAliveInterval 15`、`ClientAliveCountMax 2`、`TCPKeepAlive yes`，确保网络抖动后 30 秒内释放 `127.0.0.1:18080`。
5. **阶段 1 验收**：
   - `openssl s_client -connect lzx-mcp-hk.duckdns.org:443 -servername lzx-mcp-hk.duckdns.org -verify_return_error` 确认返回 Let's Encrypt 90 天 `EC P-256` 有效域名证书。
   - `systemctl is-active hysteria-server hy2-dnsmasq caddy lzx-img-upload lzx-mcp-images-cleanup.timer` 全部为 `active`。

## 阶段 2：LZX 本机 FastMCP 4.2.8 网关与无窗口守护部署

1. **初始化 Python 3.13 独立环境（复用本机 `uv`）**：
   ```powershell
   cd D:\projects\lzx-remote-mcp\gateway
   uv init --python 3.13 --name lzx-remote-mcp-gateway --no-readme
   uv add "fastmcp[code-mode]>=3.1.0" uvicorn orjson pillow httpx h2 pywinpty pyjwt cryptography pypdf python-docx openpyxl
   ```
2. **零编译安装 Serena（Python 3.13）**：
   ```powershell
   uv tool install --python 3.13 --force --from "git+https://github.com/oraios/serena" serena-agent
   ```
   - 工具 Schema 静态缓存于 `configs/lzx/serena-tools-cache.json`（`--context claude-code --agent-interface tools` 保留 23 个 LSP 语义工具），支持**零唤醒发现 + 按需懒启动 + 15 分钟（900s）闲置自动回收**。
3. **无窗口后台常驻托管（彻底消除黑框）**：
   - 运行 `.\scripts\install-autostart.ps1` 注册两个用户态计划任务（保留交互桌面与 Edge 会话权限，登录自启 + 崩溃重启）：
     - `LZX-RemoteMCP-Gateway`：`gateway\.venv\Scripts\pythonw.exe -m gateway.server`（内置全局子进程 `CREATE_NO_WINDOW` 补丁、Stateful Streamable HTTP `session_idle_timeout=1800s`、`uvicorn` `timeout_keep_alive=120s` 防止与 Caddy `keepalive 90s` 竞态 502、ConPTY 30 分钟闲置 GC、`main()` 按需挂载 10 MB `RotatingFileHandler` 与 `lifespan` 优雅关闭）。
     - `LZX-RemoteMCP-Tunnel`：`gateway\.venv\Scripts\pythonw.exe scripts\tunnel_supervisor.pyw`（无窗口托管 Windows 原生 `ssh.exe -R 127.0.0.1:18080:127.0.0.1:8765 zgo-hk`，内置 Named Mutex 单实例锁、Win32 `KILL_ON_JOB_CLOSE` Job Object、孤儿清理、2s→15s 指数退避、每 20s 无代理直连 `https://38.175.199.237/healthz` 端到端主动看门狗自愈与 10 MB 日志轮转；建议同时在 Clash Verge 规则中为 `38.175.199.237` 添加 `DIRECT` 规则避免 TUN 层偶发 `Send-Q` 堵死）。
4. **日常运维与状态自检**：
   - 运行 `.\scripts\status.cmd`（可双击不闪退）或 `.\scripts\status.ps1` 查看计划任务、公网 `/healthz`（直连受阻时自动回退直连 IP 与本地 `127.0.0.1:8765`，含 `cached_subtools`、ConPTY 活跃会话数、`Serena` 运行态与 `session_ready`）及 TLS 证书剩余天数（直连 SNI 受阻时自动回退 `ssh zgo-hk` 查询本地 Caddy 证书）。
   - 运行 `.\scripts\status.cmd -CopyPasscode` 安全复制 `admin_passcode` 到剪贴板（不回显到终端）。

## 阶段 3：接入 Gemini 网页端与端到端验收

1. **自动化全链路验收与本地单测**：
   ```powershell
   # 本地单元测试（43/43 PASS）
   D:\projects\lzx-remote-mcp\gateway\.venv\Scripts\python.exe -m unittest discover -s tests -v
   # 公网全链路验收（24/24 PASS）
   D:\projects\lzx-remote-mcp\gateway\.venv\Scripts\python.exe D:\projects\lzx-remote-mcp\scripts\e2e_verify.py
   ```
   覆盖：OAuth 2.1 + PKCE (`S256`) + DCR + Non-rotating Refresh Token（2×刷新）、8 工具暴露与 `ToolAnnotations`、ConPTY 多行零回显/状态持久/15s 默认超时/`exit_code`/6s 长命令/`interrupt=True`/`raw_stdin=True`/RTK 输出降噪/超长截断、LF/CRLF 与 UTF-16 保留 + 缩进容错匹配 + `mkdir`/`move`/`.xlsx` 区间读写 + `undo` 回滚、`read_file` 大纲/反向 tail/并发批量读/目录树+项目上下文、`search_files` 三引擎参数、双模 WebP 读图（文件 + `screen` + `crop`）与 `/i/` 短链、53 子工具内存缓存、`call_subtool(steps=...)` 本地变量管线、懒加载 `Serena` 自动注入 `session`、隧道主动看门狗、增强 `/healthz` 与 RFC 7009 `/revoke` HTTP `200`。
2. **绑定 Gemini 网页端**：
   - 打开 `https://gemini.google.com` → **Settings → Connected Apps → Custom apps**，填入 `https://lzx-mcp-hk.duckdns.org/mcp`。
   - 跳转至授权确认页时，通过 `.\scripts\status.cmd -CopyPasscode` 复制口令粘贴批准（若本机 Clash 将 `lzx-mcp-hk.duckdns.org` 代理到 `zgo-hk` 导致自回环，在 Clash 规则中为该域名添加 `DIRECT` 即可）。
   - 确认工具列表精确显示 **8 个工具** 且 8/8 正常调用后，即可停用商业版 Desktop Commander Remote MCP。

## 回滚方案

- **`zgo-hk` 回滚**：`systemctl disable --now caddy lzx-img-upload lzx-mcp-images-cleanup.timer`、删除 `/etc/ssh/sshd_config.d/99-lzx-tunnel.conf` 并删除新增的 UFW `80/tcp`、`443/tcp` 规则，100% 恢复至部署前原状，全程零影响 HY2。
- **LZX 回滚**：运行 `.\scripts\uninstall-autostart.ps1` 停止并卸载两项计划任务，在 Gemini 网页端切回原连接器即可。
