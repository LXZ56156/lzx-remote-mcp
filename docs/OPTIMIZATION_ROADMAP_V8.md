# LZX Remote MCP V8 深度审计修复、DC v0.3.5 全面对比与极致优化报告

> 审计与落地日期：2026-12-12  
> 适用范围：`D:\projects\lzx-remote-mcp`（FastMCP 4.2.8 聚合网关 + Windows 11 ConPTY + `codex-browser` + `codex-cua` + 懒加载 `Serena`）  
> 对比基线：Desktop Commander Remote MCP `v0.3.5`（实测总调用 `5,657` 次，`pwsh.exe`，RSS `114.02 MB`）

---

## 1. V7 真机深度审计发现的缺陷与短板（按优先级）

1. **ConPTY 2 MB 滚动裁剪与增量轮询偏移失步 & 并发 `interrupt=True` 假超时（P0）**
   - `active_captured` 超过 2 MB 按原始字节长度扣减 `active_polled_clean_offset`，与清洗 ANSI 后的字符坐标系不一致，长输出轮询可能出现重复片段或丢段。
   - 并发 `interrupt=True` 发送 `\x03` 后，PowerShell 终止点源执行会跳过末尾 `__LZX_END_` 标记，导致主调用死等满 `timeout_sec` 误报 `timed_out=True`。
   - `PersistentConPTYSession.close()` 仅调用 `proc.terminate()` 而未调用 `proc.close(force=True)`，关闭 ConPTY 时泄漏 2 个本地回环 Socket 句柄（`unittest -W default` 稳定报 `ResourceWarning: unclosed <socket.socket>`）。
2. **`oauth_provider.py` 异步阻塞、SQLite 句柄未关闭与 `X-Forwarded-For` 伪造风险（P0）**
   - `get_client`、`register_client`、`authorize`、`exchange_authorization_code`、`load_refresh_token` 等 7 处 SQLite 读写仍在主事件循环同步执行；且 `with self._conn() as conn:` 仅提交事务并未关闭连接。
   - `_client_ip()` 直接信任最左侧 `X-Forwarded-For`，未校验直连来源为本地回环反代，可绕过 `/oauth/consent` 限流。
3. **`_GatewayActivityMiddleware` 逻辑错误漏记 & 缺少调用审计流水（P1）**
   - FastMCP 工具出错通常返回 `{"ok": false}` JSON 而非抛异常，导致 `/healthz` `tool_errors_total` 长期恒为 `0`，无法反映真实失败率；也缺少类似 Desktop Commander `get_recent_tool_calls` 的最近调用审计记录与分工具耗时统计。
4. **`read_file(paths=[...])` 均分预算浪费 & 缺少原生 `mkdir`/`move`/`.xlsx` 写入与 `.ps1` AST 校验（P1/P2）**
   - 批量读固定 `max_chars // len(paths)`，短文件用不完的额度无法让渡给大文件。
   - 不增加顶层 8 工具预算的前提下，缺少目录创建、文件移动/重命名、原生 `.xlsx` 单元格区间写入，以及 Windows PowerShell `.ps1`/`.psm1` 的静态 AST 校验。
5. **浏览器首次调用未预热 & `call_subtool` 管线缺少 `sleep_ms` / 正则提取（P2）**
   - 网关启动仅预热 `codex-cua`，未并发预热 `codex-browser`。
   - `call_subtool(steps=[...])` 缺少纯本地等待步（`{"sleep_ms": N}`）与正则捕获提取（`$prev.re(pattern)` / `$steps[i].re(pattern)`），且逻辑错误未统一触发 `stop_on_error`。

> 注：按用户明确要求，本次 V8 **不增加** `search_files` / `read_image_fast` 的 `.secrets/` 硬隔离改动，保留现有行为不变。

---

## 2. V8 全量落地改动清单（精确保持 8 个顶层工具）

| 模块 | 文件 | V8 核心改动 |
| :--- | :--- | :--- |
| ConPTY 双缓冲 & 中断 | `gateway/shell_pool.py` | 引入 `active_clean_text` + `active_raw_tail` 增量 ANSI 清洗（O(chunk) 且与 `active_polled_clean_offset` 同坐标系）；新增 `_interrupted_event` 与 PowerShell `try/catch/finally` 包装实现零假超时即时返回 `interrupted=True`；`close()` 改调 `proc.close(force=True)` 根治回环 Socket 句柄泄漏 |
| OAuth 异步化 & 安全 | `gateway/oauth_provider.py` | 全部剩余 SQLite 读写经 `asyncio.to_thread` 卸载；`_conn()` 改为 `@contextlib.contextmanager` 事务结束即关闭连接；`_client_ip()` 仅在直连 loopback 时取最右侧非回环 `X-Forwarded-For` |
| 核心读写与表格能力 | `gateway/core_tools.py` | `read_file(paths=[...])` 引入注水法 `_redistribute_batch_budget()` 预算再分配；`write_or_edit_file` 新增 `mode="mkdir"`、`mode="move"`（配 `destination` 参数）及 `.xlsx` / `.xlsx#Sheet!A1:C5` 原生单元格区间写入（支持 `undo` 与原子替换）；`_run_quick_verify()` 新增 PowerShell `.ps1`/`.psm1` 静态 AST 校验 |
| 管线、双预热与可观测性 | `gateway/server.py` | `call_subtool` 新增 `{"sleep_ms": N}`（1–10000 ms）、平衡括号 `$steps[i].re(pattern)` / `$prev.re(pattern)` 正则提取与 `ok: false` 逻辑错误拦截；启动阶段并发静默预热 `codex-cua` + `codex-browser`；`_GatewayActivityMiddleware` 精准识别 `ok: false` 逻辑错误并统计 `tool_error_counts`、`tool_latency_ms`（avg/max）与 100 条脱敏 `recent_tool_calls`；`/healthz?detail=1` 暴露最近 50 条调用流水 |
| 运维面板与自动化验收 | `scripts/status.ps1`、`scripts/e2e_verify.py`、`tests/test_v8_unit.py` | `status.ps1` 展示 CUA + Browser 双预热状态；新增 `tests/test_v8_unit.py`（8 项单测）与 `e2e_verify.py` `5e` V8 全链路回归项 |

---

## 3. V8 实测验证结果（2026-12-12）

- **本地单元测试**（`python -W default -m unittest discover -s tests -v`）：**16/16 PASS**（`test_v7_unit.py` 8 项 + `test_v8_unit.py` 8 项），总耗时 `5.318s`，**0 `ResourceWarning`**（ConPTY Socket 与 SQLite 句柄泄漏均清零）。
- **网关重启与双预热**（`scripts/status.ps1 -NoPause`）：单实例网关（PID `41912`）与单 `ssh.exe`（0 孤儿），冷启动 RSS `104.7 MB`，`cua=True (6068.2 ms)`、`browser=True (553.3 ms)` 并发预热均成功。
- **公网 HTTPS 全链路 E2E**（`https://lzx-mcp-hk.duckdns.org`，`scripts/e2e_verify.py`）：**23/23 PASS**，总耗时 `39.49s`（较 V7 的 `60.47s` 提速 **34.7%**）：
  - `5e` V8 回归：`mkdir`、`move`、`.xlsx#Metrics!A1:B2` 写读闭环、`.ps1` PowerShell AST 校验、`sleep_ms` 管线全项通过；
  - `/healthz` 与 `/healthz?detail=1`：`tool_calls=70`、精准捕获 `logical_errors=10`、`cached_subtools=53`、`recent_calls=50`、`rss=146.2 MB`、`conpty_active=1`。
