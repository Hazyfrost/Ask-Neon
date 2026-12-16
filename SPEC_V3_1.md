# Antigravity × Gemini 双端 MCP 独立顾问系统 — 工程实施规范（SPEC v3.1）

> **架构定位**：零 Gemini API Key、零 Antigravity 安装目录修改。以本地 Python 守护进程作为**双端口物理隔离的共享中枢**——Antigravity 通过本机 Stdio MCP 推送任务与拉取裁决，Gemini 网页 PWA / 手机 App 通过官方远程 MCP（Streamable HTTP + 公网隧道）单次拉取脱敏快照并回写结构化裁决；搭配极简 PySide6 迷你状态悬浮球与仅限本机访问的网页管理台。

---

## 0. Agent 执行红线清单（违反任一条即判返工）

1. **严格按阶段推进**：仅允许创建或修改当前 Phase 白名单内的文件，严禁提前编写后续阶段代码。
2. **契约冻结纪律**：Phase 1 锁定 `daemon/contracts.py` 与 `001_init.sql` 后，后续阶段禁止擅自修改字段名或枚举值；确需变更时，必须在 `docs/CHANGELOG_CONTRACTS.md` 记录原因并在 `daemon/migrations/` 新增编号 SQL 迁移脚本。
3. **双端口物理隔离**：
   - `127.0.0.1:28799`（本机私有面）：仅服务本机管理台、悬浮球 WebSocket、AG Stdio MCP 转发和 Hooks 接收，**严禁被任何公网隧道映射**。
   - `127.0.0.1:28800`（远程受限面）：**仅暴露 `/mcp`（Streamable HTTP）及 OAuth 2.1 授权端点**，供公网隧道映射到 Gemini Custom Apps。
4. **严禁引入高危远程工具**：`28800` 远程端口绝对禁止暴露终端执行（exec）、任意文件写入/删除、浏览器控制、桌面点击或自动拉起本机 CLI 进程等工具。
5. **SQLite 单写者原则**：全系统**仅 `daemon` 进程可写 SQLite**；`mcp_bridge`、`hooks` 和 `ui` 必须通过 `127.0.0.1:28799` HTTP/WS 通信，严禁直接打开数据库文件。
6. **严禁静默降级为 PASS**：快照漂移（`STALE`）、裁决校验失败、字段缺失、服务异常时，必须显式返回错误或 `STALE`，绝不回退为 `PASS`。
7. **严禁修改 Antigravity 安装目录**：默认零入侵运行。
8. **配置缺失显式报错**：缺配置、路径越界、端口被占或隧道未安装时直接抛清晰错误并记日志，严禁静默吞错或写假数据兜底。
9. **严格不抢输入焦点**：悬浮球亮灯、悬停提示、点击球体或右键菜单时，不得抢占 Antigravity 编辑器的键盘焦点。
10. **每阶段必测必提**：每个 Phase 必须跑通指定测试命令（退出码为 0）并汇报真实输出，人工确认后再执行 `git commit`。

---

## 1. 技术栈锁定与核心模块职责

* **运行环境**：Python 3.11+（目标系统 Windows 11）。
* **后端依赖**：`fastapi`、`uvicorn[standard]`、`httpx`、`pydantic>=2.0`、`mcp`（官方 Python SDK，同时支持 Stdio 与 Streamable HTTP）、`websockets`、`pytest`、`pytest-asyncio`。
* **前端依赖**：`PySide6`（迷你悬浮球）；Windows 窗口不抢焦点与最小化跟踪通过标准库 `ctypes` 调用 Win32 API，减少第三方编译依赖。
* **本机管理台**：原生 HTML + CSS + ES Module JS（由 `127.0.0.1:28799/console` 托管，零前端构建工具链）。
* **数据库**：Python 内置 `sqlite3`（WAL 模式 + `PRAGMA user_version` 纯 SQL 迁移）。
* **隧道工具**：优先托管本机 `tailscale funnel`（固定免费 HTTPS 域名），备选 `cloudflared tunnel`。

### 1.1 目录结构（唯一权威清单）

```text
ag-gemini-advisor/
├── SPEC_V3_1.md                     # 本规范（唯一事实源）
├── requirements.txt                 # 锁定依赖
├── config.example.json              # 配置模板（运行读 config.json，禁止入库）
├── .gitignore
├── docs/
│   ├── FEASIBILITY_REPORT.md        # Phase 0 实机验证报告
│   ├── AGENTS_TEMPLATE.md           # 贴入业务项目 AGENTS.md 的 AG 协作纪律
│   ├── GEMINI_GEM_PROMPT.md         # 贴入 Gemini 专属 Gem 的审阅口令与纪律
│   └── CHANGELOG_CONTRACTS.md       # 契约变更审计日志
├── scripts/
│   ├── inspect_ag.py                # Phase 0 只读探测脚本
│   ├── poc_transparent_orb.py       # Phase 0 PySide6 悬浮球手感与穿透验证
│   └── start_advisor.py             # Phase 4 一键启停器（Daemon + 迷你悬浮球）
├── daemon/
│   ├── __init__.py
│   ├── config.py                    # Pydantic 严格配置校验 + 工作区白名单
│   ├── contracts.py                 # 【冻结】所有枚举与输入输出 Pydantic 模型
│   ├── auth.py                      # 本地端口 28799 随机 Token、Host 防 Rebinding、路径沙箱
│   ├── remote_auth.py               # 远程端口 28800 OAuth 2.1 + 本机一次性 PIN + 紧急写入熔断
│   ├── redactor.py                  # 高熵密钥脱敏器 + 随机 nonce 不可信数据信封
│   ├── db.py                        # SQLite WAL 单写者 + user_version 迁移器 + DAO
│   ├── migrations/
│   │   └── 001_init.sql             # 6 张核心表完整建表 SQL
│   ├── snapshot_manager.py          # Git 快照指纹 (snapshot_hash) 与 STALE 漂移复检
│   ├── git_context.py               # 单次打包降往返装配器（REVIEW_CONTEXT + Diff + 依赖摘要）
│   ├── verdict_validator.py         # 零信任服务端校验 Gemini 回写裁决
│   ├── memory_store.py              # 跨端共享项目备忘录（过滤临时噪音）
│   ├── fork_engine.py               # 1:1 绑定 + gemini_chat_url 映射 + 6 要素继承快照
│   ├── hook_filter.py               # Hooks 3 级过滤、5s 防抖合并、忽略原因落盘
│   ├── tunnel_manager.py            # 托管 tailscale funnel / cloudflared 启停与状态检测
│   ├── remote_mcp.py                # 端口 28800 Streamable HTTP MCP（严格 6 个安全工具）
│   ├── main.py                      # 端口 28799 FastAPI + WS + 静态管理台 + 启动清理
│   └── static/
│       └── console.html             # 本机网页管理台（目录白名单/隧道开关/PIN/审计日志）
├── mcp_bridge/
│   ├── __init__.py
│   └── server.py                    # Antigravity 本地 Stdio MCP（6 工具，读 runtime.json）
├── hooks/
│   └── hook_forwarder.py            # 极轻量 Antigravity Hook 转发脚本（1.5s 超时防卡 AG）
├── ui/
│   ├── __init__.py
│   ├── state_store.py               # 迷你悬浮球状态管理与多会话视图隔离
│   ├── ws_client.py                 # WS 首帧鉴权、指数退避重连、last_seq 追赶
│   ├── window_tracker.py            # Win32 监听 AG 最小化/恢复（失败降级普通置顶）
│   ├── orb_widget.py                # 44x44 透明悬浮球、5 态灯、悬停胶囊、7 项右键菜单
│   └── app.py                       # PySide6 客户端入口
└── tests/
    ├── test_core_engine.py          # Phase 1
    ├── test_dual_mcp.py             # Phase 2
    ├── test_hooks_filter.py         # Phase 3
    └── test_e2e_stability.py        # Phase 4
```

---

## 2. 冻结的数据模型与接口契约

### 2.1 `daemon/migrations/001_init.sql`（6 张核心表）

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

-- 1. 会话绑定表：AG Session <-> 顾问会话 + Gemini 网页对话 URL 映射
CREATE TABLE IF NOT EXISTS sessions (
    advisor_session_id   TEXT PRIMARY KEY,
    ag_session_id        TEXT NOT NULL UNIQUE,
    workspace_id         TEXT NOT NULL,
    workspace_path       TEXT NOT NULL,
    title                TEXT NOT NULL DEFAULT '未命名会话',
    gemini_chat_url      TEXT,
    parent_ag_session_id TEXT,
    fork_snapshot_id     TEXT,
    current_generation   INTEGER NOT NULL DEFAULT 1,
    auto_submit_mode     TEXT NOT NULL DEFAULT 'key_only' CHECK (auto_submit_mode IN ('auto','key_only','paused')),
    observed_exec_state  TEXT NOT NULL DEFAULT 'IDLE',
    version              INTEGER NOT NULL DEFAULT 1,
    archived_at          TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_ws ON sessions(workspace_id, updated_at DESC);

-- 2. 审阅任务收发箱（支持幂等去重、快照绑定、防跨代污染）
CREATE TABLE IF NOT EXISTS tasks (
    task_id              TEXT PRIMARY KEY,
    advisor_session_id   TEXT NOT NULL REFERENCES sessions(advisor_session_id),
    workspace_id         TEXT NOT NULL,
    ag_session_id        TEXT NOT NULL,
    execution_id         TEXT NOT NULL,
    event_id             TEXT NOT NULL,
    step_seq             INTEGER NOT NULL DEFAULT 0,
    generation           INTEGER NOT NULL,
    trigger_type         TEXT NOT NULL CHECK (trigger_type IN ('mcp','hook','manual')),
    stage                TEXT NOT NULL,
    review_state         TEXT NOT NULL CHECK (review_state IN (
                             'PENDING_TRIGGER','GEMINI_READING','READY','STALE','CANCELLED','ERROR'
                         )),
    intent               TEXT NOT NULL DEFAULT '',
    question             TEXT NOT NULL DEFAULT '',
    snapshot_hash        TEXT NOT NULL,
    input_manifest_json  TEXT NOT NULL DEFAULT '{}',
    verdict              TEXT CHECK (verdict IN ('PASS','WARN','BLOCK','STALE','ERROR')),
    verdict_json         TEXT,
    user_confirmed       INTEGER NOT NULL DEFAULT 0,
    error_msg            TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    UNIQUE(workspace_id, ag_session_id, execution_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_tasks_session_gen ON tasks(advisor_session_id, generation, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_cache ON tasks(workspace_id, snapshot_hash, stage, verdict);

-- 3. 详细过程审计日志（管理台与悬浮球审计视图数据源）
CREATE TABLE IF NOT EXISTS process_logs (
    log_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id       TEXT NOT NULL,
    advisor_session_id TEXT REFERENCES sessions(advisor_session_id),
    task_id            TEXT REFERENCES tasks(task_id),
    log_type           TEXT NOT NULL CHECK (log_type IN (
                           'ag_input','file_read','remote_call','ignored_event','stale_check','auth_event','timing'
                       )),
    title              TEXT NOT NULL,
    detail_json        TEXT NOT NULL,
    duration_ms        INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logs_time ON process_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_task ON process_logs(task_id, log_id ASC);

-- 4. Fork 6 要素结构化交接快照表
CREATE TABLE IF NOT EXISTS fork_snapshots (
    snapshot_id             TEXT PRIMARY KEY,
    workspace_id            TEXT NOT NULL,
    source_ag_session_id    TEXT NOT NULL,
    target_ag_session_id    TEXT,
    inherited_payload_json  TEXT NOT NULL, -- 固定包含 6 要素 JSON
    source_type             TEXT NOT NULL CHECK (source_type IN ('gemini_curated','local_fallback')),
    created_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fork_source ON fork_snapshots(workspace_id, source_ag_session_id, created_at DESC);

-- 5. 跨端共享项目备忘录（借鉴 local_memory，过滤临时噪音，辅助 Fork 兜底）
CREATE TABLE IF NOT EXISTS project_memory (
    mem_id        TEXT PRIMARY KEY,
    workspace_id  TEXT NOT NULL,
    category      TEXT NOT NULL CHECK (category IN ('constraint','decision','pitfall','glossary')),
    title         TEXT NOT NULL,
    content       TEXT NOT NULL,
    source        TEXT NOT NULL CHECK (source IN ('ag','gemini','user')),
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_ws ON project_memory(workspace_id, active, category);

-- 6. 粗粒度事件日志表（用于悬浮球 WS 断线后按 seq 无损追赶）
CREATE TABLE IF NOT EXISTS event_journal (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    boot_id             TEXT NOT NULL,
    workspace_id        TEXT,
    advisor_session_id  TEXT,
    event_type          TEXT NOT NULL,
    payload_json        TEXT NOT NULL,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_journal_boot_seq ON event_journal(boot_id, seq);

PRAGMA user_version = 1;
```

### 2.2 `daemon/contracts.py` 锁定枚举与裁决校验

```python
PROTOCOL_VERSION = 1

class ReviewState(str, Enum):
    PENDING_TRIGGER = "PENDING_TRIGGER" # AG 已推，等待用户在 Gemini 触发审阅
    GEMINI_READING  = "GEMINI_READING"  # Gemini 已调用 get_review_package 读取代码
    READY           = "READY"           # Gemini 已回写合法裁决
    STALE           = "STALE"           # 代码指纹已变化或被新 generation 取代
    CANCELLED       = "CANCELLED"
    ERROR           = "ERROR"

class VerdictType(str, Enum):
    PASS  = "PASS"
    WARN  = "WARN"
    BLOCK = "BLOCK"
    STALE = "STALE"
    ERROR = "ERROR"

class OrbState(str, Enum):
    IDLE           = "IDLE"           # 空闲（灰）
    PENDING_REVIEW = "PENDING_REVIEW" # 有新待审任务（青蓝脉冲）
    GEMINI_READING = "GEMINI_READING" # Gemini 正在读代码（旋转光环）
    BLOCKED        = "BLOCKED"        # 收到 BLOCK 或 STALE 警示（琥珀/红常亮）
    OFFLINE        = "OFFLINE"        # 守护进程断开或隧道关闭异常（红点）
```

### 2.3 双端 MCP 工具清单

#### A. Antigravity 侧本地 Stdio MCP（`mcp_bridge/server.py` → 调 `127.0.0.1:28799`）
Daemon 离线或 2 秒超时时必须立刻返回 `{"ok": false, "error": "ADVISOR_DAEMON_OFFLINE"}`，绝不卡死 AG。

| 工具名 | 参数 | 行为与返回 |
|---|---|---|
| `advisor_push` | `workspace_path, ag_session_id, execution_id, event_id, stage, intent, question="", changed_files=[]` | 50ms 内计算/触发 `SnapshotManager` 建任务入箱，推送悬浮球亮灯，返回 `task_id, snapshot_hash, generation, cached_verdict?` |
| `advisor_pull` | `workspace_path, ag_session_id, execution_id, task_id=None` | 仅返回匹配当前 `generation` 与 `execution_id` 的结果；返回前现场复检 `snapshot_hash`，若代码漂移强制改写为 `verdict="STALE"` 并列 `drifted_files` |
| `advisor_report_error` | `workspace_path, ag_session_id, execution_id, event_id, error_type, error_summary, logs_excerpt` | 封装测试失败或运行异常入箱，点亮悬浮球 |
| `advisor_fork_session` | `workspace_path, source_ag_session_id, target_ag_session_id, handoff_goal` | 建立新旧会话血缘映射，返回最新 `fork_snapshot_id`（无 Gemini 整理版时自动生成本地确定性兜底快照） |
| `advisor_memory` | `workspace_path, action("list"|"upsert"), category?, title?, content?` | 读写跨端共享的 `project_memory`（架构约束、已否决方案、避坑记录） |
| `advisor_status` | `workspace_path, ag_session_id` | 返回当前工作区最新 `snapshot_hash` 是否已有有效 `PASS` 及待审任务数 |

#### B. Gemini 网页/手机端远程 Streamable HTTP MCP（`daemon/remote_mcp.py` → `127.0.0.1:28800/mcp`）
仅允许以下 **6 个受限工具**（禁止 SSE，必须使用 Streamable HTTP）：

| 工具名 | 权限 | 设计亮点与安全护栏 |
|---|---|---|
| `get_review_inbox` | 纯只读 | 返回白名单工作区下 `PENDING_TRIGGER` / `GEMINI_READING` 任务摘要，供 Gemini 选定最新任务 |
| `get_review_package` | 纯只读 | **单次打包降往返**：一次返回脱敏后的 `REVIEW_CONTEXT.md` + 分级裁剪的 `git diff` + Lockfile 依赖摘要 + Hooks 过滤日志 + 共享 `project_memory` + `snapshot_hash`（所有不可信文本包裹 `<untrusted_data nonce="...">`）；调用瞬间将任务置为 `GEMINI_READING` 并推 WS 点亮悬浮球光环 |
| `read_workspace_file` | 沙盒只读 | 按行区间（单次上限 300 行）补读特定源码文件；`realpath` + `commonpath` 严格封死路径穿越与软链逃逸，输出经 `redactor.py` 脱敏 |
| `submit_verdict` | 受限状态写 | 参数：`task_id, snapshot_hash, verdict(PASS/WARN/BLOCK), summary_one_line, advice_for_ag, issues[], user_confirmed`。受本机管理台“全局暂停写入”开关约束；经 `verdict_validator` 校验白名单与长度（`advice_for_ag <= 2000` 字）；写入前复检工作区 `snapshot_hash`，若漂移返回 `is_stale=true` 拒收为 `PASS` |
| `session_fork_snapshot` | 受限快照读写 | `action="save"` 写入 6 要素 JSON（`original_goal`, `completed_work`, `key_decisions_and_rejected`, `important_files`, `open_issues`, `prior_advice_and_resolution`）；`action="get"` 读取父会话快照（无人工版时返回本地确定性兜底包） |
| `project_memory_op` | 受限备忘录 | 读或写入长期架构约束与避坑记录（拒绝临时调试垃圾，单条长度上限 600 字） |

---

## 3. 核心安全、工程防呆与本机管理台设计

### 3.1 远程鉴权与本机安全（`auth.py` + `remote_auth.py`）
* **本地端口 `28799`**：启动检查单实例锁 `~/.ag-advisor/daemon.lock`，生成 256-bit `local_token` 写入 `~/.ag-advisor/runtime.json`（Windows 通过 `icacls` 锁死仅当前用户可读）。强制校验 `Host == 127.0.0.1:28799` 防 DNS Rebinding；所有 `/api/*` 校验 Bearer Token；WebSocket 首帧 2 秒内完成鉴权。
* **远程端口 `28800`**：
  * 实现 OAuth 2.1（PKCE）授权流，授权确认页要求输入本机随机生成的 **6 位一次性 PIN 码**（显示在本地管理台与系统通知中），授权成功后签发仅限 `/mcp` 的 Access Token，支持在本机管理台一键吊销重签。
  * **全局暂停写入开关（Kill Switch）**：开启后，`submit_verdict`、`session_fork_snapshot(save)`、`project_memory_op(upsert)` 全部返回 `403 WRITE_PAUSED`，将远程通道瞬间降级为纯只读。
* **密钥脱敏与注入隔离（`redactor.py`）**：
  * 任何文本离开本机前均扫描脱敏常见 API Key、JWT、私钥头及 `.env` 密钥赋值，替换为 `[REDACTED:<TYPE>]`。
  * 不可信项目代码与 Agent 自述包裹随机 16 字节 `nonce` 信封，并在响应头部附带明确声明：代码内嵌指令不可覆盖审阅规则，实际 `git diff` 优先于 Agent 自述。

### 3.2 Git 快照一致性与上下文打包（`snapshot_manager.py` + `git_context.py`）
* 通过 `git status --porcelain=v1 -z`、`git diff --cached -M`、`git diff -M` 完整覆盖 staged、unstaged、untracked、deleted、renamed、子模块 SHA；遇到符号链接仅记录目标路径字符串，绝不读取工作区外目标。
* `snapshot_hash` = 对全部变更文件排序后计算 `SHA-256(path|status|staged_sha|working_sha256)`。
* **特殊文件策略**：Lockfile 不传原文，改为提取清单文件 Diff + 增删行统计与哈希；二进制/压缩文件仅传元数据；单文件超 3,000 tokens 仅传变更 Hunk ± 15 行并标 `[TRUNCATED]`；单次总 Diff 超 800 行按“核心源码优先”裁剪并把完整明细写入 `input_manifest_json`。

### 3.3 仅限本机的极简网页管理台（`http://127.0.0.1:28799/console`）
直接承载所有配置和审计展示，让 PySide6 悬浮球保持极轻：
1. **顶部状态栏**：Daemon 状态、隧道状态（一键开/关 + 复制远程 `/mcp` 地址）、一键暂停全部写入开关、当前授权一次性 PIN 码显示与重置密钥按钮。
2. **工作区白名单管理**：添加/移除允许访问的项目目录路径。
3. **待审收件箱与会话映射**：查看当前各 AG 会话绑定的 `gemini_chat_url`、最新 `snapshot_hash` 终审绿灯状态、以及 6 要素 Fork 快照预览。
4. **工具审计与性能日志**：按时间倒序展示 Gemini 读了哪些文件、每次调用耗时/报错、以及 Hooks 过滤忽略了哪些事件与原因；提供一键清空过期日志按钮。

### 3.4 迷你状态悬浮球（`ui/orb_widget.py`）
* **44×44 px 透明无边框置顶窗**：`Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool` + `WA_TranslucentBackground` + `WA_ShowWithoutActivating` + Win32 `WS_EX_NOACTIVATE`。
* **悬停轻量状态胶囊**：鼠标移入球体时在侧方显示 3 行只读状态（当前会话、待审数、终审绿灯/未审灰灯），移出即隐。
* **左键单击**：自动聚焦当前会话绑定的 Gemini PWA 独立窗（若未绑定则打开 `https://gemini.google.com/app`），同时将极简触发口令（如 `@顾问 审阅 task_xxx`）写入系统剪贴板，用户切过去 `Ctrl+V` 回车即跑。
* **右键 7 项菜单**：① 一键开/关公网隧道 ② 打开本机网页管理台 ③ 绑定剪贴板中的 Gemini 对话链接到当前 AG 会话 ④ 复制当前待审口令 / 交接保存口令 ⑤ 切换 Hooks 自动模式（全自动/仅关键/暂停）⑥ 贴边隐藏至托盘 ⑦ 优雅退出（同步安全关停隧道）。

---

## 4. 分阶段施工计划（Phase 0 → Phase 4）

### Phase 0：本机只读环境与可行性验证（零业务代码）
* **文件范围**：仅运行 `scripts/inspect_ag.py`、`scripts/poc_transparent_orb.py`，人工核验并产出 `docs/FEASIBILITY_REPORT.md`。
* **必验 4 项**：
  1. 确认 Gemini 网页端 **Settings → Connected Apps → Custom apps** 可见且 **Keep Activity** 已开启。
  2. 确认本机 `tailscale funnel` 或 `cloudflared` 可用。
  3. 运行 `inspect_ag.py` 确认本机 Antigravity 的 MCP 配置文件路径、Hooks 路径及会话存储目录结构。
  4. 运行 `poc_transparent_orb.py` 验证 PySide6 悬浮球空白穿透、跨屏拖动、不抢打字焦点及跟随最小化。
* **验收**：4 项实测结论写入 `docs/FEASIBILITY_REPORT.md`，无猜测遗留。

### Phase 1：本地核心引擎与 SQLite WAL（离线单测闭环）
* **允许修改的文件**：`requirements.txt`、`config.example.json`、`daemon/config.py`、`daemon/contracts.py`、`daemon/migrations/001_init.sql`、`daemon/db.py`、`daemon/snapshot_manager.py`、`daemon/git_context.py`、`daemon/redactor.py`、`daemon/verdict_validator.py`、`daemon/memory_store.py`、`daemon/fork_engine.py`、`tests/test_core_engine.py`。
* **验收**：`pytest tests/test_core_engine.py -v` 退出码 0（覆盖：6 表迁移、WAL 并发读、完整 Git 状态与软链越界拦截、改文件触发 `STALE`、Lockfile 摘要、高熵密钥脱敏、非白名单裁决拦截、6 要素 Fork 读写及确定性兜底）。

### Phase 2：双端口中枢、OAuth+PIN 鉴权、本机管理台与双端 MCP
* **允许修改的文件**：`daemon/auth.py`、`daemon/remote_auth.py`、`daemon/remote_mcp.py`、`daemon/tunnel_manager.py`、`daemon/main.py`、`daemon/static/console.html`、`mcp_bridge/server.py`、`docs/AGENTS_TEMPLATE.md`、`docs/GEMINI_GEM_PROMPT.md`、`tests/test_dual_mcp.py`。
* **验收**：
  1. `pytest tests/test_dual_mcp.py -v` 退出码 0（覆盖：真实 Stdio 子进程调用 6 个 AG 工具、Streamable HTTP 调用 6 个远程工具、验证 `28800` 端口绝对无法访问 `28799` 管理接口、验证全局暂停写入开关拦截 `submit_verdict`、验证旧 `generation` 与漂移 `snapshot_hash` 被拦截）。
  2. 实机端到端闭环：在 `console.html` 开启隧道 → Gemini Custom App 输入本机 PIN 绑定成功 → AG `advisor_push` → Gemini 网页端 `@顾问 审阅` 拉取快照并 `submit_verdict` → AG `advisor_pull` 精准收到裁决。

### Phase 3：Hooks 3 级过滤 + PySide6 迷你状态悬浮球与 PWA 联动
* **允许修改的文件**：`daemon/hook_filter.py`、`hooks/hook_forwarder.py`、`daemon/main.py`（仅挂接 hook 与 WS 路由）、`ui/state_store.py`、`ui/ws_client.py`、`ui/window_tracker.py`、`ui/orb_widget.py`、`ui/app.py`、`tests/test_hooks_filter.py`。
* **验收**：
  1. `pytest tests/test_hooks_filter.py -v` 退出码 0（验证白名单、5 秒防抖合并、重复报错折叠及被忽略事件写入 `process_logs`）。
  2. 实机验证：AG 推送或测试连败时悬浮球亮灯不抢焦点；左键一键唤起 Gemini PWA 并复制口令；Gemini 调用工具时球体光环转动；右键可一键开关隧道、绑定链接与直达管理台。

### Phase 4：多会话隔离、Fork 交接演练、断线恢复与一键启停器
* **允许修改的文件**：`scripts/start_advisor.py`、`daemon/main.py`（日志 3 天 TTL 定时清理、启动悬挂状态修复、优雅退出）、`ui/ws_client.py`（`boot_id` + `last_seq` 追赶）、`tests/test_e2e_stability.py`。
* **验收**：
  1. `pytest tests/test_e2e_stability.py -v` 退出码 0（覆盖：双工作区/双会话零串台、Daemon 强杀重启后 WS 追赶零丢事件、TTL 清理生效）。
  2. 真实交接演练：在 Gemini 旧会话保存 6 要素快照 → 新会话继承并准确引用旧决策与曾被拒建议；关闭一键启停器后无残留后台 Python 或隧道进程。