# 02 文件索引（FILE INDEX）

> 更新时间：2026-12-23
> 维护约定：新增/重命名关键文件、路由或导出符号时同步更新本表；路径必须为工作区相对路径且真实存在。下表同时用于上传/推送时自动回填 `file_manifest.role`（未命中会显式标为 `unannotated`）。

## 核心入口与配置

| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |
| --- | --- | --- | --- |
| `README.md` | 项目定位、核心理念/安全边界、快速开始与 R20/R22/R23/R31/R33/R21/R34/R36/R38 运维速查。 | 核心理念与边界、快速开始、测试 | 文档 |
| `requirements.md` | 需求与待办总表，保留未勾选条目与已完成条目的归档链接。 | 里程碑、待办清单、请 Gemini 回答的问题 | 需求管理 |
| `config.example.json` | 配置样例与默认字段说明（不含真实凭据）。 | allowed_workspaces、local_port、remote_port、auto_submit_mode | 配置 |
| `plugins/gemini-advisor/plugin.json` | L1 Antigravity 插件清单（无需 app.asar 补丁）。 | plugin manifest | 插件 |
| `plugins/gemini-advisor/mcp_config.json` | L1 插件 stdio MCP 启动配置。 | mcpServers、PYTHONPATH | 插件 |
| `plugins/gemini-advisor/skills/gemini-advisor/SKILL.md` | Gemini-Advisor L1 MCP App 面板使用说明。 | advisor_open_panel、advisor_app_action、MCP App | 插件 |
| `plugins/gemini-advisor/skills/ask-neon/SKILL.md` | Ask-Neon 上下文防爆与文件式交接 Skill 说明。 | ask_neon、File-Backed Handoff | 插件 |

## Daemon 核心与事实核查（R39）

| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |
| --- | --- | --- | --- |
| `daemon/main.py` | 本机 FastAPI 入口与 AdvisorDaemon 生命周期，挂载全部本机 API/WS 与桥接后端路由。 | POST /api/mcp/advisor_push、/api/mcp/advisor_control、/api/mcp/fact_gate、/api/mcp/panel_action、build_review_prompt | Daemon |
| `daemon/project_context.py` | Project Fact Base 解析、文件角色清单规范化与自动回填、有界上下文构建及只读工作区搜索。 | parse_file_index_markdown、build_context_doc_payload、normalize_file_manifest、collect_submitted_files、search_workspace_impl、recent_uploads_from_db、trim_text_preserving_redlines | 事实核查 |
| `daemon/fact_gate.py` | 事实纠错门持久化（daemon_meta）、结构化《事实纠错单》生成、阻断/确认/查询与事件审计。 | FactGateService、FactGateError、normalize_correction_items、format_correction_report、build_fact_correction_prompt | 事实核查 |
| `daemon/remote_mcp.py` | 远程 Streamable HTTP MCP 服务（28800 /mcp + OAuth 2.1）与 19 个受控工具、白名单/脱敏/只读注解。 | RemoteToolService、RemoteGuardMiddleware、build_remote_app、REMOTE_TOOL_NAMES、READ_ONLY_TOOL_ANNOTATIONS、write_planning_doc、get_project_context、search_workspace | 远程 MCP |
| `daemon/remote_auth.py` | 远程 OAuth 2.1/PKCE、令牌管理、Kill Switch 暂停写入与 Protected Resource 元数据。 | RemoteAuthManager、KillSwitch、OAuthError、WritePausedError、compute_pkce_challenge | 远程安全 |
| `daemon/redactor.py` | 敏感信息脱敏、非可信数据标签中和与随机 nonce 信封包装。 | redact_secrets、redact_value、generate_nonce、neutralize_untrusted_tags、wrap_untrusted_data、REVIEW_SECURITY_DECLARATION | 安全脱敏 |
| `daemon/git_context.py` | 构建脱敏审阅包（diff、Lockfile 摘要、Hook 过滤日志、Project Context Summary、Submitted Files Manifest）。 | GitContextBuilder、assemble_review_package、with_isolation_notice、estimate_tokens | 审阅上下文 |
| `daemon/attachments.py` | 附件元数据/MIME 校验、内存分片缓冲与脱敏组装，携带 file_manifest 到上传 payload。 | append_upload_chunk、validate_attachment_meta、AttachmentError、sanitize_filename | 附件上传 |
| `daemon/agent_control.py` | 本地 Agent 控制协议（loop_read/loop_write 等）与 overlay 代理上传，受事实纠错门与暂停开关约束。 | AgentControl、AgentControlError、_loop_write、_enforce_fact_gate、_upload_attachment | 代理控制 |
| `daemon/panel_console.py` | 管理台快照与会话详情/方案/路线图受控只读聚合，严格剥离密钥与本地令牌。 | PanelActionError、contains_forbidden_panel_key、strip_panel_secrets | 管理台 |
| `daemon/config.py` | 严格配置模型、工作区路径规范化与白名单校验。 | AdvisorConfig、load_config、normalize_workspace_path、compute_workspace_id、is_path_within | 配置安全 |
| `daemon/db.py` | SQLite 单写者连接、迁移执行、事务与审计/任务/记忆/状态存储。 | Database、DatabaseError、MigrationError、OptimisticLockError、utc_now_iso | 数据层 |
| `daemon/auth.py` | 本机运行文件、Bearer 令牌与互斥锁安全校验。 | generate_local_token、extract_bearer_token、validate_local_host、default_runtime_path、RuntimeSecurityError | 本机安全 |

## 深度合作、自动交接与外部集成

| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |
| --- | --- | --- | --- |
| `daemon/loop_orchestrator.py` | 深度合作状态机编排，含 Plan Gate、路线图/工单、审批/放行/验收与事实纠错门早阻断。 | LoopOrchestrator、LoopError、handle_write_op | 深度合作 |
| `daemon/loop_executor.py` | Mode A/Mode B 工单执行、工作区写锁与环境净化。 | LoopExecutor、WorkspaceWriteLock、LoopExecutionError、apply_mode_a_order、validate_mode_b_order | 深度合作 |
| `daemon/loop_verifier.py` | 工单验证命令安全校验、路径保护与高风险识别。 | is_protected_path、is_sensitive_path、is_high_risk_file、auto_escalate_risk | 深度合作 |
| `daemon/loop_policy.py` | 自动放行顺序与批处理就绪度确定性策略。 | evaluate_auto_order、evaluate_batch_readiness、AutoPolicyDecision | 深度合作 |
| `daemon/loop_autonomy.py` | 无人值守授权范围、权限审计与计划阶段解析。 | AutonomyManager、AutonomyAuthority | 深度合作 |
| `daemon/loop_workspace.py` | 工作区保存点、影子副本沙盒与路径安全读写。 | LoopWorkspace、ShadowSandboxManager、LoopWorkspaceError | 深度合作 |
| `daemon/loop_store.py` | 深度 Loop 的 SQLite 状态存取与审计。 | LoopStore、LoopStoreError | 深度合作 |
| `daemon/loop_decisions.py` | R31 重大决策点校验、摘要哈希与推荐项。 | validate_decision_points、decision_payload_sha256、recommended_option | 深度合作 |
| `daemon/loop_gc.py` | 保存点/上下文归档回滚式垃圾回收（默认 dry-run）。 | LoopGC、LoopGCError | 深度合作 |
| `daemon/loop_ledger.py` | 阶段账本压缩与封存摘要。 | apply_ledger_patch、compact_ledger_to_budget、seal_phase_summary | 深度合作 |
| `daemon/loop_context_slim.py` | 上下文瘦身（diff 过滤、AST 骨架、token 估算）。 | SlimDiffResult、FileSkeleton、estimate_tokens_mixed | 深度合作 |
| `daemon/loop_compact_verdict.py` | 紧凑 verdict 解析、补拉文件请求与执行器反馈格式化。 | CompactReview、parse_compact_review、map_compact_to_verdict、validate_need_files | 深度合作 |
| `daemon/loop_blocker_classifier.py` | 阻塞原因确定性分类与处置建议。 | classify_blocker、BlockerDecision | 深度合作 |
| `daemon/plan_reviewer.py` | 隔离上下文方案审查 / 挑毛病后端、输出脱敏与审查管理。 | PlanReviewManager、CallableReviewerBackend、SubprocessReviewerBackend、fixed_system_prompt | 方案审查 |
| `daemon/plan_graph/store.py` | 2D 计划图状态持久化、历史回放与迁移。 | PlanGraphStore、default_state、replay_history | 计划图 |
| `daemon/plan_graph/bridge.py` | 路线图/阶段到计划图节点的桥接与绑定上下文。 | PlanGraphBridge、map_phase_state_to_status、seed_from_roadmap | 计划图 |
| `daemon/plan_graph/projector.py` | 计划图视图投影（聚焦/折叠/摘要）。 | project_view、build_focus_view、build_collapsed_view、summarize_view | 计划图 |
| `daemon/plan_graph/renderer.py` | 原生泳道 SVG 渲染与防抖渲染器。 | NativeSwimlaneSvgRenderer、DebouncedPlanGraphRenderer | 计划图 |
| `daemon/plan_graph/validator.py` | 计划图节点/边/补丁校验与环检测。 | normalize_nodes、build_edges、detect_cycle_edges、validate_patch | 计划图 |
| `daemon/auto_handoff.py` | 自动交接队列、幂等/去重、缓存预热、冷却与最大轮次控制。 | AutoHandoffManager、handoff_summary | 自动交接 |
| `daemon/hook_filter.py` | 外部 hook 事件归一化、过滤、去抖/合并与错误摘要提取。 | HookFilter、HookClassification、HookFilterError | Hook 接入 |
| `daemon/fork_engine.py` | 会话 Fork 血缘、Gemini chat URL 校验与 6 要素快照。 | ForkEngine、validate_gemini_chat_url、InvalidForkPayloadError | 会话交接 |
| `daemon/verdict_validator.py` | 结构化裁决 schema 校验与 Loop action 约束。 | VerdictValidator、ValidatedVerdict、validate_verdict_payload | 裁决校验 |
| `daemon/memory_store.py` | 项目长期记忆校验、噪声拒绝与存取。 | MemoryStore、MemoryValidationError、MemoryNotFoundError | 项目记忆 |
| `daemon/snapshot_manager.py` | 工作区文件/快照安全读取、路径逃逸与 symlink 防护。 | resolve_inside_workspace、validate_relative_path、PathEscapeError、SymlinkEscapeError | 快照安全 |
| `daemon/ask_neon.py` | Ask-Neon 确定性输出截断、File-Backed Handoff 与原子工单校验。 | estimate_tokens、truncate_to_tokens、HandoffError、TicketValidationError | Ask-Neon |
| `daemon/turn_scheduler.py` | 多会话轮次排队、会话标识归一化与退避计算。 | normalize_queue_state、validate_bridge_tuple、backoff_delay_for_attempt | 会话调度 |
| `daemon/model_policy.py` | 默认最高级模型/思考强度选择与页面实际值校验。 | select_consult_model、enforce_policy_matches、build_model_policy | 模型策略 |
| `daemon/overlay_hub.py` | Overlay WebSocket 会话绑定、定向过滤与影子检查点缓存。 | OverlayHub、OverlayStore、ShadowCheckpointCache | 悬浮层通信 |
| `daemon/window_shell.py` | 隔离浏览器/PWA 窗口壳、离屏静默、DWM 与启动参数控制。 | WindowShellManager、build_r7_chrome_args、clamp_rect_to_work_area | 窗口壳 |
| `daemon/tunnel_manager.py` | Tailscale/Cloudflare 隧道生命周期、状态与闲置超时。 | TunnelManager、TunnelError、TunnelNotInstalledError | 远程隧道 |
| `daemon/workspace_diff.py` | 本机工作区 diff 收集、敏感分区过滤与脱敏。 | collect_redacted_workdir_diff | 工作区差异 |
| `daemon/patch_watcher.py` | Antigravity overlay 补丁状态后台巡检与退避熔断。 | OverlayPatchWatcher | 补丁恢复 |
| `daemon/ag_host_adapter.py` | Antigravity 安装目录/ASAR 探测、版本与 fuse 检查。 | resolve_install_root、parse_asar_header、read_antigravity_version、inspect_electron_fuses | 宿主适配 |
| `daemon/perf_trace.py` | 本地性能轨迹与 100ms 事件循环审计（AG_PERF_TRACE 门控）。 | perf trace 记录与汇总 | 性能诊断 |
| `daemon/capability_probe.py` | 宿主/浏览器能力探测与兼容诊断。 | 能力探测辅助 | 宿主适配 |

## MCP 桥、Hook、浏览器扩展与前端

| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |
| --- | --- | --- | --- |
| `mcp_bridge/server.py` | 本地 Stdio MCP 服务与全部 advisor_* 工具转发，含 L1 面板工具和事实纠错门工具。 | advisor_push、advisor_pull、advisor_control、advisor_fact_gate、advisor_open_panel、advisor_app_action、_safe_call | 本机 MCP |
| `mcp_bridge/advisor_app.html` | 自包含 L1 MCP App 面板，含管理台分区、分会话详情/方案/路线图与安全 Markdown 渲染。 | 管理台、会话选择器、详细数据、方案、路线图 | L1 面板 |
| `hooks/hook_forwarder.mjs` | Antigravity hook 异步转发器（Node stdlib，快速失败与熔断）。 | hook forwarder CLI | Hook 接入 |
| `hooks/hook_forwarder.py` | Python 版 hook 转发与运行文件/熔断兼容实现。 | 运行文件解析、熔断、日志 | Hook 接入 |
| `browser_bridge/manifest.json` | Gemini PWA MV3 伴生扩展清单。 | MV3 manifest | 浏览器扩展 |
| `browser_bridge/background.js` | 扩展后台：单 Gemini 标签、模型校验、PWA 工具栏转发与工作区 Diff 请求。 | resolveTargetTab、enforceSingleGeminiTab、AG_ADVISOR_GET_WORKDIR_DIFF | 浏览器扩展 |
| `browser_bridge/content.js` | 页面内注入 PWA Shell 工具栏、上传/流式增量/停止与草稿保护。 | Shadow DOM 工具条、流式抑制、附件注入 | 浏览器扩展 |
| `browser_bridge/shell_focus.css` | 受控 PWA 窗口的 focused 皮肤与工具栏样式。 | html[data-ag-shell="focused"] 样式 | 浏览器扩展 |
| `browser_bridge/binding_state.js` | Chat URL 绑定状态机共享逻辑（UMD）。 | evaluateChatUrlBinding、BindingStateMachine | 浏览器扩展 |
| `browser_bridge/media_guard.js` | R9 内存瘦身：MAIN world 媒体设备权限拒绝守卫，避免隐藏页拉起视频捕获服务进程。 | navigator.mediaDevices 拒绝桩（enumerateDevices/getUserMedia/getDisplayMedia） | 浏览器扩展 |
| `ui/overlay/src/main.jsx` | Antigravity 渲染进程内悬浮层主 UI，含深度面板、路线图、审阅与流式展示。 | Overlay app、深度/日常模式切换、插话条 | 悬浮层 |
| `ui/overlay/src/loop/loop_view_model.mjs` | 深度合作面板确定性视图模型与阶段状态映射。 | loop view model helpers | 悬浮层 |
| `ui/overlay/src/session_isolation.mjs` | 跨会话消息过滤与排队展示逻辑。 | 会话隔离/排队辅助 | 悬浮层 |
| `ui/overlay/src/panel_console.mjs` | L1 面板管理台共享纯逻辑（会话视图/路由/安全约束）。 | 管理台纯函数与请求门控 | L1 面板 |
| `ui/overlay/src/overlay_logic.mjs` | 悬浮球/悬浮窗纯逻辑（位置、菜单、外观、状态）。 | 悬浮层纯逻辑辅助 | 悬浮层 |
| `ui/overlay/src/markdown.mjs` | 安全 Markdown 渲染（纯 DOM/转义，无危险 HTML 注入）。 | 安全 Markdown renderer | 悬浮层 |
| `ui/overlay/src/bundle_version.mjs` | overlay bundle 构建版本标记。 | 版本常量 | 悬浮层构建 |
| `ui/shared/design_tokens.css` | v2 灰白色毛玻璃与降级主题共享设计 token。 | data-theme、data-glass 样式 token | 前端样式 |
| `ui/app.py` | 旧版 PySide6 宿主入口，已弃用（不再启动，历史源码）。 | Legacy UI app | 旧版 UI |
| `ui/orb_widget.py` | 旧版 PySide6 悬浮球窗口，已弃用（不再启动，历史源码）。 | Orb widget | 旧版 UI |
| `ui/state_store.py` | 旧版 UI 状态缓存与同步，已弃用（不再启动，历史源码）。 | UI state store | 旧版 UI |
| `ui/ws_client.py` | 旧版 UI 的本地 WebSocket 客户端，已弃用（不再启动，历史源码）。 | WS client | 旧版 UI |
| `ui/window_tracker.py` | 旧版 UI 窗口跟踪辅助，已弃用（不再启动，历史源码）。 | window tracker | 旧版 UI |

## 脚本与测试

| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |
| --- | --- | --- | --- |
| `scripts/start_advisor.py` | 启动/复用 Daemon 并执行 overlay 补丁 preflight 的启动器；仅内嵌 overlay / --no-ui。 | 启动器 CLI、--no-ui、--headless | 运维脚本 |
| `scripts/daemon_ctl.py` | 脱离当前 shell 管理 Daemon（start/restart/stop/status、--backup-db）。 | start/restart/stop/status、launch_detached_windows | 运维脚本 |
| `scripts/status_snapshot.py` | 输出 git/Daemon/overlay patch/bridge/队列/未勾需求等紧凑状态快照。 | --workspace、状态快照 CLI | 运维脚本 |
| `scripts/archive_requirements.py` | 确定性把已完成 requirements 原文归档到 docs/requirements_archive.md（支持 dry-run/check/apply/restore）。 | --dry-run、--check、--apply、--restore | 需求工具 |
| `scripts/ask_neon.py` | Ask-Neon CLI（prompt/run/tickets/progress/resume 与文件回执）。 | prompt、run、tickets、progress、resume | Ask-Neon |
| `scripts/perf_probe.py` | A0–A5 性能基线与审计探针。 | --matrix、--rounds、tier_definitions、evaluate_credibility_gate | 性能探针 |
| `scripts/provision_cft.py` | 下载/校验/安装 Chrome for Testing 与 ACL 修复。 | provision、check_install、main | 浏览器部署 |
| `scripts/patch_ag_workbench.py` | Antigravity overlay 补丁安全应用/恢复与备份管理。 | PatchError、apply_patch、restore_patch | 补丁工具 |
| `scripts/register_patch_task.py` | 注册/移除 Windows overlay 补丁巡检计划任务。 | --dry-run、--install、--remove | 补丁工具 |
| `scripts/ag_compat_probe.py` | Antigravity 宿主兼容性探测。 | compat probe CLI | 诊断脚本 |
| `scripts/e2e_pwa_shell_verify.py` | PWA 外壳聚焦 pytest、CPU 采样与报告合并验收脚本。 | E2E 验证 CLI | 验收脚本 |
| `scripts/probe_pwa_shell.py` | 未跟踪的开发调试探针，不属于运行时提交面，请勿删除。 | probe CLI | 调试探针 |
| `tests/test_gemini_reality_check.py` | R39 事实基座/搜索/manifest/事实纠错门/远程 E2E 回归测试（8 项）。 | pytest 用例 | 测试 |
| `tests/test_planning_docs.py` | 受控规划文档写入/读取/乐观锁/路径/symlink/暂停写入与注解测试。 | pytest 用例 | 测试 |
| `tests/test_remote_tool_annotations.py` | 远程 14 工具 camelCase annotations 与扁平 schema 校验。 | EXPECTED_ANNOTATIONS | 测试 |
| `tests/test_r38_session_console.py` | L1 管理台动作白名单、Origin/令牌、会话视图与 Markdown 安全测试。 | pytest 用例 | 测试 |
| `tests/test_core_engine.py` | 核心引擎：数据库、裁决校验、审阅包、脱敏与安全声明测试。 | pytest 用例 | 测试 |
| `tests/test_dual_mcp.py` | 本机/远程 MCP 工具契约、静态 HTML、面板与兼容测试。 | pytest 用例 | 测试 |
| `tests/test_overlay_shadow.py` | 远程 MCP、Overlay 阴影检查点与数据请求全链路测试。 | pytest 用例 | 测试 |
| `tests/test_r8_security_boundaries.py` | 工作区逃逸、敏感路径、上传上限/MIME 与脱敏边界测试。 | pytest 用例 | 测试 |
| `tests/js/r38_console_session_view.test.mjs` | L1 管理台会话视图与安全 Markdown 的 JS 单测。 | node --test 用例 | JS 测试 |

## 文档

| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |
| --- | --- | --- | --- |
| `docs/planning/00_PROJECT_BRIEF.md` | 常驻项目事实基座：未完成需求、架构边界、红线与纠错机制。 | 历史不变量红线、架构与执行通道边界 | 事实基座 |
| `docs/planning/01_CURRENT_PHASE.md` | 当前阶段 R39 目标、工具契约、锁域与验收标准。 | get_project_context、search_workspace、file_manifest、fact_gate | 事实基座 |
| `docs/planning/02_FILE_INDEX.md` | 本文件：关键本地文件与近期递交文件固定列索引表。 | 准确相对路径、基本作用、核心导出符号/路由、所属模块 | 事实基座 |
| `docs/AGENTS_TEMPLATE.md` | 供受管项目 AGENTS.md 使用的双端 MCP 协作约定模板。 | 标准审阅流程、安全红线 | 文档 |
| `docs/GEMINI_GEM_PROMPT.md` | Gemini 远程 MCP Custom App / Skill 系统提示词。 | 远程工具清单、审阅流程、禁止事项 | 文档 |
| `docs/requirements_archive.md` | 已完成需求原文与归档锚点（requirements.md 链接目标）。 | requirement-archive 标记与锚点 | 需求归档 |
| `docs/overlay_capability_matrix.md` | 悬浮球能力覆盖与例外 fallback 清单。 | 覆盖矩阵、例外清单 | 文档 |
| `docs/OVERLAY_IMPLEMENTATION_PLAN.md` | 内嵌悬浮层实施与运维说明。 | 实施与运维说明 | 文档 |
| `docs/HOST_COMPATIBILITY.md` | Antigravity 宿主兼容与低维护架构说明。 | 兼容性说明 | 文档 |
| `docs/FEASIBILITY_REPORT.md` | 项目可行性报告。 | 可行性分析 | 文档 |
| `browser_bridge/README.md` | Gemini PWA 伴生扩展安装与行为说明。 | 扩展安装说明 | 文档 |

## R43/R44 编号记忆与主 Agent 命令（2026-12-23）

| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |
| --- | --- | --- | --- |
| `daemon/session_memory.py` | R43 分会话编号化项目记忆核心：原子编号写入、乐观锁、有界读取、归档与旧 `.agent/plans` 指针导入。 | SessionMemoryService、render_doc_markdown、parse_doc_markdown、MemoryConflictError | R43 编号记忆 |
| `daemon/memory_api.py` | R43 记忆 API 请求解析与工作区/服务装配，转发给 SessionMemoryService。 | handle_memory_docs_request、get_session_memory_service、MemoryApiError | R43 编号记忆 |
| `daemon/loop_gc.py` | Loop 产物与归档 GC：按时间/配额回收 shadow/savepoint 与过期产物并安全清理。 | LoopGC、LoopGCError | R43 编号记忆 |
| `daemon/command_router.py` | R44 主 Agent 受控命令路由：5 元组绑定、T0–T3 分级、状态机、幂等与重启 RUNNING→INTERRUPTED。 | CommandRouter、LeadCommandError | R44 主 Agent |
| `daemon/subagent_hub_bridge.py` | R44 命令执行桥：Subagent Hub 与本地队列拉取双通道执行、超时与结果校验。 | LeadExecutionBridge、BridgeError | R44 主 Agent |
| `daemon/lead_api.py` | R44 本地 lead API：处理 `/api/lead/*` 与 `/api/mcp/lead_command_op`，输出 <=1536 字节紧凑回执。 | handle_lead_request、get_lead_runtime、_fit_receipt | R44 主 Agent |
| `daemon/migrations/012_r43_r44_memory_and_lead.sql` | SQLite 迁移 012：建 memory_sessions/memory_docs/lead_commands/lead_command_events 表并设 user_version=12。 | memory_sessions、memory_docs、lead_commands、lead_command_events、PRAGMA user_version=12 | R43/R44 迁移 |
| `ui/overlay/src/r43_r44_logic.mjs` | Overlay/L1 面板 R43/R44 纯逻辑：编号记忆浏览格式化、命令回执摘要与控制条按钮派生。 | R44_MEMORY_KINDS、formatMemoryIndexView、buildMemoryReadView、deriveLeadControlButtons、formatLeadReceipt | R43/R44 UI |
| `tests/test_r43_r44_schema.py` | R43/R44 配置键、迁移 012 与表结构校验测试。 | pytest 用例 | 测试 |
| `tests/test_r43_session_memory.py` | R43 会话记忆服务编号写入、乐观锁与有界读取测试。 | pytest 用例 | 测试 |
| `tests/test_r43_archive_compat.py` | R43 归档/GC 与旧 `.agent/plans` 指针兼容导入测试。 | pytest 用例 | 测试 |
| `tests/test_r43_mcp_read_write.py` | R43 远程 MCP memory_read_op/memory_write_op 读写边界测试。 | pytest 用例 | 测试 |
| `tests/test_r43_memory_api.py` | R43 本地 `/api/memory/docs` 与记忆 API 路由测试。 | pytest 用例 | 测试 |
| `tests/test_r43_project_context.py` | R43 项目上下文注入编号记忆与预算截断测试。 | pytest 用例 | 测试 |
| `tests/test_r44_command_router.py` | R44 命令路由、5 元组绑定/分级/状态机与存储测试。 | pytest 用例 | 测试 |
| `tests/test_r44_execution_bridge.py` | R44 执行桥双通道选择、hub/local 执行、超时与校验测试。 | pytest 用例 | 测试 |
| `tests/test_r44_lead_api.py` | R44 本地 lead API 路由与 Overlay 控制钩子测试。 | pytest 用例 | 测试 |
| `tests/test_r44_remote_lead.py` | R44 远程 MCP lead_command_op 契约与安全约束测试。 | pytest 用例 | 测试 |
| `tests/js/r43_r44_ui.test.mjs` | Overlay R43/R44 编号记忆与控制条逻辑的 JS 单测。 | node --test 用例 | JS 测试 |

## 自动维护区（AG_AUTO）

<!-- AG_AUTO:START section="file_index" schema="v1" fingerprint="sha256:090035722d23a8a2af73713481d8baa7622dbe11402ddcbbe22f56608162fe68" -->
> 自动扫描（静态分析，无 LLM） · 指纹：`sha256:090035722d23a8a2af73713481d8baa7622dbe11402ddcbbe22f56608162fe68` · 不含凭据/二进制/越界符号链接。

| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |
| --- | --- | --- | --- |
| `README.md` | 项目定位、核心理念/安全边界、快速开始与 R20/R22/R23/R31/R33/R21/R34/R36/R38 运维速查。 | Antigravity Advisor, 核心理念与边界, 目录结构, 快速开始, 启动/复用 Daemon，并执行 Antigravity 内嵌悬浮层补丁 preflight, 仅管理 Daemon（不触碰 Antigravity、不启动 UI） | 根目录 |
| `requirements.txt` | [待补充作用] | — | 根目录 |
| `browser_bridge/README.md` | Gemini PWA 伴生扩展安装与行为说明。 | Antigravity Advisor · Gemini PWA 伴生扩展（MV3）, 功能, PWA Shell 模式, 页内工具栏, 提示槽（Notice Slot）, Phase 2B：`plan_handoff` 与动作卡 | browser_bridge |
| `MASTER_PLAN.md` | Antigravity 独立顾问协作系统 — 完整工程实施规范（SPEC v3.1） | Antigravity 独立顾问协作系统 — 完整工程实施规范（SPEC v3.1）, 0. Agent 执行总纪律（红线清单，违反即返工）, 1. 总体架构、技术栈锁定与能力可行性, 1.1 双端口物理隔离架构图, 1.2 技术栈锁定（禁止擅自更换）, 1.3 相对 SPEC v3.0 的精确变更清单（删 / 留 / 改 / 增） | 根目录 |
| `SPEC_V3_1.md` | Antigravity × Gemini 双端 MCP 独立顾问系统 — 工程实施规范（SPEC v3.1） | Antigravity × Gemini 双端 MCP 独立顾问系统 — 工程实施规范（SPEC v3.1）, 0. Agent 执行红线清单（违反任一条即判返工）, 1. 技术栈锁定与核心模块职责, 1.1 目录结构（唯一权威清单） | 根目录 |
| `handoff.md` | 会话交接卡（2026-12-19 04:31） | 会话交接卡（2026-12-19 04:31）, 基本信息, 关键约束, 已完成（前序窗口 + 本窗口）, 尚未完成（下一步按序）, 关键代码位置参考 | 根目录 |
| `requirements.md` | 需求与待办总表，保留未勾选条目与已完成条目的归档链接。 | Gemini-Advisor 需求与待办清单 (requirements.md), 一、已完成（里程碑）, 二、待办（2026-12-17 23:17 实机反馈） | 根目录 |
| `.gitignore` | Python / test caches | — | 根目录 |
| `config.example.json` | 配置样例与默认字段说明（不含真实凭据）。 | — | 根目录 |
| `config.json` | [待补充作用] | — | 根目录 |
| `browser_bridge/background.js` | 扩展后台：单 Gemini 标签、模型校验、PWA 工具栏转发与工作区 Diff 请求。 | — | browser_bridge |
| `browser_bridge/binding_state.js` | Chat URL 绑定状态机共享逻辑（UMD）。 | — | browser_bridge |
| `browser_bridge/content.js` | 页面内注入 PWA Shell 工具栏、上传/流式增量/停止与草稿保护。 | — | browser_bridge |
| `browser_bridge/media_guard.js` | R9 内存瘦身：MAIN world 媒体设备权限拒绝守卫，避免隐藏页拉起视频捕获服务进程。 | — | browser_bridge |
| `browser_bridge/notification_guard.js` | [待补充作用] | — | browser_bridge |
| `browser_bridge/popup.js` | [待补充作用] | — | browser_bridge |
| `daemon/__init__.py` | Antigravity x Gemini dual-MCP independent advisor daemon package. Phase 1 core… | — | daemon |
| `daemon/advisor_lead.py` | REQ-010: Gemini-lead (BOSS) coordinator on the local daemon side. Bridges the l… | HUB_RUNTIME_MAX_BYTES, LOOPBACK_HOSTS, HUB_LEAD_ENTER_TIMEOUT_SEC, HUB_DEFAULT_TIMEOUT_SEC, HUB_WAKE_TIMEOUT_SEC, AdvisorHubError, HubRuntime, default_hub_runtime_path, discover_hub_runtime, HubAdvisorClient, _find_forg… | daemon |
| `daemon/ag_host_adapter.py` | Antigravity 安装目录/ASAR 探测、版本与 fuse 检查。 | ELECTRON_FUSE_SENTINEL, FUSE_EMBEDDED_ASAR_INTEGRITY, FUSE_ONLY_LOAD_FROM_ASAR, _FUSE_TRUE, _FUSE_FALSE, _dedupe, candidate_install_roots, _looks_like_install_root, resolve_install_root, locate_install_targets, parse_as… | daemon |
| `daemon/agent_control.py` | 本地 Agent 控制协议（loop_read/loop_write 等）与 overlay 代理上传，受事实纠错门与暂停开关约束。 | _COMMON_CONTEXT_KEYS, _META_KEYS, _LOOP_WRITE_ALLOWED_KEYS, _LOOP_READ_ALLOWED_KEYS, _NON_LOOP_ACTIONS, _ALL_KNOWN_ACTIONS, _AGENT_LOCAL_ONLY_AUTONOMY_ACTIONS, _AGENT_LOCAL_ONLY_OTHER_ACTIONS, AgentControlError, AgentCo… | daemon |
| `daemon/ask_neon.py` | Ask-Neon 确定性输出截断、File-Backed Handoff 与原子工单校验。 | DEFAULT_PLAN_DIRNAME, DEFAULT_TASKS_DIRNAME, DEFAULT_PROGRESS_RELPATH, DEFAULT_MAX_RECEIPT_TOKENS, MIN_RECEIPT_TOKENS, MAX_RECEIPT_TOKENS, DEFAULT_TICKET_MAX_LINES, DEBUG_MAX_CHARS, MAX_CODE_BLOCK_LINES, HANDOFF_TRIGGER… | daemon |
| `daemon/attachments.py` | 附件元数据/MIME 校验、内存分片缓冲与脱敏组装，携带 file_manifest 到上传 payload。 | MAX_INLINE_UPLOAD_BYTES, MAX_CHUNK_BASE64_CHARS, MAX_UPLOAD_CHUNKS, MAX_PENDING_UPLOADS, UPLOAD_BUFFER_TTL_SECONDS, IMAGE_MIMES, TEXT_MIMES, DOCUMENT_MIMES, ALLOWED_MIMES, _ALLOWED_MIME_ALIASES, _EXTENSION_MIME, _UPLOAD… | daemon |
| `daemon/auth.py` | 本机运行文件、Bearer 令牌与互斥锁安全校验。 | PROTOCOL_VERSION, DEFAULT_HOST, WS_AUTH_TIMEOUT_SECONDS, AuthError, LockAcquisitionError, RuntimeFileError, RuntimeSecurityError, default_advisor_home, default_runtime_path, utc_now_iso, generate_local_token, extract_be… | daemon |
| `daemon/auto_handoff.py` | 自动交接队列、幂等/去重、缓存预热、冷却与最大轮次控制。 | ACTIVE_UNSUBMITTED_STATES, RECOVERABLE_STATES, IN_FLIGHT_STATES, TERMINAL_STATES, handoff_summary, _parse_iso_epoch, AutoHandoffManager | daemon |
| `daemon/capability_probe.py` | 宿主/浏览器能力探测与兼容诊断。 | _utc_now_iso, _probe_version, _executor_model_hint, classify_executor_tier, recommended_slice_limits, probe_executor_profile, safe_profile_for_display, TIER1_PROBE_VERSION, TIER1_SAMPLE_CODE, TIER1_TASK, tier1_profile_h… | daemon |
| `daemon/command_router.py` | R44 主 Agent 受控命令路由：5 元组绑定、T0–T3 分级、状态机、幂等与重启 RUNNING→INTERRUPTED。 | COMMAND_KINDS, WRITE_COMMAND_KINDS, TERMINAL_STATUSES, VERIFY_CMD_WHITELIST, FORBIDDEN_PATHS, FORBIDDEN_PREFIXES, HIGH_RISK_NAMES, HIGH_RISK_PREFIXES, META_PAUSED, META_OWNER, META_TAKEOVER_HASH, SHELL_META_RE, GIT_FORB… | daemon |
| `daemon/config.py` | 严格配置模型、工作区路径规范化与白名单校验。 | DEFAULT_GEM_URL_PLACEHOLDER, GEMINI_APP_PREFIX, ConfigError, WorkspaceNotAllowedError, normalize_workspace_path, compute_workspace_id, compute_hub_workspace_id, is_path_within, RedactorConfig, GitContextConfig, MemoryCo… | daemon |
| `daemon/contracts.py` | Frozen protocol contracts for Antigravity x Gemini advisor (SPEC v3.1). This mo… | PROTOCOL_VERSION, ReviewState, VerdictType, OrbState, AutoSubmitMode, AUTO_SUBMIT_AUTO_MODES, normalize_auto_submit_mode, HandoffState, TriggerType, LogType, ForkSourceType, MemoryCategory, MemorySource, RemoteVerdict | daemon |
| `daemon/db.py` | SQLite 单写者连接、迁移执行、事务与审计/任务/记忆/状态存储。 | DatabaseError, MigrationError, OptimisticLockError, RecordNotFoundError, DuplicateRecordError, utc_now_iso, _enum_value, _require_nonempty_str, _optional_str, _require_int, _require_bool_int, _serialize_json, Database | daemon |
| `daemon/directive_store.py` | REQ-010: local SQLite store for Gemini-lead directives, reports, facts, and sco… | DIRECTIVE_KINDS, PERMISSION_MODES, TARGET_DRIVERS, REPORT_STATUSES, TERMINAL_STATUSES, AGENT_SURFACE_ALLOWED_MODES, COLLAB_MODES, DIRECTIVE_MAX_TTL_SECONDS, DIRECTIVE_DEFAULT_TTL_SECONDS, FACTS_MAX_BYTES, FACTS_MAX_TTL_… | daemon |
| `daemon/fact_checker.py` | Deterministic, read-only fact checks for Gemini advisory answers (R39 follow-up… | UNVERIFIED_MARKER, _QUOTE_OR_NEGATION_MARKERS, _PATCHED_FALSE_RE, _UP_TO_DATE_FALSE_RE, _OFFLINE_PATCH_RE, _OFFLINE_PATCH_SKIP_MARKERS, _UNIT_THRESHOLD_RE, _CONTEXT_THRESHOLD_RE, _KEYWORD_METRIC_RE, _PATH_CANDIDATE_RE,… | daemon |
| `daemon/fact_gate.py` | 事实纠错门持久化（daemon_meta）、结构化《事实纠错单》生成、阻断/确认/查询与事件审计。 | FACT_GATE_META_INDEX, FACT_GATE_META_PREFIX, FACT_GATE_ACTIVE_PREFIX, MAX_CORRECTION_ITEMS, MAX_ITEM_FIELD_CHARS, MAX_SUMMARY_CHARS, MAX_CONFIRMATION_CHARS, MAX_INDEX_IDS, FactGateError, _utc_now_iso, _clean_text, norma… | daemon |
| `daemon/file_analysis_offload.py` | R47: read-only file analysis offload to low-cost / free external workers. This… | PROMPT_VERSION, ALLOWED_FOCUS_DIMENSIONS, ALLOWED_DEPTHS, ALLOWED_OUTPUT_MODES, ALLOWED_STATUSES, ALLOWED_SEVERITIES, MAX_QUESTIONS, MAX_QUESTION_CHARS, SMALL_BATCH_BYTES, MAX_FILE_LINES, CHUNK_OVERLAP_LINES, SKIP_DIRS,… | daemon |
| `daemon/fork_engine.py` | 会话 Fork 血缘、Gemini chat URL 校验与 6 要素快照。 | ForkError, InvalidGeminiUrlError, InvalidForkPayloadError, validate_gemini_chat_url, _canonical_json, _parse_json_object, _cap_text, ForkEngine | daemon |
| `daemon/git_context.py` | 构建脱敏审阅包（diff、Lockfile 摘要、Hook 过滤日志、Project Context Summary、Submitted Files Manifest）。 | LOCKFILE_MANIFESTS, _LOCKFILE_MANIFESTS_LOWER, _SOURCE_EXTENSIONS, _CONFIG_EXTENSIONS, _GENERATED_SUFFIXES, _GENERATED_DIRS, _TEST_DIR_NAMES, _utc_now_iso, ISOLATION_NOTICE, with_isolation_notice, estimate_tokens, _sha2… | daemon |
| `daemon/hook_filter.py` | 外部 hook 事件归一化、过滤、去抖/合并与错误摘要提取。 | HOOK_DEBOUNCE_SECONDS, MAX_ERROR_LINES, MAX_ERROR_CHARS, MAX_PATH_ITEMS, MAX_INTENT_CHARS, MAX_QUESTION_CHARS, BUSINESS_EVENT_WHITELIST, KEY_EVENTS, ERROR_EVENTS, _RAW_EVENT_ALIASES, _SUPPORTED_RAW_EVENTS, _EDIT_TOOL_HI… | daemon |
| `daemon/lead_api.py` | R44 本地 lead API：处理 `/api/lead/*` 与 `/api/mcp/lead_command_op`，输出 <=1536 字节紧凑回执。 | _RUNTIME_LOCK, _RUNTIME_FALLBACK, _ACTION_ALIASES, _MEMORY_ALIASES, _CONTROL_ACTIONS, LeadApiError, get_lead_runtime, _parse_json_field, _command_public, _event_public, _compact_bytes, _fit_receipt, _kill_switch_paused,… | daemon |
| `daemon/loop_autonomy.py` | 无人值守授权范围、权限审计与计划阶段解析。 | AUTONOMY_AUTH_SOURCE, AUTONOMY_ISSUED_VIA, AUTONOMY_DRIVER_ACTOR, AUTONOMY_STATUS_ACTIVE, AUTONOMY_STATUS_PAUSED_USER, AUTONOMY_STATUS_PAUSED_BLOCKER, AUTONOMY_STATUS_COMPLETED, AUTONOMY_STATUS_CANCELLED, AUTONOMY_STATU… | daemon |
| `daemon/loop_blocker_classifier.py` | 阻塞原因确定性分类与处置建议。 | AUTH_OR_CREDENTIAL_MISSING, PRIVILEGE_OR_RISK_ESCALATION, SCOPE_OR_PLAN_DRIFT, DESTRUCTIVE_OR_IRREVERSIBLE, AMBIGUITY_OR_CONFLICT, RETRY_BUDGET_EXHAUSTED, SECURITY_OR_POLICY_BLOCK, USER_CHECKPOINT_HIT, MAJOR_DECISION_RE… | daemon |
| `daemon/loop_compact_verdict.py` | 紧凑 verdict 解析、补拉文件请求与执行器反馈格式化。 | COMPACT_VERDICTS, MAX_BLOCKERS, MAX_NEED_FILES, MAX_BLOCKER_LOC_CHARS, MAX_BLOCKER_TEXT_CHARS, MAX_RATIONALE_CHARS, MAX_PULL_SPAN_LINES, MAX_PULL_ROUND_LINES, MAX_PULL_ROUNDS_PER_TASK, MAX_PULL_REQUESTS_PER_ROUND, Compa… | daemon |
| `daemon/loop_context_slim.py` | 上下文瘦身（diff 过滤、AST 骨架、token 估算）。 | LOCKFILE_NAMES, LOCKFILE_SUFFIXES, GENERATED_SUFFIXES, GENERATED_MARKERS, PYTHON_SUFFIXES, CJK_RE, HUNK_RE, estimate_tokens_mixed, SlimDiffResult, _norm_path, _path_from_diff_header, _split_diff_sections, _is_lockfile,… | daemon |
| `daemon/loop_decisions.py` | R31 重大决策点校验、摘要哈希与推荐项。 | MAX_DECISIONS_PER_ROADMAP, MAX_OPTIONS_PER_DECISION, MIN_OPTIONS_PER_DECISION, TRIGGER_POINTS, CATEGORIES, DECISION_FIELDS, OPTION_FIELDS, DECISION_ID_RE, OPTION_ID_RE, _SHELL_OR_SECRET_RE, ACTIVE_DECISION_STATUSES, can… | daemon |
| `daemon/loop_executor.py` | Mode A/Mode B 工单执行、工作区写锁与环境净化。 | LoopExecutionError, _failure, apply_mode_a_order, WorkspaceWriteLock, _SHELL_META, _profile_allowed_flags, validate_mode_b_order, _sanitize_mode_b_env, _format_mode_b_log, _manifest_changed_paths, _pretty_diff_excerpt,… | daemon |
| `daemon/loop_gc.py` | 保存点/上下文归档回滚式垃圾回收（默认 dry-run）。 | LoopGCError, _utc_now, _parse_utc, _clear_readonly_and_retry, LoopGC | daemon |
| `daemon/loop_ledger.py` | 阶段账本压缩与封存摘要。 | LedgerError, _canonical_json, _ledger_tokens, _normalize_list, _shorten_text, apply_ledger_patch, compact_ledger_to_budget, seal_phase_summary | daemon |
| `daemon/loop_orchestrator.py` | 深度合作状态机编排，含 Plan Gate、路线图/工单、审批/放行/验收与事实纠错门早阻断。 | — | daemon |
| `daemon/loop_policy.py` | 自动放行顺序与批处理就绪度确定性策略。 | AUTO_POLICY_MODES, AutoPolicyDecision, _verify_cmd_id, evaluate_auto_order, BatchReadinessDecision, CODE_SUFFIXES, SECURITY_MARKERS, _is_test_file, _is_high_risk_or_security, evaluate_batch_readiness | daemon |
| `daemon/loop_store.py` | 深度 Loop 的 SQLite 状态存取与审计。 | LoopStoreError, _canonical_json, _sha256_text, LoopStore | daemon |
| `daemon/loop_verifier.py` | 工单验证命令安全校验、路径保护与高风险识别。 | HEX64_RE, SHELL_META_RE, SAFE_ARG_RE, BUILTIN_VERIFY_IDS, MODE_A_OPS, MAX_EDITS, MAX_ALLOWED_FILES, MAX_PRE_READ, MAX_VERIFY_CMDS, MAX_LOG_CHARS, PROTECTED_PREFIXES, PROTECTED_EXACT, SENSITIVE_BASENAMES, SENSITIVE_SUFFI… | daemon |
| `daemon/loop_workspace.py` | 工作区保存点、影子副本沙盒与路径安全读写。 | LoopWorkspaceError, _utc_now_iso, _safe_segment, _sha256_bytes, _read_text_info, _encode_text_info, LoopWorkspace, excerpt_around, SHADOW_EXCLUDED_DIR_NAMES, SHADOW_BINARY_EXTS, SHADOW_LARGE_FILE_BYTES, _REPARSE_POINT_A… | daemon |
| `daemon/main.py` | 本机 FastAPI 入口与 AdvisorDaemon 生命周期，挂载全部本机 API/WS 与桥接后端路由。 | — | daemon |
| `daemon/memory_api.py` | R43 记忆 API 请求解析与工作区/服务装配，转发给 SessionMemoryService。 | _CACHE_LOCK, MemoryApiError, _resolve_workspace, get_session_memory_service, _int_opt, _opt_str, handle_memory_docs_request | daemon |
| `daemon/memory_store.py` | 项目长期记忆校验、噪声拒绝与存取。 | MemoryValidationError, MemoryNotFoundError, _NOISE_TITLE_RE, _NOISE_CONTENT_PATTERNS, _coerce_category, _coerce_source, _looks_like_temporary_noise, MemoryStore | daemon |
| `daemon/model_policy.py` | 默认最高级模型/思考强度选择与页面实际值校验。 | KNOWN_MODELS, BASELINE_MODELS, PREFERRED_FALLBACKS, THINKING_FALLBACKS, NON_MODEL_TOKENS, GENERIC_PREFIX_RE, MODEL_PICKER_NOISE_RE, _clean, normalize_model_name, normalize_thinking_level, model_candidates, thinking_cand… | daemon |
| `daemon/overlay_hub.py` | Overlay WebSocket 会话绑定、定向过滤与影子检查点缓存。 | now_iso, ShadowCheckpointCache, OverlayStore, OverlayHub | daemon |
| `daemon/panel_console.py` | 管理台快照与会话详情/方案/路线图受控只读聚合，严格剥离密钥与本地令牌。 | PLANNING_DOCS_REL_DIR, MAX_PLANNING_DOC_BYTES, _CONFIRM_TTL_SECONDS, _CONFIRM_MAX_ENTRIES, PANEL_READ_ACTIONS, PANEL_WRITE_CANONICAL, PANEL_WRITE_ALIASES, PANEL_WRITE_ACTIONS, PANEL_ALLOWED_ACTIONS, FORBIDDEN_PANEL_KEYS… | daemon |
| `daemon/patch_watcher.py` | Antigravity overlay 补丁状态后台巡检与退避熔断。 | OverlayPatchWatcher | daemon |
| `daemon/perf_trace.py` | 本地性能轨迹与 100ms 事件循环审计（AG_PERF_TRACE 门控）。 | TRACE_ENV, TRACE_PATH_ENV, PAYLOAD_MAX_BYTES, POLL_INTERVAL_MIN_MS, TIMEOUT_2S_MS, P95_LOOP_LAG_TARGET_MS, HOOK_BLOCK_P95_TARGET_MS, perf_trace_enabled, perf_trace_path, normalize_record, audit_record, audit_trace_recor… | daemon |
| `daemon/plan_graph/__init__.py` | R29 2D plan graph micro-kernel (zero external dependencies). | — | daemon |
| `daemon/plan_graph/bridge.py` | 路线图/阶段到计划图节点的桥接与绑定上下文。 | PUBLISHED_PHASE_STATE_TO_STATUS, _STATE_ALIASES, _loads, _clip, map_phase_state_to_status, PlanGraphBridge, build_binding_context, seed_from_roadmap | daemon |
| `daemon/plan_graph/config.py` | R29 plan graph configuration & schema layer (single source of truth). Zero thir… | NODE_STATUSES, PLAN_NODE_STATUSES, STATUS_ALIASES, STATUS_TRANSITIONS, STATUS_STYLE, CARD_MAPPING, LAYOUT_METRICS, DEFAULT_RENDER_THEME, DEFAULT_PLAN_BINDINGS, _STAGE_ALIASES, PLAN_GRAPH_CONFIG, normalize_status, is_sta… | daemon |
| `daemon/plan_graph/projector.py` | 计划图视图投影（聚焦/折叠/摘要）。 | ACTIVE_STATUSES, ATTENTION_STATUSES, DONE_STATUSES, _natural_key, _empty_view, project_view, build_focus_view, build_collapsed_view, summarize_view | daemon |
| `daemon/plan_graph/renderer.py` | 原生泳道 SVG 渲染与防抖渲染器。 | _canonical, _sha256_text, _n, _clip, _attr, _status_style, _dash_attr, IRenderer, compute_struct_hash, compute_style_hash, compute_hashes, _compute_columns, NativeSwimlaneSvgRenderer, DebouncedPlanGraphRenderer | daemon |
| `daemon/plan_graph/store.py` | 2D 计划图状态持久化、历史回放与迁移。 | CURRENT_SCHEMA_VERSION, SCHEMA_VERSION, _PATH_LOCKS, _PATH_LOCKS_GUARD, _utc_now, _canonical_json, _lock_for, default_plan_graph_root, default_state, migrate_state, _extract_state_nodes, _build_history_ops, PlanGraphSto… | daemon |
| `daemon/plan_graph/validator.py` | 计划图节点/边/补丁校验与环检测。 | MAX_METHOD_CHARS, CORE_FIELDS, _KNOWN_TOP, _METHOD_WS_RE, _text, _json_safe, _clean_depends, sanitize_node, node_core, normalize_nodes, build_edges, detect_cycle_edges, normalize_patch_ops, validate_patch | daemon |
| `daemon/plan_reviewer.py` | 隔离上下文方案审查 / 挑毛病后端、输出脱敏与审查管理。 | PLAN_REVIEW_CATEGORIES, PLAN_REVIEW_SEVERITIES, PLAN_REVIEW_OVERALL_RISK, PLAN_REVIEW_REVIEWER_KINDS, PLAN_REVIEW_DECISIONS, DEFAULT_MAX_BUNDLE_BYTES, DEFAULT_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS, S… | daemon |
| `daemon/planning_indexer.py` | Generic, zero-LLM planning-doc index generator/refresher (R40). Scans a workspa… | PROJECT_BRIEF_REL, CURRENT_PHASE_REL, FILE_INDEX_REL, PLANNING_DOCS, SCHEMA_VERSION, MAX_DOC_BYTES, MAX_FILES, MAX_SYMBOLS, PLACEHOLDER_ROLE, SUMMARY_LIMIT, AUTO_BLOCK_BUDGET, _EXCLUDE_DIRS, _EXCLUDE_SUFFIXES, _LOCK_NAM… | daemon |
| `daemon/proc_utils.py` | [待补充作用] | hidden_subprocess_kwargs, git_hidden_env | daemon |
| `daemon/project_context.py` | Project Fact Base 解析、文件角色清单规范化与自动回填、有界上下文构建及只读工作区搜索。 | PROJECT_BRIEF_REL, CURRENT_PHASE_REL, FILE_INDEX_REL, MEMORY_INDEX_REL, MEMORY_INDEX_MAX_BYTES, PLANNING_DOC_RELS, MAX_PLANNING_DOC_BYTES, DEFAULT_CONTEXT_MAX_CHARS, MIN_CONTEXT_MAX_CHARS, MAX_CONTEXT_MAX_CHARS, DEFAULT… | daemon |
| `daemon/redactor.py` | 敏感信息脱敏、非可信数据标签中和与随机 nonce 信封包装。 | REVIEW_SECURITY_DECLARATION, _PRIVATE_KEY_RE, _JWT_RE, _GITHUB_TOKEN_RE, _AWS_ACCESS_KEY_RE, _GOOGLE_API_KEY_RE, _DEEPSEEK_KEY_RE, _OPENAI_KEY_RE, _BEARER_RE, _SENSITIVE_ENV_KEY, _DOTENV_ASSIGN_RE, _QUOTED_ASSIGN_RE, _S… | daemon |
| `daemon/remote_auth.py` | 远程 OAuth 2.1/PKCE、令牌管理、Kill Switch 暂停写入与 Protected Resource 元数据。 | _LOGGER, PROTOCOL_VERSION, WRITE_PAUSED_CODE, PKCE_CHALLENGE_RE, PKCE_VERIFIER_RE, REDIRECT_FORBIDDEN_SCHEMES, OAUTH_PUBLIC_PATHS, NO_STORE_HEADERS, SECURITY_HEADERS, OAuthError, WritePausedError, write_paused_payload,… | daemon |
| `daemon/remote_mcp.py` | 远程 Streamable HTTP MCP 服务（28800 /mcp + OAuth 2.1）与 19 个受控工具、白名单/脱敏/只读注解。 | REMOTE_TOOL_NAMES, WRITE_TOOL_NAMES, REMOTE_MEMORY_KINDS, MAX_REMOTE_BODY_BYTES, PLANNING_DOCS_REL_DIR, MAX_PLANNING_DOC_BYTES, READ_ONLY_TOOL_ANNOTATIONS, OFFLOAD_FILE_ANALYSIS_ANNOTATIONS, WRITE_TOOL_ANNOTATIONS, PLAN… | daemon |
| `daemon/session_memory.py` | R43 分会话编号化项目记忆核心：原子编号写入、乐观锁、有界读取、归档与旧 `.agent/plans` 指针导入。 | KINDS, STATUSES, MANIFEST_SCHEMA, INDEX_SCHEMA, DEFAULT_MEMORY_ROOT_REL, MAX_LINES_PER_READ, _FRONTMATTER_KEYS, _REQUIRED_FRONTMATTER_KEYS, SessionMemoryError, MemoryDisabledError, MemoryPausedError, MemoryValidationErr… | daemon |
| `daemon/snapshot_manager.py` | 工作区文件/快照安全读取、路径逃逸与 symlink 防护。 | SnapshotError, GitCommandError, InvalidPathError, PathEscapeError, SymlinkEscapeError, BinaryFileError, FileTooLargeError, ReadOutputTooLargeError, LineTooLongError, MAX_WORKSPACE_FILE_BYTES, MAX_WORKSPACE_READ_OUTPUT_B… | daemon |
| `daemon/static/overlay/bundle.js` | [待补充作用] | — | daemon |
| `daemon/static/overlay/loader.js` | [待补充作用] | — | daemon |
| `daemon/subagent_hub_bridge.py` | R44 命令执行桥：Subagent Hub 与本地队列拉取双通道执行、超时与结果校验。 | DEFAULT_HUB_STATE_PATH, DEFAULT_HUB_MCP_CONFIG_PATH, BridgeError, LeadExecutionBridge | daemon |
| `daemon/tunnel_manager.py` | Tailscale/Cloudflare 隧道生命周期、状态与闲置超时。 | CLOUDFLARED_URL_RE, TunnelError, TunnelNotInstalledError, _PROXY_ENV_KEYS, _SUPPORTED_PROXY_SCHEMES, _FORCED_NO_PROXY, _WINDOWS_INTERNET_SETTINGS_KEY, _normalize_proxy_url, _sanitize_proxy_url, _merge_no_proxy, _normali… | daemon |
| `daemon/turn_scheduler.py` | 多会话轮次排队、会话标识归一化与退避计算。 | STATE_WAITING_BRIDGE, STATE_QUEUED, STATE_DISPATCHING, STATE_ACTIVE, STATE_CANCELLING, STATE_COMPLETE, STATE_FAILED, STATE_CANCELLED, STATE_INTERRUPTED, STATE_SUPERSEDED, TURN_QUEUE_STATES, QUEUE_RESUMABLE_STATES, QUEUE… | daemon |
| `daemon/verdict_validator.py` | 结构化裁决 schema 校验与 Loop action 约束。 | ALLOWED_VERDICTS, MAX_SUMMARY_CHARS, MAX_ADVICE_CHARS, MAX_ISSUES, MAX_ISSUE_MESSAGE_CHARS, MAX_ISSUE_SUGGESTION_CHARS, _REQUIRED_PAYLOAD_KEYS, _ISSUE_REQUIRED_KEYS, _ISSUE_ALLOWED_KEYS, _OPTIONAL_PAYLOAD_KEYS, _LOOP_AC… | daemon |
| `daemon/win_job.py` | Pure-ctypes Windows Job Object process runner for R15 M2. No third-party depend… | CREATE_NO_WINDOW, CREATE_SUSPENDED, DETACHED_PROCESS, CREATE_NEW_CONSOLE, CREATE_UNICODE_ENVIRONMENT, STARTF_USESHOWWINDOW, STARTF_USESTDHANDLES, SW_HIDE, HANDLE_FLAG_INHERIT, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, WAIT_OB… | daemon |
| `daemon/window_shell.py` | 隔离浏览器/PWA 窗口壳、离屏静默、DWM 与启动参数控制。 | IS_WINDOWS, SW_HIDE, SW_SHOWNORMAL, SW_SHOWNOACTIVATE, SW_SHOW, SW_RESTORE, HWND_TOPMOST, HWND_NOTOPMOST, SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED, SWP_SHOWWINDOW | daemon |
| `daemon/workspace_diff.py` | 本机工作区 diff 收集、敏感分区过滤与脱敏。 | _SENSITIVE_PATHSPECS, _SENSITIVE_MARKERS, _run_git, _filter_sensitive_sections, collect_redacted_workdir_diff | daemon |
| `hooks/hook_forwarder.py` | Python 版 hook 转发与运行文件/熔断兼容实现。 | FORWARD_TIMEOUT_SECONDS, CIRCUIT_FAILURE_THRESHOLD, CIRCUIT_COOLDOWN_SECONDS, MAX_PAYLOAD_BYTES, _SAFE_LOG_LIMIT, default_advisor_home, resolve_runtime_path, resolve_log_path, resolve_circuit_path, is_pid_alive, log_err… | hooks |
| `mcp_bridge/server.py` | 本地 Stdio MCP 服务与全部 advisor_* 工具转发，含 L1 面板工具和事实纠错门工具。 | TOOL_TIMEOUT_SECONDS, OFFLINE_RESPONSE, runtime_path, read_runtime, call_daemon, _safe_call, call_daemon_path, _safe_call_path, _with_optional, _apply_messages_handoff, advisor_push, advisor_pull, advisor_shadow_push, a… | mcp_bridge |
| `plugins/gemini-advisor/skills/ask-neon/SKILL.md` | Ask-Neon 上下文防爆与文件式交接 Skill 说明。 | Ask-Neon Context Guard (R36), Commands, Render prompt templates (plan / debug / review); auto-injects redacted docs/planning/* project fact base, Use --workspace <dir> to point at the repo and --no-project-context to di… | plugins |
| `plugins/gemini-advisor/skills/gemini-advisor/SKILL.md` | Gemini-Advisor L1 MCP App 面板使用说明。 | Gemini Advisor (L1 MCP App), Open the panel, Local bridge, Reality check & fact gate, Gemini lead mode (REQ-010), Install as a plugin | plugins |
| `scripts/advisor_autostart.py` | Resident guardian that keeps Gemini Advisor running alongside Antigravity. Mode… | ROOT, DEFAULT_CONFIG_PATH, DEFAULT_LOCAL_PORT, DEFAULT_INTERVAL_SECONDS, DAEMON_SPAWN_COOLDOWN_S, LOCK_NAME, STATE_NAME, LOG_MAX_BYTES, resolve_runtime_path, _state_dir, _log_path, _rotate_log_if_needed, make_logger, _n… | scripts |
| `scripts/ag_compat_probe.py` | Antigravity 宿主兼容性探测。 | ROOT, JS_BOOTSTRAP_MAX_BYTES, BOOTSTRAP_MARKER, INTERNAL_AG_SYMBOLS, HOT_UPDATE_GUARDRAIL_FILES, HOT_UPDATE_WCV_MARKERS, _entry_bytes, _count_entries, bootstrap_thinness, hot_update_guardrails, _asar_guardrail_contents,… | scripts |
| `scripts/archive_requirements.py` | 确定性把已完成 requirements 原文归档到 docs/requirements_archive.md（支持 dry-run/check/apply/restore）。 | ROOT, DEFAULT_REQUIREMENTS, DEFAULT_ARCHIVE, DEFAULT_BACKUP_DIRNAME, REQ_START_RE, HEADING_RE, SUMMARY_RE, ARCHIVE_MARKER_RE, DATE_NOTE_RE, LEFTOVER_RE, _newline_of, _strip_line_ending, _line_ending, requirement_anchor | scripts |
| `scripts/ask_neon.py` | Ask-Neon CLI（prompt/run/tickets/progress/resume 与文件回执）。 | ROOT, _read_text_arg, _emit, _cmd_prompt, _cmd_handoff, _cmd_tickets, _cmd_lint, _cmd_progress, _cmd_resume, _cmd_run, _cmd_memory_import, build_parser, main | scripts |
| `scripts/daemon_ctl.py` | 脱离当前 shell 管理 Daemon（start/restart/stop/status、--backup-db）。 | ROOT, EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_QUEUE_BUSY, CtlError, _home_dir, _config_path, load_config_brief, _psutil, proc_create_time, is_same_process, _pid_alive, control_lock | scripts |
| `scripts/diagnose_ag_host.py` | Read-only diagnostics for the Antigravity host integration. Runs eight independ… | _REPO_ROOT, CONFIG_FILENAMES, _result, _check_install_root, _check_electron_fuses, detect_asar_features, _check_asar_layout, _check_temp_patch, _check_bootstrap_thinness, _check_overlay_hot_update_guards, _check_config_… | scripts |
| `scripts/e2e_pwa_shell_verify.py` | PWA 外壳聚焦 pytest、CPU 采样与报告合并验收脚本。 | MANUAL_CHECKS, MANUAL_STATUSES, MANUAL_GUIDE, AUTOMATED_KEYS, REPO_ROOT, REPORT_NAME, _now, _manual_defaults, _automated_skeleton, _new_report, _load_or_new_report, _recompute_summary, _write_report, _run_pytest | scripts |
| `scripts/inspect_ag.py` | Phase 0 只读环境探测脚本（严禁修改任何 Antigravity 或系统文件） 运行方式：python scripts/inspect_ag.py 输出… | run_cmd, safe_json_keys, inspect_dir_shallow, check_python_packages, find_antigravity_candidates, main | scripts |
| `scripts/install_antigravity_plugin.py` | Install the Gemini Advisor L1 plugin into Antigravity's global plugin root. The… | ROOT, SOURCE_PLUGIN, MARKER_NAME, HOOK_SCRIPT, DEFAULT_CONFIG, _gemini_config_dir, default_plugin_target, _python_exe, _hook_command, _normalize_path_text, _mcp_entry_covers_repo, find_global_mcp_coverage, _build_instal… | scripts |
| `scripts/patch_ag_workbench.py` | Antigravity overlay 补丁安全应用/恢复与备份管理。 | OVERLAY_VERSION, OVERLAY_MARKER_VERSION, LOADER_URL, LOADER_URL_WITH_QUERY, JS_START_MARKER, JS_END_MARKER, HTML_START_MARKER, HTML_END_MARKER, JS_BOOTSTRAP, HTML_INJECTION, ASAR_BLOCK_SIZE, BACKOFF_DELAYS_SECONDS, DEFA… | scripts |
| `scripts/perf_probe.py` | A0–A5 性能基线与审计探针。 | PROJECT_ROOT, TIER_DEFINITIONS, ACCEPTANCE_TARGETS, tier_definitions, parse_tier_selection, percentile, _psutil_module, CpuDeltaSampler, run_hook_forwarder_probe, _load_runtime_json, _read_jsonrpc_response, run_stdio_mc… | scripts |
| `scripts/poc_transparent_orb.py` | Phase 0 迷你透明悬浮球手感与不抢焦点 POC（Windows 11 + PySide6） 运行方式： python scripts/poc_trans… | GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, IS_WIN, find_target_hwnd, MiniOrbPOC, main | scripts |
| `scripts/probe_pwa_shell.py` | 未跟踪的开发调试探针，不属于运行时提交面，请勿删除。 | REPO, DEFAULT_OUT_DIR, DEFAULT_DAEMON_URL, CHROME, DB_PATH, ORIGINAL_TITLE_EXPECTED, TARGET_PID, TARGET_HWND, OUT_DIR, DAEMON_URL, MANUAL_CHECKS, MANUAL_STATUSES, SCREENSHOT_NAME, REPORT_NAME | scripts |
| `scripts/provision_cft.py` | 下载/校验/安装 Chrome for Testing 与 ACL 修复。 | CFT_VERSIONS_URL, MARKER_NAME, MIN_ARCHIVE_BYTES, default_dest, resolve_download, _download_file, verify_executable, ensure_windows_read_exec_acl, read_marker, _find_extracted_root, provision, check_install, main | scripts |
| `scripts/register_autostart_task.py` | Register/unregister the hidden Windows task that keeps Advisor running. The tas… | DEFAULT_TASK_NAME, DEFAULT_INTERVAL_SECONDS, DEFAULT_SELF_HEAL_MINUTES, DEFAULT_LOGON_DELAY_SECONDS, _project_root, _default_pythonw, _current_user_id, resolve_runtime_path, build_task_arguments, build_task_xml, _run_sc… | scripts |
| `scripts/register_patch_task.py` | 注册/移除 Windows overlay 补丁巡检计划任务。 | DEFAULT_TASK_NAME, DEFAULT_INTERVAL_MINUTES, _project_root, _default_python_executable, _current_user_id, _build_arguments, build_task_xml, _run_schtasks, install_patch_task, remove_patch_task, build_parser, main | scripts |
| `scripts/start_advisor.py` | 启动/复用 Daemon 并执行 overlay 补丁 preflight 的启动器；仅内嵌 overlay / --no-ui。 | PROJECT_ROOT, PROTOCOL_VERSION, DEFAULT_HEALTH_TIMEOUT, DEFAULT_CONFIG_PATH, LauncherError, resolve_runtime_path, check_health, read_runtime, send_tunnel_stop, is_pid_alive, _child_env, _drain_stream, _spawn_daemon, _ov… | scripts |
| `scripts/status_snapshot.py` | 输出 git/Daemon/overlay patch/bridge/队列/未勾需求等紧凑状态快照。 | DEFAULT_PORT, DEFAULT_TIMEOUT_S, ROOT, _http_json, fetch_local_token, _auth_headers, git_brief, requirements_unchecked, _parse_ts, compute_needs_ag_restart, _psutil, _is_antigravity_app_process, process_brief, _safe_sta… | scripts |
| `scripts/sync_planning_docs.py` | Generate / refresh project planning Markdown docs for any workspace (R40). Usag… | REPO_ROOT, build_parser, main | scripts |
| `browser_bridge/manifest.json` | Gemini PWA MV3 伴生扩展清单。 | — | browser_bridge |
| `browser_bridge/popup.css` | [待补充作用] | — | browser_bridge |
| `browser_bridge/popup.html` | [待补充作用] | — | browser_bridge |
| `browser_bridge/shell_focus.css` | 受控 PWA 窗口的 focused 皮肤与工具栏样式。 | — | browser_bridge |
| `daemon/migrations/001_init.sql` | [待补充作用] | sessions, tasks, process_logs, fork_snapshots, project_memory, event_journal | daemon |
| `daemon/migrations/002_auto_handoff.sql` | Migration 002 (R6): auto-handoff state machine and extended auto_submit_mode | sessions_r6, handoff_tasks | daemon |
| `daemon/migrations/003_r16_session_queue.sql` | Migration 003 (R16/R17/R18): per-session identity tuple, durable turn queue, | session_messages, turn_queue, daemon_meta | daemon |
| `daemon/migrations/004_deep_loop.sql` | Migration 004 (R15 M1): deep collaboration loop state, phase orders, reports, | loop_runs, loop_roadmaps, loop_phases, loop_orders, loop_reports, loop_acceptances, loop_snapshots, loop_events | daemon |
| `daemon/migrations/005_deep_loop_m2.sql` | R15 M2: Shadow sandbox, Mode B, L3 baseline diff, escalation bundles, Tier-1 pr… | loop_shadows, loop_baseline_suites, loop_escalation_bundles, loop_capability_cache | daemon |
| `daemon/migrations/006_deep_loop_m3.sql` | R15 M3: Semi-auto policy, blind review metadata, metrics and safe GC audit. | loop_phase_metrics, loop_gc_runs | daemon |
| `daemon/migrations/007_r24_release_arm.sql` | R24: combined approve-and-release one-time release arm on loop_roadmaps. | loop_phase_grants | daemon |
| `daemon/migrations/008_r27_r28_r29_r30.sql` | R27/R28/R29/R30: unattended autonomy grants, isolated plan reviews, | loop_autonomy_grants, loop_plan_reviews | daemon |
| `daemon/migrations/009_r31_decision_points.sql` | R31: Gemini major decision points declared per roadmap version. | loop_decision_points | daemon |
| `daemon/migrations/010_r21_context_slim.sql` | R21: context-slimming state ledgers, archives, pull cache and phase tracking. | loop_state_ledgers, loop_context_archives, loop_review_pulls, loop_repo_map_cache | daemon |
| `daemon/migrations/011_req010_gemini_lead.sql` | REQ-010: Gemini-lead (BOSS) directive bridge state, reports, boss facts and lea… | sessions_r40, advisor_directives, advisor_directive_reports, advisor_boss_facts, advisor_lead_sessions | daemon |
| `daemon/migrations/012_r43_r44_memory_and_lead.sql` | SQLite 迁移 012：建 memory_sessions/memory_docs/lead_commands/lead_command_events 表并设 user_version=12。 | memory_sessions, memory_docs, lead_commands, lead_command_events | daemon |
| `daemon/migrations/013_r47_file_analysis_ledger.sql` | R47: harness execution ledger for read-only file analysis offload. | harness_execution_ledger | daemon |
| `daemon/static/console.html` | [待补充作用] | — | daemon |
| `daemon/static/overlay/manifest.json` | ag-advisor-overlay | — | daemon |
| `hooks/hook_forwarder.mjs` | Antigravity hook 异步转发器（Node stdlib，快速失败与熔断）。 | — | hooks |
| `mcp_bridge/advisor_app.html` | 自包含 L1 MCP App 面板，含管理台分区、分会话详情/方案/路线图与安全 Markdown 渲染。 | — | mcp_bridge |
| `plugins/gemini-advisor/hooks.json` | [待补充作用] | — | plugins |
| `plugins/gemini-advisor/mcp_config.json` | L1 插件 stdio MCP 启动配置。 | — | plugins |
| `plugins/gemini-advisor/plugin.json` | L1 Antigravity 插件清单（无需 app.asar 补丁）。 | — | plugins |
| `docs/AGENTS_TEMPLATE.md` | 供受管项目 AGENTS.md 使用的双端 MCP 协作约定模板。 | Antigravity 项目协作约定模板（Advisor 双端 MCP）, 1. 可用本地工具（核心）, 2. 标准审阅流程, 2.1 事实核查与《事实纠错单》阻断门（强制）, 3. 异常与失败上报, 4. 会话 Fork 与交接 | docs |
| `docs/FEASIBILITY_REPORT.md` | 项目可行性报告。 | Phase 0 可行性实测报告（SPEC v3.1 / 无 API Key 双端 MCP 方案）, 1. 自动探测结果汇总, 2. 必验 4 项（SPEC v3.1）, 项 1：Gemini 网页 Custom Apps 与 Keep Activity（人工检查）, 项 2：本机公网 HTTPS 隧道（Tailscale Funnel / Cloudflare Tunnel）, 项 3：Antigravity Hooks 载荷、MCP… | docs |

> 已按 60KB 预算折叠 118 个低优先级文件；可扩大预算或移除非必要目录后重试。
> 超出单文件数上限而折叠的目录：ui:20
<!-- AG_AUTO:END section="file_index" -->
