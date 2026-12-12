# LZX Remote MCP V4 真机深度审计与 V5 极致优化路线图

> 生成日期：2026-12-12  
> 适用项目：`D:\projects\lzx-remote-mcp`  
> 审计基线：V4（M6，commit `1aea9b4`）全 8 工具 + 3 子系统（`codex-browser` / `codex-cua` / 懒加载 `Serena`）真机深度压测、网关源码逐行审计、进程树与内存画像，以及与同机 **Desktop Commander Remote MCP v0.3.5** 的并行实测对比。  
> 红线约束：严格遵守 `AGENTS.md` 硬约束——**对外暴露顶层工具数严格维持 8 个不变**、**零编译原则**、**HY2 零干扰**、**不引入任意代码执行工具**。

---

## 1. V4 真机深度实测基线（2026-12-12）

| 测试模块 | 实测项与执行方式 | 实测数据与观察 | 状态 |
| :--- | :--- | :--- | :--- |
| **项目入口与大纲** | `read_file` 目录树 (`depth=4`, `project_context=True`) + 批量 4 文件读 + `core_tools.py` `outline=True` | 自动跳过 `.git`/`.venv`/`__pycache__` 并返回 `git status`/最近提交；`1252` 行代码瞬出 29 个符号及起止行号；但树中裸露 `.secrets/` 且 `docs_present` 漏检 `docs/PROGRESS.md`/`GEMINI.md` | 需微调 |
| **持久 ConPTY 与轮询** | 多行中文/Emoji + 退出码 `42` + 跨调用 `$x`/`cwd` 持久化 + `timeout_sec=1` 超时后 `command=""` 轮询 | 跨调用变量与 `cwd` 100% 保持（`107.5 ms`）；V4 状态机干净剥离 `__LZX_END_` 并返回 `running=false, exit_code=0`；但 2.5 s 命令在 21 s 后轮询误报 `elapsed_ms=21689.0`，且缺无重建关闭会话能力 | **P1 待修** |
| **直出 WebP 视觉** | `read_image_fast(path="screen")` 全屏抓取 + 压缩 + `/i/` 上传 | `12000.0 KB → 25.4 KB` WebP（`1280×800`），编码 **69.3 ms** + 上传 **88.5 ms** = **157.8 ms**；但本地文件带 `crop` 路径仍在事件循环同步执行 I/O 与裁剪 | 优秀（可再异步化） |
| **单 RTT 子工具管线** | `call_subtool(steps=[...])` 执行 `browser_codex_doctor` + `desktop_list_windows`；Serena 激活 + 符号概览 2 步管线 | Edge 管道 **1 ms**（总 `602.5 ms`）；Serena 热态 2 步管线 **272.0 ms**；`codex-cua` 首次冷启 **6058.5 ms**（热态秒返）；**`browser_codex_claim_tab` 缺少配套 `codex_user_tabs` 处于不可用状态** | **P0 Bug** |
| **文件搜索与编辑** | `search_files` (`rg`/`fd`) 与 `write_or_edit_file` 源码逐行审计 | `edit`/`write` 原子落盘与零落盘语法校验完备；`mode="append"` 未保留 CRLF 且非原子写；`rg` 与 Python fallback 大小写行为不一致、单文件硬上限 10 条、缺 `context_lines` | **P1/P2 待修** |
| **守护进程与内存画像** | `scripts/status.ps1` + `Win32_Process` `ParentProcessId` 核验 | `gateway.server` 仅 1 组（`2.6 + 78.6 = 81.2 MB`），隧道 1 组（`3.1 + 4.1 + 6.3 = 13.5 MB`，0 孤儿 `ssh.exe`，0 端口冲突）；常驻 Browser+CUA `91.7 MB`；懒加载 Serena `47.3 MB`；但 `gateway.server` 子进程未绑定 Win32 Job Object | **P1 待加固** |

---

## 2. 全面对比：Lzx Remote MCP（V4） vs Desktop Commander Remote MCP（v0.3.5）

| 对比维度 | Lzx Remote MCP（V4 自托管） | Desktop Commander Remote MCP（v0.3.5 商业版） | 实测结论与差距分析 |
| :--- | :--- | :--- | :--- |
| **调用配额与成本** | **无上限**（仅走自有 `zgo-hk` VPS） | 月配额 10,000 次（当月仅剩 **44%**，已用 5,618 次） | **Lzx 完胜** |
| **工具上下文开销** | **8 个顶层工具**（折叠 51 个子工具） | **30+ 工具**，高上下文 Token 占用 | **Lzx 完胜** |
| **长命令与 Shell 持久态** | 命名 ConPTY，默认 **35 s**（上限 300 s），保留 `cwd`/env/局部变量/venv + Ctrl+C + 干净轮询 | 远程硬截断 **3 s**（实测 4 s `Start-Sleep` 被迫转后台 PID `39384` 二次轮询） | **Lzx 架构完胜**（仅缺交互式 REPL 原始 stdin） |
| **视觉与截屏** | Direct WebP + 10m 短链 **157.8 ms**（支持文件/`clipboard`/`screen`/`crop`/`all_screens`） | 原图 Base64 裸传（8 MB PNG 膨胀至 23.4 MB 易超限），无截屏/剪贴板直读 | **Lzx 降维打击（100×+）** |
| **浏览器 / 桌面 / LSP** | Edge 真实登录态（1 ms 管道，真后台）+ `@oai/sky` 桌面 CUA + 懒加载 Serena LSP + 单 RTT 变量管线 | 无 | **Lzx 独有王牌** |
| **代码浏览与外科编辑** | `<5 ms` AST/正则大纲 + 原子 `os.replace` 批改 + LF/CRLF/BOM 保护 + 缩进自适应 + CAS 冲突拦截 + 20 步 `undo` + 零落盘校验 | 基础 `edit_block`（含字符级 diff），无大纲/批改/撤销/CAS 保护 | **Lzx 明显领先** |
| **目录探索与代码搜索** | 目录树自动过滤 `.git`/`.venv`/`__pycache__` + 返回 `git status`/提交/文档索引；`rg`/`fd` 极速检索 | `list_directory` 实测暴露 `.git\*`、`.venv`、`__pycache__` 噪音；但搜索支持 `contextLines=5` 与流式分页 | **目录感知 Lzx 完胜；搜索上下文 DC 略优** |
| **Office 富文档处理** | 支持 `.pdf` 分页、`.xlsx` 行分页、`.docx` 抽取；无 `.docx` 分页与 `.xlsx` 指定 Sheet/区域读写 | 原生支持 `.xlsx` 指定 Sheet/单元格区域读写、`.docx` XML 精准替换、PDF 增删页与 URL 直读 | **DC 在 Office 精细写入上仍有优势** |
| **常驻内存占用** | 核心网关+隧道 **94.7 MB**（含常驻 Browser+CUA 共 **186.4 MB**） | 仅文件+Shell 代理（含 npx/bash/node 嵌套链）即占 **136.2 MB** | **Lzx 单位能力内存效率更高** |

---

## 3. V5 待修复 Bug 与极致优化清单（按优先级分级）

### 阶段一：P0 紧急修复（打通死工具）

- [x] **P0-1：补齐 `codex_user_tabs` 白名单，激活 `browser_codex_claim_tab`**（`configs/lzx/codex-browser-allowlist.json`，深度审计同步补齐 `codex_finalize` 释放闭环）
  - **实测根因**：`browser_codex_claim_tab` 要求传入 `codex_user_tabs` 返回的 `{id, title, url}` 完整快照（拒绝纯数字 ID），但当前 14 个白名单工具遗漏了 `codex_user_tabs`，导致无法接管用户已打开的 Edge 标签页。
  - **修复方案**：在 `allowed_tools` 中追加 `"codex_user_tabs"`（浏览器子工具 14 → 15，对外顶层暴露仍精确保持 8 个工具）。
  - **验收标准**：`search(query="user_tabs")` 命中 `browser_codex_user_tabs`；单 RTT 管线 `browser_codex_user_tabs` → `browser_codex_claim_tab` 可成功接管用户 Edge 页面。

### 阶段二：P1 稳定性、进程托管与并发加固

- [x] **P1-1：统一 Win32 Job Object 托管 `gateway.server` 全部子进程**（新增 `gateway/win_job.py`，接入 `gateway/server.py` 与 `scripts/tunnel_supervisor.pyw`）
  - **实测根因**：`tunnel_supervisor.pyw` 已通过 `CreateJobObjectW` + `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 根治孤儿 `ssh.exe`，但 `gateway.server` 拉起的 `codex-browser-bridge.exe`、`codex-cua`（`node.exe` + `codex-computer-use.exe`）、`serena.exe` 和 ConPTY `pwsh.exe` 尚未绑定 Job Object，异常强杀网关时可能残留孤儿进程。
  - **修复方案**：将 Job Object 封装抽至公共模块 `gateway/win_job.py`，在 `gateway/server.py` 进程启动时将当前进程自身加入 `KILL_ON_JOB_CLOSE` Job Object（Windows 下子进程自动继承父进程 Job），同时让 `tunnel_supervisor.pyw` 复用同一实现。
  - **验收标准**：强制终止 `LZX-RemoteMCP-Gateway` 后，其名下 `codex-browser-bridge.exe`、`node.exe`（codex-cua）、`serena.exe` 与 ConPTY `pwsh.exe` 100% 同步消失。

- [x] **P1-2：修复 `shell_run` 轮询耗时失真 + 增加 `close: bool = False` 会话释放**（`gateway/shell_pool.py`、`gateway/core_tools.py`）
  - **实测根因**：
    1. `shell_pool.py:355-360` 在 `command=""` 轮询命中结束标记时，用 `time.perf_counter() - sess.active_started_at` 计算耗时，将“等待 Agent 发起轮询的空闲时间”算进了命令执行耗时（实测 2.5 s 命令报 `21689.0 ms`）；
    2. 仅有 `reset=True`（销毁后立即重建新 `pwsh.exe`），无法在不重建的情况下关闭临时会话，导致闲置会话驻留内存 30 分钟。
  - **修复方案**：
    1. 在 PowerShell 包装脚本内用 `$__lzx_sw = [Diagnostics.Stopwatch]::StartNew()` 计时，并将 `$__lzx_sw.ElapsedMilliseconds` 随 `__LZX_END_` 标记回传，轮询与同步路径均返回命令真实耗时；
    2. 为 `shell_run` 增加 `close: bool = False` 参数：关闭并移除指定 `session` 返回 `{ok: true, closed: true}` 而不拉起新进程。
  - **验收标准**：2.5 s 命令以 `timeout_sec=1` 超时、10 s 后轮询，返回 `elapsed_ms` 落在 `2400–3200 ms` 区间；调用 `shell_run(command="", session="tmp", close=True)` 后 `/healthz` 的 `conpty.active_sessions` 立即减 1。

- [x] **P1-3：修复 `write_or_edit_file(mode="append")` 的 CRLF 与原子写缺口**（`gateway/core_tools.py:1008-1020`）
  - **实测根因**：`mode="append"` 直接 `p.open("ab")` 写入未规范化的 `content.encode("utf-8")`，会破坏 CRLF 文件行尾一致性且绕过原子写。
  - **修复方案**：若目标文件已存在，检测原文件 `eol` 并将追加内容按 `eol` 规范化；文件 ≤ 1 MB 时合并后走 `_atomic_write_bytes`，大文件则按规范化字节流安全追加。
  - **验收标准**：向 CRLF 文件 `mode="append"` 多行文本后，全文件无混杂 LF，且 `mode="undo"` 可完整回滚。

- [x] **P1-4：彻底消除异步工具中剩余的同步磁盘与 PIL 阻塞**（`gateway/core_tools.py:814, 920, 939, 958, 1197, 1230-1236`）
  - **实测根因**：`read_file` 小文件读取、`write_or_edit_file` 读写与 diff 计算、`read_image_fast` 文件读取与 `crop` 裁剪仍在事件循环主线程同步执行。
  - **修复方案**：统一封装同步 I/O 与图像处理逻辑并通过 `asyncio.to_thread()` 卸载，确保高并发下事件循环零卡顿。
  - **验收标准**：并发执行 5 路 `read_image_fast(..., crop=...)` + `read_file` 时，`/healthz` 响应保持 <50 ms。

### 阶段三：P2 搜索增强、防泄密卫生与富文档闭环

- [x] **P2-1：升级 `search_files` 全面反超 Desktop Commander**（`gateway/core_tools.py:1030-1164`）
  - **修复与增强**：
    1. 新增 `ignore_case: bool = True`，在 `rg`（`--ignore-case`）、`fd`（`--ignore-case`）与 Python fallback 三分支统一大小写语义；
    2. 新增 `context_lines: int = 0`（上限 10），向 `rg` 透传 `-C N` 并在 Python fallback 同步实现前后文行输出；
    3. 取消 `rg` 硬编码 `--max-count 10`，改为动态跟随 `max_results`（如 `min(max_results, 100)`），避免单文件多命中被静默截断。
  - **验收标准**：`rg` 与 Python fallback 在大小写敏感/不敏感、上下文行输出、单文件 >10 命中场景下行为完全一致。

- [x] **P2-2：强化项目感知与 `.secrets` 防泄密卫生**（`gateway/core_tools.py:355-376`, `TREE_SKIP_DIRS`）
  - **修复与增强**：
    1. `_gather_project_context` 的 `docs_present` 增补检测 `GEMINI.md`、`docs/PROGRESS.md` 与 `.agent/rules`；
    2. 将 `.secrets` 加入 `TREE_SKIP_DIRS`，默认在目录树与 `search_files`（含 `include_hidden=True`）中自动跳过，防止误将本地 OAuth 密钥/Token grep 进云端上下文（显式传入 `.secrets/...` 精确路径时仍可按需读取）。
  - **验收标准**：`read_file("D:\\projects\\lzx-remote-mcp")` 不再展示 `.secrets/` 内部文件，且 `docs_present` 准确列出 `["AGENTS.md", "README.md", "docs/PROGRESS.md"]`。

- [x] **P2-3：补齐 `.docx` 分页与 `.xlsx` 指定 Sheet/区域语法**（`gateway/core_tools.py:534-598`）
  - **修复与增强**：
    1. `.docx` 复用 `start_line`/`max_lines` 对“段落 + 表格块”列表分页，返回 `total_blocks`、`start_block`、`end_block`、`has_more`；
    2. `.xlsx` 在现有行分页基础上支持路径锚点语法 `path="report.xlsx#Sheet1!A1:D50"` 或 `path="report.xlsx#Sheet1"`（零新增顶层参数），精准读取单个工作表或单元格区间，避免多表工作簿全量输出刷屏。
  - **验收标准**：实测多 Sheet `.xlsx` 传 `#Sheet2!A1:C10` 仅返回目标区间；长 `.docx` 可按 `start_line`/`max_lines` 无损翻页。

### 阶段四：P3 本地 Agent 终极形态跃迁

- [x] **P3-1：`shell_run` 新增 `raw_stdin: bool = False` 支持交互式 REPL**（`gateway/shell_pool.py`）
  - **痛点**：当前命令均走 Base64 点源包装，无法向已运行的交互式进程（`python -i`、`gdb`、`ssh`、`y/n` 确认提示）注入原始标准输入——这是 Desktop Commander `interact_with_process` 仅存的少数优势。
  - **方案**：当 `raw_stdin=True` 且会话处于活跃运行态（或 `command` 非空）时，直接向 `sess.proc.write(command + "\r\n")` 写入原始输入，等待短窗口（`min(timeout_sec, 5.0)`）返回增量清洗输出并继续保持活跃态。
  - **收益**：彻底抹平与 Desktop Commander 在交互式终端上的最后一项能力差。

- [x] **P3-2：扩展 `outline=True` 语言覆盖与 RTK 智能降噪范围**（`gateway/core_tools.py:379-406`、`gateway/shell_pool.py:49-83`）
  - **`outline=True` 扩展**：新增 **`.c`/`.h`/`.cpp`/`.hpp`**（适配嵌入式 Linux / i.MX 8M Plus 毕设源码的结构体与函数提取）及 **`.md`**（提取 `#`/`##`/`###` 标题大纲与精确行号，快速定位长文档章节）；
  - **RTK 降噪器扩展**：除测试框架外，新增 `uv`/`pip`/`npm`/`pnpm` 安装进度条折叠、`git diff`/`git log` 冗长噪音压缩与 `ruff`/`tsc`/`gcc` 编译告警聚焦，进一步降低 50–80% 远程 Token 消耗。

- [x] **P3-3：后台静默预热 `codex-cua` + 扩展自动化回归验收**（`gateway/server.py`、`scripts/e2e_verify.py`）
  - **预热方案**：在 `gateway_lifespan` 启动后异步延迟 3 秒发起一次 `desktop_computer_use_status`（失败静默降级不阻塞启动），并在 `/healthz` 暴露 `cua_warmed` 状态，消除首次桌面操控的 6 秒冷启动抖动；
  - **回归验收**：将 V5 全部新增能力（`browser_codex_user_tabs`、Job Object 子进程回收、轮询精确 `elapsed_ms`、`shell_run(close=True)`、`append` CRLF 保护、`search_files(ignore_case, context_lines)`、`.secrets` 过滤、`.docx` 分页、`.xlsx#Sheet!Range`、`raw_stdin` REPL、`.c/.md` 大纲）纳入 `scripts/e2e_verify.py` 全自动验收。

---

## 4. 推荐落地顺序与工时估算

1. **第一批（立即止血，~25 分钟）**：P0-1（`codex_user_tabs` 白名单）→ P1-1（公共 `win_job.py` 托管网关子进程）→ P1-2（`shell_run` 精确计时 + `close=True`）→ P1-3（`append` CRLF/原子写）→ P1-4（异步卸载剩余同步 I/O）。
2. **第二批（反超 DC，~30 分钟）**：P2-1（`search_files` 统一大小写 + `context_lines` + 动态 `--max-count`）→ P2-2（`docs_present` 扩充 + `.secrets` 跳过）→ P2-3（`.docx` 分页 + `.xlsx#Sheet!Range`）。
3. **第三批（终极形态，~40 分钟）**：P3-1（`shell_run(raw_stdin=True)` 交互式 REPL）→ P3-2（`.c/.h/.cpp/.md` 大纲 + RTK 降噪扩展）→ P3-3（`codex-cua` 静默预热 + `e2e_verify.py` V5 回归）。
