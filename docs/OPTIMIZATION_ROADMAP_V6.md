# LZX Remote MCP V5 真机深度审计与 V6 极致优化路线图

> 生成日期：2026-12-12  
> 适用项目：`D:\projects\lzx-remote-mcp`  
> 审计基线：V5（M7，commit `ce9bbf1`）公网入口 `https://lzx-mcp-hk.duckdns.org/mcp` 全 8 顶层工具 + 3 子系统（53 子工具：`codex-browser` 16 / `codex-cua` 14 / 懒加载 `Serena` 23）真机深度压测、核心源码逐行审计、`gateway.log` 运行时会话画像，以及与同机 **Desktop Commander Remote MCP v0.3.5** 的现场并测对比。  
> 红线约束：严格遵守 `AGENTS.md` 硬约束——**对外暴露顶层工具数严格维持 8 个不变**、**零编译原则**、**HY2 零干扰**、**不引入任意代码执行工具**、**Non-rotating Refresh Token**。

---

## 1. V5 真机深度实测基线（2026-12-12）

| 测试模块 | 实测项与执行方式 | 实测数据与观察 | 状态 |
| :--- | :--- | :--- | :--- |
| **项目入口与大纲** | 目录树（`depth=3`, `project_context=True`）+ 4 文件单 RTT 批读 + `.py`/`.md` `outline=True` + `gateway.log` 倒数 30 行 tail | 自动跳过 `.git`/`.venv`/`__pycache__`/`.secrets`，一键返回 `git status`/最近 3 条提交/`docs_present`；`1533` 行 `core_tools.py` 瞬出 36 符号、`README.md` 瞬出 4 级标题大纲；反向 tail 无损 | 优秀 |
| **持久 ConPTY 与 REPL** | `Start-Sleep 2` 设 `timeout_sec=1` 后 `command=""` 轮询 + `python -i -q` + `raw_stdin=True` + `close=True` | 轮询返回 Stopwatch 精确耗时 **`2030.0 ms`**、中文变量 `你好V5` 完整保留、`close=True` 即时释放；但 **`raw_stdin=True` 在 Python 3.13 PyREPL 下出现逐字符光标重绘拼接乱码**（`>>> p>>> pr>>> pri...`） | **P1 Bug** |
| **外科编辑与撤销** | 临时 `.py` 写入 → 传入 2 空格偏移 `old_text` + 0/4 空格 `new_text` 触发 `whitespace_tolerant` 批改 → `mode="undo"` 回滚 | `undo`（58 bytes 精准恢复）与零落盘 Python 语法校验通过；但 **`_reindent_replacement` 将 4 空格函数体错误砍成 2 空格缩进** | **P0 Bug** |
| **高速视觉读图** | `read_image_fast(path="screen", crop=[0,0,640,400])` 区域截屏 + WebP + `/i/` 上传 | `750.0 KB → 15.4 KB`，本地编码仅 **`10.6 ms`**；但 15.4 KB 上传耗时 **`532.5 ms`**（`httpx` 默认 5s 连接池过期导致重复 TCP+TLS 握手） | **P1 性能点** |
| **子工具与单 RTT 管线** | 3 步管线（`browser_codex_doctor` + `browser_codex_user_tabs` + `desktop_list_windows`）+ 2 步 Serena LSP 管线 | Edge 管道本身仅 `1 ms`，网关单次调用却达 `375–593 ms`；`desktop_list_windows` 闲置 ~20 分钟后再次触发 **`6228.1 ms`** 冷启（1 分钟后热调回落至 **`84.1 ms`**）；Serena 懒启动 + 自动注入 `session` + 15m 闲置自动回收（`reclaims=1`）稳定运行 | **P1 性能点** |
| **守护进程与会话健康** | `scripts/status.ps1` + `/healthz` + `logs/gateway.log` 审计 | 网关/隧道/ssh 全部单实例、`0` 孤儿进程、`0` 端口冲突、证书剩余 `89.86` 天；但日志暴露 **Streamable HTTP 每次调用新建一次性 session 且在内存滞留 30 分钟**，重启后旧 ID 产生 404 拒绝日志；`e2e` ConPTY 会话未主动关闭 | **P1/P2 待优化** |

---

## 2. 全面对比：Lzx Remote MCP（V5） vs Desktop Commander Remote MCP（v0.3.5）

结合本次同机并测数据及 Desktop Commander 实测账户使用统计（当月累计 `5,621` 次调用，剩余配额 **`44%`**）：

| 对比维度 | Lzx Remote MCP（V5 自托管） | Desktop Commander Remote MCP（v0.3.5 商业版） | 实测结论与差距分析 |
| :--- | :--- | :--- | :--- |
| **调用配额与成本** | **无上限**（仅走自有 `zgo-hk` VPS + DuckDNS） | 月配额受限（当前仅剩 **44%**） | **Lzx 完胜** |
| **工具上下文开销** | **8 个顶层工具**（动态折叠 53 个子工具） | **30+ 工具**，高 Schema Token 占用 | **Lzx 完胜** |
| **长命令与轮询效率** | 命名 ConPTY，默认 **35 s**（上限 300 s）；本次 2 s 命令 1 次轮询即返回 Stopwatch 精确耗时 `2030.0 ms`；支持 `raw_stdin`、`close=True`、RTK 降噪 | 远程硬截断 **3 s**（本次 `Start-Sleep 4` 被迫转后台 PID `25416`）；历史统计 **`start_process` 1,712 次伴随 `read_process_output` 930 次额外轮询**（+54% 无效 RTT） | **Lzx 架构碾压** |
| **代码搜索效率** | 单 RTT 同步返回（`rg`/`fd`/Python 三引擎统一支持 `ignore_case`、`context_lines=0..10`、`glob`、`literal`） | 必须 `start_search` + `get_more_search_results`（历史 107 次搜索伴随 95 次二次拉取） | **Lzx 明显领先** |
| **目录感知与隐私防护** | 自动过滤 `.git`/`.venv`/`__pycache__`/`.secrets`，附带 `git status`/最近提交/文档索引 | 现场实测直接暴露 `.git\*`、`.secrets\secrets.json`、`.secrets\oauth_state.sqlite3`、`.venv`、`__pycache__` | **Lzx 完胜** |
| **代码浏览与外科编辑** | `<5 ms` 多语言+Markdown 大纲、原子 `os.replace` 批改、LF/CRLF/BOM 保护、CAS 冲突拦截、20 步 `undo`、零落盘语法校验 | 基础单块 `edit_block`（含字符级 diff），无大纲/批改/撤销/CAS | **Lzx 明显领先**（修复 P0-1 后无短板） |
| **视觉与截屏能力** | Direct WebP（编码 `10.6 ms`）+ 10m 短链，支持文件/`clipboard`/`screen`/`crop`/`all_screens` | 原图 Base64 裸传，无截屏/剪贴板直读 | **Lzx 降维打击** |
| **浏览器 / 桌面 / LSP** | Edge 真实登录态真后台（含 `user_tabs` / `claim_tab` / `finalize`）+ 桌面 CUA + 懒加载 Serena LSP + 单 RTT 变量管线 | 无 | **Lzx 独有王牌** |
| **Office 精细写入与 PDF 编辑** | 支持 `.pdf`/`.docx`/`.xlsx#Sheet!Range` 分页读取，精细写入需走 Python 脚本 | 原生支持 `.xlsx` 单元格区间写入、`.docx` XML 精准替换、PDF 增删页及 `read_file(isUrl=True)` | **DC 仅存的细粒度优势** |
| **运维与进程托管** | Win32 `KILL_ON_JOB_CLOSE` Job Object 0 孤儿、无黑框 `pythonw`，自建隧道需自维护 | 官方托管云端通道，零自运维（冷备价值高） | **主备互补最优** |

---

## 3. V6 待修复 Bug 与极致优化清单（按优先级分级）

### 阶段一：P0 紧急修复（正确性止血）

- [x] **P0-1：修复 `_reindent_replacement` 缩进破坏 Bug + Windows `os.replace` 瞬态锁重试**（`gateway/core_tools.py:127-139, 217-235`）
  - **实测根因**：`whitespace_tolerant` 回退分支假设 `dst_lines` 必然带有 `src_indent`，当 `old_text` 多了 2 空格（`src_indent="  "`）而 `new_text` 本身是正确缩进（`dst_indent=""`，函数体 4 空格）时，行首匹配 `startswith("  ")` 会错误截去 2 空格，将 4 空格缩进破坏为 2 空格。另在实测中偶发 Windows Defender/索引器短暂占用导致的 `os.replace` `[WinError 5]`。
  - **已落地修复**：`_reindent_replacement` 改为以 `dst_indent = _common_leading_indent(dst_lines)` 对齐 `file_indent`（`file_indent == dst_indent` 直接保留原缩进）；`_atomic_write_bytes` 增加 5 次 `PermissionError` 指数退避重试（25ms–200ms）。
  - **验收结果**：单元断言 3 组缩进用例 + `e2e_verify.py` 5c 全通过。

### 阶段二：P1 延迟砍半与高影响体验修复

- [x] **P1-1：修复 `raw_stdin=True` 在 Python 3.13 PyREPL 下的逐字重绘乱码**（`gateway/shell_pool.py:18-27, 468-482`）
  - **实测发现**：验证发现强制注入 `PYTHON_BASIC_REPL=1` 会在 Windows ConPTY 512 列缓冲下触发 Python 3.13 无限重绘死循环（1.25 MB `7  8` 垃圾输出），因此绝不可启用 `PYTHON_BASIC_REPL=1`。
  - **已落地修复**：在 `ANSI_ESCAPE_RE` 中补齐 DECSC/DECRC 与键盘模式序列 `|[78=>]`，并在 `raw_stdin=True` 返回前智能剥离首行命令回显（含 PyREPL 逐字重绘行 `>>> p>>> pr>>> ...`），保留标准 `\r` 换行语义。
  - **验收结果**：`e2e_verify.py` 3g（`REPL_SUM=42` + 干净 `exit()`）与 5c（无 `>>> p>>>` 碎片）全部通过。

- [x] **P1-2：`browser_proxy` 改用持久 `Client` 包装 + `codex-cua` 闲置防冷启保活**（`gateway/server.py:201-297, 505-525`）
  - **已落地修复**：`browser_proxy` 统一改为 `create_proxy(Client(StdioTransport(..., keep_alive=True)))`；新增 `codex-cua` 条件保活协程（近 30 分钟有活跃调用且 CUA 闲置 ≥7 分钟时每 8 分钟静默保活），`/healthz` 新增 `cua_last_active_sec` 字段。
  - **验收结果**：`e2e_verify.py` 5a-v4 变量管线降至 **`49.5 ms`**，`/healthz` 返回 `cua_warmed=True` 与 `cua_last_active_sec`。

- [x] **P1-3：图床 `httpx` 连接池 `keepalive_expiry` 调优**（`gateway/image_middleware.py:33-41`）
  - **已落地修复**：`httpx.Limits` 显式配置 `keepalive_expiry=180.0`，避免默认 5 秒连接过期反复触发 TCP+TLS 1.3 握手。
  - **验收结果**：`e2e_verify.py` 4 双模读图 + 短链上传端到端实测仅 **`127 ms`**（HTTP `200`）。

- [x] **P1-4：Streamable HTTP 会话窗口实测核验**（`gateway/server.py:555-565`）
  - **实测结论**：现场压测证实 Gemini 网页端会跨多轮复用同一 Stateful MCP session ID 超过 11 分钟；若将 `session_idle_timeout` 收紧至 180s 会导致用户思考 3 分钟后触发 `MCP session with server terminated`。因此明确保留 `stateless_http=False` + `session_idle_timeout=1800.0` 作为最优生产稳态配置。

### 阶段三：P2 安全边界、并发与长运行效率加固

- [x] **P2-1：`shell_pool.py` 安全性、并发锁、增量轮询与 `e2e` 会话零残留**（`gateway/shell_pool.py:221-235, 379-555`、`scripts/e2e_verify.py`）
  - **已落地修复**：`raw_stdin=True` 在无前台子进程（`active_token is None`）时强制执行 `check_command_safety`；`close=True` 加 `existing._lock` 杜绝并发关闭竞态；新增 `active_polled_offset` 支持 `command=""` 增量轮询；放宽 `raw_stdin` 等待上限至 `30.0s`；`e2e_verify.py` 结束主动关闭 `e2e` 会话，`/healthz` 验收 `conpty_active=0`。

- [x] **P2-2：`oauth_provider.py` WAL 模式与异步/缓存优化**（`gateway/oauth_provider.py:71-88, 257-325`）
  - **已落地修复**：启用 SQLite `PRAGMA journal_mode=WAL`、`synchronous=NORMAL`、`busy_timeout=5000`；`load_access_token` 增加 60s TTL 内存缓存（`revoke_token` 即时失效）；将 token 查写与吊销全量卸载至 `asyncio.to_thread`。

---

## 4. 推荐落地顺序与工时估算

1. **第一批：秒级止血（~20 分钟）**：P0-1（`_reindent_replacement` 修复 + 单测）→ P1-3（`httpx` `keepalive_expiry=180.0`）→ P1-2（`browser_proxy` `Client` 包装 + `codex-cua` 条件保活）。
2. **第二批：终端与会话体验封神（~25 分钟）**：P1-1（`PYTHON_BASIC_REPL=1` + `\r` 覆写清洗）→ P2-1（`raw_stdin` 安全校验 + `close` 加锁 + 增量轮询 + `e2e` 会话清理）→ P1-4（Streamable HTTP `stateless_http` 实测或 `180s` 回收）。
3. **第三批：高并发鉴权与回归验收（~15 分钟）**：P2-2（SQLite WAL + Token 内存缓存）→ 扩充 `scripts/e2e_verify.py` V6 回归项并跑公网全量验收。
