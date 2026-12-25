# 01 当前阶段（R43/R44：分会话编号项目记忆与 Gemini 主 Agent 受控命令闭环）

> 更新时间：2026-12-23 | 当前工作树保留未提交改动与非破坏性快照分支，禁止破坏性回滚

## 1. 阶段目标

让 Gemini Web 无需反复弹窗确认即可读取稳定项目事实、搜索工作区并核验已有实现，停止凭记忆编造文件路径/IPC/接口；同时把「发现事实错误必须先纠错、再执行」固化为本地硬阻断闭环。

## 2. 已落地技术方案

### 2.1 项目事实基座（复用 `docs/planning/`）

- `docs/planning/00_PROJECT_BRIEF.md`：进行中需求、总体架构、真实执行通道边界、历史不变量红线。
- `docs/planning/01_CURRENT_PHASE.md`：本文件，当前阶段目标、接口契约、锁域与验收标准。
- `docs/planning/02_FILE_INDEX.md`：固定列索引表 `准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块`。
- 复用既有 `write_planning_doc` / `list_planning_docs`（单文件上限 64KB、乐观锁 `expected_sha256`、原子临时文件 + `os.replace`、防 `..`/绝对路径/symlink、暂停写入开关）与 `read_workspace_file` 读取全文。

### 2.2 新增远程只读工具（`daemon/remote_mcp.py`，`readOnlyHint=True`，扁平 schema，无 `anyOf`/`$ref`）

- `get_project_context(workspace_path="", include_file_index=true, max_chars=24000)`：
  - `workspace_path` 可省略，默认按当前活跃绑定会话解析；缺失规划文档返回 `missing: true` 提示而不报错。
  - 返回 `project_brief`、`current_phase`（内容 + sha256）、`file_index`（内容或截断摘要）、`recent_uploads`（本会话最近上传/递交文件的 `name/path/role/key_exports/uploaded_at`）、`active_memories`（脱敏活跃项目记忆）、nonce/安全声明与 `truncated` 提示。
  - 总输出默认 ≤24KB（UTF-8 字节预算），超限优先截断 `file_index`，绝不截断 `00_PROJECT_BRIEF.md` 的红线段落；所有文档脱敏并包进 `<untrusted_data nonce="...">` 信封。
- `search_workspace(mode="files", query="", subdir="", max_results=30, workspace_path="")`：
  - `mode="files"` 匹配相对路径/文件名（关键词或 glob），`mode="text"` 按字面关键词搜索文件行。
  - `subdir` 经工作区范围校验；强制排除 `.git/`、`node_modules/`、`dist/`、`.venv/`、`.env*`、凭据/密钥文件与二进制文件，拒绝越界与指向工作区外的 symlink；匹配行脱敏，单行 ≤200 字符，总输出 ≤8KB，默认 30 条、硬上限 40 条，返回相对路径/行号/摘要。
- 两工具加入 `REMOTE_TOOL_NAMES`（R43/R44 后共 19 个），不加入 `WRITE_TOOL_NAMES`，零确认弹窗；既有 12 个工具签名与行为保持兼容。
- 远程 MCP `instructions`、`REVIEW_SECURITY_DECLARATION` 与审阅提示模板固化：先核实仓内已有实现；未核实符号/通道/字段/路由/文件路径/数值阈值/运行态状态/版本日期标 `[待本地核实]`；事实源优先级为实时运行态与工具/源码证据 > `docs/planning/*` > `requirements.md` > 旧聊天历史；不得把猜测写成确定性施工指令。回答完成时附带确定性事实核查 `fact_warnings`（`STATUS_CONFLICT` / `UNVERIFIED_METRIC` / `MISSING_PATH`），命中后须按证据更正。

### 2.3 上传/推送与审阅包注入《文件角色清单》

- `advisor_push`、`advisor_shadow_push`、`advisor_control` 上传入口与代理分片上传支持可选 `file_manifest: [{path, name, role, key_exports?}]`；`daemon/attachments.py` 分片缓冲携带 manifest 至组装 payload；`daemon/main.py` 与 `daemon/agent_control.py` 负责规范化、相对路径补全与审计。
- 未显式提供时按 `docs/planning/02_FILE_INDEX.md` 匹配相对路径回填 `role` / `key_exports`；未命中则显式标记 `role: "unannotated"`。
- `daemon/git_context.py` 的审阅包头部注入 `## Project Context Summary`（基座文档存在性/哈希/精简摘要）与 `## Submitted Files Manifest`（本次 `changed_files`/附件的准确路径与作用）；全部经脱敏。`get_review_package` 只在缓存已含两新区块时复用旧缓存，否则按已存 manifest 重建。

### 2.4 强制「事实核查与纠错阻断门」

- 契约端点：本机 `POST /api/mcp/fact_gate`（`FactGateBody` 严格校验）；本地 Stdio 工具 `advisor_fact_gate`；`daemon/fact_gate.py` 仅用现有 `daemon_meta` 持久化，不改 SQLite 表结构。
- `action="open"`：接收 `items: [{claim, evidence, impact, expected_fix}]`（四字段均非空、脱敏、最多 50 条）与 `summary`，生成中文《事实纠错单》与纠错提示词（前缀 `/ag-advisor @antigravity-gemini-advisor-remote ` 以通过 soft-tool 门控），经 `target=gemini` 派发；写入 `fact_correction` 事件与审计日志。
- **硬阻断**：`daemon/agent_control.py` 写动作与 `daemon/loop_orchestrator.py` `handle_write_op` 在会话解析后立即检查活动 gate；未解除时返回 `409`，`error/code = "FACT_CORRECTION_BLOCKED"`，携带 `gate_id/items/report_text/prompt_text` 等结构化信息。阻断覆盖实现推进与审批/放行类 Loop 写操作。
- `action="confirm"`：仅当存在活动 gate 且 `no_factual_conflict=true`、`confirmation_text` 与 `revised_plan_summary` 均非空时解除；记录确认与修订计划摘要、审计与 `fact_correction` 事件。`action="status"` 只读返回当前阻断状态。
- 本地 Agent 协作约定：收到方案先只读核查（重复造轮子、符号与接口幻觉、历史红线冲突、假安全边界）；发现错误禁止直接执行或悄悄改掉继续写，必须先走事实纠错单并由 Gemini 确认无事实冲突的修订方案。

### 2.5 R43/R44 落地（2026-12-23）

- **SQLite 迁移 012**（`daemon/migrations/012_r43_r44_memory_and_lead.sql`，`user_version = 12`）：新增表 `memory_sessions`、`memory_docs`、`lead_commands`、`lead_command_events`。
- **R43 分会话编号化项目记忆**：`daemon/session_memory.py` 实现原子编号写入（`.agent/memory/`）、乐观锁、有界读取（`00_INDEX<=4KB`、单篇 `<=8KB`、归档 `<=1.5KB`）、归档/GC（`daemon/loop_gc.py`），并兼容旧 `.agent/plans` 指针导入；`daemon/memory_api.py` 与本地 `/api/memory/docs`、`POST /api/mcp/memory_read_op`/`memory_write_op`、远程 MCP `memory_read_op`/`memory_write_op`、本地 `advisor_memory_doc` 与 `scripts/ask_neon.py memory-import` 提供读写入口。
- **R44 Gemini 主 Agent 受控命令协议**：`daemon/command_router.py` 实现 5 元组绑定、T0–T3 权限分级、RECEIVED→…状态机、暂停、急停（Kill Switch）、接管/交还、幂等键与重启时 `RUNNING→INTERRUPTED`；`daemon/subagent_hub_bridge.py` 提供 Subagent Hub 与本地队列拉取双通道执行；`daemon/lead_api.py` 输出 `<=1536` 字节紧凑回执并暴露本地路由 `POST /api/lead/*` 与 `POST /api/mcp/lead_command_op`，远程 MCP 暴露 `lead_command_op`，L1 bridge 提供 `advisor_lead_command`，Overlay 提供控制条与编号记忆浏览。
- **测试**：`tests/test_r43_*.py`、`tests/test_r44_*.py` 与 `tests/js/r43_r44_ui.test.mjs`。
- **默认开关**：`r43_session_memory_enabled=false`、`r44_gemini_lead_enabled=false` 默认保持关闭，待实机验收与归档。

## 3. 锁域、数据与外部写者

- 事实 gate 状态只存于 Daemon SQLite `daemon_meta`（键前缀 `fact_gate:` 与每会话活动索引），继续满足 SQLite 单写者；无迁移、无表结构变更。
- `docs/planning/*.md` 由人工编辑与 `write_planning_doc` 共同读写；乐观锁 `expected_sha256` 不匹配时拒绝覆盖并返回 `CONFLICT` + 当前 sha256；写入前/后 sha256 与路径写入 `process_logs`（不记录全文）。
- 工作区实现写操作仍受白名单、`paused_writes`、工作区锁、Loop 状态机与验收器约束；外部 Antigravity/用户编辑通过快照哈希与漂移检测感知。
- 旧 Gemini 会话在 Daemon 重启后可能出现会话级 MCP 404，需要新开或重挂聊天；此为既有运维约束。

## 4. 待决问题与已知边界

- 事实纠错门属于 Daemon/MCP 层强约束；若 Antigravity 完全绕过本插件手工改代码，本插件无法在 OS 级阻止（见 `00_PROJECT_BRIEF.md` 真实能力边界）。
- 基座文档需要随架构、路由与新文件变更维护；评审仍应以工具实时读取与源码为准。
- `search_workspace` 使用纯安全遍历实现（避免 shell 拼接注入），超大仓库可能慢于原生 `rg`，但输出严格有界；需要精确源码片段时用 `read_workspace_file`。
- 总上下文预算默认 24000 字节；超限优先截断 `file_index`，红线章节保持原样。可调整 `include_file_index` 或 `max_chars`，但红线不会被截断。

## 5. 验收标准与验证方式

- 自动化：`tests/test_gemini_reality_check.py`（上下文读取/缺失容错/预算与红线保留、搜索 files/text/敏感过滤/symlink/逃逸/上限、文件索引回填与 manifest、git_context 注入与脱敏、推送与上传 manifest/最近上传、事实纠错门阻断/解除/脱敏/日志/事件、远程 MCP 零弹窗 E2E/annotations/扁平 schema），以及 `tests/test_planning_docs.py`、`tests/test_remote_tool_annotations.py` 与既有全量回归。
- 全量命令：`python -m pytest -v`；JS 测试：`node --test tests/js/*.test.mjs`。
- 完成后重启本机 Daemon（`scripts/daemon_ctl.py stop/start --backup-db`）并核查 `/healthz` 与状态；不自动 `git commit`。
- 下一阶段待办：P0 已收口归档（R24/R28/R32，2026-12-21）；P1 轨道 A 进展（2026-12-21）：R10 已完成（显式隐藏前台释放修复 + 30min 联合长测 0 违规 + 41 项定向通过），R9 完成 30min 实测与 1400/720MB 标定但旧 500–600/300–400MB 目标未达仍待进一步调优，R1 修复权限自动点击风暴并完成 A5 10×30s 探针（hook p95 58.13ms >50ms 未过；A5-only 无真实分层开关 → `INCONCLUSIVE/N/A`）仍待多 tier 终验；随后进入轨道 B（R29 ∥ R30 → R27）与 P2（R35、R40 通用自动生成设计）。

## 6. 最近验证记录

- 2026-12-21 P0 收口：定向 `tests/test_r24_r25_release_and_conv_auth.py`、`tests/test_r28_overlay_ack_refresh.py`、`tests/test_r32_switch_and_interjection.py` → 10 passed；定向 JS（`r24_r25_ui`/`r28_feedback`/`r32_layout_switch_interjection`）→ 17/17；全量 `python -m pytest -v` → 613 passed, 1 skipped（384 warnings，212.28s，exit 0）；全量 JS → 103/103；`run_r32_after.py` Chrome/CDP 快照回归 exit 0、errors_count=0（深度默认 480×720、宽屏 1120×800、单开关自动启动、后台胶囊、插话/里程碑、确认弹窗）。已更新并归档 R24/R28/R32，该时点剩余未勾选 8 项（R1/R9/R10/R27/R29/R30/R35/R40）；R10 已于同日 P1 完成，当前未勾选编号需求 7 项。
- 2026-12-21 P1 轨道 A 收尾：R10 完成（显式隐藏前台释放修复 + 30min 联合长测 0 违规 + 定向 41 passed）；R9 完成 30min 实测与 1400/720MB 标定但旧 500–600/300–400MB 目标未达仍待进一步优化；R1 修复权限自动点击风暴并完成 A5 10×30s 探针（hook p95 58.13ms >50ms 未过，A5-only 无真实分层开关 → `INCONCLUSIVE/N/A`）仍待多 tier 终验。验证：全量 `python -m pytest -q --disable-warnings` → 622 passed, 384 warnings（213.74s，exit 0）；JS `node --test tests/js/*.test.mjs` → 103/103；`node --check`（content.js/background.js/media_guard.js）/`py_compile`/`git diff --check`/定向密钥扫描（23 文件 0 命中）通过；最终正常 Daemon PID 31752（无 trace）在线，正式会话 `adv_d90e8a38145b1f88` 已恢复，前台为 Antigravity。
- 2026-12-21：`tests/test_gemini_reality_check.py` 8 项通过；`tests/test_planning_docs.py` 与 `tests/test_remote_tool_annotations.py` 共 21 项通过；全量 `python -m pytest -v` → 605 passed, 1 skipped（384 warnings，约 238.74s，exit 0）；JS `node --test tests/js/*.test.mjs` → 103/103 passed；真实三份事实文档上下文预算校验通过（默认 24000 字节内，brief/current_phase 完整、file_index 头部保留并先截断、红线不截断）。守护进程：先执行带备份重启，备份成功但旧 PID 33812 已失效导致 `STOP_FAILED`；确认本机原进程已停止（reachable/running=false）后执行 `scripts/daemon_ctl.py start`，新守护进程 PID 2988、`healthz=true`、端口 28799，状态快照确认 `reachable=true, running=true`。

- 2026-12-22 剩余需求收口（Neon High 咨询）：向项目 Neon（model=Neon / thinking=High）发送剩余未完成需求清单并核实源码，答复保存于 scratch `neon_unfinished_req_answer.md` 与 `.json`；给出 Wave 0–4 顺序、R27/R29/R30 缺口清单、R40 通用生成器设计、R1 分层/hook 指标拆解、R9 现实口径、R35 文档结构及需用户拍板的 D1–D5。
- 2026-12-22 已落地：① R40 `daemon/planning_indexer.py` + `scripts/sync_planning_docs.py` + `POST /api/planning/sync`（兼 `/api/mcp/planning_sync`）+ `advisor_sync_planning` + `get_project_context`/`advisor_status` 的 `planning_freshness` + `AG_AUTO` 刷新本仓库 `02_FILE_INDEX.md`（保留 91 条人工角色、91 个低优先级文件按 60KB 预算折叠），`tests/test_r40_planning_indexer.py` 7 项通过；② R35 README 完整安装指南（Tailscale Funnel/Cloudflare/隔离 CfT/Agent 提示词/人工清单/排障），命令参数已对照脚本核实；③ R9 低风险 flag 增补 `--disable-spell-checking`、`--disable-translate` 并更新单测；④ 复核 R27/R29/R30 既有实现与 12 项定向测试通过，待真实 UI 实机核验后勾选归档。R1/R9 门槛与 R30 runner 形态等待用户拍板 D1/D2/D3，本轮不虚报 PASS。
- 2026-12-22 最终回归：修复 `daemon/planning_indexer.py` 调用 git 子进程改为携带 `**hidden_subprocess_kwargs()`（满足 R13 无弹窗约束），并更新 `tests/test_fact_checker.py` 中已过时的“留待后续”断言为检查 `sync_planning_docs.py`/`AG_AUTO`；全量 `python -m pytest -q --disable-warnings` 结果 **631 passed**（213.75s，exit 0），`python scripts/archive_requirements.py --check` 为 `CLEAN unarchived_completed=0 unchecked=5`，`sync_planning_docs.py --mode check` 为 `stale=false`（237 files）。随后重启本机 Daemon 以加载新接口。

## 自动维护区（AG_AUTO）

- 2026-12-22 复查修正（R40/R35）：① R40 旧版无围栏 `00/01` 文档在 `refresh` 时追加 `AG_AUTO` 自动区（此前被跳过导致不维护），`planning_freshness` 检查三份文档围栏/指纹并返回 `stale_docs`；② `refresh` 改为按原始换行读写、仅脱敏自动区内容，围栏外人工文本（含 CRLF 与 `API_KEY` 样式测试原文）逐字节保留；③ 移除易变 UTC 时间戳使 `refresh` 幂等（重复刷新 `updated=[]`）；④ `expected_sha256` 同时接受原始 hex 与 `sha256:` 前缀，补充 `.sqlite*` 排除与独立模块 `proc_utils` 回退；⑤ R35 修正 README/OVERLAY 中 `dialog_shell_mode` 默认值（`overlay_proxy`）与扩展仅 `channel=cft` 自动加载等失实表述；R40 测试 8 项通过，全量 `python -m pytest -q --disable-warnings` **632 passed**（237.99s，exit 0）；修复后 Daemon 已重启（PID 3232，`bridge_connected=true`），实测 `POST /api/planning/sync`、`/api/mcp/planning_sync` 均 200 且 `stale=false`/`stale_docs=[]`，`advisor_status.planning_freshness` 正常，冲突返回 `409 PLANNING_DOC_CONFLICT`。

<!-- AG_AUTO:START section="current_phase" schema="v1" fingerprint="sha256:090035722d23a8a2af73713481d8baa7622dbe11402ddcbbe22f56608162fe68" -->
- 更新方式：静态扫描（AG_AUTO 围栏自动维护，无 LLM）
- 当前文件集合指纹：`sha256:090035722d23a8a2af73713481d8baa7622dbe11402ddcbbe22f56608162fe68`
- 模块分布：测试=98, daemon=82, scripts=19, _build_contracts=13, browser_bridge=11, 根目录=9, docs=8, plugins=5, hooks=2, mcp_bridge=2, ui=1
- 说明：本区由 `scripts/sync_planning_docs.py` 自动维护，阶段目标与人工决策写在围栏外。
<!-- AG_AUTO:END section="current_phase" -->
