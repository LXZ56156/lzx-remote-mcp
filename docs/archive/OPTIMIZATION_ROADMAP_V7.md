# LZX Remote MCP V7 深度审计、DC 全面对比与极致优化落地报告

> 审计日期：2026-12-12  
> 基线版本：V6（`4f1df33`）→ 落地版本：V7（`9427352`）  
> 对比对象：Desktop Commander Remote MCP `v0.3.5`（实测在线：`LZX`，当月剩余配额 `43%`）

---

## 1. V6 源码与公网深度审计暴露的 11 项问题

通过对 `gateway/core_tools.py`、`gateway/shell_pool.py`、`gateway/server.py`、`gateway/image_middleware.py`、`gateway/lazy_serena.py`、`gateway/oauth_provider.py`、`gateway/win_job.py` 与 `scripts/` 的逐行体检，定位出以下 P0–P2 缺陷与性能短板：

| 级别 | 编号 | 所在模块 | 问题描述与根因 | V7 修复方案 |
| :--- | :--- | :--- | :--- | :--- |
| **P0** | P0-1 | `gateway/core_tools.py` | `_atomic_write_bytes` 在 Windows `PermissionError` 指数退避重试分支调用了 `time.sleep(...)`，但文件顶部漏导入 `import time`，高并发/杀毒软件短锁文件时会直接触发 `NameError` 崩溃 | 补齐 `import time`，并补充 `test_atomic_write_bytes_retries_permission_error` 单测覆盖 2 次 `PermissionError` 后成功落盘 |
| **P0** | P0-2 | `gateway/shell_pool.py` | 当 PowerShell 命令清空或未设置 `$LASTEXITCODE`（`$LASTEXITCODE = $null`）时，原结束标记拼出空退出码，导致 `end_re` 严格匹配 `(-?\d+)` 失败并卡死直至超时 | 改为显式判定 `$__lzx_rc = if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { [int]$LASTEXITCODE } elseif ($__lzx_ok) { 0 } else { 1 }`，同时放宽 `end_re` 为 `(-?\d*)` |
| **P0** | P0-3 | `gateway/shell_pool.py` | `interrupt=True` 与 `close=True` 需等待 `sess._lock` 释放；若前台命令仍在持锁运行，打断与关闭会被阻塞至命令超时 | `interrupt=True` 在 `sess._lock.locked()` 时绕过锁直接向 ConPTY 注入 `\x03`；`close=True` 直接从会话池 `pop` 并调用 `existing.close()`，零等待 |
| **P1** | P1-1 | `gateway/shell_pool.py` | `ConPTYShellPool.get_or_create()` 缺少池级异步锁，并发首次访问同名会话时会竞态拉起多个 `pwsh.exe` 并泄露先创建的进程 | 引入 `self._pool_lock = asyncio.Lock()` 串行化同名会话首次创建，单测验证并发 2 路 `get_or_create` 仅 spawn 1 次 |
| **P1** | P1-2 | `gateway/server.py` | `last_gateway_activity_at` 仅在部分子系统调用时刷新，长时间纯编码（`read_file`/`write_or_edit_file`/`shell_run`）期间 `codex-cua` 条件保活误判网关空闲 | 新增 `_GatewayActivityMiddleware` 拦截全部 8 个顶层工具统一刷新 `last_gateway_activity_at` |
| **P1** | P1-3 | `gateway/shell_pool.py` | `command=""` 轮询每次都会对整段 `active_captured` 重复执行 `strip_ansi`，且长输出未做内存封顶 | 仅在收到新分片或首次轮询时清洗 ANSI，引入 2 MB 滚动缓冲区上限（`_MAX_ACTIVE_CAPTURED_CHARS`）并切换至 `active_polled_clean_offset` |
| **P1** | P1-4 | `gateway/core_tools.py` | `read_file` 对 `.exe`/`.dll`/`.png`/`.bin` 等非富文档二进制文件仍按 UTF-8 `errors="replace"` 强行解码，输出乱码污染上下文 | 新增 `_is_probably_binary()`（8 KB 采样：空字节检测 + >10% 控制字符阈值，兼容 UTF-16 BOM 与中文 UTF-8），命中直接返回 `{"ok": False, "type": "binary", ...}` |
| **P1** | P1-5 | `gateway/core_tools.py` | `read_file` / `write_or_edit_file` 未对 `.secrets/` 目录做硬拦截，存在误读密钥或 OAuth SQLite 状态风险 | 新增 `_is_blocked_secret_path()` 解析真实路径并硬拦截对 `SECRETS_DIR` 的直接读写 |
| **P2** | P2-1 | `gateway/shell_pool.py` | `raw_stdin=True` 的首行回显剥离仅覆盖部分分支，运行中态与完成态行为不完全一致 | 抽取 `_strip_raw_stdin_echo()` 并统一应用于 `raw_stdin=True` 的完成与运行中双分支 |
| **P2** | P2-2 | `gateway/core_tools.py` | `read_file(paths=[...])` 内部为串行循环，批量读取多个大文件或跨盘文件未发挥异步 IO 并发优势 | 改为 `asyncio.gather` 并发执行批量读 |
| **P2** | P2-3 | `gateway/server.py` / `core_tools.py` / `scripts/status.ps1` | `/healthz` 缺少进程运行时长、真实内存占用（RSS）、按工具调用/错误计数以及 `core_tools` 缓存/撤销栈体积；注释仍写 `51` 子工具 | `/healthz` 新增 `uptime_sec`、`process_rss_mb`（Win64 `GetProcessMemoryInfo` 精确声明 `argtypes`/`restype`）、`tool_calls_total`、`tool_errors_total`、`tool_call_counts`、`core_tools`；修正 `53` 子工具注释并在 `status.ps1` 展示 |

---

## 2. LZX Remote MCP V7 vs Desktop Commander Remote MCP v0.3.5 全面对比

| 维度 | LZX Remote MCP V7（自托管主力） | Desktop Commander Remote MCP v0.3.5（冷备） |
| :--- | :--- | :--- |
| **月度配额与成本** | **无限调用**，零域名费用（DuckDNS + 自有 `zgo-hk`） | 商业配额制（实测当月剩余 `43%`），高频开发易耗尽 |
| **上下文开销（顶层工具数）** | **精确 8 个顶层工具**（5 直通 + 3 声明式路由，节省 93%+ Token） | 30+ 顶层工具全量注入上下文 |
| **Shell 持久化与交互** | 持久 ConPTY + Base64 点源防转义 + `[Diagnostics.Stopwatch]` 精确计时 + 无锁 `interrupt`/`close` + `raw_stdin` REPL + RTK 降噪 + 30m GC | 支持 `start_process` / `interact_with_process`，无内置 RTK 降噪，单次远程等待上限 3s |
| **文件读写与安全防护** | 并发批量读 + >1 MB 流式切片 + `<5 ms` AST/正则大纲 + 富文档（PDF/DOCX/XLSX 锚点）+ 原子批改/缩进容错/20 步 Undo/CAS + `.secrets/` 硬拦截 + 二进制嗅探 | 支持基础读写、多文件读与 `edit_block`，无内建代码大纲、无 20 步 Undo、无 `.secrets/` 路径防线 |
| **看图与视觉反馈** | **WebP 压缩 60–70 ms + `/i/` 10 分钟短链双模输出**，支持文件/`clipboard`/`screen`/`crop`/`all_screens`，提速 30–200× | 仅基础读图，大图易超 20 MB 限制或高延迟 |
| **多模态与 IDE 生态** | 单网关统一编排 `codex-browser`（16，真实登录态后台不抢焦点）+ `codex-cua`（14，后台预热）+ `Serena`（23，零唤醒懒加载 LSP）+ `steps=[...]` 单 RTT 变量管线 | 仅文件与进程操控，无浏览器/桌面 CUA/LSP 语义重构 |
| **容灾定位** | **唯一主力**（日常研发、调试、看图、桌面/浏览器自动化全链路） | **应急冷备**（仅在 LZX 网关重启/隧道失联时用于自救恢复） |

---

## 3. 验证与交付闭环

1. **新增本地单元测试体系（`tests/test_v7_unit.py`）**：**8/8 PASS**（`1.957s`），覆盖 `PermissionError` 重试、二进制嗅探、`.secrets/` 拦截、缩进容错、REPL 回显剥离、并发 `get_or_create` 单例创建、`$LASTEXITCODE=$null` 快速返回与 Win64 RSS 采样。
2. **公网 HTTPS E2E 回归（`scripts/e2e_verify.py`）**：新增 `5d` V7 专项回归与 `/healthz` V7 遥测断言，全量 **22/22 PASS**（`60.47s`）。
3. **重启后线上巡检（`scripts/status.ps1 -NoPause`）**：`/healthz` 实测 `Status: OK`，`rss=101.4 MB`，`gateway.server` / `tunnel_supervisor` / `ssh.exe` 均严格单实例（孤儿 `0`），TLS 证书有效至 `2027-03-12`（剩余 `89.84` 天）。
4. **云端技能同步**：已同步更新 `local-agent-workflow` 技能至 V7 规范。
