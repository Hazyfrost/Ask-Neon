# Antigravity Advisor · Gemini PWA 伴生扩展（MV3）

该扩展是浏览器侧伴生组件：连接本机 Daemon 的 **127.0.0.1:28799**（不接触公网 `28800`，不读取 SQLite / 磁盘），并与 Antigravity 内嵌悬浮层配合。默认启用 **PWA Shell 对话壳模式**（`dialog_shell_mode: "pwa_shell"`），可在 Gemini PWA 页面内直接承载 Advisor 工具栏与操作卡片；回退模式为 `embedded_legacy`（仅使用 Antigravity 渲染进程内嵌悬浮层）。

## 功能

- 与 Daemon 的 `ws://127.0.0.1:28799/ws?role=pwa_bridge` 建立长连接（通过 `/overlay/handshake` 获取一次性本地 token）。
- 接收 Daemon 派发的 `dispatch_prompt`：在 Gemini PWA 标签页自动填入并发送消息。
- 接收 `activate_gemini_tab`：在 Antigravity 切换会话时自动切换/聚焦对应的 Gemini 对话标签页。
- 接收 `fork_gemini_chat`：为交接产生的新 Antigravity 会话打开新的 Gemini 对话，并自动发送带 `fork_snapshot_id` 的接续提示词。
- 通过 MutationObserver 采集 Gemini 的最新思考（Thinking）和回答增量，实时以 `gemini_stream_delta` / `gemini_turn_complete` 回传 Daemon。
- 检测 Gemini 需要人工确认/选择的内容，回传 `action_required` 卡片。
- 自动识别 Gemini 对话 URL（`/app/<chat_id>`）并通过 `gemini_chat_bound` 绑定到当前 Advisor 会话。

## PWA Shell 模式

### 页内工具栏

PWA Shell 在 Gemini 页面内注入 **closed shadow DOM** 宿主 `#ag-advisor-shell-host`，顶部为 28px 工具栏，包含 4 个元素：

1. 状态圆点 + 截断的会话标题。
2. 置顶按钮（`📌`）。
3. **「交付 AG」** 按钮：发起 `plan_handoff` 计划交接，打开确认卡片。
4. **「⋯」菜单**：悬浮层动作 / 会话控制；按 `Esc` 关闭菜单。

内嵌悬浮层与 PWA Shell 通过 `overlay_actions_sync`（含 `bridge_connected`）保持动作卡与数据授权状态同步，并做**互斥显示**：页内壳可见时不再由 Antigravity 内嵌悬浮层重复展示动作卡。

### 提示槽（Notice Slot）

页内 `.ag-notice-slot` 承载草稿保护、URL 漂移（`url_drifted`）警告及恢复操作。皮肤分为 `minimal` 与 `focused` 两档：由 `shell_focus_css` 开启 focused 皮肤；若 hydration 自检失败，自动回退到 minimal 皮肤并在提示槽提供「重试完整皮肤」恢复动作。

### Phase 2B：`plan_handoff` 与动作卡

- **选材规则**：优先使用页面中已选中的文本；否则取最新一条 Gemini 回答的 Markdown（保留 fenced code 代码块）。
- **确认动作**：`confirm_execute`（确认并交付执行）、`confirm_context_only`（仅交付上下文）、`cancel`（取消）；解析具备幂等性，重复提交不会重复生效。
- **数据授权**：可在卡片中逐项「撤销」（`revoke_data_grants`）。
- **降级提示**：Gemini 仍在流式输出（`is_streaming`）或页面 URL 已漂移（`url_drifted`）时，卡片与提示槽会显示警告，需用户确认后再提交。

## 配置项（见 `config.example.json`）

| 键 | 取值 / 默认 | 说明 |
| --- | --- | --- |
| `dialog_shell_mode` | `"pwa_shell"`（默认）/ `"embedded_legacy"` | 对话壳载体模式 |
| `shell_dock_mode` | `"popover"`（默认）/ `"dock_right"` | 壳停靠方式 |
| `shell_topmost` | `true` | 窗口置顶 |
| `shell_focus_css` | `true` | 启用 focused 皮肤（hydration 失败自动回退 minimal） |
| `shell_inactive_opacity` | `80..255`，默认 `192` | 非激活态不透明度 |
| `shell_width` | `380..900`，默认 `450` | 壳宽度（DIP） |
| `shell_height` | `420..1400`，默认 `680` | 壳高度（DIP） |
| `shell_hide_taskbar` | `false` | 是否隐藏任务栏条目 |

## 安装（Chrome / Edge）

1. 确认本机 Daemon 已启动：`python scripts/start_advisor.py --config config.json`（监听 28799）。
2. 打开 `chrome://extensions`（Edge 为 `edge://extensions`），打开右上角「开发者模式」。
3. 点击「加载已解压的扩展程序」，选择本目录 `browser_bridge/`。
4. 用同一浏览器（建议使用专门的 Gemini PWA 窗口/Profile）打开 <https://gemini.google.com/app> 并登录。
5. 点击工具栏中的扩展图标可查看连接状态、当前会话与最近错误；无需手动输入 token。

> 扩展在 `manifest.json` 中通过固定公钥锁定扩展 ID（`fhpohfmfookedjmjobodjgbcjbphccmo`，可通过 `config.json` 的 `trusted_extension_ids` 追加自定义 ID），通过 `chrome-extension://<id>` Origin 访问 `http://127.0.0.1:28799/overlay/handshake`。Daemon 只对本机回环地址与已验证的 Origin 返回 token（更新到 v1.0.1 后需在 `chrome://extensions` 移除并重新加载一次扩展）。请勿把 28799 暴露到局域网/公网。不改变 Gemini 登录方式，也不引入任何 Gemini API Key。

## 更新与排障

- **仅扩展改动**：打开 `chrome://extensions` 点击本扩展的「重新加载」，再刷新已打开的 Gemini PWA 标签页。
- **Python / Daemon 改动**：重启 Daemon（`python scripts/start_advisor.py --config config.json`），随后刷新 Gemini PWA 标签页重新握手。
- **回退到 `embedded_legacy`**：在 `config.json` 中将 `dialog_shell_mode` 设为 `"embedded_legacy"` 并重启 Daemon；或断开伴生扩展连接（关闭/重载扩展、关闭 Gemini 标签页），页内壳与工具栏随即消失，由 Antigravity 内嵌悬浮层接管。
- **说明**：`scripts/probe_pwa_shell.py` 是未纳入版本跟踪的开发调试探针，不属于运行时或提交面，请勿删除，也无需随扩展分发。

## 注意

- 页面 DOM 结构可能随 Gemini 前端改版变化；选择器集中在 `content.js` 的 `INPUT_SELECTORS`、`findSendButton`、`getLatestAssistantElement`、`collectThinkingNodes` 中，必要时更新即可。
- 扩展不保存或打印 token（每次连接重新握手获取，仅保存在 Service Worker 内存变量中）。
- 若 Gemini 页面未授权麦克风/剪贴板等无关权限请求，扩展不会触发任何其他权限。
