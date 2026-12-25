# 会话交接卡（2026-12-19 04:31）

## 基本信息
- 工作区：`C:\Users\Chirnelle\.gemini\antigravity\scratch\Gemini-Advisor`
- Git 基线：`56f1bde`（工作树含大量既有 + R16/R17/R18 未提交改动，禁止回滚）
- 模式：**Solo Mode**（直接编辑/测试；禁止 subagent / MCP subagent / swarm / define_subagent）
- 当前任务：完成并验证 **R16（多会话自动连接/隔离）、R17（悬浮窗 9 项体验修复）、R18（跨会话悬浮窗串台修复）**，然后更新 `requirements.md` 勾选并做最终汇报。

## 关键约束
- 不触碰线上 daemon / DB / 正式会话 / asar / 进程（`127.0.0.1:28799`、`adv_d90e8a38145b1f88`、`~/.ag-advisor/advisor.sqlite3`）。
- R17 ⑧ 不得绕过付费墙/订阅/Ultra；仅允许合法 Carbon UI 选项 + 不可用提示。
- 不向 Gemini prompt 注入路由元数据；隐藏 CfT 自动唤醒不得抢焦点/弹窗。
- 不得弱化/删改测试来过关；仅允许在注释中说明被取代的旧断言并改测新语义。
- 禁止破坏性 git 回滚（`checkout --` / `reset --hard` / `clean -fd`）。
- 最终用户回复：中文 <200 字，首行状态前缀 `[Orchestrator | Mode: ... | Round: ... | Scope: ... | Author: ... | Verifier: ...]`，附 `file:///` 可点击链接。

## 已完成（前序窗口 + 本窗口）
- R16/R17/R18 主要实现已落在：
  - `daemon/main.py`
  - `daemon/db.py`、`daemon/turn_scheduler.py`、`daemon/migrations/003_r16_session_queue.sql`
  - `browser_bridge/*`
  - `ui/overlay/src/main.jsx`、`overlay_logic.mjs`、`session_isolation.mjs`、`markdown.mjs`
  - 已构建产物 `daemon/static/overlay/bundle.js`（本窗口未再改前端，无需重建）
- 已更新旧测试：
  - `tests/test_r13_concurrency_isolation.py`（3 个定向测试曾通过；**改动后整文件待重跑**）
  - `tests/test_overlay_shadow.py`（上一窗口整文件 30 passed, exit 0）
- 本窗口对 `daemon/main.py` 的关键改动（已通过 `python -m py_compile daemon/main.py`）：
  1. `_resolve_overlay_command_session`：WS overlay 未绑定（`sub_id is not None` 且非显式 sid/ag）时 fail-closed 返回 `(None, {"code":"SESSION_UNBOUND","message":"overlay connection has no bound session"})`，不再回退全局 active；直接内部调用 `sub_id=None` 保留 legacy fallback。
  2. 新增 `_encode_turn_expires_at` / `_decode_turn_expires_at`；`_persist_turn_queue_entry` 将数值 `expires_at` 转为字符串写入 DB（修复 `_optional_str` 拒绝数值导致离线队列 DB 持久化静默失败的真实 bug）；`_restore_turn_queue_from_db` 与 `_turn_watchdog_tick` 解码为数值。
  3. `build_overlay_init_message` R18 fail-closed 收紧：
     - 未绑定连接（无 sid）：`sessions/sessions_summary=[]`、`queue_state=[]`、`queue_position=None`、`blocking_session_id=None`、`active_turn=None`、`queue_length=0`、`data_request_grants=[]`、history/actions/shadows/logs 空。
     - 已绑定连接：`sessions/sessions_summary` 仅含自身；`queue_state` 仅含本会话条目；`active_turn` 仅在属于本会话时返回；`blocking_session_id` 保留当前活跃 turn 所属会话 ID（R13 测试依赖）。
     - 注意：曾误替换 `full_resync` 的 `sessions`，已立即恢复为 `sessions`。
  4. `user_send_to_gemini` ack 增加 `deduplicated` 字段。
- `py_compile daemon/main.py daemon/db.py daemon/overlay_hub.py daemon/turn_scheduler.py` 与 `node --check browser_bridge/background.js browser_bridge/content.js` 均 exit 0。

## 尚未完成（下一步按序）
1. 立即重跑基础验证（上次在用户转交时被取消）：
   - `python -m pytest -q tests/test_r13_concurrency_isolation.py --disable-warnings`
   - `node --test tests/js/*.test.mjs`（PowerShell 用 `Get-ChildItem tests\js\*.test.mjs | % FullName` 展开）
   - 如 `build_overlay_init_message` 收紧影响测试，先定位修复。
2. 新建 `tests/test_r16_auto_connect_isolation.py`：
   - 离线入队 + 自动唤醒浏览器（mock `window_shell.ensure_background_engine` / `show_web_window`，`explicit_user_action=False`、单飞、重连后 FIFO 提升、不抢焦点）。
   - 自动连接退避/降级 `ENGINE_DEGRADED`、系统消息持久化、条目保留；重连 bridge 重置并提升。
   - 离线队列 TTL 过期（`BRIDGE_UNAVAILABLE`）、DB `expires_at` ISO 持久化、重启恢复：DISPATCHING/ACTIVE/CANCELLING -> `INTERRUPTED`/`DAEMON_RESTART`，WAITING_BRIDGE/QUEUED 恢复并 `expires_at` 数值解码；新 daemon 绑定 overlay init 返回持久化 history（含 model/thinking_level/thinking），未绑定 init fail-closed。
   - request_id 幂等去重（同 turn_id、`deduplicated=True`、DB 单行、bridge 单次 dispatch）。
   - `overlay_message_action`：`view_thinking`、`retry`（`retry_of_turn_id`）、`edit` prefill、`withdraw_and_edit` 原子删除旧消息+重发、`withdraw` 删除；`overlay_message_deleted` 广播；user 消息 retry -> `INVALID_TARGET`。
   - 旧 `bridge_epoch` 静默丢弃（`STALE_BRIDGE_EPOCH`）、stop barrier（`STOPPING_SUPPRESSED`）、`proxy_stop_ack` -> CANCELLED/STOPPED、终态后迟到事件忽略（`TERMINAL_TURN`）。
   - `bind_gemini_url` 禁止静默新会话（`CHAT_REBIND_FORBIDDEN`/`CHAT_ALREADY_BOUND`）、非用户模式缺绑定 `CHAT_BINDING_REQUIRED`、显式 `proxy_switch_session` 才允许重绑并递增 `history_epoch`。
   - 注意 `tests/test_r13_concurrency_isolation.py` 与 `tests/test_overlay_shadow.py` 已有 `Conn`/`wait_for`/`make_sessions`/`connect_bridge`/`connect_overlay`/`send_prompt`/`bridge_delta`/`overlay_complete`/`ws_auth` 等工具可 import 复用（把 tests 目录加入 `sys.path`）。
3. 新建 `tests/test_r18_cross_session_overlay.py`：
   - 未绑定 overlay fail-closed：init 无 sid/ag/nonce/history/sessions/queue；`user_send_to_gemini` / `overlay_message_action` / `proxy_stop_generation` -> `SESSION_UNBOUND`；不产生 DB 队列/bridge dispatch。
   - nonce 不匹配：query 或 auth frame 显式错 nonce 清空绑定；query 与 auth frame nonce 冲突 -> close 4001；正确 tuple 绑定 init 仅返回本会话历史。
   - 双会话 A/B 回复隔离：A 的 delta/complete/overlay_message/queue 只到 A 绑定 overlay，B 和 legacy 收不到；`_overlay_publish` 目标过滤、会话事件无目标丢弃、全局事件广播；`overlay_init` 仅含自身数据。
   - `switch_session` 解耦：不停止其他活跃会话、不触发 bridge 导航、`blocked_by_other_session`；切回原会话 init 仅自身历史。
   - 静态 UI 检查（`ui/overlay/src/main.jsx` + `daemon/static/overlay/bundle.js`）：
     - R18：`shouldAcceptOverlayMessage` 在非 init 消息与 `overlay_message` 前校验、绑定未建立时忽略、`history_loaded=false` 同会话保留本地缓存/异会话清空、auth frame 带 `session_nonce`。
     - R17：右上角 `⋯` 菜单、markdown 渲染、秒级时间戳、模型/思考强度徽标、顶部默认位置/跟随滚动、右键菜单含重试/全选/查看思考步骤/撤回/撤回修改/修改、思考步骤弹窗、Carbon 合法提示、消息本地缓存与持久化恢复。
   - 持久化历史与本地缓存恢复测试（可与 R16 重启测试合并避免重复）。
4. 扩展 `tests/js/session_isolation.test.mjs`：
   - `buildOverlayAuthBinding` nonce 处理。
   - `shouldAcceptOverlayMessage` 绑定 nonce 拒绝/接受矩阵、未绑定拒绝带会话消息/init。
   - `nextQueueNotice` 对 `overlay_message_action` retry/withdraw_and_edit/withdraw 的排队/派发/离线/失败/取消。
   - 可为 `markdown.mjs` 的 `formatMessageTimestamp`（秒级/跨日）与 `parseMarkdownBlocks`（代码块/表格/列表/链接/无原始 HTML）加单元测试。
5. 如测试暴露缺口则修复；若修改 `ui/overlay/src/main.jsx` 需 `cd ui\overlay; npm run build` 重建 `daemon/static/overlay/bundle.js`。
   - 已知待评估点（非阻塞）：`handleBubbleMenuAction("withdraw_and_edit")` 当前立即发送 `withdraw` 并预填输入框，不走原子 `withdraw_and_edit`；而“修改”走 `editTarget` -> 提交时发送 `withdraw_and_edit`。按需求语义如决定调整需重建 bundle 并测。
6. 全量验证：
   - 定向：新测试 + `tests/test_r13_concurrency_isolation.py`、`tests/test_r13_urgent_regressions.py`、`tests/test_overlay_shadow.py`、`tests/test_r2_r3_r4_ui_static.py`、`tests/test_r7_overlay_ui_static.py`、`tests/test_r5_design_v2.py`、`tests/test_auto_handoff_pipeline.py`、`tests/test_bridge_pwa_op_timeout.py`、`tests/test_r7_overlay_proxy.py`、`tests/test_r7_1_remaining.py`、`tests/test_shell_follow_focus.py`、`tests/test_core_engine.py`。
   - 全量 `python -m pytest -q --disable-warnings`（重定向日志查看尾部，避免工具截断）。
   - `git diff --name-only`、`git diff --check`、本地正则密钥扫描（只输出命中摘要，不打印完整 diff/日志）。
7. 全部 exit 0 后，更新 `requirements.md` 中 R16/R17/R18 的 `- [ ]` 状态与证据/残余缺口（未做真实 Antigravity overlay 重载/真实 CfT 扩展重载；未触碰线上 daemon/DB）。
8. 最终中文简洁回复，附文件链接。

## 关键代码位置参考
- `daemon/main.py`：`_resolve_overlay_command_session`(~L1569)、`_overlay_publish`(~L1728)、`build_overlay_init_message`(L2634+)、`_encode/_decode_turn_expires_at` + `_persist_turn_queue_entry` / `_restore_turn_queue_from_db` / `_turn_watchdog_tick`(~L2970-3460, ~4479+)、`_gate_bridge_turn`(~L4733+)、`user_send_to_gemini`(~L6406+)、`overlay_message_action`(~L6526+)、`gemini_stream_delta`(~L8836+)、`gemini_turn_complete`(~L8974+)、`bind_gemini_url`(~L12101+)、WS overlay auth/init(~L14215-14275)。
- `daemon/db.py` turn_queue schema/持久化；`daemon/migrations/003_r16_session_queue.sql`。
- `ui/overlay/src/main.jsx`：`overlay_init`(L2885+)、`overlay_message`(L3021+)、`sendMessageAction`(L4120+)、`beginEditMessage`/`handleBubbleMenuAction`(L4224-4317)、`submitComposer` edit flow(L4700-4775)、消息头/徽标(L1448-1545)、顶部菜单(L1620-1760)、右键菜单(L5898-5975)、`applyPanelFollowDom`(L4499-4550)。
- `ui/overlay/src/session_isolation.mjs`：`buildOverlayAuthBinding`(L23+)、`shouldAcceptOverlayMessage`(L60-132)、`nextQueueNotice`(L176+)。
- `ui/overlay/src/markdown.mjs`：`parseMarkdownBlocks`、`formatMessageTimestamp`(L289-320)。
- `tests/js/session_isolation.test.mjs`（现有 6 个测试）；`tests/test_overlay_shadow.py`（OverlayHarness 等 helper）；`tests/test_r13_concurrency_isolation.py`（Conn 等 helper）。
- `requirements.md` L30-67 含 R16/R17/R18 全文。
