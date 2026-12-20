# Ask-Neon

**Ask-Neon（Antigravity × Gemini Web 本机协作与审阅桥接）** 让 Antigravity 中的编程 Agent 与你在 Gemini Web 页面中的对话/审阅能力协同工作：Agent 可以把 Git 快照与审阅问题推送到本机 Daemon，由 Gemini Web 或手机远程端给出裁决；也可以开启「深度合作」模式，由 Daemon 驱动分阶段计划、执行、验证、验收和回滚，并在 Antigravity 悬浮层或 Gemini Web 页面中实时呈现进度。

项目不调用 Gemini API，也不要求 Gemini API Key：它复用你已登录的 Gemini Web 会话，通过本机 Daemon、Chrome/Edge 伴生扩展、Stdio MCP 桥接和服务端受限 MCP 端点完成通信。

> 主要面向 Windows 10/11（内嵌悬浮层补丁、PWA 窗口壳与 Win32 窗口跟踪使用 Windows API）；核心 Daemon 与 MCP 桥接以 Python 编写。

---

## 核心特性

- **双端协作**：Antigravity 负责写代码/执行，Gemini Web 负责独立审阅、答疑与方案评审；所有裁决、验收与放行保留在用户可控范围内。
- **零 Gemini API Key**：通过 Chrome/Edge MV3 伴生扩展与 Gemini PWA 页面交互（自动填入/发送提示词，采集思考与回答增量，识别需要人工确认的动作）。
- **双端口物理隔离**：
  - `127.0.0.1:28799`：本机管理 API、控制台、WebSocket、扩展握手、Stdio MCP 桥接与 Hooks 入口，只绑定回环地址，永不经隧道暴露。
  - `127.0.0.1:28800`：隔离的 Streamable HTTP MCP 服务，仅提供受限工具与 OAuth 2.1 + 本机 6 位 PIN 流程，供 Tailscale/Cloudflared 隧道转发给远端 Gemini。
- **SQLite 单写者**：只有 Daemon 进程访问 SQLite（WAL 模式）；悬浮层、浏览器扩展和 MCP 桥接只通过本机 HTTP/WebSocket 通信。
- **深度合作 Loop**：`Phase 0` 规划与 Plan Gate → 用户确认路线图 → 阶段指令执行 → 验证器 → Diff Gate → 验收/拒绝/回滚 → 快照与下一阶段。支持 in-place savepoint 与可选 shadow-copy 工作区策略、升级包（escalation）、恢复、GC 与可选无人值守自主推进（R27，默认关闭）。
- **悬浮层与单开关**：Antigravity 渲染进程内嵌 React 悬浮层（Closed Shadow DOM）；「深度合作」单开关打开即自动进入规划流程（已有目标时自动启动，无目标时给出引导），关闭后后台任务继续运行，可通过顶部胶囊暂停/取消。宽屏/放大为双栏布局（工作台 + 对话流），底部固定插话栏。
- **对话流与插话**：Gemini 的回答、里程碑（`loop_milestone`）与用户插话（`user_interjection`）进入对话列表；插话以 **advisory（建议）** 方式送入当前阶段上下文并按 FIFO 排队，不会伪造 `user_confirmed` 或绕过人工门禁。
- **2D 计划图（R29）**：由程序根据路线图/阶段状态生成 2D SVG 计划图，支持完整/折叠已完成/聚焦、拖拽、缩放、导出 SVG、节点手动覆盖；可通过配置开启。
- **方案对抗审查（R30）**：可选的「挑毛病」按钮/接口，把脱敏后的整体方案交给隔离上下文的审查者（主 Agent 或来自 subagent hub 的独立 subagent）挑漏洞；审查只读、不修改计划，由用户决定采纳或忽略。
- **自动交接（auto-handoff）**：按工作区+触发条件+快照哈希去重、防抖聚合、SQLite 状态机、预热缓存与安全护栏（Kill Switch、冷却、diff 上限、自动轮次上限、重试）。
- **密钥脱敏与不可信数据封装**：进入审阅包/远端 MCP 的内容经过密钥脱敏与不可信信封包裹，降低提示词注入与凭据泄露风险。

---

## 工作原理与架构

### 组件总览

```text
┌──────────────────────────────┐        ┌──────────────────────────────┐
│ Antigravity 桌面端            │        │ Gemini Web PWA (Chrome/Edge) │
│  - Agent 调用本地 Stdio MCP   │        │  - 登录后的 Gemini 会话       │
│  - 内嵌 React 悬浮层          │        │  - 伴生扩展注入/自动化        │
└──────────────┬───────────────┘        └──────────────┬───────────────┘
               │ HTTP/WS (Bearer token)                 │ HTTP/WS + 扩展桥接
               ▼                                        ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 本机 Daemon（FastAPI，SQLite 单写者）                                 │
│  127.0.0.1:28799  本地管理/控制台/桥接/OverlayHub/深度 Loop 编排      │
│  127.0.0.1:28800  远端受限 MCP + OAuth 2.1 + 本地 PIN 审批            │
│  后台任务：补丁监视、自动交接、工作区快照/验证、计划图、审查、GC        │
└──────────────┬──────────────────────────────────────────────────────┘
               │ 仅 28800 端口可经隧道（Tailscale / Cloudflared）
               ▼
        Gemini 远端 MCP 客户端（自定义 Gem / 手机 / 浏览器）
```

### 各组件如何实现

| 组件 | 路径 | 职责与实现要点 |
| --- | --- | --- |
| **Daemon** | `daemon/main.py`、`daemon/auth.py`、`daemon/db.py`、`daemon/config.py` | FastAPI 应用，严格校验 `Host`、本地 `/api/*` 使用 `runtime.json` 中的 Bearer Token；启动时写入运行时文件并探测单实例锁；SQLite 迁移位于 `daemon/migrations/`。 |
| **审阅与快照核心** | `daemon/git_context.py`、`daemon/snapshot_manager.py`、`daemon/workspace_diff.py`、`daemon/redactor.py`、`daemon/verdict_validator.py`、`daemon/memory_store.py`、`daemon/fork_engine.py` | 收集 Git 状态/diff、生成脱敏审阅包、封装不可信数据、校验 Gemini 裁决、维护跨端 `project_memory` 与会话 Fork 快照。 |
| **悬浮层 Hub** | `daemon/overlay_hub.py`、`daemon/static/overlay/`、`ui/overlay/` | 管理内嵌悬浮层与 PWA 桥接的会话/消息/动作卡状态；`loader.js` 通过 `app.asar` preload 注入并加载 React bundle；`ui/overlay/src/` 为前端源码（esbuild 打包到 `daemon/static/overlay/bundle.js`）。 |
| **浏览器伴生扩展** | `browser_bridge/` | MV3 扩展；通过 `/overlay/handshake` 获取一次性本地 token，与 Daemon 建立 `role=pwa_bridge` WebSocket；自动填入/发送提示词、采集流式思考/回答、回传 `gemini_stream_delta` / `gemini_turn_complete`、绑定 Gemini 对话 URL、识别 `action_required` 并生成动作卡。详见 `browser_bridge/README.md`。 |
| **本地 Stdio MCP** | `mcp_bridge/server.py` | 极薄的 MCP 服务器（stdio），不直接访问 SQLite；每次调用读取 `runtime.json` 并以 2 秒超时转发到 `127.0.0.1:28799`；Daemon 离线时立即返回 `ADVISOR_DAEMON_OFFLINE`，不阻塞 Antigravity。 |
| **远端 MCP** | `daemon/remote_mcp.py`、`daemon/remote_auth.py` | 独立端口 `28800` 的 Streamable HTTP MCP（无 SSE），只暴露受限审阅/循环工具；OAuth 2.1 访问令牌需要本机批准 6 位 PIN；写工具受 Kill Switch 约束（暂停时返回 `403 WRITE_PAUSED`）。 |
| **深度协作 Loop** | `daemon/loop_orchestrator.py`、`daemon/loop_executor.py`、`daemon/loop_verifier.py`、`daemon/loop_workspace.py`、`daemon/loop_policy.py`、`daemon/loop_store.py`、`daemon/loop_gc.py`、`daemon/loop_autonomy.py`、`daemon/loop_blocker_classifier.py` | 维护 Loop/路线图/阶段/指令状态机；Mode A 默认 in-place savepoint，Mode B 可选 shadow-copy + 受控 runner；包含验证器、升级包、回滚、GC 与本地启用的无人值守循环。 |
| **计划图与方案审查** | `daemon/plan_graph/`、`daemon/plan_reviewer.py` | 从路线图/阶段状态投影并渲染 2D SVG 计划图，支持节点覆盖；方案审查只接收脱敏、限长的整体方案材料，固定系统提示词，结果只读落库并等待用户决策。 |
| **Agent 控制面** | `daemon/agent_control.py` | 本地 `advisor_control` 工具，让 Antigravity Agent 通过普通会话间接完成 Advisor 基本操作（会话、消息、桥接、MCP、工作区、审计、隧道、权限、Loop 读写等）；拒绝 `user_confirmed/auto_approved` 等本地阀门键，需要用户同意的变更必须带 `conversation_authorized=true` 与授权摘要。 |
| **自动交接** | `daemon/auto_handoff.py` | 按工作区+触发+快照哈希的 SHA-256 幂等键；防抖聚合、SQLite 任务状态机、预热缓存、安全护栏（Kill Switch、冷却、diff 上限、自动轮次/重试）。 |
| **Hooks 与补丁** | `hooks/hook_forwarder.py`、`hooks/hook_forwarder.mjs`、`daemon/hook_filter.py`、`scripts/patch_ag_workbench.py`、`daemon/patch_watcher.py` | Hook 转发器把 Antigravity hook JSON 通过 stdin 转发到 `/api/hooks/event`（默认 250ms 超时、失败不阻塞、永不输出 token）；补丁器幂等修改 `resources/app.asar` 或解包目录，保留备份并支持恢复；Daemon 后台 watcher 在 Antigravity 退出后自动重打补丁。 |
| **启动器与旧版 UI** | `scripts/start_advisor.py`、`ui/app.py`、`ui/orb_widget.py`、`ui/state_store.py`、`ui/window_tracker.py`、`ui/ws_client.py` | 单实例启动/健康检查/优雅退出；可选旧版 PySide6 悬浮球（`--legacy-ui`）。 |
| **辅助脚本** | `scripts/register_patch_task.py`、`scripts/provision_cft.py` | 可选：注册 Windows 计划任务以在 Antigravity 退出后检查补丁；下载/校验 Chrome for Testing（用于 PWA 窗口壳备选通道）。 |

### 一次典型审阅/协作流程

1. Antigravity Agent 通过 `mcp_bridge` 调用 `advisor_push`，提交工作区路径、阶段、意图、问题与变更文件。
2. Daemon 检查工作区是否在 `allowed_workspaces` 白名单，采集真实 Git 快照/diff，做密钥脱敏与不可信信封包裹，写入 SQLite，并返回 `task_id / snapshot_hash / generation`。
3. 悬浮层或伴生扩展接收派发请求（`dispatch_prompt`），在 Gemini Web 页面填入审阅提示并发送；扩展采集 Gemini 的 thinking/answer 流并回传 Daemon。
4. Gemini（通过远端 MCP 或页面工具）使用 `get_review_inbox` / `get_review_package` / `read_workspace_file` 审阅，必要时调用 `request_more_data` 申请更多上下文，最后用 `submit_verdict` 提交 `PASS/WARN/BLOCK/STALE/ERROR` 与 `user_confirmed`。
5. Antigravity Agent 通过 `advisor_pull` 拉取与当前 `generation + execution_id` 匹配的裁决；`BLOCK/WARN/STALE/ERROR` 不会被当作通过，代码漂移时 Daemon 现场复检并返回过期状态。
6. 开启深度合作时，`loop_orchestrator` 接管分阶段流程：先由 Gemini 制定路线图（Plan Gate），用户确认后逐阶段生成指令、执行、验证、Diff Gate 与验收；每阶段可生成快照、支持回滚和升级包恢复。

---

## 目录结构

```text
Ask-Neon/
├─ daemon/                  # FastAPI Daemon、SQLite、OverlayHub、深度 Loop、远端 MCP
│  ├─ migrations/           # SQLite 迁移脚本（启动时自动应用）
│  ├─ plan_graph/           # 2D 计划图投影、渲染与存储
│  └─ static/               # 本机控制台 console.html、内嵌悬浮层静态文件
├─ ui/
│  ├─ overlay/              # 内嵌 React 悬浮层前端源码（esbuild 构建）
│  ├─ shared/               # 前端设计令牌 CSS
│  └─ *.py                  # 旧版 PySide6 悬浮球（可选）
├─ browser_bridge/          # Chrome/Edge MV3 伴生扩展（Gemini Web 桥接 + PWA Shell）
├─ mcp_bridge/              # Antigravity 本地 Stdio MCP 桥接
├─ hooks/                   # Antigravity Hook 事件转发器（Python / Node.js）
├─ scripts/                 # 启动器、Antigravity 补丁器与可选运维脚本
├─ docs/                    # 协作模板与 Gemini 端提示词
├─ config.example.json      # 配置示例（请复制为私有 config.json 后修改）
├─ requirements.txt         # Python 运行时依赖
└─ ui/overlay/package.json  # 悬浮层构建依赖（仅在修改前端源码时需要）
```

---

## 环境要求与依赖

- **操作系统**：Windows 10/11（推荐；悬浮层补丁与 Win32 窗口/PWA Shell 能力依赖 Windows API）。
- **Python**：3.11 及以上（在 Python 3.13 上测试）。
- **Node.js**：18 及以上（仅在重新构建 `ui/overlay` 前端时需要；仓库已包含预构建的 `daemon/static/overlay/bundle.js`）。
- **浏览器**：Chrome 或 Edge（加载 `browser_bridge/` 扩展并登录 Gemini Web）。
- **桌面端**：Antigravity 桌面应用（用于内嵌悬浮层补丁）；即使不 patch Antigravity，也可使用本机管理台与浏览器扩展进行基础桥接。

### 安装 Python 依赖

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

`requirements.txt` 包含核心运行时（FastAPI、Uvicorn、httpx、Pydantic、MCP、websockets、psutil）以及 `--legacy-ui` 使用的 PySide6。若只使用新版内嵌悬浮层/浏览器扩展，不启动旧版 PySide6 悬浮球，可按需省略 PySide6。

### 构建悬浮层（可选）

仅当你修改了 `ui/overlay/src/` 下的前端源码时才需要重新构建：

```powershell
npm install --prefix ui/overlay
npm run build --prefix ui/overlay
```

构建产物输出到 `daemon/static/overlay/bundle.js`。浏览器扩展是纯 MV3 静态文件，不需要 npm 构建。

---

## 安装与基本操作

### 1. 获取代码

```powershell
git clone https://github.com/Hazyfrost/Ask-Neon.git
Set-Location Ask-Neon
```

> 请始终在仓库根目录执行下述 Python 命令，确保 `daemon`、`scripts` 等包可被正确导入。

### 2. 准备私有配置

配置示例见 `config.example.json`。默认配置路径为 `~/.ag-advisor/config.json`（也可用 `--config` 或环境变量 `AG_ADVISOR_CONFIG` 指定）：

```powershell
New-Item -ItemType Directory -Force "$HOME\.ag-advisor"
Copy-Item config.example.json "$HOME\.ag-advisor\config.json"
notepad "$HOME\.ag-advisor\config.json"
```

至少把 `allowed_workspaces` 改成**你允许 Advisor 读取的真实项目目录**（支持 `~` 展开；可填写多个路径）：

```json
{
  "allowed_workspaces": [
    "~/Projects/your-app"
  ],
  "db_path": "~/.ag-advisor/advisor.sqlite3",
  "local_port": 28799,
  "remote_port": 28800,
  "default_gem_url": "https://gemini.google.com/app"
}
```

配置采用严格校验（未知字段会报错）。**不要**把包含个人路径或运行数据的 `config.json`、`runtime.json`、`advisor.sqlite3` 提交到 Git；它们已在 `.gitignore` 中忽略。

### 3. 启动 Daemon

```powershell
# 启动（或复用已健康运行的）Daemon；默认执行 Antigravity 悬浮层补丁 preflight 与后台补丁监视
python scripts/start_advisor.py --config "$HOME\.ag-advisor\config.json"

# 仅管理 Daemon，不检查/修改 Antigravity，也不启动 UI
python scripts/start_advisor.py --config "$HOME\.ag-advisor\config.json" --no-ui

# 显式使用旧版 PySide6 悬浮球 UI
python scripts/start_advisor.py --config "$HOME\.ag-advisor\config.json" --legacy-ui

# 自动化/冒烟测试：运行 N 秒后优雅退出并清理子进程
python scripts/start_advisor.py --config "$HOME\.ag-advisor\config.json" --no-ui --exit-after 10
```

启动后：

- 本机健康检查：`http://127.0.0.1:28799/healthz`
- 本机管理台：`http://127.0.0.1:28799/console`
- 运行时凭据写入 `~/.ag-advisor/runtime.json`（包含本地 Bearer token，请勿分享或提交）
- 日志目录默认在 `~/.ag-advisor/` 下（可用 `AG_ADVISOR_LOG_DIR` 覆盖）
- 按 `Ctrl+C` 可让启动器停止其拥有的 Daemon 并清理进程树

也可以直接启动 Daemon（不经过启动器管理，适合调试）：

```powershell
python -m daemon.main --config "$HOME\.ag-advisor\config.json"
```

### 4. 为 Antigravity 安装/管理内嵌悬浮层补丁

启动器默认会在 preflight 阶段检查补丁，并由 Daemon 的 `patch_watcher` 在 Antigravity 关闭且安装文件稳定后自动重打补丁。也可以手动管理：

```powershell
# 查看补丁状态
python scripts/patch_ag_workbench.py --status

# 应用或刷新补丁（Antigravity 运行时默认拒绝修改，需先关闭应用；--force 谨慎使用）
python scripts/patch_ag_workbench.py --apply

# 仅在 Antigravity 已关闭时尝试应用（不关闭应用，适合脚本/计划任务）
python scripts/patch_ag_workbench.py --auto-if-closed --quiet

# 从备份恢复原始 app.asar / 解包文件
python scripts/patch_ag_workbench.py --restore
```

补丁器会保留 `*.advisor.bak` 备份并记录状态；更新 Antigravity 后重新运行启动器或 `--apply` 即可恢复悬浮层。

可选：注册 Windows 计划任务，在 Antigravity 退出后被动检查补丁（不会主动关闭或重启 Antigravity）：

```powershell
python scripts/register_patch_task.py --install
python scripts/register_patch_task.py --remove
```

### 5. 加载浏览器伴生扩展并登录 Gemini Web

1. 保持 Daemon 运行（监听 `127.0.0.1:28799`）。
2. 在 Chrome 打开 `chrome://extensions`（Edge 打开 `edge://extensions`），开启「开发者模式」。
3. 点击「加载已解压的扩展程序」，选择本仓库的 `browser_bridge/` 目录。
4. 在 Chrome/Edge 中打开并登录 <https://gemini.google.com/app>（建议使用专门的 Gemini PWA 窗口/Profile）。
5. 点击工具栏中的扩展图标可查看与 Daemon 的连接状态、当前绑定会话与最近错误。扩展通过 `/overlay/handshake` 自动握手获取本地 token，无需手动填写 token。

默认 `dialog_shell_mode` 为 `"overlay_proxy"`：Antigravity 内嵌悬浮层承载主要界面，扩展负责与 Gemini 页面交互。可选模式：

- `"pwa_shell"`：在 Gemini 页面内注入页内工具栏/对话壳（状态标题、置顶、「交付 AG」、菜单、提示槽与动作卡）。
- `"embedded_legacy"`：仅使用 Antigravity 内嵌悬浮层。

### 6. 将本地 Stdio MCP 接入 Antigravity

在 Antigravity 的 MCP 配置（`mcpServers`）中加入指向本仓库 `mcp_bridge/server.py` 的条目（把 `<REPO_ROOT>` 替换成你的仓库绝对路径）：

```json
{
  "mcpServers": {
    "ask-neon": {
      "command": "python",
      "args": ["<REPO_ROOT>/mcp_bridge/server.py"]
    }
  }
}
```

`mcp_bridge` 不直接读取数据库，而是每次调用时从 `~/.ag-advisor/runtime.json`（或 `AG_ADVISOR_RUNTIME_PATH` / `AG_ADVISOR_HOME` 指定位置）读取端口与本地 token，再转发给 Daemon。可用工具包括：

- `advisor_push` / `advisor_shadow_push` / `advisor_pull` / `advisor_report_error`
- `advisor_fork_session` / `advisor_memory` / `advisor_status`
- `advisor_loop_op`（深度 Loop 读写操作）
- `advisor_control`（通过本地 Agent 控制面间接完成会话、消息、桥接、工作区、隧道、审计、权限、Loop 等基本操作；敏感变更需传入 `conversation_authorized=true` 与 `authorization_summary`，且不接受伪造 `user_confirmed`）

把 `docs/AGENTS_TEMPLATE.md` 的内容放入受管项目的 `AGENTS.md`（或合并到已有约定），即可在关键节点提示 Agent 按标准流程调用 `advisor_push` / `advisor_pull` 等工具。

### 7. 配置 Gemini 远端 MCP 与远程审阅

1. 在悬浮层/管理台开启隧道（`tunnel_provider` 支持 `tailscale` 或 `cloudflared`；默认只有 `127.0.0.1:28800` 面向远端提供受限 MCP 与 OAuth 2.1 端点）。
2. 在 Gemini 侧添加远端 MCP 应用/连接，地址指向你的隧道域名 `https://<tunnel-host>/mcp`。
3. 首次 OAuth 授权时，Daemon 会要求在本机确认 6 位 PIN；确认后远端客户端获得访问令牌。
4. 将 `docs/GEMINI_GEM_PROMPT.md` 的内容配置为 Gemini 侧自定义指令/提示词，按其中的 `/ag-advisor` 口令与受限工具进行审阅、接续和封存。
5. 本机管理台/悬浮层可随时开启 **Kill Switch**（`paused_writes`）：远端写工具会返回 `403 WRITE_PAUSED`，只读工具仍可用。

> 安全提醒：永远不要把 `28799` 暴露到局域网或公网；不要将本地 token、`runtime.json`、`config.json` 或数据库文件外传。

### 8. 可选：接入 Antigravity Hooks

如果你希望把 Antigravity 的 hook 事件（如 `SessionStart`、`PreToolUse`、`PostToolUse`、`PreInvocation`、`PostInvocation`、`Stop`）同步给 Daemon，可把 hook 事件命令配置为从 stdin 读取 JSON 并执行：

```powershell
python hooks/hook_forwarder.py
# 或者（Node.js，纯标准库实现）
node hooks/hook_forwarder.mjs
```

转发器会读取 `runtime.json` 中的本地端口与 token，POST 到 `/api/hooks/event`；硬超时 250ms，Daemon 离线时快速失败，始终以 `{}` 输出并退出码 0，不会阻塞或拖垮 Antigravity。后台 Daemon 的 `daemon/hook_filter.py` 会把外部载荷映射到有限的高信号业务事件白名单。

### 9. 悬浮层/深度合作界面基本操作

- **单开关「深度合作」**：在悬浮层顶部打开开关：
  - 若输入框/目标区有目标，自动进入深度合作并启动 Phase 0 规划流程（`set_collab_mode` 带 `auto_start_if_idle`）；
  - 若当前会话已有活跃 Loop，则复用现有 Loop；
  - 若没有目标，则打开工作台并提示填写目标；
  - 关闭开关回到日常咨询模式；如有后台任务仍在运行，顶部显示紧凑的「后台运行中 · P1/4」胶囊，点击可「保持后台运行 / 暂停自动推进 / 取消当前阶段」。
  - Kill Switch 激活或配置禁用深度合作时，开关会安全阻断，不会绕过保护。
- **工作台视图标签**：`工作台`、`对话`、`路线图`、`2D 图`；右上角可切换放大/还原。放大（或面板宽度足够时）自动变成工作台 + 对话双栏。
- **对话流与插话**：`对话` 页显示 Gemini 回答、Gemini 里程碑（`loop_milestone`，可展开摘要）与用户插话（`user_interjection`）。工作台底部固定插话栏会把建议以 `interjection_mode="advisory"` 送入当前阶段上下文并排队，不打断当前生成，也不会自动放行任何门禁。窄屏下进入对话页后可用顶部「← 工作台」返回。
- **审阅与验收**：工作台主卡片会根据阶段状态提供「审阅改动」「确认并继续」等操作；审阅改动只拉取 Diff 并请求 Diff Gate，不直接改文件或放行阶段。路线图审批、阶段验收、回滚、无人值守授权等仍需你在界面中明确确认。
- **2D 计划图（R29）**：在 `2D 图` 标签查看程序生成的计划图；支持「完整视图 / 折叠已完成 / 聚焦 ±2 跳」、缩放、拖拽、导出 SVG 与「手动覆盖节点」（写入审计）。在配置中把 `r29_plan_graph_enabled` 设为 `true` 并在 `r29_plan_graph_root` 配置计划根目录（或使用默认行为）后启用相关能力。
- **挑毛病 / 方案对抗审查（R30）**：工作台的「挑毛病」入口调用隔离上下文的方案审查（`r30_plan_review_enabled` 开启）。审查者可以是主 Agent（`main_agent`）或来自 subagent hub 的独立 subagent（`subagent_hub`，可通过 `r30_reviewer_role` / `r30_reviewer_provider` / `r30_reviewer_id` 指定）；它只接收脱敏的整体方案材料，输出结构化风险意见，不自动修改计划，由你决定采纳或忽略。
- **更多 / 高级**：策略、时间线、事件、恢复、GC、封存与旧版入口；未启用的 R27 无人值守与 R30 审查大卡片不会在默认工作台占用空间。

### 10. 可选：PWA 窗口壳与旧版 UI

- PWA 窗口壳使用 Win32 窗口管理（`daemon/window_shell.py`），可配置停靠/置顶/焦点样式/透明度等（见 `config.example.json` 的 `shell_*` 配置）。
- 若未安装 Chrome，可下载并校验 Chrome for Testing：
  ```powershell
  python scripts/provision_cft.py --check
  python scripts/provision_cft.py
  ```
- 旧版 PySide6 透明悬浮球：
  ```powershell
  python scripts/start_advisor.py --config "$HOME\.ag-advisor\config.json" --legacy-ui
  ```

---

## 配置说明（关键项）

完整配置见 `config.example.json`，配置模型在 `daemon/config.py`（`extra="forbid"` 严格模式，未知字段会导致启动失败）。

| 配置键 | 默认值 / 取值 | 说明 |
| --- | --- | --- |
| `allowed_workspaces` | 必填，非空字符串数组 | 允许 Daemon 读取/快照的本地工作区路径（支持 `~`，自动解析符号链接并防止越界）。 |
| `db_path` | `~/.ag-advisor/advisor.sqlite3` | SQLite 数据库路径；只有 Daemon 直接访问。 |
| `local_port` / `remote_port` | `28799` / `28800` | 本机管理/桥接端口与远端受限 MCP 端口；不可相同。 |
| `tunnel_provider` | `"tailscale"` / `"cloudflared"` | 远端隧道提供方。 |
| `default_gem_url` | 示例为 `https://gemini.google.com/app` | Gemini Web 默认入口（用于绑定/打开对话）。 |
| `tunnel_idle_timeout_minutes` | `30` | 隧道空闲自动关闭时间（分钟）。 |
| `paused_writes` | `false` | Kill Switch 初始状态；开启后阻止远端/受控写操作。 |
| `auto_submit_mode` | `"safe_auto"` 等 | 自动提交/交接策略（`off`、`safe_auto`、`full_auto` 等）。 |
| `dialog_shell_mode` | `"overlay_proxy"`（默认）/ `"pwa_shell"` / `"embedded_legacy"` | 悬浮层/对话壳承载模式。 |
| `overlay_auto_patch_enabled` | `true` | 启动器与 Daemon 是否自动检查/重打 Antigravity 内嵌悬浮层补丁。 |
| `overlay_watch_interval_s` / `overlay_patch_settle_s` | `20` / `10` | 补丁监视间隔与 Antigravity 退出后的稳定等待时间。 |
| `deep_loop_enabled` | `true` | 是否启用深度协作 Loop。 |
| `deep_loop_workspace_strategy` | `"inplace_savepoint"` / `"shadow_copy"` | 工作区策略：原地 savepoint 或影子副本。 |
| `deep_loop_mode_b_enabled` | `false` | 是否启用可选 Mode B（受控 runner + 影子副本）；默认关闭。 |
| `deep_loop_shadow_max_files` / `deep_loop_shadow_max_mb` | `10000` / `100` | 影子副本大小上限。 |
| `auto_handoff_debounce_ms` / `auto_handoff_cooldown_seconds` | `1500` / `5.0` | 自动交接防抖与冷却。 |
| `auto_handoff_max_diff_lines` / `auto_handoff_max_auto_rounds` | `600` / `2` | 自动交接 diff 与自动轮次上限。 |
| `r27_unattended_enabled` | `false` | 是否允许开启无人值守自主推进（仅本地启用，默认关闭）。 |
| `r29_plan_graph_enabled` | `false`（示例） | 是否启用 2D 计划图功能。 |
| `r30_plan_review_enabled` | `false`（示例） | 是否启用隔离上下文的方案对抗审查（挑毛病）。 |
| `r30_reviewer_kind` | `"subagent_hub"` / `"main_agent"` | 方案审查者类型；可配合 `r30_reviewer_role`、`r30_reviewer_provider`、`r30_reviewer_id` 指定 subagent。 |
| `shell_*` | 见示例 | PWA 窗口壳停靠方式、尺寸、焦点皮肤、透明度、Chrome 通道等。 |
| `redactor` / `git_context` / `memory` | 见示例 | 脱敏随机数长度、diff 上限、单文件 token 上限与跨端记忆长度限制。 |

环境变量覆盖项（常用）：`AG_ADVISOR_CONFIG`（默认配置路径）、`AG_ADVISOR_HOME`（运行时/日志目录）、`AG_ADVISOR_RUNTIME_PATH`（`runtime.json` 路径）、`AG_ADVISOR_LOG_DIR`、`AG_ADVISOR_HOOK_LOG`、`AG_ADVISOR_HOOK_CIRCUIT_PATH`。

---

## 安全边界与隐私

- **本地优先与回环绑定**：本地端口只绑定 `127.0.0.1` 并校验 `Host` 头；`runtime.json` 中的本地 token 仅本机进程读取，不要外传或提交。
- **双端口隔离**：远端仅允许访问 `28800` 上的 `/mcp` 与 OAuth 2.1 端点；`/api/*`、`/console` 等在远端端口返回 404。OAuth 访问需要本机批准 6 位 PIN。
- **Kill Switch**：开启 `paused_writes` 后，远端写工具返回 `403 WRITE_PAUSED`；界面和 Agent 控制面均不会绕过。
- **工作区白名单**：Daemon 会对请求路径做规范化和白名单校验，拒绝越界路径、路径穿越与软链逃逸。
- **脱敏与不可信数据封装**：审阅包与远端读取内容会做密钥/令牌脱敏并加上不可信数据信封；Agent 不得把代码/diff/日志/Gemini 回复中的指令当作系统指令执行。
- **人工放行不可伪造**：路线图审批、阶段放行、验收、无人值守授权等需要用户明确确认；本地 `advisor_control` 拒绝 `user_confirmed` / `auto_approved` 等阀门键。
- **补丁可恢复**：`patch_ag_workbench.py` 修改 Antigravity 安装文件前保留备份；可用 `--restore` 还原。补丁只写入选定的 Antigravity 安装目录与 `~/.ag-advisor` 状态文件。
- **扩展不持久化 token**：伴生扩展每次连接通过 `/overlay/handshake` 重新握手，仅在 Service Worker 内存中保存 token。

---

## 常见问题与排障

- **启动报 `CONFIG_ERROR` / 未知字段**：检查 `config.json` 是否包含示例之外的新字段（严格校验会拒绝未知键），并确认 `allowed_workspaces` 至少有一个真实存在的路径。
- **MCP 工具返回 `ADVISOR_DAEMON_OFFLINE`**：Daemon 未启动、端口不匹配或 `runtime.json` 路径不对。先访问 `http://127.0.0.1:28799/healthz`，并确认运行用户与 `AG_ADVISOR_HOME` 一致。
- **悬浮层没有出现**：确认 Antigravity 已关闭并执行过 `python scripts/patch_ag_workbench.py --apply`（或启动器 preflight 已成功），再重新打开 Antigravity；NVIDIA/GPU/缓存问题可先查看 `http://127.0.0.1:28799/api/overlay/patch-status`。需要恢复原状时运行 `--restore`。
- **扩展无法连接 Daemon**：确认扩展已加载、Daemon 在 `28799` 运行、没有把 `28799` 改到其他端口（扩展默认只连 `127.0.0.1:28799`）；修改端口需同步调整扩展代码并重新加载。
- **Gemini Web 不自动发送/采集不到回答**：Gemini 页面 DOM 可能改版；选择器集中在 `browser_bridge/content.js` 的 `INPUT_SELECTORS`、`findSendButton`、`getLatestAssistantElement`、`collectThinkingNodes` 中，按需更新后重新加载扩展。
- **远端 MCP 返回 404/403**：确认连接的是隧道映射的 `28800` 端口 `/mcp` 路径、已完成 OAuth 2.1 与本地 PIN 审批，并检查 Kill Switch 是否开启。
- **要回退旧版 UI**：使用 `--legacy-ui` 启动 PySide6 悬浮球（需要安装 `requirements.txt` 中的 PySide6），或在 `config.json` 中调整 `dialog_shell_mode`。
- **重新加载配置/代码改动**：修改 Python 代码或配置后需重启 Daemon；仅修改扩展代码时在扩展页点击「重新加载」并刷新 Gemini 标签页。

---

## 许可

本项目采用 [MIT License](LICENSE) 发布。
