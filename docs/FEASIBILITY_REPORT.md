# Phase 0 可行性实测报告（SPEC v3.1 / 无 API Key 双端 MCP 方案）

- 生成时间：2026-12-15 16:36 (+08:00)
- 工作区：`C:\Users\Chirnelle\.gemini\antigravity\scratch\Gemini-Advisor`
- 环境：Windows-11-10.0.26300 / Python 3.13.6
- 执行脚本：`python scripts/inspect_ag.py`（纯标准库、100% 只读）→ 输出 `./ag_env_report.json`
- 边界确认：未修改 Antigravity 安装目录或任何系统配置；Phase 0 仅使用白名单文件 `scripts/inspect_ag.py`、`scripts/poc_transparent_orb.py`、`docs/FEASIBILITY_REPORT.md`（以及脚本生成的 `ag_env_report.json`）。

---

## 1. 自动探测结果汇总

| 检查项 | 实测结果 | 状态 |
|---|---|---|
| Python 运行环境 | Python 3.13.6 (`C:\Users\Chirnelle\AppData\Local\Programs\Python\Python313\python.exe`) | OK |
| Python 依赖（`importlib.metadata` 探测） | `uvicorn 0.54.0`、`pydantic 2.14.3`、`mcp 2.3.0`、`websockets 17.4`、`pytest 9.2.0` 已装；`fastapi`、`httpx` 未装；`PySide6` 元包名 `NOT_INSTALLED`（备注见下） | 部分待补装 |
| Git | `git version 2.56.1.windows.2`（`C:\Program Files\Git\cmd\git.EXE`） | PASS |
| Tailscale / Funnel | `tailscale` 未安装 / 未找到 | 未就绪 |
| Cloudflared | `cloudflared version 2026.11.2`（`C:\Program Files (x86)\cloudflared\cloudflared.EXE`） | PASS（可与 Tailscale 二选一） |
| Antigravity 安装目录 | 检测到 1 个：`C:\Users\Chirnelle\AppData\Local\Programs\Antigravity`（`user_writable: true`，未修改，`resources/app/package.json` 未找到版本号） | PASS（只读） |
| 检测到的配置文件 | `C:\Users\Chirnelle\.gemini\config\mcp_config.json`（顶层键 `mcpServers`，size 1210 bytes） | PASS |
| 会话/存储线索目录 | 2 个：`~/.gemini/antigravity/brain`、`~/.gemini/antigravity/conversations` | PASS |

**关于 PySide6 报告 `NOT_INSTALLED` 的说明**：
`importlib.metadata.version("PySide6")` 返回 `NOT_INSTALLED`，但本机实际已安装并成功运行 `PySide6_Essentials 6.12.0` 与 `PySide6_Addons 6.12.0`（`python scripts/poc_transparent_orb.py --help` 退出码 0，`import PySide6` 正常）。若需要 `pip install PySide6` 标准元包名，可在 Phase 1 建 `requirements.txt` 时统一补齐。

**依赖补齐清单（Phase 1/2 前）**：
- `fastapi`（未装）
- `httpx`（未装）
- 如需标准元包，可安装 `PySide6`（当前已具备 Essentials + Addons 6.12.0 可运行）
- 注意：之前 Phase 0(v3.0) 曾安装 `mcp 2.3.0`、`google-genai 3.9.0`、`pywin32 312`；v3.1 不再需要 `google-genai` / `pywin32`（悬浮球 POC 仅用标准库 `ctypes`），无需主动卸载。

---

## 2. 必验 4 项（SPEC v3.1）

### 项 1：Gemini 网页 Custom Apps 与 Keep Activity（人工检查）

- **要求**：Google 个人账号在 `https://gemini.google.com` → Settings → Activity 确认 **Keep Activity** 已开启；Settings → Connected Apps 确认底部存在 **Custom apps / Add a custom app** 入口。
- **状态**：待人工核验（脚本无法在本地只读探测 Google 账号云端设置，已列入 `ag_env_report.json` 的 `manual_checklist_required`）。
- **核验结果记录**：[ ] 待用户确认 / 通过后勾选。

### 项 2：本机公网 HTTPS 隧道（Tailscale Funnel / Cloudflare Tunnel）

- **自动探测**：`tailscale` 未安装；`cloudflared 2026.11.2` 已安装可执行。
- **状态**：降级方案已具备（使用 Cloudflare Tunnel 代替 Tailscale Funnel）；需人工确认 `cloudflared` 已登录/可建立隧道并将本地 `127.0.0.1:28800` 转发为公网 HTTPS。
- **后续验证命令**：
  - `cloudflared tunnel --url http://127.0.0.1:28800`（Phase 2 由 `scripts/start_tunnel.py` 封装）
  - 或安装并登录 Tailscale 后使用 `tailscale funnel --bg 28800`。

### 项 3：Antigravity Hooks 载荷、MCP 配置路径及会话 ID 获取方式

- **自动探测（脚本已完成）**：
  - MCP 配置：`C:\Users\Chirnelle\.gemini\config\mcp_config.json`（顶层键 `mcpServers`）；
  - Antigravity 数据目录：`~/.gemini/antigravity/`（含 `brain/`、`conversations/`、`conversation_summaries.db` 等）；
  - 会话 ID 来源（此前只读探测已验证）：环境变量 `ANTIGRAVITY_CONVERSATION_ID`、Hooks 载荷 `conversationId`、`conversation_summaries.db.conversation_id` 均一致；
  - 实际 Hooks 事件（此前探测 + 官方文档只读核对）：`SessionStart`、`PreToolUse`、`PostToolUse`、`PreInvocation`、`PostInvocation`、`Stop`（camelCase protojson 载荷，由 Phase 3 `hook_filter.py` 映射到 7 类业务白名单事件）。
- **状态**：**PASS（只读证据充分）**；真实 AG 小任务 Hook 端到端转发将在 Phase 3 配置 `hooks.json` 时再次演练。

### 项 4：PySide6 透明悬浮球手感 POC（`scripts/poc_transparent_orb.py`）

- **脚本就绪**：已写入用户提供的 v3.1 POC（纯 PySide6 + `ctypes`，无需 `pywin32`），`python -m py_compile scripts/poc_transparent_orb.py` 与 `python scripts/poc_transparent_orb.py --help` 均退出码 0。
- **待人工实机确认（需在交互桌面运行）**：
  1. 圆外空白区域 100% 鼠标穿透；
  2. 自由跨屏拖动与贴边；
  3. 点击悬浮球切换状态并复制口令时，不抢 Antigravity / 记事本输入焦点（可用 `--target Notepad` 先测）；
  4. 最小化/恢复目标窗口时悬浮球同步隐藏/显示，以及右键菜单与系统托盘隐藏/唤起；
  5. 运行命令：`python scripts/poc_transparent_orb.py` 或 `python scripts/poc_transparent_orb.py --target Notepad`。
- **状态**：待人工实机核验（注意：本 Agent Shell 运行在隔离桌面 `exebox`，无法观察交互桌面窗口，故无法替代人工点击测试）。

---

## 3. 进入 Phase 1 前的人工确认门禁

1. 人工核验项 1（Gemini Settings → Activity / Connected Apps → Custom apps）并反馈结果。
2. 人工核验项 4（运行 `python scripts/poc_transparent_orb.py --target Notepad` 测试穿通/拖动/不抢焦点/最小化跟随）。
3. 确认云隧道采用 **Cloudflare Tunnel**（本机已装 `cloudflared 2026.11.2`）或补装 **Tailscale Funnel**。
4. 确认允许在 Phase 1 安装缺失依赖 `fastapi`、`httpx`（及按需补齐 `PySide6` 元包）。
5. 确认是否在 Phase 1 启动前初始化 Git 仓库（当前工作区尚无 `.git`，Phase 1 验收要求 `git commit`）。
