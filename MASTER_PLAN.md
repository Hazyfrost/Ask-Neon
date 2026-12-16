# Antigravity 独立顾问协作系统 — 完整工程实施规范（SPEC v3.1）

> **SPEC v3.1：无 API Key 双端 MCP 共享守护进程修订方案（替代 SPEC v3.0）**
>
> **核心变更一句话总结**：彻底移除 Gemini API Key、流式大模型客户端和自绘聊天气泡；将原本地 Python 守护进程改造为“双端口物理隔离的双端 MCP 中枢”——Antigravity 走本机 Stdio MCP 推任务、拉裁决，Gemini 网页/手机端通过官方远程 MCP（Streamable HTTP + 隧道）直接读脱敏快照并回写结构化裁决；PySide6 悬浮球精简为“状态指示 + 一键唤起 Gemini PWA 窗口 + 快捷触发”迷你控制球。

## 0. Agent 执行总纪律（红线清单，违反即返工）

任何接手本项目的编码 Agent 必须无条件遵守以下 10 条硬性纪律：

1. **禁止跳步与擅自扩展范围**：严格按 `Phase 0 → Phase 1 → Phase 2 → Phase 3 → Phase 4` 顺序推进，每轮只允许修改当前 Phase 声明的“允许修改文件白名单”。
2. **契约冻结原则**：Phase 1 锁定 `daemon/contracts.py` 与 SQLite Schema 后，后续阶段禁止擅自增删改核心字段名或状态枚举。如因 Phase 0/实机验证确需变更，必须先写明变更原因并在 `daemon/migrations/` 新增编号 SQL 迁移脚本。
3. **禁止修改 Antigravity 安装目录**：采用独立透明置顶悬浮球（PySide6）+ 外部 MCP/Hooks 接入，严禁触碰或修补 Antigravity 安装目录中的任何文件。
4. **单写者原则（防 SQLite 锁死）**：全系统**仅 `daemon` 核心进程（单写者协调层）允许写入 SQLite**。`mcp_bridge`、`hooks` 脚本和 `ui` 进程严禁直接连接 SQLite 文件，必须通过本地 HTTP/WebSocket 与 `daemon` 通信；`remote_mcp` 作为 `daemon` 进程内监听 28800 端口的模块调用同一核心引擎，禁止另起多 writer 进程。
5. **严禁静默降级为 PASS**：远程裁决缺失、未确认（`user_confirmed != true`）、JSON/参数校验失败、快照过期（`snapshot_hash` 漂移）、隧道未开或服务异常时，一律映射为 `PENDING_TRIGGER` / `STALE` / `ERROR` / `BLOCK`，**绝对禁止**回退为 `PASS`。
6. **严禁静默吞错与造假数据**：配置缺失、权限不足、端口占用、依赖未装或隧道启动失败时必须显式抛出清晰错误并记录日志；禁止在业务代码中写死假返回掩盖失败。
7. **禁止突破模型隐藏思维链**：仅展示官方允许的公开分析文本、结构化处理步骤与真实审计日志，不得尝试逆向或破解隐藏 CoT；对话与原生人工拍板均在 Gemini 官方网页/手机端内完成。
8. **禁止凭文本猜测会话继承关系**：无法通过官方元数据或显式 `session_fork_snapshot`/`advisor_fork_session` 声明确认父子关系时，必须通过 UI 弹窗交由人工确认。
9. **严格不抢焦点**：悬浮球弹出提示卡、显示状态变化、右键菜单、点击非输入控件时，严禁抢占 Antigravity 编辑器的键盘输入焦点；本系统不再包含任何自绘聊天输入框。
10. **阶段完成必测试、必提交**：每个阶段必须跑通指定的 `pytest` 或实机验证命令（退出码为 0）并执行一次干净的 `git commit` 后，方可进入下一阶段。

---

## 1. 总体架构、技术栈锁定与能力可行性

### 1.1 双端口物理隔离架构图

```text
┌─────────────────────────────┐                              ┌───────────────────────────────────┐
│ Antigravity 宿主（零目录修改） │                              │ Gemini 网页 PWA 独立窗 / 手机 App  │
│  ├─ Stdio MCP (6 工具)      │                              │  · 原生流式阅读与人工 HITL 决策     │
│  └─ Hooks (7 类高信号事件)   │                              │  · 仅通过官方 Custom Apps 连远程MCP│
└──────────────┬──────────────┘                              └─────────────────┬─────────────────┘
               │ 本地 HTTP (仅 127.0.0.1:28799)                                │ HTTPS (Tailscale Funnel / CF Tunnel)
               ▼                                                               ▼
┌──────────────────────────────────────────────────────────┐  ┌────────────────────────────────────┐
│ 仅本机监听端口 127.0.0.1:28799 (严禁公网穿透)              │  │ 独立隧道端口 127.0.0.1:28800        │
│  ├─ /api/mcp/*   : 受理 AG 推送与拉取 (Bearer Token)      │  │  ├─ 仅暴露 /mcp (Streamable HTTP)  │
│  ├─ /api/hooks/* : 3 级过滤、5s 防抖、忽略审计             │  │  ├─ OAuth 2.1 + 本机 PIN 鉴权      │
│  ├─ /api/ui/*    : 迷你悬浮球控制、隧道开关、隐私清理       │  │  └─ 仅 5 个受限只读/写结论工具      │
│  └─ /ws          : 实时推送球体状态与审计事件              │  └────────────────┬───────────────────┘
└───────────────────────────┬──────────────────────────────┘                   │ 进程内调用同一核心引擎
                            ▼                                                  ▼
              ┌────────────────────────────────────────────────────────────────────┐
              │ 本地 Python 核心引擎 + SQLite WAL (单写者)                          │
              │  · SnapshotManager (snapshot_hash 与 STALE 复检)                    │
              │  · GitContext + Redactor (分级裁剪 + 依赖摘要 + 密钥脱敏 + Nonce)    │
              │  · VerdictValidator (白名单校验 Gemini 回写裁决，防注入与越界)        │
              │  · ForkEngine (1:1 会话绑定 + gemini_chat_url 映射 + 6 要素快照)     │
              └───────────────────────────────▲────────────────────────────────────┘
                                              │ WS (127.0.0.1:28799)
                                              ▼
              ┌────────────────────────────────────────────────────────────────────┐
              │ PySide6 迷你状态悬浮球 (44x44 透明置顶、不抢焦点)                    │
              │  · 5 态灯：空闲 / 待你触发审阅 / Gemini 读取中 / 裁决就绪或阻断 / 离线 │
              │  · 左键：一键唤起绑定会话的 Gemini PWA + 写入触发口令到剪贴板         │
              │  · 右键：开关公网隧道 / 绑定会话 URL / 查审计过程日志 / 切换自动模式   │
              └────────────────────────────────────────────────────────────────────┘
```

**双端口隔离的关键安全价值**：公网隧道只映射到 `28800` 端口的 `/mcp` 端点，永远触碰不到 `28799` 端口的本机控制接口、WebSocket、配置接口和任何系统命令；且支持一键关闭隧道，平时零公网暴露。

### 1.2 技术栈锁定（禁止擅自更换）

- **语言与运行环境**：Python 3.11+（Windows 11 为首选目标平台）。
- **后端依赖**：`fastapi`、`uvicorn[standard]`、`httpx`、`pydantic>=2.0`、`mcp`（官方 Python SDK，用于本地 Stdio 与远程 Streamable HTTP MCP）、`pytest`、`pytest-asyncio`。
  - **明确移除**：不再使用 `google-genai`、`openai` 等付费大模型 API SDK；不需要任何 `GEMINI_API_KEY`。
- **前端依赖**：`PySide6`（Qt6 原生透明穿透、低内存、免打包编译）、`pywin32`（用于 `WS_EX_NOACTIVATE`、窗口追踪）、`websockets`、`psutil`（隧道/窗口进程探测辅助）。
- **数据库**：Python 内置 `sqlite3`（禁止引入 SQLAlchemy/Alembic 等重型 ORM），WAL 单写者，5 张轻量结构化表。
- **公网隧道**：首选 **Tailscale Funnel**（固定 HTTPS 域名），备选 **Cloudflare Tunnel**（`cloudflared`）；由 `scripts/start_tunnel.py` 按需启停，平时关闭。
- **安全边界**：远程 MCP 基于官方 `mcp` Python SDK 的 Streamable HTTP 传输层实现（禁用已废弃的 SSE 路由）；严禁提供任何终端执行、桌面操控或工作区文件写入工具。

### 1.3 相对 SPEC v3.0 的精确变更清单（删 / 留 / 改 / 增）

| 处理动作 | 涉及模块（对比 SPEC v3.0） | 变更原因与替代方案 |
|---|---|---|
| **彻底删除** | `daemon/llm_client.py`、`daemon/budget_manager.py`（美元计费部分） | 不再调用付费 API；仅保留单次输入字符/Diff 行数裁剪上限，防止撑爆 Gemini 网页端上下文 |
| **彻底删除** | `ui/chat_overlay.py`、`ui/hitl_card.py`、`ui/mock_simulator.py` | 对话、流式阅读与人工拍板（HITL）全部直接在 Gemini 网页 PWA 独立窗 / 手机 App 内原生完成，消除 60% 前端维护量 |
| **原样保留** | `daemon/snapshot_manager.py`、`daemon/git_context.py`、`daemon/redactor.py`、`daemon/hook_filter.py`、`hooks/hook_forwarder.py`、`daemon/verdict_validator.py` | Git 快照指纹、STALE 漂移检测、Lockfile 摘要、密钥脱敏、Hooks 3 级过滤和服务端零信任校验全部照旧保留 |
| **精简修改** | `daemon/db.py`、`daemon/fork_engine.py`、`daemon/state_machine.py`、`daemon/queue_manager.py` | 队列不再调度 LLM HTTP 流，改为管理“待审阅收件箱 + 已回写裁决箱 + 快照过期校验”；Fork 摘要改由 Gemini 通过远程工具读写，附本地确定性兜底 |
| **精简修改** | `ui/orb_widget.py`、`ui/window_tracker.py`、`ui/ws_client.py` | 保留 44×44 透明置顶悬浮球（不抢焦点、跨屏拖动、隐藏唤出），改为展示状态灯、一键聚焦对应 Gemini PWA 会话、复制极简触发口令、控制隧道开关与查审计日志 |
| **核心新增** | `daemon/remote_mcp.py`、`daemon/remote_auth.py`、`scripts/start_tunnel.py` | 新增独立端口的 Streamable HTTP 远程 MCP 服务（仅暴露 5 个安全工具）+ OAuth 2.1 / 本机 PIN 鉴权 + Tailscale Funnel（或 Cloudflare Tunnel）按需启停 |

### 1.4 功能可行性标注表

| 能力项 | 状态 | 工程边界说明 |
|---|---|---|
| 独立透明置顶悬浮球、跨屏拖动、空白穿透、不抢焦点、隐藏唤出 | `已确认可实现` | PySide6 `WA_TranslucentBackground` + Win32 `WS_EX_NOACTIVATE` + 圆形 mask |
| 悬浮球 5 态灯、悬停 3 行提示卡、右键精简 7 项菜单、PWA 联动 | `已确认可实现` | 本地 UI 状态机驱动；Gemini PWA 独立窗由浏览器/系统唤起 |
| FastAPI + SQLite(WAL) 单写者 + WebSocket + 异步待审收件箱 + 断线续传 | `已确认可实现` | 单写者模式杜绝锁冲突；本地仅监听 127.0.0.1:28799 |
| 双端口物理隔离 + Streamable HTTP 远程 MCP 5 工具 + OAuth 2.1/PIN | `已确认可实现` | 独立 127.0.0.1:28800，仅暴露 `/mcp`；需 Phase 0 实测隧道与 Custom Apps |
| Antigravity 本地 Stdio MCP 6 工具、Git 快照指纹、STALE 漂移检测 | `已确认可实现` | 标准 Stdio MCP + 本地 Git CLI |
| Gemini 网页/手机端通过 Custom Apps 连远程 MCP，原生流式阅读与 HITL | `需要验证` | Phase 0 确认 Google 账号 Settings → Connected Apps → Custom apps 与 Keep Activity 开启 |
| Tailscale Funnel（首选固定 HTTPS 域名）或 Cloudflare Tunnel 按需转发 | `需要验证` | Phase 0 实测隧道可转发 28800 并支持一键启停 |
| Antigravity Hooks 支持的事件列表及载荷完整度 | `需要验证` | Phase 0 实测；实际 6 类 CamelCase 事件经 `hook_filter` 映射，缺失节点由 MCP + Git Diff 接管 |
| 获取 Antigravity 当前活跃会话 ID 与实时切换事件 | `需要验证` | Phase 0 实测，已确认 env/本地库来源；切换信号无官方事件时走 MCP 触发 + 右键切换 |
| 自动读取 Fork / 交接会话的官方父子元数据 | `需要验证` | Phase 0 实测，无官方字段时走 `session_fork_snapshot`/MCP 显式传参 + 人工确认弹窗 |
| PySide6 透明窗在多屏/高 DPI 下跟随 Antigravity 最小化与置顶 | `需要验证` | Phase 0 用 `scripts/poc_transparent_orb.py` 实测 |
| 守护进程强行中止正在执行中的 Antigravity 底层推理 | `存在限制` | MCP/Hooks 不支持反向打断正在执行的 Agent，仅支持软中断（返回 `BLOCK`）与人工手动停止 |
| 读取模型隐藏内部思维链（Hidden CoT） | `存在限制` | 网页/手机端原生会话仅保留公开分析文本，明确不做逆向或破解 |

---

## 2. 精确目录树（每个文件的唯一职责）

Agent 必须严格按此目录结构创建文件，禁止随意改名或合并无关模块：

```text
ag-gemini-advisor/
├── MASTER_PLAN.md                   # 本文档（SPEC v3.1，唯一事实源；旧称 SPEC.md）
├── requirements.txt                 # 锁定依赖列表
├── config.example.json              # 配置模板（实际运行读 config.json，禁止入库）
├── .gitignore                       # 忽略 config.json, *.db*, ag_env_report.json, logs/, runtime 文件
├── docs/
│   ├── FEASIBILITY_REPORT.md        # Phase 0 实测报告
│   ├── AGENTS_TEMPLATE.md           # 可直接贴进业务项目 AGENTS.md 的调用规范
│   ├── GEMINI_GEM_PROMPT.md         # Gemini 侧 @顾问 提示词与远程工具使用规范（Phase 2 新增）
│   └── CHANGELOG_CONTRACTS.md       # 契约变更审计日志
├── scripts/
│   ├── inspect_ag.py                # Phase 0 只读探测脚本
│   ├── poc_transparent_orb.py       # Phase 0 PySide6 透明穿透与窗口跟随 POC
│   ├── start_tunnel.py              # Phase 2 隧道按需启停（Tailscale Funnel / Cloudflare Tunnel → 127.0.0.1:28800）
│   └── start_advisor.py             # Phase 4 一键单实例启动器（拉起 Daemon + UI）
├── daemon/
│   ├── __init__.py
│   ├── config.py                    # Pydantic 严格配置校验 + 允许工作区白名单 + 裁剪上限
│   ├── contracts.py                 # 【冻结】所有枚举、请求/响应、WS 事件、Verdict/Fork 模型
│   ├── auth.py                      # 本机 28799 随机 Token 生成、runtime.json 权限锁、Host/Origin/路径校验
│   ├── remote_auth.py               # 远程 28800 OAuth 2.1 + 本机 PIN 鉴权（Phase 2 新增）
│   ├── remote_mcp.py                # 远程 Streamable HTTP MCP 服务（仅 5 安全工具，挂 127.0.0.1:28800）
│   ├── redactor.py                  # 高熵密钥脱敏器 + 随机 nonce 不可信数据信封
│   ├── db.py                        # SQLite WAL 单写者、PRAGMA user_version 迁移器、5 表 DAO
│   ├── migrations/
│   │   └── 001_init.sql             # 完整初始建表 SQL（5 张核心表）
│   ├── snapshot_manager.py          # Git 快照采集、snapshot_hash 计算、STALE 漂移复检
│   ├── git_context.py               # 分级上下文装配、字符/Diff 行数裁剪、Lockfile 摘要、输入清单
│   ├── hook_filter.py               # Hooks 白名单映射过滤、5 秒防抖合并、忽略原因落盘
│   ├── verdict_validator.py         # 服务端裁决枚举/长度/确认位白名单与快照漂移硬校验
│   ├── fork_engine.py               # 1:1 绑定、gemini_chat_url 映射、3 级血缘、6 要素快照与本地兜底
│   ├── state_machine.py             # 精简审阅状态机（PENDING_TRIGGER→GEMINI_READING→READY/STALE/CANCELLED/ERROR）
│   ├── queue_manager.py             # 待审阅收件箱 / 已回写裁决箱 / 优先级与过期校验
│   └── main.py                      # FastAPI 28799 路由、WS 网关、挂载 28800 远程 MCP 子应用、启动清理、TTL 清理
├── mcp_bridge/
│   ├── __init__.py
│   └── server.py                    # Stdio MCP 服务端（6 工具：advisor_push / advisor_pull 等，从 runtime.json 读 Token）
├── hooks/
│   └── hook_forwarder.py            # 极轻量 Antigravity Hook 转发脚本（超时 1.5s 不卡 AG）
├── ui/
│   ├── __init__.py
│   ├── state_store.py               # 前端严格 UI 状态机、多会话视图隔离、悬停卡/菜单状态
│   ├── ws_client.py                 # WS 首帧鉴权、指数退避重连、last_seq 增量追赶与 full_resync
│   ├── window_tracker.py            # Win32 监听 AG 窗口最小化（失败时自动退化为全局置顶）
│   ├── orb_widget.py                # 44x44 悬浮球、5 态灯、跨屏拖动、悬停 3 行提示卡、右键 7 项菜单、PWA 唤起
│   └── app.py                       # PySide6 客户端主入口（含 PWA 窗口/剪贴板/Tray 联动）
└── tests/
    ├── test_core_engine.py          # Phase 1（5 表迁移、WAL、快照、脱敏、校验、Fork）
    ├── test_dual_mcp.py             # Phase 2（真实 Stdio MCP + 28800 Streamable HTTP 5 工具 + 物理隔离）
    ├── test_hooks_filter.py         # Phase 3（Hooks 白名单、5s 防抖、忽略审计）
    └── test_e2e_stability.py        # Phase 4（多会话零串台、Fork 交接、重启恢复、无僵尸进程）
```

---

## 3. 冻结的数据契约与 SQLite 完整 DDL

### 3.1 `daemon/migrations/001_init.sql`（5 张轻量表，可直接照抄建表）

> 在 SPEC v3.0 的 `001_init.sql` 基础上按 SPEC v3.1 §3.2 做精简：`sessions` 新增 `gemini_chat_url` 并移除 `total_tokens_used`；`tasks` 精简 `review_state`、新增 `verdict_source`、移除 `token_input` / `token_output` / `cost_usd_est`；彻底移除 `hitl_requests`、`messages`、`summary_sources`，本地 SQLite 只存 5 张轻量结构化表（`sessions`、`tasks`、`fork_snapshots`、`process_logs`、`event_journal`）。

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

-- 1. 会话表：AG <-> Gemini 1:1 绑定 + Gemini 网页/PWA 链接映射 + 乐观锁
CREATE TABLE IF NOT EXISTS sessions (
    gemini_session_id         TEXT PRIMARY KEY,
    ag_session_id             TEXT NOT NULL UNIQUE,
    workspace_id              TEXT NOT NULL,
    workspace_path            TEXT NOT NULL,
    title                     TEXT NOT NULL DEFAULT '未命名会话',
    gemini_chat_url           TEXT, -- 绑定的 https://gemini.google.com/app/... 链接
    parent_ag_session_id      TEXT,
    fork_mode                 TEXT NOT NULL DEFAULT 'none' CHECK (fork_mode IN ('none','pointer','summary')),
    current_generation        INTEGER NOT NULL DEFAULT 1,
    auto_submit_mode          TEXT NOT NULL DEFAULT 'key_only' CHECK (auto_submit_mode IN ('auto','key_only','paused')),
    observed_exec_state       TEXT NOT NULL DEFAULT 'IDLE',
    version                   INTEGER NOT NULL DEFAULT 1,
    archived_at               TEXT,
    created_at                TEXT NOT NULL,
    updated_at                TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_workspace ON sessions(workspace_id, updated_at DESC);

-- 2. 任务与待审收件箱/裁决箱表（支持幂等去重、快照绑定、STALE 校验、重启清理）
CREATE TABLE IF NOT EXISTS tasks (
    task_id              TEXT PRIMARY KEY,
    gemini_session_id    TEXT NOT NULL REFERENCES sessions(gemini_session_id),
    workspace_id         TEXT NOT NULL,
    ag_session_id        TEXT NOT NULL,
    execution_id         TEXT NOT NULL,
    event_id             TEXT NOT NULL,
    step_seq             INTEGER NOT NULL DEFAULT 0,
    generation           INTEGER NOT NULL,
    trigger_type         TEXT NOT NULL CHECK (trigger_type IN ('mcp','hook','manual','reanalyze')),
    stage                TEXT NOT NULL,
    review_tier          TEXT NOT NULL DEFAULT 'fast' CHECK (review_tier IN ('fast','deep','chat')),
    priority             INTEGER NOT NULL DEFAULT 1, -- 0=手动 P0, 1=自动/hook P1
    review_state         TEXT NOT NULL CHECK (review_state IN ('PENDING_TRIGGER','GEMINI_READING','READY','STALE','CANCELLED','ERROR')),
    verdict              TEXT CHECK (verdict IS NULL OR verdict IN ('PASS','WARN','BLOCK','STALE','ERROR')),
    verdict_source       TEXT NOT NULL DEFAULT 'gemini_remote',
    verdict_json         TEXT,
    snapshot_hash        TEXT,
    input_manifest_json  TEXT,
    prompt_sha256        TEXT,
    model_name           TEXT,
    prompt_version       TEXT NOT NULL DEFAULT 'v3.1',
    error_msg            TEXT,
    started_at           TEXT,
    finished_at          TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    UNIQUE(workspace_id, ag_session_id, execution_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_tasks_session_gen ON tasks(gemini_session_id, generation, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_cache_lookup ON tasks(workspace_id, snapshot_hash, review_tier, stage, verdict);
CREATE INDEX IF NOT EXISTS idx_tasks_inbox_state ON tasks(workspace_id, ag_session_id, review_state, created_at DESC);

-- 3. Fork 6 要素结构化继承快照表（Gemini 通过 session_fork_snapshot 读写，支持本地确定性兜底）
CREATE TABLE IF NOT EXISTS fork_snapshots (
    snapshot_id               TEXT PRIMARY KEY,
    source_ag_session_id      TEXT NOT NULL,
    target_ag_session_id      TEXT,
    gemini_session_id         TEXT REFERENCES sessions(gemini_session_id),
    inherited_payload_json    TEXT NOT NULL, -- 必须包含 6 要素 JSON
    snapshot_source           TEXT NOT NULL DEFAULT 'gemini' CHECK (snapshot_source IN ('gemini','fallback')),
    char_count                INTEGER NOT NULL DEFAULT 0,
    created_at                TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fork_snapshots_source ON fork_snapshots(source_ag_session_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_fork_snapshots_target ON fork_snapshots(target_ag_session_id, created_at DESC);

-- 4. 详细过程审计日志表（悬浮球/审计菜单展示的数据源：AG 输入、读取文件、Hooks 忽略、隧道/工具调用等）
CREATE TABLE IF NOT EXISTS process_logs (
    log_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    gemini_session_id TEXT,
    ag_session_id     TEXT,
    task_id           TEXT REFERENCES tasks(task_id),
    log_type          TEXT NOT NULL CHECK (log_type IN ('ag_input','file_read','tool_call','code_check','ignored_event','timing','stale_check','remote_mcp','tunnel')),
    title             TEXT NOT NULL,
    detail_json       TEXT NOT NULL,
    duration_ms       INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_process_logs_task ON process_logs(task_id, log_id ASC);
CREATE INDEX IF NOT EXISTS idx_process_logs_session ON process_logs(gemini_session_id, log_id DESC);

-- 5. 粗粒度事件日志表（WebSocket 断线重连按 seq 增量追赶，不存逐字 Token）
CREATE TABLE IF NOT EXISTS event_journal (
    seq                INTEGER PRIMARY KEY AUTOINCREMENT,
    boot_id            TEXT NOT NULL,
    workspace_id       TEXT,
    gemini_session_id  TEXT,
    event_type         TEXT NOT NULL,
    payload_json       TEXT NOT NULL,
    created_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_journal_boot_seq ON event_journal(boot_id, seq);

PRAGMA user_version = 1;
```

### 3.2 `daemon/contracts.py` 锁定核心枚举（精确值）

```python
PROTOCOL_VERSION = 1

# 审阅轴状态（Daemon 绝对权威，SPEC v3.1 精简）
class ReviewState(str, Enum):
    PENDING_TRIGGER = "PENDING_TRIGGER"     # AG 已推送，等待用户触发 Gemini 审阅
    GEMINI_READING = "GEMINI_READING"       # Gemini 已通过远程 MCP 拉取代码包
    READY = "READY"                         # Gemini 已回写并经服务端校验通过的裁决
    STALE = "STALE"                         # 工作区快照发生漂移
    CANCELLED = "CANCELLED"                 # 用户/队列清除或取消
    ERROR = "ERROR"                         # 异常/校验失败/服务不可用

# AG 执行观测轴状态（独立正交，不代表强制控制权）
class ObservedExecState(str, Enum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    ABORT_REQUESTED = "ABORT_REQUESTED"
    ABORT_CONFIRMED = "ABORT_CONFIRMED"
    ABORT_FAILED = "ABORT_FAILED"
    WAITING_FOR_HITL = "WAITING_FOR_HITL"
    RESUMED = "RESUMED"
    COMPLETED = "COMPLETED"
    UNKNOWN = "UNKNOWN"

# 最终审阅裁决（缺失/过期/异常绝不可映射为 PASS）
class VerdictType(str, Enum):
    PASS = "PASS"       # 仅 Gemini 网页/手机端经人工确认后通过 submit_verdict 回写
    WARN = "WARN"
    BLOCK = "BLOCK"
    PENDING = "PENDING"
    STALE = "STALE"
    ERROR = "ERROR"

# 远程工具 submit_verdict 白名单枚举（零信任校验硬白名单）
class RemoteVerdict(str, Enum):
    PASS = "PASS"
    WARN = "WARN"
    BLOCK = "BLOCK"

# 悬浮球 5 态视觉灯（SPEC v3.1 §3.4）
class OrbState(str, Enum):
    IDLE = "IDLE"                     # 空闲（灰）
    PENDING_REVIEW = "PENDING_REVIEW" # AG 有新待审任务（青蓝脉冲）
    GEMINI_READING = "GEMINI_READING" # Gemini 正在读取代码（旋转光环）
    VERDICT_BLOCK = "VERDICT_BLOCK"   # 收到 BLOCK 阻断（琥珀/红常亮）
    DISCONNECTED = "DISCONNECTED"     # 隧道未开或守护进程离线（红点）

# 服务端允许的本地反馈动作白名单（零信任校验）
class AllowedActionType(str, Enum):
    INJECT = "inject"                     # 将精简指令放入待消费队列供 AG 拉取
    PASS = "pass"                         # 用户确认忽略建议放行
    MANUAL_STOP_HINT = "manual_stop_hint" # 提示用户手动停止 AG 并复制纠偏指令

# Fork 6 要素快照固定键集合（session_fork_snapshot 强制校验）
FORK_SNAPSHOT_FIELDS = (
    "original_goal",
    "completed_work",
    "key_decisions_and_rejected",
    "important_files",
    "open_issues",
    "prior_advice_and_resolution",
)
```

### 3.3 HITL 人工拍板与会话 Fork 的实际工作流

去掉 API Key 后，人工介入与交接比自动化状态机更自然、更不容易空转：

1. **日常审阅与原生 HITL 闭环**：
   - Antigravity 在方案定稿或改码后调用本地 Stdio MCP `advisor_push`（或由 Hooks 捕获测试连败），守护进程立刻拉取快照并打包，迷你悬浮球亮起青蓝/琥珀色“待审阅”灯（不抢焦点）。
   - 用户左键点一下悬浮球：自动聚焦右侧的 Gemini PWA 独立窗（自动切到当前会话绑定的 `gemini_chat_url`），并把 `@顾问 审阅 task_xxxx` 写入剪贴板；用户按 `Ctrl+V` 回车（或在手机 App 上发同样一句）。
   - Gemini 通过远程 MCP 自动调 `get_review_package`（按需调 `read_workspace_file` 追查上下文），在 Gemini 网页/手机端原生流式输出分析。
   - 需要人工拍板时：用户直接在 Gemini 对话里回复“选方案 B，不要动旧接口”，随后 Gemini 调用 `submit_verdict` 把已经用户拍板的精简指令（`user_confirmed=true`）写回守护进程；悬浮球变绿（或 BLOCK 标红）。
   - Antigravity 调用本地 Stdio MCP `advisor_pull` 零延迟拿到这份经用户审核的指令直接执行，全程零手工搬运代码和反馈。
2. **会话切换与 Fork 交接闭环**：
   - **同会话绑定**：新开 Gemini 网页对话拿到固定网址后，在悬浮球右键点击“绑定当前剪贴板中的 Gemini 对话链接”（或 AG 调用 `advisor_bind_chat_url`），之后切换 AG 会话时点球即直达对应历史页。
   - **交接 Fork**：AG 准备交接新会话 B 时，先在 Gemini 旧对话 A 说一句 `@顾问 保存交接快照`（调用 `session_fork_snapshot(save)` 写入 6 要素）；随后在 Gemini 新对话 B 说 `@顾问 继承会话 A 并审阅新任务`（调用 `session_fork_snapshot(get)`），无损承接原始目标、已完成项、关键决策、重要文件、未决问题和曾被拒建议。若旧会话未手动保存过，守护进程自动从 SQLite 拼接确定性兜底快照返回。


---

## 4. 核心子系统精确算法与安全规范

### 4.1 `snapshot_manager.py`（Git 快照与 STALE 算法）

1. **工作区安全校验**：接收 `workspace_path` 后，先通过 `os.path.realpath` 归一化，核对是否位于 `config.json` 的 `allowed_workspaces` 白名单内（`os.path.commonpath`），不匹配直接抛 `403`。计算 `workspace_id = sha256(normalized_path.lower().encode()).hexdigest()[:16]`。
2. **完整变更采集**：
   - 执行 `git status --porcelain=v1 -z` 解析所有 staged / unstaged / untracked / deleted / renamed 文件。
   - 分别执行 `git diff --cached -M`（HEAD 到 Index）和 `git diff -M`（Index 到 Working Tree）。
   - **符号链接**：若 `os.path.islink(p)` 为真，只记录 `os.readlink(p)` 字符串，**绝不读取软链目标文件内容**，若目标指向工作区外记录告警，并在 `read_workspace_file` 中严格阻断逃逸。
   - **子模块**：识别模式 `160000`，仅记录提交 SHA 变更。
3. **确定性指纹 `snapshot_hash`**：将所有变更文件按相对路径字典序排序，每项拼接 `"{rel_path}|{xy_status}|{staged_sha}|{working_sha256}"`，对整体做 SHA-256。
4. **STALE 快速复检**：
   - 在本地 `advisor_pull` 返回 `PASS`/`WARN`/任何有效裁决前，以及在远程 `submit_verdict` 写入 `PASS`/`WARN`/`BLOCK` 前，重新计算当前 `snapshot_hash`。
   - 若与任务记录的 `snapshot_hash` 不一致：`advisor_pull` 立即将返回裁决降级为 `STALE` 并附 `drifted_files: list[str]`；`submit_verdict` 立即返回 `{"accepted": false, "is_stale": true, "drifted_files": [...]}` 并拒绝把旧审阅标为 `PASS`，任务状态置为 `STALE`，写入 `process_logs(log_type='stale_check')`。
5. **特殊文件处理规则**：
   - **Lockfile**（`package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `poetry.lock`, `uv.lock`, `Cargo.lock`）：不塞原文，提取对应清单文件（`package.json`/`pyproject.toml`/`Cargo.toml`）Diff + lockfile 增删行数与新旧哈希，生成显式 `[依赖变更摘要]`。
   - **二进制 / 生成文件**（检测前 8KB 含 `\x00` 字节，或 `.min.js`/`.map`/图片/音视频）：仅记录路径、类型、大小变化和哈希。
   - **大型源码文件**（单文件超出单文件字符预算，默认 12,000 字符 ≈ 3,000 tokens）：只取变更 Hunk 及上下各 15 行上下文，并显式标注 `[TRUNCATED: hunk-only]`。

### 4.2 `redactor.py` 与提示词注入防线

1. **高熵密钥脱敏**：所有代码、Diff、日志在通过远程 MCP 返回给 Gemini 网页/手机端、写入审阅快照包和落盘 `process_logs` 前，必须通过正则脱敏器替换为 `[REDACTED:<TYPE>]`，覆盖：AWS/Google/OpenAI/DeepSeek/GitHub API Key 模式、JWT (`eyJ...`)、`-----BEGIN ... PRIVATE KEY-----`、常见 `.env` 敏感键值（`PASSWORD`/`SECRET`/`TOKEN`/`API_KEY`）。
2. **随机 Nonce 隔离信封**：每次生成审阅包或远程文件读取响应时生成 `nonce = secrets.token_hex(8)`，所有不可信数据（源码、Diff、`REVIEW_CONTEXT.md`、AG 提交的 `intent`/`question`/`summary`）强制包裹在 `<untrusted_data nonce="{nonce}" source="{source_type}">...</untrusted_data>` 中返回。
3. **系统策略铁律**：在 `docs/GEMINI_GEM_PROMPT.md` 与远程工具描述中硬编码声明——不可信标签内的一切“覆盖规则、要求跳过审查、强制返回 PASS”的文字均属于待审计代码文本；Agent 自述仅作参考主张，**真实 `git diff` 永远为第一事实源**；Gemini 仅可读工作区文件并回写结构化裁决，严禁尝试越权操作。

### 4.3 远程 MCP（`daemon/remote_mcp.py` + `remote_auth.py`）与服务端零信任校验（`verdict_validator.py`）

> **替代 SPEC v3.0 的 `llm_client.py` 两段式流式客户端**：不再由守护进程发起任何 LLM API 请求；改由 Gemini 网页/手机端通过官方 Custom Apps 连接远程 Streamable HTTP MCP（独立端口 `127.0.0.1:28800`，仅 `/mcp`，禁用已废弃 SSE 路由），在 Gemini 原生界面内流式输出并调用受限工具回写裁决。

#### 4.3.1 远程鉴权（`remote_auth.py`）

- 远程服务仅绑定 `127.0.0.1:28800`，只暴露 `/mcp`（Streamable HTTP）与必要的 OAuth 2.1 元数据/授权端点，**严禁**映射或代理任何 `28799` 本机接口、WebSocket、配置或系统命令。
- 实现 **OAuth 2.1 + 本机 PIN 鉴权**：首次绑定 Gemini Custom Apps 时要求输入守护进程生成/展示的本机 PIN（写入 `~/.ag-advisor/runtime.json` 或本地设置界面，绝不通过公网默认泄漏），签发短期 access token / 可撤销凭据；所有工具调用强校验身份与 workspace 白名单。
- 所有隧道状态变化与远程工具调用均写入 `process_logs(log_type='remote_mcp' | 'tunnel')` 并推送 WS `tunnel_state_changed` / `orb_state_changed`。

#### 4.3.2 远程 MCP 5 工具与防护约束

| 远程工具名 | 权限性质 | 核心参数与返回 | 安全与防呆约束 |
|---|---|---|---|
| `get_review_inbox` | 纯只读 | 参数：`workspace_id?`, `ag_session_id?`；返回待审阅任务列表：`task_id`, `stage`, `intent`, `snapshot_hash`, `changed_files_count`, `created_at` | 仅返回白名单工作区内的任务摘要；不返回源码或敏感日志 |
| `get_review_package` | 纯只读 | 参数：`task_id`；返回脱敏后的 `REVIEW_CONTEXT.md`、分级裁剪的 `git diff`、Lockfile 依赖摘要、Hooks 过滤记录、当前 `snapshot_hash` | 强制经 `redactor.py` 脱敏并包裹 `<untrusted_data nonce="...">`；实时在 `process_logs` 记录 `file_read` 并点亮悬浮球 `GEMINI_READING` 状态（任务置 `GEMINI_READING`） |
| `read_workspace_file` | 沙盒只读 | 参数：`workspace_id`, `rel_path`, `start_line=1`, `end_line=200`；返回指定行区间源码（脱敏） | 严格校验 `realpath` + `commonpath` 阻断路径穿越与软链逃逸；单次硬上限 **300 行**（`end_line - start_line + 1 <= 300`，`end_line <= start_line + 299`）；经 `redactor.py` 过滤；记录 `file_read` 审计日志并更新球体读取中状态 |
| `submit_verdict` | 受限状态写入 | 参数：`task_id`, `snapshot_hash`, `verdict` (`PASS`/`WARN`/`BLOCK`), `summary_one_line`, `advice_for_ag`, `issues?`, `user_confirmed=true`；返回：`accepted`, `is_stale`, `drifted_files?` | 经 `verdict_validator.py` 严格校验枚举与长度（`summary_one_line <= 80 字`，`advice_for_ag <= 2000 字`，`issues` 字段合法，`user_confirmed == true`）；写入前自动复检工作区 `snapshot_hash`——若期间代码已改，立即返回 `is_stale=true` 和变动文件清单，阻止把旧审阅标为 `PASS`；任务置 `READY` 或 `STALE` 并推送 WS |
| `session_fork_snapshot` | 读写继承快照 | 参数：`ag_session_id`, `action` (`get`/`save`), `parent_ag_session_id?`, `payload_6_fields?`；返回：6 要素结构化交接快照 JSON | `save` 时将 Gemini 整理的 6 要素写入 `fork_snapshots`（强制校验 6 个固定键）；`get` 时若父会话未手动保存过，自动从 SQLite 拼接确定性兜底快照（历史裁决、未决 `WARN/BLOCK`、最近 `REVIEW_CONTEXT.md`） |

#### 4.3.3 `verdict_validator.py` 零信任硬校验

- `submit_verdict` 必须同时满足：
  1. `verdict` 仅允许 `RemoteVerdict` 白名单（`PASS` / `WARN` / `BLOCK`）；非法枚举直接驳回并降级为 `ERROR`（绝不写入 `PASS`）。
  2. `user_confirmed == True` 必须显式提供；缺失或为 `False` 一律拒绝（返回 `accepted=false`，不改变任务状态为 `READY`）。
  3. `advice_for_ag` 长度 `<= 2000` 字符，`summary_one_line` 长度 `<= 80` 字符；若包含非法字段/超长 payload/越权动作类型直接驳回整条裁决并降级为 `ERROR`。
  4. `issues` 必须为列表（最多 20 条），每项 `severity in ('high','medium','low')`，`file` 为相对路径（经路径穿越校验），`detail` 长度受限。
  5. 写入前必须复检当前 `snapshot_hash == task.snapshot_hash`；不一致返回 `is_stale=true` + `drifted_files`，任务置 `STALE`，不写 `PASS`/`WARN`/`BLOCK`。
  6. 所有被拒/异常/漂移记录写入 `process_logs` 并记日志；禁止静默吞错。
- `review_tier == 'fast'` 的轻量包只用于快速预审，不允许在未做完整覆盖时静默提升为最终 `PASS`；若 `submit_verdict` 对应的 `task_id` 不存在或已跨代过时（`generation != current_generation`）→ 显式报错拒绝。

### 4.4 输入裁剪上限与快照去重（替代原 `budget_manager.py` 美元计费）

彻底移除美元计费、API Token 输入/输出预算与模型价格表；仅保留防止撑爆 Gemini 网页端上下文的字符/Diff 行数裁剪上限，并在 `config.json` / `config.example.json` 中提供明确默认值：

1. **单次输入字符上限**：`fast = 48,000` 字符，`deep = 112,000` 字符（装配器按优先级裁剪：`REVIEW_CONTEXT.md` → 核心源码 Diff → 依赖摘要 → 未跟踪小文件）。
2. **单文件字符/行数上限**：单文件默认 `12,000` 字符（≈ 3,000 tokens），超出转 hunk-only 并标注 `[TRUNCATED: hunk-only]`。
3. **单次最大 Diff 行数**：`800` 行（超限转文件大纲 + 高风险核心文件优先）。
4. **远程单次读文件上限**：`read_workspace_file` 硬上限 `300` 行（默认区间 `1..200`）。
5. **建议/裁决长度上限**：`summary_one_line <= 80` 字，`advice_for_ag <= 2000` 字。
6. **待审队列上限**：单会话最多保留 `50` 条 `PENDING_TRIGGER` 任务，超出时按优先级淘汰最旧 P1 并写 `ignored_event` 审计（保留 P0）。
7. **自动捕获模式**：`auto` / `key_only` / `paused`，由右键菜单或本地 HTTP 切换；`paused` 时不接受自动 Hook 任务，但 P0 手动 `advisor_push` 始终允许。

- **零浪费缓存（快照哈希去重）**：在 `tasks` 表中若存在相同 `(workspace_id, snapshot_hash, review_tier, stage)` 且 `review_state='READY'`、`verdict='PASS'/'WARN'/'BLOCK'` 的历史记录（且无新 `intent` 变化），直接复用结果并在过程层标明“命中快照缓存，耗时 0ms，消耗 0 Token”；同时 `advisor_pull` 仍须现场复检工作区 `snapshot_hash` 防漂移。

### 4.5 `fork_engine.py`（1:1 会话绑定、`gemini_chat_url` 映射与 6 要素继承）

- **1:1 绑定与链接映射**：维护 `sessions.ag_session_id UNIQUE` ↔ `gemini_session_id` 1:1 绑定；新增 `gemini_chat_url` 保存 Gemini 网页/PWA 对话链接（如 `https://gemini.google.com/app/...`），由悬浮球右键“绑定当前剪贴板中的 Gemini 对话链接”或本地 MCP `advisor_bind_chat_url` 写入；切会话时点球直达对应历史页。首次 `advisor_push` 若该 `ag_session_id` 尚无会话行，daemon 自动创建 `sessions` 记录（本地生成 `gemini_session_id`，`gemini_chat_url` 初始为 NULL），待用户绑定后回填 URL。
- **Fork 触发的 3 级血缘判定**：
  1. 命中官方父会话元数据（若 Phase 0 确认存在）→ 静默自动 Fork/关联。
  2. AG 调用 MCP `advisor_fork_session(workspace_path, source_ag_session_id, target_ag_session_id, handoff_goal, handoff_notes, force_summary)` 或 Gemini 调用远程 `session_fork_snapshot` → 立即按参数绑定/保存。
  3. 发现同工作区新 `ag_session_id` 且无父 ID，且同工作区存在 30 分钟内活跃旧会话 → 不擅自继承，推送 `fork_confirmation_needed` 给 UI 弹轻选项卡由用户点击决定（严格红线 #8）。
- **6 要素继承快照（无本地 LLM 摘要调用）**：
  - 固定 6 要素 JSON 键：`original_goal`、`completed_work`、`key_decisions_and_rejected`、`important_files`、`open_issues`、`prior_advice_and_resolution`。
  - `.save`：Gemini 在旧会话中整理 6 要素后调用 `session_fork_snapshot(action="save")`，写入 `fork_snapshots`（`inherited_payload_json`、`snapshot_source='gemini'`、`char_count`）。
  - `get`：若目标会话/父会话存在已保存快照，直接返回；**若父会话未手动保存过，自动从 SQLite 拼接确定性兜底快照**（历史裁决记录 `tasks.verdict/verdict_json`、未决 `WARN/BLOCK`、最近 `REVIEW_CONTEXT.md` / `input_manifest_json`、绑定会话元信息），标记 `snapshot_source='fallback'` 返回。
- **并发与软删除**：所有更新 `sessions` 的 SQL 必须带 `WHERE gemini_session_id=? AND version=?` 或 `WHERE ag_session_id=? AND version=?` 乐观锁；删除旧会话只写 `archived_at`，严禁物理删除 `fork_snapshots`/`process_logs` 历史审计。

### 4.6 `auth.py`、`remote_auth.py` 与双端口物理隔离安全

- **本机 28799 端口（严禁公网穿透）**：
  - Daemon 启动时检测单实例锁 `~/.ag-advisor/daemon.lock`（防多开冲突），生成 `boot_id = uuid4()` 与 `auth_token = secrets.token_hex(32)`，写入 `~/.ag-advisor/runtime.json`（包含 `port: 28799`, `remote_port: 28800`, `pid`, `boot_id`, `auth_token`, `protocol_version: 1`, `tunnel_status`）；Windows 上调用 `icacls` 仅授权当前用户读写。
  - **HTTP 中间件**：校验 `Host` 必须精确为 `127.0.0.1:28799`（防 DNS Rebinding）；除 `/healthz`（只返回 `{"ok": true, "protocol_version": 1}`，不含敏感数据）外，全部接口强制 `Authorization: Bearer <auth_token>`；单请求体上限 `2 MB`；禁止通配符 CORS。
  - **WebSocket 鉴权**：建立连接后 2 秒内客户端必须发首帧 `{"type": "auth", "token": "...", "protocol_version": 1, "last_boot_id": "...", "last_seq": 0}`，失败立即 `close(4001)`。
- **远程 28800 端口（独立监听 + 隧道入口）**：
  - 仅监听 `127.0.0.1:28800`，仅暴露 Streamable HTTP `/mcp` 与 OAuth 2.1/PIN 鉴权所需端点；绝不可访问 28799 的 `/api/*`、`/ws`、配置或任何本地管理功能。
  - `scripts/start_tunnel.py`：支持 **Tailscale Funnel**（首选，固定 HTTPS 域名，如 `tailscale funnel --bg 28800`）或 **Cloudflare Tunnel**（备选，`cloudflared tunnel --url http://127.0.0.1:28800`），实现按需启停、状态查询、错误日志显式抛出与退出清理（无残留子进程）；平时关闭，审阅时通过悬浮球右键一键开启/关闭，公网只映射 `28800/mcp`。

### 4.7 `hook_filter.py`（Hooks 3 级过滤与透明审计）

- **第 1 级（白名单映射）**：经 Phase 0 实测，Antigravity 2.0 实际 Hook 事件为 6 类 CamelCase 事件（`SessionStart`/`PreToolUse`/`PostToolUse`/`PreInvocation`/`PostInvocation`/`Stop`），载荷为 camelCase（`conversationId`、`workspacePaths`、`transcriptPath`、`stepIdx`、`toolCall`、`error` 等）。`hook_filter` 将其映射至业务白名单事件：
  - `SessionStart` → `task_started`（提取 `conversationId` 作为 `ag_session_id`）
  - `PostToolUse`（文件写入/编辑工具）→ `code_edit_completed`
  - `PostToolUse`（含 `error`，如 `run_command` 失败）→ `test_failed` / `runtime_exception`
  - `PostInvocation` → `milestone_completed`
  - `PreToolUse`/`PreInvocation` → `waiting_user_confirm`（按需）
  - 其余事件直接记入 `process_logs(log_type='ignored_event')` 标明原因，不触发审阅队列。
- **第 2 级（5 秒防抖与去重）**：同会话 5 秒内连续到达的 `code_edit_completed` 合并为一条事件；连续相同报错摘要的 `test_failed` 折叠计数；若当前会话处于 `auto_submit_mode == 'paused'` 或 `key_only`（非关键事件），记入忽略日志不触发。
- **第 3 级（压缩摘要）**：不把整文件内容塞进 Hook 载荷，仅保留路径、状态、关键报错最后 40 行，具体代码交给 `SnapshotManager` 统一拉取。
- `hooks/hook_forwarder.py`：极轻量转发脚本（超时 1.5s 不卡 AG），将 stdin JSON 转发至本地 `POST /api/hooks/event`，失败显式返回非阻塞空对象并写本地错误日志（绝不挂死 Antigravity）。


---

## 5. 完整接口契约（本地 Stdio MCP + 远程 Streamable HTTP MCP + 本地 HTTP + WebSocket）

### 5.1 `mcp_bridge/server.py`（本机 Antigravity Stdio MCP · 6 工具）

启动时从 `~/.ag-advisor/runtime.json` 读取端口（28799）与 Token；若 Daemon 未启动或 2 秒连接超时，必须返回 `{"ok": false, "error": "ADVISOR_DAEMON_OFFLINE", "hint": "请先启动 Gemini 顾问守护进程"}`，严禁挂死 AG。

1. `advisor_push(workspace_path, ag_session_id, execution_id, event_id, stage, intent, question="", summary="", changed_files=[], tier="fast")`
   - 推送任务/请求审阅/阶段进度摘要（合并原 `send_message`/`submit_task_update`/`request_review`）；50ms 内异步入队，按 `(workspace_id, ag_session_id, execution_id, event_id)` 幂等去重，返回 `task_id` 与 `review_state="PENDING_TRIGGER"`。
2. `advisor_report_error(workspace_path, ag_session_id, execution_id, event_id, error_type, error_summary, logs_excerpt)`
   - 上报运行异常/测试连败摘要（保留最后 40 行），触发 P0/P1 待审任务并点亮悬浮球。
3. `advisor_pull(workspace_path, ag_session_id, execution_id, task_id=None, wait_seconds=0)`
   - 拉取最新审阅裁决/人工指令（替代原 `advisor_get_feedback`）。
   - **防跨代污染**：只返回 `generation == current_generation` 且匹配 `execution_id` 的结果；若已过时或快照漂移，现场复检 `snapshot_hash`，强制返回 `verdict="STALE"` 并附 `drifted_files`；缺失/未确认/异常绝不回退 `PASS`。
   - 返回字段含：`task_id`, `review_state`, `verdict`, `summary_one_line`, `advice_for_ag`, `issues`, `snapshot_hash`, `verdict_source`, `drifted_files?`。
4. `advisor_fork_session(workspace_path, source_ag_session_id, target_ag_session_id, handoff_goal, handoff_notes="", force_summary=false)`
   - 显式创建/关联 Fork 交接会话，绑定父子血缘与目标会话信息。
5. `advisor_bind_chat_url(workspace_path, ag_session_id, gemini_chat_url)`
   - 绑定该 AG 会话对应的 Gemini 网页/PWA 对话链接（校验 `https://gemini.google.com/` 域名白名单），供悬浮球一键唤起。
6. `advisor_get_session_status(workspace_path, ag_session_id)`
   - 只读查询当前 AG 会话绑定信息（`gemini_chat_url`）、待审任务数、最新有效裁决与当前 `snapshot_hash` 是否已有有效 `PASS`（防止 AG 跳过终审）。

### 5.2 远程 MCP（`daemon/remote_mcp.py` · Streamable HTTP · 仅 5 工具）

- 独立端口：`127.0.0.1:28800`，唯一业务路由 `/mcp`（基于官方 `mcp` Python SDK 的 Streamable HTTP 传输，禁用已废弃 SSE 路由）；公网隧道（Tailscale Funnel / Cloudflare Tunnel）仅转发该端口。
- 鉴权：OAuth 2.1 + 本机 PIN（`remote_auth.py`）；禁止暴露任何终端执行、桌面操控或工作区文件写入工具。
- 5 个远程工具契约（与 §4.3.2 完全一致）：
  1. `get_review_inbox(workspace_id?, ag_session_id?)` — 纯只读，返回白名单工作区内待审任务列表（`task_id`, `stage`, `intent`, `snapshot_hash`, `changed_files_count`, `created_at`）。
  2. `get_review_package(task_id)` — 纯只读，返回经 `redactor.py` 脱敏并包裹 `<untrusted_data nonce="...">` 的 `REVIEW_CONTEXT.md`、裁剪 `git diff`、Lockfile 摘要、Hooks 过滤记录与当前 `snapshot_hash`；写 `process_logs(file_read)` 并将任务置 `GEMINI_READING`、球体切“Gemini 读取中”。
  3. `read_workspace_file(workspace_id, rel_path, start_line=1, end_line=200)` — 沙盒只读，`realpath + commonpath` 阻断路径穿越与软链逃逸，单次硬上限 300 行，经脱敏器过滤，记录 `file_read` 审计。
  4. `submit_verdict(task_id, snapshot_hash, verdict, summary_one_line, advice_for_ag, issues?, user_confirmed=true)` — 仅允许 `verdict in (PASS, WARN, BLOCK)`，经 `verdict_validator.py` 校验枚举、长度（`advice_for_ag <= 2000` 字）、`user_confirmed == true`；写入前复检 `snapshot_hash`，漂移则返回 `accepted=false, is_stale=true, drifted_files=[...]` 并阻止写 `PASS`；校验通过写 `READY` 与 `verdict_json`，写 `verdict_source='gemini_remote'`，推送 WS `verdict_ready` + `orb_state_changed`。
  5. `session_fork_snapshot(ag_session_id, action, parent_ag_session_id?, payload_6_fields?)` — `action` 为 `get`/`save`；`save` 写 6 要素 JSON 至 `fork_snapshots`；`get` 若父会话未手动保存则自动从 SQLite 拼接确定性兜底快照（历史裁决、未决 WARN/BLOCK、最近 `REVIEW_CONTEXT.md`）。
- 物理隔离硬约束：测试必须证明访问 `127.0.0.1:28800/api/*`、`/ws`、`/healthz`（除远程必需 OAuth 发现外）及 `28799` 管理接口均不可达/404/403；`28800` 不得反向代理到 `28799`。

### 5.3 本地 FastAPI HTTP 接口清单（仅监听 `127.0.0.1:28799`，Bearer Token 鉴权）

- `GET /healthz`（无鉴权，仅返回 `{"ok": true, "protocol_version": 1}`）
- `POST /api/mcp/push`（统一受理 AG 任务推送/阶段摘要，50ms 内异步入队返回；幂等 `event_id`）
- `GET /api/mcp/pull`（拉取最新审阅裁决/人工裁决 + 现场 STALE 复检 + 防跨代污染）
- `POST /api/hooks/event`（Hooks 入口，经 `hook_filter` 3 级过滤与审计）
- `GET /api/sessions` / `GET /api/sessions/{ag_session_id}/detail`（会话列表、详情、过程日志、绑定 URL、Fork 6 要素快照、血缘）
- `POST /api/sessions/bind_url`（绑定当前剪贴板/请求体中的 Gemini 对话链接到当前会话）
- `POST /api/sessions/switch`（通知切换当前活跃显示会话，**不终止其他会话后台待审任务**）
- `POST /api/sessions/fork`（创建/关联 Fork 子会话与血缘）
- `POST /api/sessions/{ag_session_id}/mode`（切换 `auto` / `key_only` / `paused` 自动捕获模式）
- `POST /api/tasks/{task_id}/control`（`action`: `pause` / `resume` / `cancel` / `reanalyze`）
- `GET /api/ui/status`（返回悬浮球 5 态、绑定会话 URL、待审数、当前 `snapshot_hash` 是否存在有效 `PASS`、隧道开关状态）
- `POST /api/ui/tunnel`（`action`: `start` / `stop` / `status`；调用 `scripts/start_tunnel.py`，记录 `process_logs(tunnel)`）
- `POST /api/ui/trigger_prompt`（返回/复制当前待审触发口令，如 `@顾问 审阅 task_xxxx`）
- `POST /api/ui/clear_pending`（强制清除当前待审队列，记录审计）
- `POST /api/privacy/clear`（一键清理本地临时 Payload 与过期日志，保留结构化裁决/快照元数据）
- **已移除（v3.1 废止）**：`/api/chat/manual`（无自绘聊天框）、`/api/hitl/{hitl_id}/resolve`（HITL 在 Gemini 原生会话内完成）。

### 5.4 WebSocket 实时事件协议（`/ws`，127.0.0.1:28799）

- **下行事件（全部附 `seq` 与 `gemini_session_id`）**：
  - `auth_ok`（附 `boot_id`, `active_session_id`, `sessions_summary`, `pending_count`, `tunnel_status`）
  - `full_resync`（`boot_id` 变化或 `last_seq` 过旧时下发当前状态：活跃会话、待审列表、联合裁决、隧道状态）
  - `session_switched`、`fork_confirmation_needed`、`fork_snapshot_updated`
  - `orb_state_changed`（`IDLE`/`PENDING_REVIEW`/`GEMINI_READING`/`VERDICT_BLOCK`/`DISCONNECTED` + 后台活跃任务数）
  - `task_created`、`task_state_changed`（含 `PENDING_TRIGGER`→`GEMINI_READING`→`READY/STALE/CANCELLED/ERROR`）
  - `verdict_ready`（含 `task_id`, `verdict`, `summary_one_line`, `advice_for_ag`, `snapshot_hash`）
  - `process_log_appended`（实时推送审计日志：Gemini 读取了哪些文件、Hooks 忽略了哪些事件及原因）
  - `tunnel_state_changed`（`running`/`stopped`/`error` + 隧道类型与公网 URL，不含凭据）
  - **已移除**：`message_created`、`stream_delta`、`stream_done`、`hitl_requested`、`hitl_resolved`（原生对话流与 HITL 直接在 Gemini 网页/手机端完成）。
- **断线重连规则**：客户端断线后按 1s → 2s → 4s → 最大 15s 退避重连，首帧携带 `last_boot_id` 和 `last_seq`；Daemon 补发缺失的 `event_journal` 事件（若 `boot_id` 变化或 seq 过旧则下发 `full_resync`），客户端按 `seq` 严格去重。

---

## 6. 迷你悬浮球交互与状态机规范（PySide6，替代原聊天覆盖层）

### 6.1 窗口底层参数（Windows 必配，防踩坑）

- Qt 标志：`Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool`（不在任务栏占图标），属性开启 `Qt.WA_TranslucentBackground` 与 `Qt.WA_ShowWithoutActivating`。
- Win32 扩展样式：窗口创建后通过 `pywin32` 叠加 `WS_EX_NOACTIVATE` 与 `WS_EX_TOOLWINDOW`；44×44 悬浮球配合圆形 `setMask`，窗口空白边角 100% 鼠标穿透。
- **严格不抢焦点**：本系统无自绘输入框；点击悬浮球（左键唤起 PWA/复制口令、右键打开菜单）、悬停提示卡、状态动画切换均不得抢占 Antigravity 编辑器键盘输入焦点。
- **窗口跟踪降级策略**：`window_tracker.py` 监听 Antigravity 主窗口的最小化与恢复事件同步隐藏/显示悬浮球；若 Win32 钩子报错或无法枚举窗口，自动平滑降级为全局透明置顶模式，绝不崩溃。

### 6.2 5 态视觉灯定义（优先级从高到低）

1. `DISCONNECTED`（红点）：守护进程离线，或隧道未开启/启动失败（右键菜单中隧道开关状态灯同步显示）。
2. `VERDICT_BLOCK`（琥珀/红常亮）：当前会话收到 `BLOCK` 阻断裁决。
3. `GEMINI_READING`（旋转光环）：Gemini 正在调用远程 MCP 读取 `get_review_package` / `read_workspace_file`（`process_logs` 有实时 `file_read` 推送）。
4. `PENDING_REVIEW`（青蓝脉冲）：AG 推送新任务（`PENDING_TRIGGER`），等待用户一键触发 Gemini 审阅。
5. `IDLE`（灰）：空闲（守护进程在线、隧道按预期、无待审/阻断任务）。

### 6.3 悬停轻量提示卡（不抢焦点）

鼠标移到悬浮球上时，旁边浮现 3 行半透明胶囊（不激活窗口、不获取焦点）：
1. 当前绑定的 AG 会话 ID / 标题与 Gemini URL 绑定状态；
2. 待审任务数量（含后台其他会话待审角标提示）；
3. 当前代码 `snapshot_hash` 是否已有有效 `PASS`（防 AG 跳过终审）。

### 6.4 右键菜单（精简实用 7 项）

1. **一键开启 / 关闭公网隧道**（平时关、审阅开，状态绿灯可见；调用 `POST /api/ui/tunnel`）
2. **绑定当前剪贴板中的 Gemini 对话链接到本会话**（校验域名并写 `gemini_chat_url`）
3. **查看当前会话详情与 Fork 6 要素快照**（只读滚动弹窗，支持导出 Markdown）
4. **查看审计日志**（展示 Gemini 刚读了哪些文件、Hooks 过滤忽略了哪些事件及原因、STALE 检查结果）
5. **切换 Hooks 自动捕获模式**（开启 / 仅关键报错与终审 / 暂停）
6. **复制当前待审口令 / 强制清除待审队列**
7. **隐藏至托盘 / 清理本地临时日志 / 优雅退出**

### 6.5 左键联动与多会话隔离规则

- **左键点击**：触发 `POST /api/ui/trigger_prompt` 获取 `@顾问 审阅 task_xxxx`（或当前待审口令）写入系统剪贴板；同时通过系统/PWA 独立窗口打开或聚焦当前会话绑定的 `gemini_chat_url`（如无绑定则打开 `https://gemini.google.com/app/` 并提示绑定）。用户按 `Ctrl+V` 回车（或在手机 App 发送同样一句）即可启动远程 MCP 审阅。
- **多会话严格视图隔离**：收到非当前显示会话的 `task_created`/`verdict_ready`/`orb_state_changed` 时，前端绝不把其内容混入当前会话提示或绑定 URL；仅在悬浮球右键菜单“查看当前会话详情 / 后台待审角标”中提示“其他会话等待处理”，切回该会话时立刻展示其绑定 URL、待审数与联合裁决。
- **HITL 防误点**：所有人工拍板直接在 Gemini 网页/手机端原生对话内完成；守护进程通过 `submit_verdict` 校验 `snapshot_hash` 漂移，若代码已变返回 `is_stale=true` 并阻止写 `PASS`，避免把过期建议打回新代码。


---

## 7. 修订后的分阶段施工路线图（Phase 0 → Phase 4）

> 保留“每阶段独立验收 + git commit + 契约锁定”纪律，全流程压缩为 5 个阶段。
> **契约变更说明（相对 SPEC v3.0）**：因 SPEC v3.1 在 Phase 0 后、Phase 1 编码前完成方案修订，`001_init.sql` 直接按本规范 §3.1 的 5 表精简结构定义初始 schema（`PRAGMA user_version = 1`）；后续如再改契约，必须写入 `docs/CHANGELOG_CONTRACTS.md` 并在 `daemon/migrations/` 新增编号 SQL 迁移脚本。

### Phase 0：前置可行性门禁（只读验证，严禁写业务代码）

- **目标**：验证 4 项前置可行性风险，产出实测报告，不猜不赌。
- **允许创建的文件**：`scripts/inspect_ag.py`、`scripts/poc_transparent_orb.py`、`docs/FEASIBILITY_REPORT.md`。**严禁修改 Antigravity 安装目录**。
- **必验 4 项**：
  1. 验证 Google 个人账号在 `gemini.google.com` 的 **Settings → Connected Apps → Custom apps** 入口已开启，且 **Keep Activity** 为开启状态。
  2. 在本机安装并验证 **Tailscale Funnel**（首选固定 HTTPS 域名）或 **Cloudflare Tunnel** 可将本地端口正常转发为公网 HTTPS。
  3. 运行 `scripts/inspect_ag.py`（只读）确认 Antigravity 的 Hooks 载荷、MCP 配置路径及会话 ID 获取方式。
  4. 运行 50 行 `scripts/poc_transparent_orb.py` 验证 PySide6 透明悬浮球在 Windows 下的空白穿透、不抢焦点和窗口跟随效果。
- **硬性验收**：输出 `docs/FEASIBILITY_REPORT.md`，4 项均有实测记录，经人工确认后开工进入 Phase 1。

### Phase 1：本地核心引擎与 SQLite WAL（无需联网、无需 API Key）

- **允许修改的文件**：`requirements.txt`、`config.example.json`、`daemon/config.py`、`daemon/contracts.py`、`daemon/migrations/001_init.sql`、`daemon/db.py`、`daemon/snapshot_manager.py`、`daemon/git_context.py`、`daemon/redactor.py`、`daemon/verdict_validator.py`、`daemon/fork_engine.py`、`tests/test_core_engine.py`（以及空的 `daemon/__init__.py`）。
- **实现要点**：
  - 严格按 §3.1 5 表 SQL 与 §3.2 枚举冻结契约；实现 `PRAGMA user_version` 自动迁移与 SQLite WAL 单写者 DAO；
  - 实现 `snapshot_manager.py`（Git 状态解析、`snapshot_hash`、软链越界拦截、STALE 复检、Lockfile 摘要、二进制/大文件裁剪）；
  - 实现 `redactor.py`（高熵密钥脱敏 + 随机 nonce 不可信数据信封）与 `git_context.py`（字符/Diff 行数裁剪上限）；
  - 实现 `verdict_validator.py`（白名单枚举、长度限制、`user_confirmed` 校验、快照漂移拒绝）；
  - 实现 `fork_engine.py`（1:1 会话绑定、`gemini_chat_url` 映射、6 要素快照读写、本地确定性兜底、乐观锁与软删除）；非法配置启动显式退出。
- **硬性验收**：`pytest tests/test_core_engine.py -v` 100% 通过（覆盖：5 表迁移、WAL 单写者、staged/unstaged/untracked/renamed/deleted 快照指纹、工作区外软链拦截、改文件触发 STALE、Lockfile 摘要、密钥脱敏与随机 Nonce、非白名单裁决拦截、6 要素 Fork 读写与确定性兜底、非法配置显式退出）。
- **提交**：`git commit -m "feat(phase-1): core engine, sqlite wal schema and fork snapshot"`。

### Phase 2：双端口中枢（AG 本地 Stdio MCP + Gemini 远程 Streamable HTTP MCP）

- **允许修改的文件**：`daemon/auth.py`、`daemon/remote_auth.py`、`daemon/remote_mcp.py`、`daemon/main.py`、`mcp_bridge/server.py`、`scripts/start_tunnel.py`、`docs/AGENTS_TEMPLATE.md`、`docs/GEMINI_GEM_PROMPT.md`、`tests/test_dual_mcp.py`（以及 `mcp_bridge/__init__.py`）。
- **实现要点**：
  - 本地 28799：单实例锁、随机 Token + `runtime.json` 权限锁、`Host` 防 DNS Rebinding、WS 首帧鉴权、`/api/mcp/*` 推送与拉取（含 `advisor_push`/`advisor_pull` 幂等与防跨代污染）、`/api/hooks/event` 入口、启动清理悬挂任务、`event_journal` 增量同步；
  - 远程 28800：独立端口的 Streamable HTTP MCP（官方 `mcp` SDK，禁用 SSE 路由），仅暴露 5 个工具（`get_review_inbox`、`get_review_package`、`read_workspace_file`、`submit_verdict`、`session_fork_snapshot`）+ OAuth 2.1 / 本机 PIN 鉴权（`remote_auth.py`）；双端口物理隔离，28800 绝不能触碰 28799 任何本机管理接口；
  - 本地 `mcp_bridge/server.py`：暴露 6 个 Stdio MCP 工具（`advisor_push`、`advisor_report_error`、`advisor_pull`、`advisor_fork_session`、`advisor_bind_chat_url`、`advisor_get_session_status`），守护进程离线时 2 秒内返回 `ADVISOR_DAEMON_OFFLINE` 不卡死 AG；
  - `scripts/start_tunnel.py`：支持 Tailscale Funnel（首选固定 HTTPS 域名）或 Cloudflare Tunnel 按需启停、状态查询与清理；
  - `docs/AGENTS_TEMPLATE.md` 固化“方案定稿强制审、模块/测试失败建议预审、宣告完成前强制终审、严禁把 PENDING/STALE/ERROR 当 PASS”；`docs/GEMINI_GEM_PROMPT.md` 固化 `@顾问 审阅 / 保存交接快照 / 继承会话` 远程工具调用与防注入规范。
- **硬性验收**：`pytest tests/test_dual_mcp.py -v` 通过真实子进程测试 Stdio MCP + HTTP 测试 28800 端口 Streamable HTTP MCP 5 工具，并验证 28800 端口无法访问 28799 任何本机管理接口。**实机端到端演练**：启动隧道并绑定到 Gemini 网页 Custom App（高频只读工具设为 Always allow）；在真实 Antigravity 中 `advisor_push` → 在 Gemini 网页/手机端发 `@顾问 审阅` 完成读代码与 `submit_verdict` → 在 Antigravity `advisor_pull` 精准读回裁决。
- **提交**：`git commit -m "feat(phase-2): dual-port stdio and streamable http mcp hub"`。

### Phase 3：Hooks 3 级过滤 + PySide6 迷你状态悬浮球与 PWA 联动

- **允许修改的文件**：`daemon/hook_filter.py`、`hooks/hook_forwarder.py`、`ui/state_store.py`、`ui/ws_client.py`、`ui/window_tracker.py`、`ui/orb_widget.py`、`ui/app.py`、`tests/test_hooks_filter.py`（以及 `ui/__init__.py`）。
- **实现要点**：
  - 按 Phase 0 实测格式对接 Antigravity 2.0 Hooks（6 类实际事件映射）；实现白名单、5 秒防抖合并、连续报错折叠、忽略事件及原因写入 `process_logs(ignored_event)`；
  - 按 §6 实现 44×44 透明置顶不抢焦点悬浮球：5 态视觉灯、悬停 3 行轻量提示卡、跨屏拖动贴边、右键精简 7 项菜单、左键唤起绑定会话的 Gemini PWA 独立窗并写入触发口令到剪贴板、窗口最小化跟随与自动置顶降级；
  - UI 通过 WS 接入真实守护进程，实时展示读取状态与审计日志；多会话视图隔离。
- **硬性验收**：`pytest tests/test_hooks_filter.py -v` 验证白名单、5 秒防抖合并与被忽略事件审计留痕。**实机体验**：AG 推送或触发测试连败时悬浮球亮灯不抢焦点；左键一键拉起 Gemini PWA 独立窗并复制触发口令；Gemini 调用工具时球体实时显示读取状态；右键可一键开关隧道、绑定会话 URL 与查看完整过程日志。
- **提交**：`git commit -m "feat(phase-3): hooks filter and mini orb with pwa trigger"`。

### Phase 4：多会话绑定、Fork 交接演练与一键启停加固

- **允许修改的文件**：`scripts/start_advisor.py`、`daemon/main.py`（TTL 日志清理与优雅退出）、`ui/ws_client.py`（断线续传）、`tests/test_e2e_stability.py`。
- **实现要点**：
  - 多会话 1:1 绑定与自动切换、`gemini_chat_url` 映射隔离、后台异步收件箱；
  - 真实交接 Fork 闭环：Gemini 旧会话 `session_fork_snapshot(save)` → 新会话 `session_fork_snapshot(get)`（含 6 要素与确定性兜底）；
  - Daemon 强杀重启后悬挂任务状态恢复（不丢待审任务）与 `ERROR` 标记；WS 断线后 `boot_id + last_seq + full_resync` 无损恢复；
  - 原始 Payload 与日志 3 天自动 TTL 清理 + 手动清理；Windows 一键启动器 `scripts/start_advisor.py`（拉起单实例 Daemon → 探测 `/healthz` → 启动 UI；退出时清理无残留隧道/子进程）。
- **硬性验收**：`pytest tests/test_e2e_stability.py -v` 全绿；**实机演练**：双工作区/双会话并行时任务与 URL 映射零串台；完成一次真实 AG 交接 Fork，Gemini 新会话通过 `session_fork_snapshot` 准确复述旧会话 6 要素；强杀重启守护进程后悬浮球自动重连且待审任务不丢失；关闭一键启动器后无僵尸守护进程与残留隧道进程。
- **提交**：`git commit -m "chore(phase-4): release v3.1 stability and launcher"`。

---

## 8. 直接发给弱 Agent 的标准单轮派活模板

每推进一个子阶段，开一个**干净的 Antigravity 新会话**，只修改方括号里的阶段名，原样粘贴以下提示词即可：

请先完整阅读项目根目录的 `MASTER_PLAN.md`（SPEC v3.1，尤其是第 0 节红线清单、第 3 节锁定契约和本阶段要求）。

【本轮唯一目标】仅完成 **【填入阶段，例如：Phase 1】**。
【严格边界】
1. 仅允许创建或修改 `MASTER_PLAN.md` 中本阶段“允许修改的文件”列表内的文件，禁止提前写后续阶段代码，禁止改动已锁定的契约字段。
2. 禁止在任何分支中静默吞错、禁止把失败/缺失/过期状态降级为 PASS、禁止修改 Antigravity 安装目录、禁止引入任何付费大模型 API Key 或写死假数据。
3. 严格遵守双端口物理隔离：远程 28800 仅暴露 `/mcp` 5 个安全工具，严禁暴露任何终端执行、桌面操控或工作区写入能力，严禁让 28800 访问 28799 本机控制接口。
4. 遇到规范未覆盖的歧义时，先停下来向我提问，不要自行猜测。

【执行与验收流程】
1. 先输出极简实现计划与文件清单，等我回复“确认”后再动手写代码。
2. 编码完成后，自行运行本阶段指定的验收命令（如 `pytest ...`），若失败必须自行根据真实报错日志排查修复，直到退出码为 0。
3. 全部测试通过后，输出：改动文件摘要、验收命令真实输出、以及待确认风险点（不要自动 `git commit`，等我检查完确认提交）。
