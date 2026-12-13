# 边缘节点迁移方案：`zgo-hk` → `vps-do`（DigitalOcean SFO3）

> 状态：**已完成生产切换与全量验收**（方案定稿：2026-12-12；生产切流与验收：2026-12-13）  
> 原因：`zgo-hk`（`38.175.199.237`）即将到期，需在零额外成本、零停机风险且不干扰现有代理服务的前提下替换公网入口节点。

---

## 1. 候选节点实测对比与选型结论（2026-12-12 实测）

| 评估维度 | 现网 `zgo-hk` (`38.175.199.237`) | 候选 A：`v6vps` 原 HKCloudX (`#1291840`) | 候选 B：**`vps-do` (`24.199.121.61`，推荐)** |
| :--- | :--- | :--- | :--- |
| **公网入口** | 独享 IPv4 | **仅纯 IPv6**（`2404:3881:123:200d::1`）；IPv4 为共享 NAT 仅映 `20013→22` | **独享公网 IPv4** |
| **资源余量** | 1C / 609 MiB / 8.0 GB | 1C / 691 MiB / 3.5 GB | 1C / **618 MiB / 19 GB** |
| **TCP 80 / 443** | Caddy 占用 | 空闲 | **TCP 443 空闲**；TCP 80 已有 Nginx（含 ACME 目录）；HY2 仅占 UDP 443 |
| **LZX SSH 建连** | `< 0.5 s` | **4.8 s – 26.3 s**（4 次中 1 次 5 s 超时失败） | **1.91 – 1.98 s**（3/3 稳定，经 Clash） |
| **LZX 3 MB 上传** | 0.73 s（4.10 MB/s） | **28.87 s（综合 0.10 MB/s，峰值 0.34 MB/s）** | **5.02 s（综合 0.60 MB/s，传输段 1.7 MB/s）** |
| **到 Gemini / API** | 117–129 ms / 65–77 ms | 180 ms（IPv6） | **145 ms（200）/ 60.6 ms** |
| **Gemini / 浏览器兼容** | 100% 兼容 | 纯 IPv6 入口，纯 IPv4 网络下浏览器 OAuth/图床受限且需验证 Gemini 后端 | **100% 兼容（独享 IPv4）** |

### 为什么不选 `v6vps`（原 HKCloudX）作为主力？
1. **无公网 IPv4 443**：只能暴露纯 IPv6（AAAA-only），LZX 在无公网 IPv6 的 Wi-Fi 下无法直连其 SSH 22 端口与 443 端口。
2. **共享 IPv4 NAT 端口丢包严重**：`v6vps` 的 `sshd` 已配置 `UseDNS no` 与 `GSSAPIAuthentication no`，但广东电信 IPv4 到 `154.49.152.38:20013` 丢包高，实测建连 4.8–26.3 s、偶发超时、上传仅 0.10–0.34 MB/s，不适合作为主力 MCP 隧道。

### 为什么选 `vps-do`（DigitalOcean SFO3）？
- 独享 IPv4、零额外费用、磁盘/内存充裕、到 Google API 延迟极低（60.6 ms）。
- 已有 Nginx + `/var/lib/venera-acme`（TCP 80）与 `/etc/letsencrypt/live/`，TCP 443 完全空闲，可**直接复用 Nginx，免装 Caddy**。
- 压缩后 WebP 截图仅 30–130 KB，在长连接隧道下传图仍约 `~0.1 s`。

---

## 2. 只读审计发现的 3 个必须处理项

1. **断 `zgo-hk` 后的 Clash 防自环规则（最关键）**：
   - `vps-do` 的 `/etc/hysteria/config.yaml` ACL 包含 `reject(24.199.121.61)`，不允许 `DO-SFO3-HY2` 代理回连自身 IP。
   - 本次预检时 Clash 出口仍指向 `zgo-hk`（`38.175.199.237`）。当 `zgo-hk` 到期且 LZX 处于纯 IPv4 网络时，若 Clash 回落到 `DO-SFO3-HY2`，SSH 连 `24.199.121.61:22` 会被 DO 自身 ACL 拦截。
   - **对策**：在 Clash Verge 规则中为 `IP-CIDR,24.199.121.61/32` 显式指定走 **`v6vps` 或 `Mitce` 机场节点组**（绝不走 `DO-SFO3-HY2`）。
2. **`sshd` 默认 `AllowTcpForwarding local`（禁止 `-R`）**：
   - `vps-do` 的 `/etc/ssh/sshd_config.d/00-vps-hardening.conf` 全局限制了 `AllowTcpForwarding local`，但同目录已有按独立用户放行的现网范式（`00-00-venera-relay.conf`、`00-01-vm-ssh-tunnel.conf`）。
   - **对策**：新建受限用户 `lzx-mcp-tunnel` 与 `/etc/ssh/sshd_config.d/00-02-lzx-mcp-tunnel.conf`（文件名排在 `00-vps-hardening.conf` 之前），仅对该用户放行 `AllowTcpForwarding yes`（同时支持 `-R 18080` 与 `-L 18081`）、`GatewayPorts no`、`ClientAliveInterval 15`、`ClientAliveCountMax 2`，零影响现有 `venera` / `vm-ssh-tunnel` / `wechat-egress`。
3. **图床上传改走 SSH 正向转发 `-L 127.0.0.1:18081:127.0.0.1:18081`**：
   - 由于 LZX 直连 DO TCP 443 不通，不再使用裸 IP 6 天证书直连上传；直接在主隧道 `ssh.exe` 中增加 `-L 127.0.0.1:18081:127.0.0.1:18081`，将 `gateway/config.py` 的 `IMAGE_UPLOAD_BASE_URL` 改为 `http://127.0.0.1:18081`。加密复用同一条隧道、免 IP 证书、免代理回环。

---

## 3. 分步执行方案（零停机灰度切换）

> 红线：**严禁修改或重启 `vps-do` 上现有的 `hysteria-server`（UDP 443）、`hy2-dnsmasq`（`127.0.0.1:5353`）以及 `venera` 现有 Nginx 80/8443 站点。**

### 阶段 0：执行前可选复测（不依赖 `zgo-hk`）
- 在 Clash 中临时将 `24.199.121.61/32` 指向 `Mitce`（或有 IPv6 时的 `v6vps-HK-HY2`），复测一次不经过 `zgo-hk` 的 SSH 建连与 3 MB SCP 上传速度，确认无抖动。

### 阶段 1：`vps-do` 服务端部署（先备份后变更）
1. **备份现状**：备份 UFW 规则、`/etc/nginx/` 与 `/etc/ssh/sshd_config.d/` 至 `/root/backups/lzx-mcp-predeploy/`。
2. **创建独立隧道用户 `lzx-mcp-tunnel`**：
   - `useradd -r -m -s /usr/sbin/nologin lzx-mcp-tunnel`
   - 写入本机公钥至 `/home/lzx-mcp-tunnel/.ssh/authorized_keys`（权限 `700`/`600`）。
   - 新增 `/etc/ssh/sshd_config.d/00-02-lzx-mcp-tunnel.conf`：
     ```sshdconfig
     # Must sort before 00-vps-hardening.conf
     Match User lzx-mcp-tunnel
         AllowTcpForwarding yes
         GatewayPorts no
         PermitTTY no
         X11Forwarding no
         PermitOpen 127.0.0.1:18081
         PermitListen 127.0.0.1:18080
         ClientAliveInterval 15
         ClientAliveCountMax 2
     Match all
     ```
   - 执行 `sshd -t && systemctl reload ssh` 校验生效。
3. **迁移短链图床与清理定时器**：
   - 从 `zgo-hk` 同步 `/opt/lzx-img-upload/server.py`、`lzx-img-upload.service`（仅监听 `127.0.0.1:18081`，沿用 `.secrets/secrets.json` 中的 `img_upload_token`）、`/var/www/mcp-images` 目录及 `lzx-mcp-images-cleanup.{service,timer}`。
   - `systemctl enable --now lzx-img-upload lzx-mcp-images-cleanup.timer`。
4. **放行 UFW `443/tcp`**：
   - `ufw allow in to 24.199.121.61 port 443 proto tcp comment 'LZX MCP HTTPS'`（不动 `443/udp` 和 `80/tcp`/`8443/tcp`）。
5. **签发域名证书并配置 Nginx `443 ssl http2`**：
   - 检查 `vps-do` 现有 ACME 续签工具（复用于 `/etc/letsencrypt/live/venera` 的方式，如 `certbot` venv 或 `acme.sh`），待 DuckDNS 切换后通过现有 TCP 80 webroot `/var/lib/venera-acme` 签发 `lzx-mcp-hk.duckdns.org` 的 **ECDSA P-256** 90 天证书（或先用临时子域名灰度签发验证）。
   - 新增 `/etc/nginx/sites-available/lzx-mcp`（并软链至 `sites-enabled/`），核心要点：
     - `listen 24.199.121.61:443 ssl http2;`（仅 TCP 443，不启 HTTP/3，绝不碰 HY2 UDP 443）；
     - `server_name lzx-mcp-hk.duckdns.org;`；
     - `/i/` 静态目录 `/var/www/mcp-images`（`Cache-Control "public, max-age=600"`）；
     - `/_img_upload/` 反代 `http://127.0.0.1:18081`；
     - `/` 反代 `http://127.0.0.1:18080`，显式设置 `proxy_http_version 1.1`、`proxy_set_header Connection ""`、`proxy_buffering off`、`proxy_read_timeout 3600s`、`proxy_send_timeout 3600s`、`keepalive_timeout 90s`（低于本地 uvicorn `timeout_keep_alive=120s` 防临界 502）。
   - 执行 `nginx -t && systemctl reload nginx`。

### 阶段 2：LZX 本机适配（仅 5 处轻量改动）
1. **Clash Verge 规则**：
   - 新增规则将 `IP-CIDR,24.199.121.61/32` 指向非 DO 的稳定节点组（`v6vps` / `Mitce`），避免 `DO-SFO3-HY2` ACL 自环。
2. **本机 SSH 配置（`C:\Users\LIZIXUAN\.ssh\config`）与代理脚本**：
   - 在 `scripts/ssh_http_proxy.py` 固化轻量 HTTP CONNECT `ProxyCommand`（直连本机 `127.0.0.1:7897`）；
   - 新增 `Host vps-do-mcp`（`HostName 24.199.121.61`、`User lzx-mcp-tunnel`、`IdentityFile "D:/projects/VPS/.secrets/do_vless_ed25519"`、`ProxyCommand` 指向 `scripts/ssh_http_proxy.py`）。
3. **`scripts/tunnel_supervisor.pyw` & `scripts/start-tunnel.ps1`**：
   - 目标主机支持环境变量 `LZX_TUNNEL_HOST`（切流时设为 `vps-do-mcp`）；
   - SSH 参数新增 `-L 127.0.0.1:18081:127.0.0.1:18081`；
   - 主动看门狗 `PUBLIC_HEALTHZ_URL` 改为 `https://lzx-mcp-hk.duckdns.org/healthz`，并支持走本机代理 `127.0.0.1:7897`（不再无代理直连旧 IP `38.175.199.237`）。
4. **`gateway/config.py`**：
   - `IMAGE_UPLOAD_BASE_URL` 默认值改为 `http://127.0.0.1:18081`（走 SSH `-L` 正向转发）。
5. **`scripts/status.ps1` & `scripts/e2e_verify.py`**：
   - 替换硬编码的 `zgo-hk` / `38.175.199.237` 为 `vps-do-mcp` / `lzx-mcp-hk.duckdns.org`，TLS 检查回退改走 `ssh vps-do-mcp`（或本机代理直查）。

### 阶段 3：DNS 切换与全量验收
1. 在 DuckDNS 面板将 `lzx-mcp-hk.duckdns.org` 的 `A` 记录从 `38.175.199.237` 改为 `24.199.121.61`。
2. 在 `vps-do` 签发正式 ECDSA P-256 证书并 `systemctl reload nginx`。
3. 在 LZX 重启计划任务 `LZX-RemoteMCP-Gateway` 与 `LZX-RemoteMCP-Tunnel`（注意：重启隧道需在本机或通过冷备 Desktop Commander 执行，切勿在 Lzx Remote MCP 自身会话内自杀重启）。
4. 运行回归验收：
   - 本地单测：`.\gateway\.venv\Scripts\python.exe -m unittest discover -s tests -v`（44/44 PASS）；
   - 公网全链路：`.\gateway\.venv\Scripts\python.exe .\scripts\e2e_verify.py`（24/24 PASS）；
   - 状态面板：`.\scripts\status.ps1` 全项绿灯；
   - Gemini 网页端实测调用工具 + 看图短链（域名与 `oauth_state.sqlite3` 未变，**无需重新绑定 Custom App URL**）。

---

## 4. 一键回滚方案（`zgo-hk` 到期前可随时秒级回退）

- **DNS 回滚**：将 DuckDNS `lzx-mcp-hk.duckdns.org` 的 `A` 记录改回 `38.175.199.237`（`zgo-hk` 服务全程未停）。
- **LZX 回滚**：`git checkout` 还原本地脚本变更并重启两项计划任务即可恢复 `zgo-hk` 隧道。
- **`vps-do` 清理**：删除 `/etc/nginx/sites-{enabled,available}/lzx-mcp`、`/etc/ssh/sshd_config.d/00-02-lzx-mcp-tunnel.conf`，停用 `lzx-img-upload`、`lzx-mcp-images-cleanup.timer` 与 `lzx-mcp-cert-renew.timer`，删除 UFW 新增的 `443/tcp` 规则，`nginx -t && systemctl reload nginx && systemctl reload ssh`，100% 恢复原状且零影响 HY2 与 `venera`。

---

## 5. 生产切流与验收实录（2026-12-13）

- **Clash Verge 防自环规则（含实机补充项）**：
  - 在 `profiles/rzzcdIv2aCFG.yaml` 与 `clash-verge.yaml` 顶部加入两条规则并通过 `verge-mihomo` 管道热重载生效：
    - `IP-CIDR,24.199.121.61/32,香港节点,no-resolve`（防止 SSH 隧道经 `DO-SFO3-HY2` 自环）
    - `DOMAIN,lzx-mcp-hk.duckdns.org,香港节点`（防止本机看门狗、`status.ps1`、`e2e_verify.py` 访问域名时经 `DO-SFO3-HY2` 自环）
- **`vps-do` 边缘节点部署**：
  - 备份 `/etc/nginx`、`/etc/ssh/sshd_config.d`、UFW 规则至 `/root/backups/lzx-mcp-predeploy/`。
  - 新建受限隧道用户 `lzx-mcp-tunnel` 与 `/etc/ssh/sshd_config.d/00-02-lzx-mcp-tunnel.conf`（仅放行 `-R 127.0.0.1:18080` 与 `-L 127.0.0.1:18081`）。
  - 部署 `/opt/lzx-img-upload/server.py`、`lzx-img-upload.service`（`127.0.0.1:18081`）与 `lzx-mcp-images-cleanup.timer`。
  - UFW 放行 `24.199.121.61 443/tcp`；复用 `/opt/venera-certbot/bin/certbot` + `/var/lib/venera-acme` 签发 Let's Encrypt YE2 **ECDSA P-256 (`prime256v1`)** 90 天证书（有效期至 `2027-03-13`），启用 `/etc/nginx/sites-enabled/lzx-mcp` 与 `lzx-mcp-cert-renew.timer`。
  - `nginx`、`hysteria-server`、`hy2-dnsmasq`、`lzx-img-upload`、`lzx-mcp-images-cleanup.timer`、`lzx-mcp-cert-renew.timer` 全程 `active`，零干扰 HY2 与 `venera`。
- **LZX 本机适配**：
  - 新增 `scripts/ssh_http_proxy.py` 与 `~/.ssh/config` `Host vps-do-mcp`；更新 `gateway/config.py`（`IMAGE_UPLOAD_BASE_URL=http://127.0.0.1:18081`）、`scripts/tunnel_supervisor.pyw`（`-R 18080` + `-L 18081`，看门狗经 `127.0.0.1:7897` 探测公网 `/healthz`）、`scripts/start-tunnel.ps1`、`scripts/status.ps1`、`scripts/e2e_verify.py`。
- **全量回归验收结果**：
  - `.\scripts\status.ps1 -NoPause`：全项绿灯（TLS YE2 89.96 天、唯一网关/守护/隧道进程、0 孤儿、0 转发失败）。
  - 公网 E2E（`LZX_E2E_URL=https://lzx-mcp-hk.duckdns.org`）：**25/25 PASS**（OAuth 2.1 Non-rotating、8 工具预算、ConPTY/REPL/RTK、双模看图 WebP + SSH `-L 18081` 上传 + 公网 `/i/` HTTP 200、CUA/Browser 管线、懒加载 Serena、V13 并发隔离、`/healthz?detail=1` 隐私隔离全部通过）。
  - 本地单元测试：**48/48 PASS**。
