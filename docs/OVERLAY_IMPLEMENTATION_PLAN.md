# 内嵌悬浮层（Antigravity Renderer Overlay）实施与运维说明

本文件记录「将悬浮球从外部 PySide6 窗口迁移为 Antigravity 渲染进程内嵌 React 悬浮层」的实际落地方式、与最初设想的路径偏差、补丁/回滚/更新流程、协议与安全边界。作为长期约束，以下红线保持不变：

- **零 Gemini API Key**：继续使用独立 Gemini PWA（`https://gemini.google.com/app`）+ `/ag-advisor` Skill + Remote MCP。
- **双端口物理隔离**：`127.0.0.1:28799` 只服务本机（内嵌悬浮层、PWA 伴生扩展、Stdio MCP、Hooks）；`127.0.0.1:28800` 只暴露 `/mcp` 与 OAuth 2.1 端点，且仅供隧道转发。
- **SQLite 零表结构变更 + 单写者**：仍为原有 6 张表；只有 Daemon 进程访问 SQLite。内嵌悬浮层与伴生扩展都不直接读写磁盘/SQLite，全部走 `http://127.0.0.1:28799` 与 `ws://127.0.0.1:28799/ws`。
- **离线/无凭据可用**：所有新增端点只接受本机回环与白名单 Origin；不在静态 JS/HTML 中写入 token；token 仅在 `/overlay/handshake` 验证 Origin 与自定义头后动态返回。

---

## 1. 架构总览

```text
[Antigravity 渲染进程 (Electron preload 注入的 bootstrap -> loader.js -> bundle.js)]
  ├── 1. DOM/会话状态监听：会话切换、交接会话新建、Agent 工作状态
  ├── 2. Closed Shadow DOM React 悬浮球（40px，可拖动/隐藏/记忆位置）
  │      ├── 5 态指示灯（IDLE / PENDING_REVIEW / GEMINI_READING / BLOCKED / OFFLINE）
  │      ├── 点击或无背景自动弹出透明气泡面板（鼠标滚轮查看历史、Thinking 与回答流式追加）
  │      ├── Gemini 人工确认卡片自动弹出（操作按钮直接回传 Daemon）
  │      ├── 输入框双模式：「发给 Gemini」/「让 AG 转发」
  │      ├── 过程审计条（任务/派发/裁决/隧道摘要）
  │      └── 右键 7 项菜单（立即审阅、深度审阅、让 AG 转发、切换 Hooks 模式、强制同步 Fork、
  │                        封存并重置云端绑定、开关公网隧道/打开管理台）
  └── 3. 双通道上行：
        ├── WS ws://127.0.0.1:28799/ws?role=ag_overlay （UI 交互、历史同步、流式订阅）
        └── Stdio MCP mcp_bridge/server.py -> http://127.0.0.1:28799 （正式任务 / 影子预审）

[Local Advisor Daemon 127.0.0.1:28799 · FastAPI + SQLite + 内存 OverlayHub]
  ├── OverlayHub: ShadowCheckpointCache（每会话最近 16 条，15s 节流、5s 防抖由 Client 侧配合）
  │                OverlayStore（气泡历史、流式 turn、action card）
  ├── WS 角色路由：/ws?role=legacy | ag_overlay | pwa_bridge（首帧 auth + Bearer token）
  ├── 静态资源：/overlay/loader.js, /overlay/bundle.js, /overlay/manifest.json
  └── 握手：POST /overlay/handshake（Origin 白名单 + X-Advisor-Overlay/Bridge: 1）

        ├── WS ws://127.0.0.1:28799/ws?role=pwa_bridge
        ▼
[Gemini PWA 伴生扩展 browser_bridge/ (MV3)]
  • 自动切换/打开绑定 Gemini 对话标签页（activate_gemini_tab）
  • 自动填入并发送 AG/用户消息（dispatch_prompt）
  • 为交接会话新开 Gemini 对话并发送继续提示（fork_gemini_chat）
  • MutationObserver 增量回传 Thinking/回答（gemini_stream_delta / gemini_turn_complete）
  • 自动识别人工确认/选择请求（action_required）
  • 自动绑定 /app/<chat_id> URL（gemini_chat_bound）
        │
        ▼
[Gemini PWA 网页 https://gemini.google.com/app] ── Remote MCP (28800 / Tailscale Funnel) ──> Daemon
```

---

## 2. Antigravity 注入：实际偏差与实现

### 2.1 实测结构（Antigravity 2.41.1 → 2.42.0，含 2026-12-20 更新构建）

本机安装目录 `%LOCALAPPDATA%\Programs\Antigravity` 下：

- `resources/app.asar` 存在（2.42.0 原版约 1,203 条目、8.26MB，`dist/preload.js` 96,266 字节；叠加 `antigravity-add-model` 后 `dist/preload.js` 约 955KB），**不包含 `workbench.html`**；Electron ASAR 完整性 fuse（`EnableEmbeddedAsarIntegrityValidation` / `OnlyLoadAppFromAsar`）当前为关闭状态；唯一注入目标是 `dist/preload.js`，2.42.0 新增的 7 个辅助 `*Preload.js`（`catcherPreload.js`、`mcpAppViewPreload.js`、`webviewPromptPreload.js`、`scriptJailPreload.js`、`browserStream/capturePreload.js`、`ideInstall/wizardPreload.js`、`remote/sshPromptPreload.js`）均保持原样不修改。
- **2.42.0 三层 WebContentsView 兼容**：2.42.0 的 `dist/preload.js` 新增 `WCV_THREE_LAYER_STACK_ARG` 与 `installWcvThreeLayerHoleReporter`，通过 `document.elementFromPoint` 探测 `[data-browser-hole]` 并使用 `document.documentElement` 上的 `MutationObserver` 处理静止光标覆盖变化。由于 `#ag-advisor-root` 采用 closed Shadow DOM，overlay 在宿主节点同步轻量 `data-ag-overlay-interactive` / `data-ag-overlay-surface-rev` 属性（仅在面板/菜单/弹窗开关与拖拽落位时更新，不触发拖拽热路径），确保内嵌浏览器层正确让出点击区域。
- Antigravity 渲染页面由本机动态回环端口提供（`http://127.0.0.1:<port>/c/<uuid>`），而不是静态 `workbench.html` 文件。
- 因此 `scripts/patch_ag_workbench.py` 采用双层策略：
  1. **ASAR 模式（本机实际模式）**：在 `app.asar` 内 `dist/preload.js` 末尾追加带标记的 bootstrap IIFE（不覆盖也不删除原有字节）；bootstrap 检查 top-frame 与协议/主机（仅 loopback / `vscode-file:` / `file:`），动态创建 `<script id="ag-advisor-overlay-loader" src="http://127.0.0.1:28799/overlay/loader.js?v=1">`，加载失败按退避重试，对非 Antigravity 环境静默失败，不影响启动。
  2. **目录模式（兼容未来/其它打包形态）**：若安装目录是未打包的 `resources/app/`，则同时给 `out/**/workbench*.html` 注入 `<script>` 标记块，并仅在现有 `Content-Security-Policy` meta 中追加本机回环源：`script-src ... http://127.0.0.1:28799`、`connect-src ... http://127.0.0.1:28799 ws://127.0.0.1:28799`、`style-src ... 'unsafe-inline'`（不放开外网源）。
- ASAR 读写为**纯 Python** 实现（`parse_asar` / `_rebuild_asar`）：解析 pickle header，仅重写目标 packed 条目，按旧 offset 排序重建数据区，更新 `size`/`offset`（字符串）与 `integrity`（整文件 SHA-256 + 4MB 分块 SHA-256，`blockSize=4194304`），保留 unpacked/link 条目；采用同目录临时文件 + `os.replace` 原子替换。
- 标记：`/* AG-ADVISOR-OVERLAY-START v1 */ ... /* AG-ADVISOR-OVERLAY-END v1 */`（JS）与 `<!-- AG-ADVISOR-OVERLAY-START v1 --> ... <!-- AG-ADVISOR-OVERLAY-END v1 -->`（HTML），重复执行幂等（`already_patched`）。
- **更新构建兼容（2026-12-18）**：上游 / `antigravity-add-model` 新版本会整包重写 `app.asar`（本次更新 12 个 `dist/modelPatch/...` 文件及 `dist/preload.js` 追加 142 行会话观察逻辑），清除原有 overlay 标记并使旧 `.advisor.bak` 过期。补丁器不绑定版本号：真实归档副本验证 `apply_patch()` 成功（补丁后 preload 839,027 字节、标记 1/1、vendor 字节前缀完整、`node --check` 通过）、旧备份自动刷新为新构建原始字节、`restore_patch()` 精确还原；新增回归测试覆盖更新后的 HUD IIFE 尾部与 modelPatch 兄弟条目。待安装的 2.41.3 更新安装后同样会覆盖 `app.asar`，重新应用补丁即可。

### 2.2 补丁器用法

```powershell
# 查看状态（--require-patched 时未打补丁/过期会返回非 0）
python scripts/patch_ag_workbench.py --status
python scripts/patch_ag_workbench.py --status --json --require-patched

# 应用或升级补丁（Antigravity 运行中默认拒绝修改，返回 blocked_running / exit 1）
python scripts/patch_ag_workbench.py --apply --json

# 强制（仅在确认可写时）或指定自定义根目录（测试用）
python scripts/patch_ag_workbench.py --apply --root "C:\path\to\Antigravity" --force

# 回滚到备份
python scripts/patch_ag_workbench.py --restore --json
```

- 备份：`<target>.advisor.bak`（与目标同目录，如 `resources/app.asar.advisor.bak`）。回滚前会先校验备份是可解析的 ASAR 再原子覆盖。
- 状态记录：`~/.ag-advisor/antigravity_patch/state.json`（可用 `AG_ADVISOR_HOME` 或 `AG_ADVISOR_PATCH_STATE` 覆盖；记录目标、版本、SHA-256、上次动作/时间）。
- 根目录探测顺序：`--root` → `AG_ADVISOR_AG_ROOT` → `%LOCALAPPDATA%\Programs\Antigravity` → `%PROGRAMFILES%\Antigravity`。
- 进程保护：Windows 下用 ctypes Toolhelp32 + `QueryFullProcessImageNameW` 检测匹配该安装目录的 Antigravity 进程；运行中 `--apply`/`--restore` 默认拒绝（`blocked_running`），需显式 `--force`（风险自负，Electron 持有 asar 句柄）。
- **厂商更新后**：更新会覆盖 `app.asar`（补丁消失）。重新运行 `python scripts/start_advisor.py`（默认内嵌模式）即会自动 preflight；未运行时直接补丁，运行中则提示关闭 Antigravity 后由后台 watcher 在检测到进程退出后重打。原厂商 HUD 补丁字节会被保留；只有当前归档尚未包含任何补丁标记（pristine vendor）时才刷新 `.advisor.bak`；若已打旧版补丁（包括仅部分目标带标记的归档）则保留原始备份，缺失备份时拒绝覆盖。

### 2.3 启动器行为（scripts/start_advisor.py）

- 默认（无参数）：启动/复用单实例 Daemon，执行补丁 preflight 与周期 watcher（默认 20 秒，`AG_ADVISOR_AG_PATCH_WATCH_SECONDS` 可调，最小 5 秒），**不再启动外部 PySide6 悬浮球**，打印 `Advisor embedded overlay mode active...` 后保持守护。
- `--legacy-ui`：已移除（旧版 PySide6 悬浮球弃用，不再提供回退 UI；启动器仅使用新版内嵌悬浮层或 `--no-ui`）。
- `--no-ui` / `--headless`：只管理 Daemon，不检查/修改 Antigravity，也不启动任何 UI（测试与服务器自动化使用）。
- `AG_ADVISOR_DISABLE_AG_PATCH_WATCH=1`：临时禁用 preflight/watcher（排查问题时使用）。
- 退出时仍会尝试 `POST /api/tunnel/stop` 并优雅停止其拥有的 Daemon（沿用原有生命周期保障）。

### 2.4 前端构建

```powershell
cd ui/overlay
npm install
npm run build
```

产物输出到 `daemon/static/overlay/bundle.js`（`loader.js` 与 `manifest.json` 同目录）。Daemon 通过 `FileResponse` 提供，`Cache-Control: no-store`、`X-Content-Type-Options: nosniff`。`loader.js` 从 `document.currentScript.src` 推导本机 Daemon 基址（默认 `http://127.0.0.1:28799`），再注入 `bundle.js`；`bundle.js` 在闭环 Shadow DOM 中渲染悬浮球与面板。

---

## 3. Gemini PWA 伴生扩展（browser_bridge/，MV3）

安装：

1. 启动 Daemon：`python scripts/start_advisor.py --config config.json`。
2. Chrome/Edge 打开 `chrome://extensions`（或 `edge://extensions`），开启「开发者模式」→「加载已解压的扩展程序」→ 选择本仓库 `browser_bridge/` 目录。
3. 用同一浏览器 Profile 打开并登录 `https://gemini.google.com/app`；点击工具栏扩展图标查看连接状态（徽标 `ON`/`!`、当前会话与最近错误）。无需手动输入 token。

权限与边界：`tabs`、`storage`、`alarms`、`scripting`；Host 仅 `http://127.0.0.1:28799/*` 与 `https://gemini.google.com/*`。Service Worker 仅内存保存握手得到的本地 token，不写 `chrome.storage`、不打印日志；WebSocket 固定连本机 `role=pwa_bridge`（默认 20s 心跳、断线退避重连、`chrome.alarms` 看门狗）。内容脚本 `content.js` 仅在 Gemini 页面运行，选择器集中在 `INPUT_SELECTORS`、`findSendButton`、`getLatestAssistantElement`、`collectThinkingNodes`，Gemini 前端改版时只需更新这些函数。详细安装说明见 `browser_bridge/README.md`。

---

## 4. Daemon 协议与接口

### 4.1 握手与静态资源

- `OPTIONS/GET` 不适用；`OPTIONS /overlay/handshake` 返回 204 + CORS 头（仅当 Origin 允许）。
- `POST /overlay/handshake`：
  - Origin 校验（`daemon/origin_guard.py`）：`vscode-file://vscode-app`、固定扩展 ID（默认 `fhpohfmfookedjmjobodjgbcjbphccmo` 及 `trusted_extension_ids`）、本机管理台 Origin，以及经 `psutil` 核对监听进程确属 Antigravity（或 `trusted_overlay_exe_dirs`）的动态回环 Origin。不允许外部域名、未验证的本地 dev server、未知扩展或缺失 Origin → `403 INVALID_ORIGIN`。
  - 必须带 `X-Advisor-Overlay: 1`（内嵌层）或 `X-Advisor-Bridge: 1`（扩展）→ 否则 `403 OVERLAY_HANDSHAKE_FORBIDDEN`。
  - 返回 `local_token`、`local_port`、`remote_port`、`ws_url_overlay` / `ws_url_bridge`、`protocol_version`、`boot_id`、`tunnel_status`、`bridge_connected`、`overlay_connected`、`auto_start_tunnel_on_push` 等。该端点仅存在于 28799 本地端口，28800 上不存在。
- `GET /overlay/loader.js | bundle.js | manifest.json`：公开只读静态资源（不含 token），缺失返回 404 `OVERLAY_ASSET_NOT_FOUND`。

### 4.2 WebSocket `/ws?role=...`

- 角色仅允许 `legacy`（默认，PySide6/旧客户端兼容）、`ag_overlay`、`pwa_bridge`；非法角色/错误 Host/非法首帧或 token 均以 `4001` 关闭。
- 首帧：`{"type":"auth","token":"<local_token>","protocol_version":1,"last_boot_id":..., "last_seq":...}`。
- 连接建立后：
  - `legacy`：`auth_ok` +（同 boot 且 seq 可达）增量回放或 `full_resync`。
  - `ag_overlay`：`auth_ok` + `overlay_init`（会话列表、当前会话历史、气泡、action cards、shadow checkpoints、审计日志、隧道状态、`bridge_connected` 等）。
  - `pwa_bridge`：`auth_ok` + `bridge_ready`。

`ag_overlay` 上行命令（`handle_ws_command` / `_handle_overlay_command`）：

| type | 说明 |
| --- | --- |
| `request_full_resync` / `overlay_resync` / `get_overlay_init` | 重新返回 `overlay_init` |
| `switch_session` | 切换当前活动会话；返回该会话的 `overlay_init`；若已绑定 `gemini_chat_url` 向 `pwa_bridge` 发 `activate_gemini_tab`；若为交接会话且未绑定则按需生成/复用 fork 快照并发 `fork_gemini_chat` |
| `user_send_to_gemini` | 在面板中记录用户气泡并向扩展派发 `dispatch_prompt`（非 `/ag-advisor` 开头自动补前缀） |
| `overlay_action` | 右键/卡片动作：`review_now`、`deep_review`、`ag_forward`、`tunnel_toggle`/`tunnel_start`/`tunnel_stop`、`fork_sync`、`seal_reset`、`cycle_hooks_mode`、`resolve_action`/`dismiss_action`、`open_console` |
| `set_auto_submit_mode` | 切换会话 `auto` / `key_only` / `paused` |
| `hide` / `show` / `ping` | 界面状态确认 |

`pwa_bridge` 上行命令：

- `bridge_heartbeat` / `bridge_status` → `bridge_ack`
- `gemini_stream_delta`：`turn_id`、`phase`（`thinking`/`answer`）、`delta`（≤8000 字）、`is_final`、可选 `task_id` → 在内存 `OverlayStore` 合并同一 turn 的增量并广播 `gemini_stream_delta`（含累计 `thinking`/`answer` 与 `bubble`）给 `ag_overlay`；`is_final=true` 时再广播 `gemini_turn_complete`。
- `gemini_turn_complete`：结束指定 turn 的 streaming 标记。
- `gemini_chat_bound` / `bind_gemini_url`：校验并绑定 `gemini_chat_url` 到当前/指定会话。
- `action_required`：自动弹出人工确认卡片（`title`、`options`、`kind`、`detail`、`task_id`）并广播 `action_required` 给 `ag_overlay`。
- `bridge_error`：记录系统提示气泡。

下行下发（服务端 → 扩展）：`activate_gemini_tab`、`dispatch_prompt`、`fork_gemini_chat`、`reset_cloud_chat`。下行下发（服务端 → 内嵌层）：`overlay_init`、`overlay_message`、`dispatch_status`、`action_required`、`action_resolved`、`shadow_checkpoint`、`shadow_verdict_ready`、`gemini_stream_delta`、`gemini_turn_complete`、`overlay_command_ack` 及常规 journal 事件（`task_created` / `task_state_changed` / `verdict_ready` / `tunnel_state_changed` / `session_switched` 等）。

### 4.3 影子预审与检查点

- 本机 Stdio MCP 新增第 7 个工具 `advisor_shadow_push`（远程 28800 仍严格只有 6 个工具，不暴露影子能力）：
  `advisor_shadow_push(workspace_path, ag_session_id, execution_id, event_id, stage="shadow:stream", intent="", question="", changed_files=[], force=False)`
  对应本地 HTTP `POST /api/mcp/advisor_shadow_push`。
- 语义：
  - `stage` 强制以 `shadow:` 开头；任务落库 `tasks` 表但**不推进 `session.current_generation`**，也不会把同会话正式在途任务置为 STALE（正式 generation 推进只看非 shadow 任务）。
  - 默认列表/待审计数/收件箱/Hook 自动派发等只看正式任务：`db.list_tasks(..., include_shadow=False)` 默认过滤 `COALESCE(stage,'') NOT LIKE 'shadow:%'`；`count_pending_tasks` 同理；`List inbox`、`get_review_inbox` 与 `/api/inbox` 均过滤影子任务。`seal_cloud_chat` 检查最新任务时会 `include_shadow=True`。
  - 防抖/节流/缓存：`ShadowCheckpointCache` 每会话环形缓冲 16 条；同一 `snapshot_hash` 处于 `running`/`ready` 时不重复派发（`throttled=True, reason=snapshot_unchanged`）；不同快照在 `dispatch_interval_seconds=15s` 内默认节流（`reason=throttled`），传 `force=true` 可强制。重复派发会复用相同 `(execution_id, event_id)` 的影子任务行；若该唯一键已属于正式任务则返回 `409 TASK_ID_CONFLICT`。
  - 派发：向扩展异步发送 `dispatch_prompt(mode="shadow")`，同时在 `ag_overlay` 广播 `shadow_checkpoint(running)`。
  - 完成：Gemini 通过远程 `submit_verdict` 提交后，`RemoteToolService._maybe_complete_shadow_cache` 将缓存标记 `ready`（记录 `verdict`/`summary`/`issues`，注入 `shadow_verdict:<V>` 与最多 3 条 issue 摘要风险提示），通过 `on_shadow_verdict_ready` 发 `shadow_hint` 气泡与 `shadow_verdict_ready` 事件；`verdict_submitted` journal 事件带 `shadow: true`，`_translate_journal_row` 不把它广播给 legacy 客户端。
- 快速拉取：本机 Stdio 工具 `advisor_pull(..., checkpoint_mode="fast")`（`PullBody.checkpoint_mode`）：
  - 命中内存缓存 `running` → `review_state="SHADOW_RUNNING"`、`has_verdict=False`、`pending=True`、`cache_hit=True`、`shadow_ready=False`、`risk_hints`、`latency_ms`；
  - 命中 `ready` → `review_state="SHADOW_READY"`、`verdict`/`shadow_verdict`、`issues`、`summary_one_line`、`cache_hit=True`、`has_verdict=False`（不伪造正式裁决）；
  - 未命中则回退到完整 pull 并补充 `checkpoint_mode="fast"`、`cache_hit`、`latency_ms`。传入影子 `task_id` 可定位其快照缓存；对影子任务调用普通完整 pull（非 fast）会得到 `400 SHADOW_TASK_NOT_FORMAL`。
  - `advisor_pull` 的标准流程仍针对正式任务；AG 可以“边干活边影子推、步骤末尾 fast 秒取风险提示”，再在需要正式裁决时走 `advisor_push` / `advisor_pull`。

### 4.4 其余本阶段修复

- **裁决 schema 校验失败可重试**：`VerdictValidator.validate_and_store` 对字段级校验错误不再把任务置为终态 `ERROR`；保留原 `review_state`（`verdict=None`、`user_confirmed=0`、`verdict_json=None`），在日志 detail 记录 `review_state_preserved`，Gemini 可修正 payload 后对同一 `task_id` 重试。`docs/GEMINI_GEM_PROMPT.md` 已同步精确的 `issues[]` 字段约束（`severity: high|medium|low`、`file`、可选 `line`、`message`、可选 `suggestion`；禁止 `problem`/`location`/`critical`）及 `user_confirmed=true` 要求。
- **封存校验强化**：`seal_cloud_chat` 只接受属于当前 `ag_session_id` 且 `created_at` 不早于本会话最新任务（或会话创建时间）的 Gemini curated 快照，否则 `409 SNAPSHOT_NOT_SAVED`；成功后 `current_generation+1`、清空 `gemini_chat_url`、将该会话在途的 `PENDING_TRIGGER`/`GEMINI_READING` 任务标记 `STALE`（`verdict=STALE`、`error_msg=CLOUD_CHAT_SEALED`）、清理该会话内存 shadow 缓存，已 `READY` 任务与历史、快照、记忆保留。响应仍为 `{"ok": true, "safe_to_delete_cloud_chat": true}`。
- **远程读文件与请求体限制**：远程 `/mcp` 的 POST 请求体上限 2MB，超限直接返回 `413 PAYLOAD_TOO_LARGE`（含 chunked 流式读取超限，读取在鉴权后、Kill Switch 判定前进行）；`read_workspace_file` 拒绝二进制文件（`BINARY_FILE`）、>2MB 文件（`FILE_TOO_LARGE`）、单行 >8000 字符（`LINE_TOO_LONG`）、输出 >256KB（`OUTPUT_TOO_LARGE`），并保留沙箱路径/符号链接检查、脱敏与不可信信封包裹。所有 8 个远程工具均记录远程活跃时间，供隧道闲置判定使用。
- **闲置隧道按需唤醒**：配置新增 `auto_start_tunnel_on_push: bool = false`（默认关闭保持显式控制）。开启后正式 push/hook/报错任务进入 `PENDING_TRIGGER` 时，`on_task_queued` 异步调用 `_start_auto_tunnel_async` → `start_tunnel()`，不阻塞 push 返回；`tunnel_idle_timeout_minutes=0` 仍可禁用闲置自动断开（`>0` 时 Watcher 照旧，退出时自动关隧道）。

---

## 5. 安全边界与验证

- 28799 的 UI 端点不改变原有防线：`/api/*` 仍需 Bearer + 严格 `Host: 127.0.0.1:<local_port>`；`/overlay/handshake` 只对经 `OriginGuard` 验证的悬浮层/固定扩展 ID 且带自定义头返回 token，外部网页与本机任意 dev server 无法静默读取。28799 绝不由隧道暴露。
- 28800 仍由 `RemoteGuardMiddleware` 严格限制为 `/mcp` + OAuth 公开端点；所有其它路径 404；远程工具集合为 23 个；影子预审、内嵌 UI、握手与本地管理接口都不存在于 28800。
- 内嵌 bundle/loader 不包含 token、不访问磁盘/SQLite、不打开外网连接（只连 `127.0.0.1:28799`）；气泡与流式状态只保存在 Daemon 内存 `OverlayHub`，重启即清空，持久事实仍只来自 SQLite。
- 补丁只写入选定 Antigravity 目录内的目标文件与其 `.advisor.bak`，状态文件写入 `~/.ag-advisor/antigravity_patch/state.json`；不触碰系统其它位置。
- 测试覆盖：`tests/test_overlay_shadow.py`（握手/静态资源/WS 角色与流式/动作/影子预审/封存/远程限制/自动开隧道/扩展清单）、`tests/test_patch_ag_workbench.py`（合成/真实 asar 副本的补丁-幂等-状态-回滚、目录模式 HTML+CSP 引号回归、运行中保护与更新后备份刷新、CLI 退出码）。运行：`python -m pytest tests/test_overlay_shadow.py tests/test_patch_ag_workbench.py -q`。

---

## 6. 运维速查与已知限制

- **启动**：`python scripts/start_advisor.py --config <config.json>`（仅内嵌悬浮层模式，旧版 PySide6 悬浮球已弃用且 `--legacy-ui` 已移除）；仅 Daemon 时 `--no-ui`。
- **首次启用内嵌悬浮层**：应用补丁后需**完全关闭并重新打开 Antigravity**，`dist/preload.js` 才会加载 loader。若 Antigravity 正在运行，可先关闭再执行 `python scripts/patch_ag_workbench.py --apply`，或运行启动器让 watcher 在关闭后自动补丁并重启 Antigravity。
- **回滚**：`python scripts/patch_ag_workbench.py --restore`（先关闭 Antigravity），重启后恢复原样；旧版 PySide6 悬浮球已弃用，不再提供 `--legacy-ui` 回退。
- **Antigravity 自动更新或 modelPatch/HUD 整包部署后**：会覆盖 `app.asar` 并清除 overlay 标记；重新运行 `start_advisor.py` 或关闭 Antigravity 后执行 `patch_ag_workbench.py --apply` 即可（当前归档无任何标记时，过期 `.advisor.bak` 会自动刷新为新构建原始字节；若归档仍含旧补丁标记则保留原始备份）。建议同时把 `start_advisor.py` 作为开机/常驻启动入口，watcher 会在更新落盘且 Antigravity 退出后自动重打（默认 20s 轮询）。
- **Gemini DOM 改版**：若伴生扩展无法输入/采集，检查 `browser_bridge/content.js` 的选择器与 turn 检测；扩展弹窗会显示最近错误，Daemon 日志会有 `bridge_error` 气泡。
- **Antigravity CSP/沙箱变化**：若未来版本在动态渲染页启用严格 CSP 阻止加载回环脚本，需要在该版本页面响应/HTML 的 CSP 中追加 `http://127.0.0.1:28799` 与 `ws://127.0.0.1:28799`（目录模式已自动处理）；这属于厂商更新后的必要维护点，已由补丁脚本的 `up_to_date` 标记版本化（当前 `v1`）。
- **影子预审不是正式裁决**：`SHADOW_READY` 只作风险提示，不改变正式任务状态、不计入 `pending_count`、不推进 generation；正式流程仍以 `advisor_push` + 远程 `get_review_package`/`submit_verdict` 为准。

---

## 7. Phase 3：PWA Shell 对话壳模式

### 7.1 模式与回退

- `dialog_shell_mode` 默认 `"overlay_proxy"`（隔离浏览器后台静默 + Antigravity 内嵌悬浮层代理）；可设为 `"pwa_shell"` 启用 Gemini PWA 页内对话壳（Advisor 工具栏、提示槽与动作卡），或 `"embedded_legacy"` 回退到仅 Antigravity 内嵌悬浮层。
- 两种载体通过 `overlay_actions_sync`（携带 `bridge_connected`）同步动作卡 / 数据授权状态，并互斥显示：页内壳可见时内嵌悬浮层不重复展示动作卡。
- 退出 PWA 壳模式：编辑 `config.json` 将 `dialog_shell_mode` 设为 `"overlay_proxy"` 或 `"embedded_legacy"` 并重启 Daemon，或断开伴生扩展（关闭/重载扩展、关闭 Gemini 标签页）。

### 7.2 页内工具栏与提示槽

- `browser_bridge/content.js` 在 Gemini 页面注入 closed shadow DOM 宿主 `#ag-advisor-shell-host`，顶部 28px 工具栏含 4 个元素：状态圆点 + 截断会话标题、置顶按钮（`📌`）、「交付 AG」按钮（发起 `plan_handoff` 确认卡）、「⋯」菜单（悬浮层动作 / 会话控制，`Esc` 关闭）。
- `.ag-notice-slot` 提示槽展示草稿保护 / URL 漂移（`url_drifted`）警告及恢复动作。
- 皮肤分 `minimal` / `focused` 两档（由 `shell_focus_css` 控制）；hydration 自检失败时自动回退 minimal，并提供「重试完整皮肤」操作。

### 7.3 Phase 2B：`plan_handoff` 与动作卡

- 选材：优先页面选中文本，否则取最新 Gemini 回答 Markdown（保留 fenced code）。
- 确认动作：`confirm_execute` / `confirm_context_only` / `cancel`；解析幂等，重复提交不重复生效；支持数据授权逐项撤销（`revoke_data_grants`）。
- 流式输出（`is_streaming`）或 URL 漂移（`url_drifted`）时卡片与提示槽显示降级警告，须用户确认后再提交。

### 7.4 配置项（`config.example.json`）

| 键 | 取值 / 默认 |
| --- | --- |
| `dialog_shell_mode` | `"overlay_proxy"`（默认）/ `"pwa_shell"` / `"embedded_legacy"` |
| `shell_dock_mode` | `"popover"`（默认）/ `"dock_right"` |
| `shell_topmost` | `true` |
| `shell_focus_css` | `true` |
| `shell_inactive_opacity` | `80..255`，默认 `192` |
| `shell_width` | `380..900`，默认 `450` |
| `shell_height` | `420..1400`，默认 `680` |
| `shell_hide_taskbar` | `false` |

### 7.5 运维与验证

- **扩展更新**：`chrome://extensions` 重新加载本扩展 → 刷新 Gemini PWA 标签页；若改动了 Python/Daemon 代码，需重启 Daemon 后重新刷新页面握手。
- **凭据不变**：不改变 Gemini 登录方式，不引入 Gemini API Key。
- **开发探针**：`scripts/probe_pwa_shell.py` 为未纳入版本跟踪的调试探针，不属于运行时或提交面，请勿删除；仓库内不应残留临时 JSON/日志。
- **验证**：`python -m pytest tests/test_overlay_shadow.py tests/test_window_shell.py tests/test_patch_ag_workbench.py -q`；文档改动用 `git diff --check` 与尾随空白检查校验。
