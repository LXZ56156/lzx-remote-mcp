# LZX Remote MCP V3 深度实测审计与 V4 极致优化路线图

> 生成日期：2026-12-12  
> 适用项目：`D:\projects\lzx-remote-mcp`  
> 审计基线：V3（M5）全 8 工具 + 3 子系统（`codex-browser` / `codex-cua` / 懒加载 `Serena`）真机全链路实测、进程树与日志体检、以及与同机 **Desktop Commander Remote MCP v0.3.5** 的并行实测对比。  
> 红线约束：严格遵守 `AGENTS.md` 硬约束——**对外暴露工具数维持 8 个不变**、**零编译原则**、**HY2 零干扰**、**不引入任意代码执行工具**。

## 1. 深度实测基线数据（2026-12-12）

| 测试项 | 实测结果与耗时 | 状态 |
| :--- | :--- | :--- |
| `read_file` 目录树 + 项目上下文 | `depth=4` 返回 59 项 + `project_context`（识别 `is_git_repo: false`、`AGENTS.md`/`README.md`） | 通过 |
| `read_file` 批量读 / 反向 tail | `paths=[...]` 单次 RTT 读 3 文件正常；`start_line=-50` 反向读日志正常 | 通过 |
| `search_files`（`rg` / `fd`） | `rg` + `glob="*.py"` + `literal=True` 正常；`fd` + `include_hidden=True` 扫出 `__pycache__` | 需优化过滤 |
| `write_or_edit_file` 编辑闭环 | 写入、原子批改 `edits`、空白容错、`closest_match` diff、`mode="undo"` 回滚全部通过 | 有副作用待修 |
| `read_image_fast("screen")` | 591.4 KB → 67.1 KB WebP（`1280×800`），编码 **216.8 ms** + 上传 **176.4 ms** = **393.2 ms** | 可再提速 3–4× |
| `call_subtool(steps=[...])` | Edge 管道 1 ms（总 557.5 ms）、`@oai/sky 0.7.17` 2.98 s、Serena 自动注入 `session` 激活+符号概览 **2.27 s** | 缺步骤传参 |
| `shell_run` 持久态与超时轮询 | 多行/引号/持久 `cwd` 正常；超时后 `command=""` 轮询泄漏内部 `__LZX_END_...` 与 `PS>` | **P0 Bug** |
| 隧道守护与进程体检 | `logs/tunnel.log` 每 15s 报 `18080` 端口转发失败；查实存在孤儿 `ssh.exe`（PID `35228`） | **P0 Bug** |
| 富文档依赖检查（`gateway/.venv`） | `pypdf MISSING`、`docx MISSING`、`openpyxl MISSING`（仅 `yaml INSTALLED`） | **P0 Bug** |

## 2. Lzx Remote MCP (V3) vs Desktop Commander Remote MCP (v0.3.5) 全面对比

| 对比维度 | Lzx Remote MCP (V3 自托管) | Desktop Commander (v0.3.5 商业版) | 实测结论 |
| :--- | :--- | :--- | :--- |
| **额度与成本** | 无上限（仅走自有 `zgo-hk` VPS） | 月配额 10,000 次（当月已消耗 55%+） | **Lzx 完胜** |
| **工具上下文开销** | **8 个顶层工具**（折叠 51 个子工具） | **30+ 工具**，高上下文 Token 占用 | **Lzx 完胜** |
| **长命令与持久 Shell** | 命名 ConPTY，默认 **35 s**（上限 300 s），保留 `cwd`/env/venv + Ctrl+C；轮询状态机待修 | 远程硬截断 **3 s**（实测 4 s 命令被迫转后台 PID 轮询），需手动管 PID | **Lzx 架构完胜** |
| **视觉 / 浏览器 / 桌面 / LSP** | WebP + 10m 短链 **393 ms**（支持 `screen`/`clipboard`）+ Edge 真实登录态 1 ms 管道 + `codex-cua` + 懒加载 `Serena` LSP | 原图 Base64 裸传（大图易超限），无截屏/浏览器/桌面/LSP | **Lzx 降维打击** |
| **文件与富文档成熟度** | 原子批改 + LF/CRLF/BOM 保护 + CAS 预警 + 20 步 `undo` + 目录树/git 感知；缺富文档依赖与 Office 精细写入 | 原生支持 PDF/DOCX XML 精准编辑、XLSX 单元格区域读写、URL 直读、流式搜索 | **代码编辑 Lzx 领先；Office 精细编辑 DC 略胜** |

## 3. 待修复 Bug 清单（按优先级分级）

### 阶段一：P0 紧急止血（修复实测真实缺陷）

- [ ] **P0-1：彻底根治孤儿 `ssh.exe` 占用 `18080` 端口刷屏问题**（`scripts/tunnel_supervisor.pyw`）
  - **实测根因**：计划任务重启 `LZX-RemoteMCP-Tunnel` 时仅终止父 `pythonw.exe`，未连带终止子 `ssh.exe`（实测 PID `35228`，父进程 `9936` 已死），导致新拉起的 `tunnel_supervisor.pyw` 每 15s 无限撞 `remote port forwarding failed for listen port 18080`（`logs/tunnel.log` 暴涨超 1,564 行）。
  - **修复方案**：
    1. 启动隧道前，清理所有残留的 `-R 127.0.0.1:18080:127.0.0.1:8765 zgo-hk` 孤儿 `ssh.exe`；
    2. 通过 `ctypes` 调用 Win32 `CreateJobObjectW` + `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 将子 `ssh.exe` 绑定到当前守护进程 Job Object，确保父进程退出/被杀时子 `ssh.exe` 100% 同步退出；
    3. 增加基于 Windows Named Mutex 或锁文件的单实例保护，防止重复拉起多个 `tunnel_supervisor.pyw`。
  - **验收标准**：连续重启 `LZX-RemoteMCP-Tunnel` 3 次，主机仅存 1 个 `ssh.exe`、1 组 `tunnel_supervisor.pyw`，`tunnel.log` 零端口冲突报错。

- [ ] **P0-2：补齐 `gateway/.venv` 富文档解析依赖**（`gateway/pyproject.toml`）
  - **实测根因**：`read_file` 已实现 `.pdf`/`.docx`/`.xlsx` 解析分支，但 `gateway/.venv` 缺少 `pypdf`、`python-docx`、`openpyxl`，调用即报错。
  - **修复方案**：在 `gateway/` 执行 `uv add pypdf python-docx openpyxl`（纯 Python 零编译）。
  - **验收标准**：实测 `read_file` 读取真实 `.pdf`/`.docx`/`.xlsx` 文件均正常返回结构化文本与页/表摘要。

- [ ] **P0-3：修复 `shell_run` 后台轮询状态机与 `PS>` 提示符泄漏**（`gateway/shell_pool.py`）
  - **实测根因**：
    1. `shell_pool.py:312-324`：`command=""` 轮询分支未持有上次超时的 `token`/`end_re`，直接返回原始缓冲区，导致 `__LZX_END_<token>__:0:<cwd>:__LZX_EOL_<token>__` 泄漏进 `output`、`sess.cwd` 未更新、且 `running` 永远为 `true`；
    2. `shell_pool.py:240`：`function global:prompt { '' }` 返回空字符串会触发 PowerShell 默认回退打印 `PS>`。
  - **修复方案**：
    1. 在 `PersistentConPTYSession` 中保存 `active_token`、`active_end_re`、`active_command`、`active_started_at` 与累积缓冲区；
    2. `command=""` 轮询支持按 `timeout_sec`（建议默认等待上限 5s 而非写死 1s）检查是否命中 `active_end_re`，命中后剥离 marker、应用 `compact_command_output`、更新 `sess.cwd`、清空活动状态并返回 `running: false, ok: (exit_code == 0), exit_code: ...`；
    3. 初始化 prompt 改为 `function global:prompt { ' ' }`（单空格）并在输出首尾清洗，彻底消除 `PS>` 残留。
  - **验收标准**：3s 命令以 `timeout_sec=1.5` 超时后，单次 `shell_run(command="", session=...)` 干净返回 `running: false, ok: true, exit_code: 0`，输出不含 `__LZX_END_` 与 `PS>`。

- [ ] **P0-4：消除 `write_or_edit_file` 语法校验的 `__pycache__` 磁盘污染**（`gateway/core_tools.py:320`）
  - **实测根因**：`_run_quick_verify` 调用 `py_compile.compile(str(path), doraise=True)`，每次编辑 `.py` 都在项目目录落盘 `__pycache__/*.pyc`。
  - **修复方案**：改用纯内存 `compile(path.read_text(encoding="utf-8-sig"), str(path), "exec")`，零磁盘副作用且耗时降至 <1 ms。
  - **验收标准**：编辑临时目录 `.py` 文件后校验返回 `python syntax OK`，且目录内无 `__pycache__` 生成。

### 阶段二：P1 稳定性、并发与性能加固

- [ ] **P1-1：解除 `async def` 工具中的同步 `subprocess.run` 事件循环阻塞**（`gateway/core_tools.py:226,238,338,354`）
  - 将 `_gather_project_context` 与 `_run_quick_verify` 中的 `subprocess.run` 改为 `asyncio.create_subprocess_exec` 或通过 `asyncio.to_thread` 卸载，防止并发调用时阻塞 FastMCP 异步事件循环。

- [ ] **P1-2：`read_file` 正向读取流式切片，防止超大文件 OOM**（`gateway/core_tools.py:484`）
  - 文件体积 > 1 MB 时改用逐行流式迭代（`itertools.islice`），避免读 100 MB 日志前 50 行时整文件载入内存；仅在小文件（≤ 1 MB）或需要精确 `total_lines` 时快速计数。

- [ ] **P1-3：`write_or_edit_file` 原子落盘 + 缩进自适应容错 + 内存上限控制**（`gateway/core_tools.py:33-62,137-152`）
  - `_write_text_with_format` 改为写同目录临时文件后 `os.replace()` 原子替换，防止异常中断导致文件截断；
  - `_apply_edit_waterfall` 的 `whitespace_tolerant` 分支计算匹配块与 `old_text` 的公共前导缩进差值，自动将 `new_text` 对齐到目标文件实际缩进，防止破坏 Python 缩进；
  - 为 `_OBSERVED_FILES`（按条数上限 2,000 LRU）与 `_UNDO_HISTORY`（按总字节上限 32 MB LRU）增加内存封顶，防止长时运行内存泄漏；
  - 新增可选参数 `strict_cas: bool = False`，允许高危写入场景在检测到外部并发修改时直接拒绝而非仅发 `cas_warning`。

- [ ] **P1-4：`read_image_fast` 跳过 PNG 中转直出 WebP（提速 3–4×）**（`gateway/core_tools.py:839-869`、`gateway/image_middleware.py`）
  - 新增 `ImagePipeline.process_pil_image(img, ...)`，让 `screen` 与 `clipboard` 直接把 `PIL.Image` 编码为 WebP，省去「PIL → PNG 编码 → PNG 解码 → WebP 编码」双倍开销，预计本地编码耗时从 **217 ms 降至 ~50 ms**；
  - 可选支持 `crop: list[int] | None = None`（`[x, y, w, h]`）与 `all_screens: bool = False`，支持多屏与高分屏局部高清放大。

- [ ] **P1-5：统一 `search_files` 排除规则与 `call_subtool` 管线错误语义**（`gateway/core_tools.py:738`、`gateway/server.py:360`）
  - `search_files(mode="files", include_hidden=True)` 对齐 `read_file` 目录树，默认排除 `.git`、`__pycache__`、`node_modules`、`.venv`；
  - `call_subtool(steps=..., stop_on_error=False)` 在部分步骤成功时，返回结构化 `ok: false` 载荷而非把整次 MCP 响应标记为 `is_error=True`（仅在 `stop_on_error=True` 失败或全部步骤失败时置 `is_error=True`），避免云端客户端将成功步骤结果整包丢弃。

## 4. V4 极致优化方案（媲美本地 Agent：Claude Code / Codex 级体验）

### 阶段三：P2 极限压榨远程 RTT 与代码级体感

- [ ] **P2-1：`call_subtool(steps=[...])` 支持步骤间变量传递（真单 RTT 本地编排）**（`gateway/server.py`）
  - **痛点**：当前 `steps` 仅支持静态参数，无法把前一步输出的 `node_id`/`tab_id`/`window` 传给下一步，浏览器与桌面操作仍需多轮 RTT。
  - **方案**：在 `call_subtool` 管线循环中维护 `step_outputs`，在调用第 `k` 步前递归解析参数字符串中的轻量占位符：
    - `$steps[i].text`（原始文本）、`$steps[i].json.a.b[0]`（解析 JSON 路径取值）、`$prev.json.xxx`（上一步快捷引用）；
  - **收益**：1 次远程 RTT 完成「`browser_codex_find_element` → `browser_codex_click_element` → `browser_codex_screenshot`」或「`desktop_list_windows` → `desktop_get_window_state`」，交互延迟直降 60–75%。

- [ ] **P2-2：`read_file` 增加 `outline: bool = False` 轻量结构视图**（`gateway/core_tools.py`）
  - **痛点**：浏览大代码文件时，直接分页读费 Token，唤起 Serena LSP 冷启动又需 ~2.5 s。
  - **方案**：`read_file(..., outline=True)` 对 `.py` 用标准库 `ast`、对 `.ts`/`.tsx`/`.js`/`.jsx`/`.go`/`.rs`/`.ps1` 用轻量正则提取类/函数/方法签名与精确起止行号（<5 ms），无需启动 LSP 即可 1 轮摸清文件骨架并精准切片读取。

- [ ] **P2-3：富文档分页读取闭环**（`gateway/core_tools.py`）
  - 在 `read_file` 读取 `.pdf` 时复用 `start_line`/`max_lines` 作为起止页码分页（如 `start_line=1, max_lines=10` 读 1–10 页）；读取 `.xlsx` 时支持按行区间切片，避免长文档截断丢失后半部分。

### 阶段四：P3 工程运维与版本化闭环

- [ ] **P3-1：`scripts/status.ps1` 增加进程唯一性与日志健康度检测**
  - 检测 `tunnel_supervisor.pyw` / `ssh.exe` / `gateway.server` 是否存在孤儿或多实例进程，若检测到重复进程或近 5 分钟 `tunnel.log` 连续端口转发失败，直接标红告警并给出清理建议。

- [ ] **P3-2：`D:\projects\lzx-remote-mcp` 初始化本地 Git 仓库与扩充回归探针**
  - 在项目根目录初始化本地 Git 仓库（确认 `.secrets/`、`logs/`、`.venv/` 已被 `.gitignore` 严格忽略），让每次迭代可享受 `write_or_edit_file` 自动 `git diff --stat` 与版本回溯；
  - 将 P0–P2 全部新能力（轮询状态机、零 `PS>` 残留、零 `__pycache__`、富文档抽取、缩进自适应编辑、`steps` 变量传递、`outline` 模式）加入 `scripts/e2e_verify.py` 自动化回归验收。

## 5. 推荐落地顺序

1. **第一批（立即可做，~15 分钟，收益最高）**：P0-1（清理孤儿 `ssh.exe` + Job Object）→ P0-2（`uv add pypdf python-docx openpyxl`）→ P0-3（修复 `shell_run` 轮询与 `PS>`）→ P0-4（内存 `compile` 替代 `py_compile`）。
2. **第二批（稳定性与提速，~20 分钟）**：P1-1（异步化 subprocess）→ P1-2（大文件流式读）→ P1-3（原子写 + 缩进自适应 + 内存封顶）→ P1-4（`read_image_fast` 直出 WebP）→ P1-5（搜索与管线语义对齐）。
3. **第三批（V4 本地 Agent 级跃迁，~30 分钟）**：P2-1（`steps` 变量传递）→ P2-2（`read_file(outline=True)`）→ P2-3（富文档分页）→ P3-1/P3-2（`status.ps1` 进程检测 + Git 初始化 + `e2e_verify.py` 回归）。
