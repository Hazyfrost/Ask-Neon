# 00 项目事实基座（Project Brief）

> 更新时间：2026-12-23 | 适用工作区：Gemini-Advisor 整个仓库
> 本文件是远程工具 `get_project_context` 返回的常驻事实之一。任何规划、审阅或方案设计先以本文件、`01_CURRENT_PHASE.md` 与 `02_FILE_INDEX.md` 为准；未经工具核实的内容必须标注 `[待本地核实]`。

## 1. 项目定位与核心流程

- **Gemini-Advisor** 是本机 **Antigravity × Gemini PWA** 协作、代码审阅与深度合作桥接：FastAPI Daemon（本机 `127.0.0.1:28799`）+ SQLite 单写者 + Chrome/Edge 伴生扩展（`browser_bridge/`）+ 本地 Stdio MCP（`mcp_bridge/`）+ 远程 Streamable HTTP MCP（`127.0.0.1:28800/mcp`）+ Antigravity overlay / L1 MCP App 插件。
- **零 Gemini API Key**：通过隔离 Chrome/CfT 中的 Gemini PWA 页面与 `/ag-advisor` Skill / 远程 MCP 工作，不改变用户登录方式，不依赖并不存在的 Gemini 桌面客户端自动化接口。
- 主流程：Antigravity 经本地 Stdio MCP / Hooks 推送脱敏审阅包 → 用户在 Gemini Web 触发审阅或远程 MCP 读取上下文 → Gemini 提交结构化 verdict / 方案 → 本地 Daemon 校验、缓存、回传，或驱动深度合作 Loop（Plan Gate、路线图、工单执行、验证、验收）。

## 2. 进行中/未完成需求（截至 2026-12-22）

`requirements.md` 中未勾选编号需求（共 5 条；R35/R40 已于 2026-12-22 完成并归档）：

- **R1** MCP 连接卡顿验证：`scripts/perf_probe.py` 已修复/校准并完成 A5 10×30s 终验（修权限自动点击风暴后 trace 2491/0 违规、HTTP p95 25.28ms、loop p95 15.03ms、ws_idle 0.2333 msg/s、timeout 0、stdio MCP 12 tools ok）；hook p95 58.13ms >50ms 未过，remote MCP OAuth token 未提供跳过；`layer_toggled=false`/`delta_comparable=false`，A5-vs-A0 CPU delta `INCONCLUSIVE/N/A`。2026-12-22 Neon 建议拆 hook_daemon/hook_script/hook_e2e 并在隔离探针配置做 T0–T3 分层开关，门槛待用户拍板 D1。
- **R9** 隔离浏览器内存占用优化：保留硬件加速+真实已加载聊天下 30min 实测 CfT 8 进程/2 renderer、稳态 p95 RSS 1298.12MB/私有 661.56MB，T2 后斜率 RSS 0.221/私有 1.204 MB/min；旧 500–600/300–400MB 目标未达（legacy 净私有增长 +118.09MB=false），`R9_R10_TARGETS` 已按实测定标 1400/720MB 并保留 legacy 失败披露；2026-12-22 增补 `--disable-spell-checking`/`--disable-translate` 低风险 flag 与单测，终验口径待用户拍板 D2。
- **R27** 一键全自动跑完预设计划与免重复授权（显式可选自动化；实现+4 项测试已核查通过，待实机 UI 复检后归档）。
- **R29** 插件阶段自动填写的 2D 计划图（`daemon/plan_graph/` 核心实现+4 项测试已核查通过，待实机 UI 复检后归档）。
- **R30** 可选的隔离上下文方案对抗审查（挑毛病 Subagent；`daemon/plan_reviewer.py`+4 项测试已核查通过，runner 形态待用户拍板 D3 后收口）。
- **R35（已完成归档）** README 增补 Tailscale/Cloudflare 远程连接、隔离浏览器与 Agent 一键安装指南。
- **R40（已完成归档）** 通用规划文档自动生成/维护机制：`daemon/planning_indexer.py`、`scripts/sync_planning_docs.py`、`/api/planning/sync`、`advisor_sync_planning`、`planning_freshness` 与 `AG_AUTO` 围栏刷新。

P0 已收口并归档：R24、R28、R32（2026-12-21）。历史残余事项：Antigravity 内嵌 overlay 补丁 / 重启实机复核、部分 UI 实机点击与长测需用户显式确认后再执行；禁止自动改 `app.asar`、禁止后台测试强制弹窗抢焦。

P1 进展（2026-12-21）：R10 已完成（显式隐藏前台释放修复 + 30min 联合长测 0 违规 + 41 项定向通过）；R9 完成 30min 实测与 1400/720MB 标定但旧 500–600/300–400MB 目标未达仍待进一步调优；R1 修复权限自动点击风暴并完成 A5 10×30s 探针（hook p95 58.13ms >50ms 未过；A5-only 无真实分层开关 → `INCONCLUSIVE/N/A`）仍待多 tier 终验。

P2 进展（2026-12-22）：Neon High 剩余需求收口方案已保存；R35 README 安装指南与 R40 通用规划索引生成器完成并归档，R27/R29/R30 既有实现与测试复核通过；剩余 R1/R9 门槛与 R30 runner 待用户确认 D1–D3，内嵌悬浮层 2.42.0 补丁仍待 Antigravity 自然重启应用。

R43/R44 进展（2026-12-23）：**R43（分会话编号化项目记忆）** 已实现 `daemon/session_memory.py`、`daemon/memory_api.py`、`daemon/loop_gc.py`、`.agent/memory/`、远程 `memory_read_op`/`memory_write_op`、本地 `advisor_memory_doc`（`00_INDEX<=4KB`、单篇读 `<=8KB`、归档 `<=1.5KB`、`scripts/ask_neon.py memory-import`）；**R44（Gemini 主 Agent 受控命令协议）** 已实现 `daemon/command_router.py`、`daemon/subagent_hub_bridge.py`、`daemon/lead_api.py`、远程 `lead_command_op`（5 元组绑定/T0–T3/状态机/暂停/急停/接管/幂等/回执 `<=1.5KB`）、Overlay 与 L1 面板 UI 控制条与编号记忆浏览。两项均待实机验收/归档，`requirements.md` 中 R43/R44 仍未勾选。

## 3. 总体架构与真实能力边界

| 组件 | 位置 | 能做什么 | 不能做什么 |
| --- | --- | --- | --- |
| 本机 Daemon | `daemon/`（FastAPI + SQLite） | 会话/任务/审阅包/Overlay WS/本地管理 API/深度 Loop/事实纠错门/R43 会话编号记忆（`session_memory.py`、`memory_api.py`、`loop_gc.py`）/R44 主 Agent 命令（`command_router.py`、`subagent_hub_bridge.py`、`lead_api.py`） | 不绕过白名单、脱敏、Kill Switch 或用户确认 |
| 本机 Stdio MCP | `mcp_bridge/server.py` | `advisor_push/pull/shadow_push/report_error/fork_session/memory/status/loop_op/control/fact_gate` 与 L1 面板工具，转发到 `127.0.0.1:28799` | 不直接改业务源码，不直接读写 SQLite；离线约 2 秒返回 `ADVISOR_DAEMON_OFFLINE` |
| 远程 MCP | `daemon/remote_mcp.py`（`127.0.0.1:28800/mcp` + OAuth 2.1） | 19 个受控工具：审阅、只读读取/搜索/项目基座、受控规划文档写入、记忆、Fork、Loop，以及 R43/R44 的 `memory_read_op`/`memory_write_op`/`lead_command_op`；只读工具 `readOnlyHint=True` 零确认弹窗 | 不暴露管理台、任意源码写入、shell/exec 或直接库访问；公网仅隧道转发 `/mcp` 与 OAuth |
| 伴生扩展 + 隔离浏览器 | `browser_bridge/`、`daemon/window_shell.py` | MV3 扩展注入 PWA Shell 工具栏，代理上传/流式/模型校验；隔离 profile（默认 CfT）离屏不抢焦点、反节流、通知静音 | 不直接写磁盘/数据库；上传经 28799，约 4MB 硬上限并做 MIME/扩展名交叉校验 |
| Hooks / 自动交接 | `hooks/hook_forwarder.mjs`、`daemon/hook_filter.py`、`daemon/auto_handoff.py` | 监听 AG hook 事件、去抖/过滤/打包、自动派发、supersede、冷却与杀开关 | 不绕过用户确认与轮次上限，不伪造 verdict |
| 深度合作 Loop | `daemon/loop_*.py` | 路线图/工单/Plan Gate/Diff Gate/验证器/工作区写锁/快照 savepoint/GC/审计；写操作受暂停开关与事实纠错门约束 | 不在未批准或无验收时静默宣称完成；Mode B 仅为可选隔离影子副本运行器 |
| Antigravity overlay / L1 面板 | `ui/overlay/`、`plugins/`、`mcp_bridge/advisor_app.html` | React 悬浮层、MCP App 面板与管理台会话视图（含 R43/R44 编号记忆浏览与主 Agent 控制条，见 `ui/overlay/src/r43_r44_logic.mjs`）；仅经本地 HTTP/WS 与 Daemon 交互 | 不把本地令牌/PIN/会话原文硬编码进静态 HTML 或发给远程模型 |

- **通信事实**：没有额外自定义 IPC 通道、命名管道或任意 HTTP 路由；只有 28799 本机 HTTP/WS、28800 `/mcp` + OAuth、Stdio MCP、hook 进程与浏览器扩展消息传递。新增 UI/工具前必须先用 `search_workspace` / `read_workspace_file` 核实已有实现。
- **外部写者与锁域**：工作区可能同时被用户与 Antigravity 编辑；Daemon 依赖 `snapshot_hash` / Git 状态检测漂移，深度 Loop 写操作用工作区锁串行化，默认 in-place savepoint，可选 Mode B shadow copy；SQLite 只允许 Daemon 单进程写。`docs/planning/*.md` 采用同目录临时文件 + `os.replace` 原子写与 `expected_sha256` 乐观锁，`CONFLICT` 表示已被人工或其他写者修改。
- **执行环境真相**：本机 CLI 子进程与 hook 以当前 OS 用户权限运行，**没有 OS 级沙箱**；插件提供的路径校验、敏感文件过滤、脱敏与 Kill Switch 属于应用层边界，不得宣称等价于容器或 OS 隔离。

## 4. 盲猜防护与事实纠错（R39 常驻机制）

- Web 端及本地顾问提任何新文件、新 IPC、新接口、新状态机、路径、数值阈值或运行态结论前，必须先通过 `get_project_context`、`search_workspace` 或 `read_workspace_file` 核实仓内是否已有同类实现；未经工具核实的符号/通道/字段/路由/文件路径/数值阈值/运行态状态/版本日期不得写成确定性施工指令，必须标注 `[待本地核实]`。事实源优先级：实时运行态与工具/源码证据 > `docs/planning/*` > `requirements.md` > 旧聊天历史；确定性事实核查结果 `fact_warnings`（`STATUS_CONFLICT` / `UNVERIFIED_METRIC` / `MISSING_PATH`）命中时必须依据证据更正并重述。
- 审阅包注入 `Project Context Summary` 与 `Submitted Files Manifest`：显式 `file_manifest` 优先，否则按 `docs/planning/02_FILE_INDEX.md` 回填 `role`，仍未命中显式标记 `unannotated`。
- Antigravity 收到方案后必须先只读核查（重复造轮子、符号/接口幻觉、历史红线冲突、假安全边界）；一旦发现事实错误禁止直接执行，也禁止悄悄改掉继续写，必须通过 `fact_gate` / `advisor_fact_gate` 开出结构化《事实纠错单》（`claim/evidence/impact/expected_fix`），实现与审批类本地写操作将被 `409 FACT_CORRECTION_BLOCKED` 硬阻断；仅在 Gemini 确认更正（`no_factual_conflict=true` + `confirmation_text` + `revised_plan_summary`）后解除。

## 5. 历史不变量红线（不可违反）

- 红线：远程 MCP 严禁写入业务源码、执行 shell/任意命令或读取白名单工作区外内容；仅允许 `write_planning_doc` 原子写 `docs/planning/*.md`（单文件 <64KB、拒绝 `..`/绝对路径/symlink、受暂停写入开关约束）。
- 红线：公网 28800 仅暴露 `/mcp` 与 OAuth 2.1；本地管理端口 28799 不得暴露公网；管理台接口仅本机 28799 + Bearer + 严格 Origin，写入动作仅由面板 UI 二次确认触发，拒绝 `valve`/`consent`/`force`/`user_confirmed` 绕过键。
- 红线：SQLite 单写者仅 Daemon；不得绕过既有迁移/备份安全流程，不破坏已有表结构与 Loop/审阅状态机。
- 红线：读取与输出必须经 `redact_secrets` / 敏感路径过滤；不得在文档、日志、prompt、测试夹具或响应中泄露 `.env`、API Key、Token、私钥、PIN、OAuth 状态或真实用户绝对路径。
- 红线：保持工作区白名单与路径校验；拒绝 `..`、工作区外绝对路径、指向工作区外的 symlink/junction、二进制/超限文件；`docs/planning` 写入严格限制在该目录内。
- 红线：不得绕过 `paused_writes` Kill Switch，不得伪造 `user_confirmed=true`，不得把 `STALE`/`ERROR`/`WARN`/`BLOCK` 当作 `PASS`，不得在事实纠错阻断未解除时继续实现；不得自动 `git commit` 或执行破坏性回滚（`checkout --`、`reset --hard`、`clean -fd`）。
- 红线：保持隔离浏览器离屏静默与不抢焦点，不允许后台事件/轮询意外弹出网页窗口；新增能力不得引入高频空闲轮询或未经审计的后台写者。
- 红线：本插件不提供 OS 级沙箱；任何方案不得把应用层白名单/脱敏/Kill Switch 描述为 OS 隔离或虚假安全保证。

## 自动维护区（AG_AUTO）

<!-- AG_AUTO:START section="project_brief" schema="v1" fingerprint="sha256:090035722d23a8a2af73713481d8baa7622dbe11402ddcbbe22f56608162fe68" -->
- 生成方式：静态扫描（无 LLM，scripts/sync_planning_docs.py）
- 安全文件数：250
- 文件集合指纹：`sha256:090035722d23a8a2af73713481d8baa7622dbe11402ddcbbe22f56608162fe68`
- 识别技术栈：Node/JavaScript, Python, SQL
- 入口候选：`requirements.txt`
- 预算折叠目录：ui:20
<!-- AG_AUTO:END section="project_brief" -->
