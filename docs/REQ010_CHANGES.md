# REQ-010 Gemini 主导模式 — Gemini-Advisor 改动记录

本文件专门记录为 REQ-010（Gemini 主导模式 × Antigravity Subagent Hub 零信任指令桥）在 Gemini-Advisor 仓库中按用户授权所做的全部改动。仅限当前会话及当前会话已登记的 fork 生效，不影响其他会话。

## 约束与安全不变量
- BOSS 硬门禁；Solo 模式 fail-closed。点击进入/切换「Gemini 主导」时若 Solo 激活或 Hub 离线，拒绝并保持原模式（`HUB_UNAVAILABLE` 503）；Hub 离线退出记录 `exit_pending=true` 并立即在本地停发，待下次 Hub 唤醒/对账补发退出（按计划设计）。远程提案不探测 Hub 在线状态，但要求当前 workspace/session 存在活跃 `gemini_lead` scope，并受 Kill Switch 与伪造字段校验约束。
- 本地确认强制：远程 MCP / 网页 / 云端只能创建 `PENDING_LOCAL_CONFIRMATION`，不能确认、释放或认领；`confirmedByUser` / `status` / `confirmedAt` / `release` / `claimToken` 等生命周期字段即使顶层或嵌套伪造也一律拒绝（`FORGED_CONFIRMATION_FORBIDDEN`，HTTP 400/相应错误响应）。
- 仅本地用户通过 Overlay / console / 本地受鉴权 HTTP 确认或拒绝；`confirm` 后才是 `RELEASED`，并由本机一次性 `POST /_hub/advisor/wake` 唤醒；wake 失败不回滚 `RELEASED`。
- Kill Switch 开启时 `propose` / `next` / `claim` / `confirm` 返回 403 `WRITE_PAUSED`。
- 零新增 Hub HUD IPC 通道（复用 `hub:get-state`）；零后台轮询 / 空闲定时器（REQ-007）；仅本地确认时触发一次性 wake，保留手动 Poll Now。
- `kind` 首期仅允许 `task_packet`；`permission_mode` 默认 `plan`；`allowShell` 固定 `false`；`allowWriteEdits` 默认 `false`；`acceptEdits` 快照漂移 fail-closed `DIRECTIVE_DRIFTED`（`plan` 漂移告警）；`allowUnattendedExecutor` 默认关闭（`false`），按计划仅显式设置 `allowUnattendedExecutor=true` 时才允许 Hub 执行器无人值守代执行；默认由 Antigravity 主 Agent 作为中层管理者认领队列。
- Daemon 侧对指令路径做词法校验（仅相对路径、限制写域、拒绝绝对路径与 `..`）；Hub 执行器侧另做 realpath/symlink 与路径黑名单校验，Hub 运行时只读发现拒绝 symlink/非回环；写入仅允许沙箱化 `api_agent`，不调用 CLI/WorkBuddy 写子进程。
- 报告 / BossFacts / 提案内容递归脱敏：密钥（`redact_secrets`）与本地绝对路径（`redact_paths` → `<workspace>`/`<local-path>`）在 Remote MCP、本地 stdio MCP bridge、facts 落库/读取与 Hub manager inbox（`toPublic`）返回前脱敏；本地管理台/Overlay 保留绝对 `workspacePath` 供本机 Hub 匹配（不外传）。限制 TTL（30..3600s）、预算、验收标准数量与事实行数；禁止打印/泄露 token、PIN、API key。

## 新增文件
| 文件 | 用途 / 改动摘要 | 验证 |
| --- | --- | --- |
| `daemon/migrations/011_req010_gemini_lead.sql` | 新增 `advisor_directives`、`advisor_directive_reports`、`advisor_boss_facts`、`advisor_lead_sessions` 四张表及 7 个索引；重建 `sessions` 表将 `collab_mode` CHECK 扩展为 `('daily','deep','gemini_lead')` 并保留全部列与旧数据；`PRAGMA user_version = 11`。 | `test_core_engine.py::test_database_schema_wal_and_reopen_idempotent`、`test_req010_gemini_lead.py`（含 v10→v11 升级）通过 |
| `daemon/directive_store.py` | 指令 / 回报 / BossFacts / Lead 会话持久层；状态机（`PENDING_LOCAL_CONFIRMATION`→`RELEASED`→`CLAIMED`→终态）、CAS、过期、Kill Switch 403、路径/预算/跳数校验、递归脱敏（含本地绝对路径）、伪造字段检测（含 `release`）、事实 TTL 与行数上限清理、Lead scope 记录与 `exit_pending` 状态；BossFacts 写入与读取均脱敏，旧数据读取时回退脱敏。 | `test_req010_gemini_lead.py` 9 passed |
| `daemon/advisor_lead.py` | Hub 运行时发现与零代理回环 HTTP 客户端（`/_hub/advisor/lead/enter|exit|register-fork`、`/_hub/advisor/wake`）；`AdvisorLeadManager` 串联会话 scope、facts 推送、`reconcile_pending_exits` 对账、enter/exit/register_fork、propose/confirm/reject/next/claim/report、inbox/wake/get_boss_facts 与本地桥操作分发；`handle_directive_op` 递归检测伪造字段（`FORGED_CONFIRMATION_FORBIDDEN`），Kill Switch 暂停覆盖 `propose`/`next`/`claim`/`confirm`（`reject`/`report`/`ingest_facts` 按设计不暂停）；`propose_directive` 缺省 workspace/session 且存在多个活跃项时 fail-closed 返回 `WORKSPACE_REQUIRED`/`SESSION_REQUIRED`（400），不再静默选第一项；`get_boss_facts` 读取时再次值级脱敏。 | `test_req010_gemini_lead.py` 9 passed |
| `docs/REQ010_CHANGES.md` | 本改动记录文件。 | — |
| `tests/test_req010_gemini_lead.py` | 9 个后端测试：迁移与 store 校验、v10→v11 升级保留会话与 FK、进出模式/scope/fork/回滚/`exit_pending` 对账、Hub 离线 fail-closed、生命周期/伪造字段（含 `release`）/Kill Switch、多会话/多工作区歧义 fail-closed、fork 指令与 loop 写门禁、远程 MCP/本地桥/事实路径与密钥脱敏及 TTL/行数上限、本地 HTTP 路由鉴权与 Origin 校验。 | `pytest ... -q` → 9 passed, exit 0 |
| `tests/js/req010_gemini_lead_ui.test.mjs` | Overlay 三态选择器、Gemini 主导面板/徽标、确认入口的视图模型与源码/bundle 标记静态断言（不含真实 DOM 交互端到端测试）。 | `node --test tests/js/*.test.mjs` → 109 passed, exit 0 |

## 修改文件
| 文件 | 用途 / 改动摘要 | 验证 |
| --- | --- | --- |
| `daemon/redactor.py` | 新增路径/通用值脱敏助手：`redact_paths`（先工作区→`<workspace>`，再通用 Windows/Unix 绝对路径→`<local-path>`，最后家目录前缀→`~`）、`redact_text`、`redact_value(..., workspace_paths=...)`；既有密钥脱敏默认行为不变。 | 脱敏单测通过 |
| `daemon/db.py` | `sessions.collab_mode` 合法值扩展为 `daily|deep|gemini_lead`（创建与更新校验）；`_execute_idempotent_migration_locked` 支持迁移脚本在事务外执行 `PRAGMA foreign_keys = OFF/ON`（事务内跳过 pragma 并在 `finally` 恢复 `ON`），使 `011` 重建带外键引用的 `sessions` 表可行；保持 `ADD COLUMN` 幂等容忍。 | `test_db_migration_backup.py`、schema/FK 升级测试通过 |
| `daemon/loop_orchestrator.py` | `set_session_mode` 支持第三态 `gemini_lead`（仅 `user/local_user/overlay/console` 可切换，不要求 deep loop 开关；进入前调用 Hub `lead/enter`，失败保持原模式；退出与 `start_loop`/`resume_loop` 自动离开时调用 Hub `lead/exit` 并将同 scope 内其他激活会话恢复为 `daily`；广播携带 `advisor_lead` 状态；redirect to deep/agent_surface 禁止切换为 `gemini_lead`）。 | `test_req010_gemini_lead.py`、`test_auto_handoff_pipeline.py`、`test_r15_*` 通过 |
| `daemon/main.py` | 初始化 `DirectiveStore` 与 `AdvisorLeadManager`；新增 `handle_advisor_directive_op`（含 `advisor_directive_pending` 会话定向事件）与 `_register_lead_fork_best_effort`；新建 fork 时登记 `gemini_lead` scope 并更新 fork 会话模式；Overlay/console 支持 `gemini_lead` 三态、`list_directives` / `get_advisor_lead` / `confirm_directive` / `reject_directive` 及首次进入不自动启动 loop；新增本地受鉴权 HTTP 路由（`/api/v1/directives/next|facts|inbox|{id}/claim|report|confirm|reject`、`/api/mcp/advisor_directive_op`）；修复 `/api/v1/directives/next` 对已转换 camelCase 指令二次转换导致字段丢失的问题；本地状态广播/路由返回 `advisor_lead`。 | `test_req010_gemini_lead.py` 9 passed、HTTP 路由测试通过 |
| `daemon/remote_mcp.py` | 将 `propose_ag_directive`、`get_boss_facts` 加入 `REMOTE_TOOL_NAMES` / 写工具集合及工具注册；远程提案强制 `origin_surface=remote_mcp`、只返回 `pending_local_confirmation=true` / `released=false`、拒绝额外/伪造字段（含 `release`，`FORGED_CONFIRMATION_FORBIDDEN`）、受 Kill Switch 403 约束；远程 `get_boss_facts` 只读且受工作区白名单/soft gate 约束，返回与错误响应经 `redact_value` 脱敏（路径→`<workspace>`、密钥），`workspace_path` 返回 `<workspace>`；`loop_write_op` 在 `gemini_lead` 下返回 `MODE_MISMATCH`；修正模块 docstring 与工具说明（Solo/Hub 离线在进入主导模式时强制；远程提案要求活跃 `gemini_lead` scope + Kill Switch）。 | `test_remote_tool_annotations.py`、`test_dual_mcp.py`、`test_req010_gemini_lead.py` 通过 |
| `mcp_bridge/server.py` | 新增 stdio MCP 工具 `propose_ag_directive`（写类注解）与 `get_boss_facts`（只读注解），调用本地 `advisor_directive_op`；对这两个 REQ-010 工具的返回/异常 opt-in 路径+密钥脱敏（`_strip_app_secrets(..., workspace_paths=...)`），既有管理台/Overlay 调用默认行为不变；更新工具提示说明 `gemini_lead` 下的确认门禁、作用域与 `loop_write_op` 限制。 | `test_dual_mcp.py::test_real_stdio_bridge_all_six_tools_and_offline_timeout`（工具数 15）通过 |
| `ui/overlay/src/main.jsx` | 协作条三态互斥选择器「日常咨询 / 深度合作 / Gemini 主导」；Gemini 主导待确认面板（BOSS 徽标、目标/写域/跳数、确认/拒绝按钮、待处理状态）、`advisor_directive_pending` / `collab_mode_changed` 事件处理、首次进入与切换 ack toast、指令列表拉取与本地确认/拒绝交互、样式适配。 | `npm run build` exit 0 + JS 109 tests |
| `ui/overlay/src/loop/loop_view_model.mjs` | `normalizeCollabMode` 支持 `gemini_lead`；无活跃 loop 时返回「Gemini 主导中」动作；模式切换命令映射 `set_collab_mode`；保持 `deep`/`daily` 既有行为。 | `req010_gemini_lead_ui.test.mjs`、`r32_layout_switch_interjection.test.mjs` 通过 |
| `ui/overlay/src/loop/action_feedback.mjs` | 指令列表/lead 只读命令白名单更新（`list_directives`、`get_advisor_lead`）。 | JS 109 tests |
| `ui/overlay/src/bundle_version.mjs` | 版本号更新为 `r40-req010-20261222-1`。 | 构建与静态检查 |
| `daemon/static/overlay/manifest.json` | `bundle_version` 同步为 `r40-req010-20261222-1`。 | 构建与静态检查 |
| `daemon/static/overlay/bundle.js` | 由 `npm run build` 重新生成的前端构建产物（`node --check` 通过）。 | `node --check` exit 0 |
| `docs/GEMINI_GEM_PROMPT.md` | 增加 Gemini 主导模式（BOSS / 中层管理）协议说明、`propose_ag_directive` 与 `get_boss_facts` 工具说明、作用域/本地确认/最小权限/脱敏/重放与 `loop_write_op` 限制。 | `test_planning_docs.py` 通过 |
| `plugins/gemini-advisor/skills/gemini-advisor/SKILL.md` | 新增 `## Gemini lead mode (REQ-010)` 技能说明：主导/中层管理者职责、`get_boss_facts`→`propose_ag_directive`（`task_packet`、相对路径、默认 `allowShell=false`/`allowWriteEdits=false`）、禁止伪造确认/生命周期字段、`loop_write_op` 返回 `MODE_MISMATCH`、会话/fork 作用域与脱敏要求。 | 文档静态检查通过 |

## 新增/更新测试
- 新增 `tests/test_req010_gemini_lead.py`（9 tests：新增多会话/多工作区歧义 fail-closed、`release` 伪造字段、远程/本地桥/facts 路径与密钥脱敏断言；覆盖后端迁移升级、store 校验、enter/exit/scope/fork/rollback、Hub 离线 fail-closed、生命周期/伪造字段/Kill Switch、fork 指令与 loop 写门禁、远程 MCP 与事实脱敏/TTL/行数上限、本地 HTTP 路由鉴权）。
- 新增 `tests/js/req010_gemini_lead_ui.test.mjs`（Overlay 三态/主导面板/事件/确认交互）。
- 更新既有测试以匹配新 schema 与工具集，未削弱断言：
  - `tests/test_core_engine.py`：期望 schema v11、4 张新表及 7 个新索引。
  - `tests/test_dual_mcp.py`：stdio 工具期望更新为 15 个（新增 `propose_ag_directive`、`get_boss_facts`）。
  - `tests/test_auto_handoff_pipeline.py`、`tests/test_r15_loop_mvp.py`、`tests/test_r15_mode_b_worktree.py`、`tests/test_r15_policy_and_gc.py`、`tests/test_r21_pregate_and_schema.py`、`tests/test_r24_r25_release_and_conv_auth.py`：schema version 11 期望。
  - `tests/test_overlay_shadow.py`、`tests/test_planning_docs.py`、`tests/test_r27_autonomy.py`、`tests/test_remote_tool_annotations.py`：新工具、状态字段与文档/overlay 期望更新。
  - `tests/js/r32_layout_switch_interjection.test.mjs`：三态选择器与注入交互升级。

## 实际验证命令与结果
均在 `C:\Users\Chirnelle\.gemini\antigravity\scratch\Gemini-Advisor` 下执行（不重启、不干扰 28799/28800 在线守护进程）：
1. `python -m pytest tests/test_req010_gemini_lead.py -q` → **8 passed**, exit code 0（Round 0，含新增 v10→v11 升级测试，5.63s；Round 1 增补测试后为 **9 passed**，见下文）。
2. 17 文件目标回归套件（`test_req010_gemini_lead.py`、`test_r32_switch_and_interjection.py`、`test_auto_handoff_pipeline.py`、`test_core_engine.py`、`test_dual_mcp.py`、`test_overlay_shadow.py`、`test_remote_tool_annotations.py`、`test_planning_docs.py`、`test_r27_autonomy.py`、`test_r15_loop_mvp.py`、`test_r15_mode_b_worktree.py`、`test_r15_policy_and_gc.py`、`test_r21_pregate_and_schema.py`、`test_r24_r25_release_and_conv_auth.py`、`test_gemini_reality_check.py`、`test_r38_session_console.py`、`test_db_migration_backup.py`）：
   - 首轮（16 文件，未含最后一项）：`2 failed, 214 passed in 160.43s`，exit code 1；两处均为旧测试期望未跟上 REQ-010：schema 新表/索引、stdio 工具 13→15。
   - 更新两处测试期望后单项复跑 `pytest tests/test_core_engine.py::test_database_schema_wal_and_reopen_idempotent tests/test_dual_mcp.py::test_real_stdio_bridge_all_six_tools_and_offline_timeout -q` → **2 passed in 9.90s**, exit code 0。
   - 全量 17 文件复跑（含 `tests/test_db_migration_backup.py`）→ **220 passed, 181 warnings in 157.79s**, exit code 0。
3. `node --test tests/js/*.test.mjs` → **109 passed, 0 failed**, exit code 0。
4. `cd ui/overlay; npm run build` → exit code 0（bundle 约 595.7kb）；随后 `node --check daemon/static/overlay/bundle.js` → exit code 0。
5. 语法与清洁检查：
   - `python -m py_compile daemon/advisor_lead.py daemon/directive_store.py daemon/db.py daemon/main.py daemon/loop_orchestrator.py daemon/remote_mcp.py mcp_bridge/server.py tests/test_req010_gemini_lead.py tests/test_core_engine.py tests/test_dual_mcp.py` → exit code 0。
   - `git diff --check` → exit code 0（仅既有 LF→CRLF 提示）。
   - 本地正则密钥扫描（AIza / sk- / ghp_ / AKIA / PRIVATE KEY，针对改动与新增文件）→ `SECRET_SCAN_CLEAN:0`（零命中，未输出任何敏感值）。
   - 新增/改动文件行尾空白检查 → `TRAILING_WS_CLEAN:0`。
   - 在线守护进程端口 28799 / 28800 均保持 `LISTEN`，未重启或终止在线进程。

## 关联 Hub 仓库验证与改动
在 `C:\Users\Chirnelle\.gemini\antigravity\scratch\Queengravity's Subjects`：
- 原有 REQ-036 等未提交改动保持不动。Round 0 仅修复 `src/__tests__/hub-architecture-mode.test.ts` 中缺失的 `./hub/providerGroups` 测试 mock（既有 `src/customIpc.ts` 引用了它）；Round 1 按用户授权修改 Hub 侧 `src/hub/bridges/advisorManager.ts` 与 `src/__tests__/advisor-coordinator.test.ts` 并重生成 `dist/**`（详见下文 Round 1）。未新增任何 REQ-010 HUD IPC 通道（复用 `hub:get-state`）。
- `npx tsc --noEmit` → exit code 0。
- `npx vitest run src/__tests__/advisor-directive-bridge.test.ts src/__tests__/advisor-coordinator.test.ts src/__tests__/hud-boss-advisor.test.ts src/__tests__/hub-architecture-mode.test.ts src/__tests__/hud-architecture-ui.test.ts src/__tests__/architecture-boss-custom.test.ts src/__tests__/ipc-compatibility.test.ts` → **7 files / 44 tests passed**, exit code 0。
- `npm run build`（`tsc` + `scripts/bundle-hud.mjs`）→ exit code 0（bundled 19 modules）。
- `git diff --check` → exit code 0（仅既有 CRLF 提示）。

## REQ-010 验证缺口修复（2026-12-22，Round 1）

独立隔离上下文审计后，按用户授权修复发现的缺口；保持会话/当前 fork 隔离，未触碰在线服务（端口 28799/28800、Hub 端口 50999）。

| 仓库 / 文件 | 改动摘要 |
| --- | --- |
| Gemini-Advisor `daemon/redactor.py` | 新增 `redact_paths` / `redact_text` / `redact_value(..., workspace_paths=...)`：工作区→`<workspace>`，其余 Windows/Unix 本地绝对路径→`<local-path>`，最后家目录前缀→`~`；默认密钥脱敏行为不变。 |
| Gemini-Advisor `daemon/directive_store.py` | 伪造字段集合新增 `release`；`_sanitize_json_value` 改用 `redact_text`；BossFacts 写入/读取均脱敏密钥与绝对路径（旧数据读取回退）。 |
| Gemini-Advisor `daemon/advisor_lead.py` | `get_boss_facts` 读取时再次值级脱敏；`propose_directive` 多活跃 workspace/session 歧义 fail-closed（`WORKSPACE_REQUIRED` / `SESSION_REQUIRED`，400），不再静默选第一项。 |
| Gemini-Advisor `daemon/remote_mcp.py` | `_FORGED_DIRECTIVE_KEYS` 新增 `release`；远程提案/facts/错误响应统一 `redact_value`，facts 的 `workspace_path` 返回 `<workspace>`；修正模块 docstring 与工具说明。 |
| Gemini-Advisor `mcp_bridge/server.py` | `_strip_app_secrets(..., workspace_paths=...)` 对 `propose_ag_directive` / `get_boss_facts` 的返回与异常做路径+密钥脱敏；既有管理台调用默认不变；修正工具说明。 |
| Gemini-Advisor `tests/test_req010_gemini_lead.py` | 新增歧义 fail-closed、`release` 伪造字段、路径/密钥脱敏断言；测试数 8→9。 |
| Gemini-Advisor `plugins/gemini-advisor/skills/gemini-advisor/SKILL.md` | 新增 Gemini lead mode（REQ-010）使用说明（职责、调用顺序、默认权限、禁止伪造、会话作用域、脱敏）。 |
| Gemini-Advisor `docs/REQ010_CHANGES.md` | 修正不准确描述并记录 Round 1 全部改动与验证。 |
| Hub `src/hub/bridges/advisorManager.ts` | `AdvisorManager` 保存 `workspacePath`；`toPublic` 对 `objective` / `acceptanceCriteria` / `writeDomain` / `allowedPaths` / `report.summary` / `report.code` / `report.modifiedPaths` 经 `redactAdvisorText` 脱敏并截断，保持 null/undefined 结构。 |
| Hub `src/__tests__/advisor-coordinator.test.ts` | 夹具加入工作区绝对路径与伪 Bearer 串，断言 inbox/claim/report 序列化结果脱敏为 `<workspace>` 且不含原始路径/token。 |
| Hub `dist/**` | `npm run build` 生成的标准编译/打包产物（不手改）。 |

### Round 1 验证结果
Gemini-Advisor：
- `python -m py_compile ...` → `PY_COMPILE_OK`，exit 0
- `python -m pytest tests/test_req010_gemini_lead.py -q` → **9 passed**，exit 0
- `python -m pytest tests/test_core_engine.py -q -k "redact"` → **5 passed, 26 deselected**，exit 0
- `python -m pytest tests/test_dual_mcp.py tests/test_remote_tool_annotations.py tests/test_planning_docs.py tests/test_overlay_shadow.py -q` → **73 passed**，exit 0
- `node --test tests/js/*.test.mjs` → **109 passed, 0 failed**，exit 0
- MCP bridge 冒烟：工作区路径→`<workspace>`、伪 Bearer 串→`Bearer [REDACTED:BEARER_TOKEN]`。
Hub：
- `npx tsc --noEmit` → exit 0
- `npx vitest run src/__tests__/advisor-coordinator.test.ts src/__tests__/advisor-directive-bridge.test.ts src/__tests__/hub-architecture-mode.test.ts` → **3 files / 21 tests passed**
- `npx vitest run src/__tests__/hud-boss-advisor.test.ts src/__tests__/hud-architecture-ui.test.ts src/__tests__/architecture-boss-custom.test.ts src/__tests__/ipc-compatibility.test.ts` → **4 files / 23 tests passed**
- `npm run build` → exit 0（`bundle-hud` bundled 19 modules）
卫生检查：
- 两仓库 `git diff --check` 仅既有 LF→CRLF 提示，新增非 CRLF 警告 0；改动文件尾随空白 0；本地正则密钥扫描 0 命中（未输出敏感值）；在线端口 28799/28800/50999 保持原进程监听。
