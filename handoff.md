# Gemini-Advisor 会话交接文档（handoff.md）

- 更新日期：2026-12-16
- 项目路径：`C:\Users\Chirnelle\.gemini\antigravity\scratch\Gemini-Advisor`
- 规范：`SPEC_V3_1.md` / `MASTER_PLAN.md`（SPEC v3.1，无 Gemini API Key，双端口物理隔离）
- 原会话 ID：`a075a6eb-2174-4980-bf41-913b2e3a2b25`

## 1. 当前完成状态

- Phase 0～4 全部实现：
  - Phase 1：SQLite WAL 6 表、快照/Git 状态、脱敏、裁决校验、Fork 引擎。
  - Phase 2：双端口中枢（本机 28799 / 远程 28800）、OAuth 2.1+PIN、本机管理台、Stdio MCP 6 工具、远程 MCP 6 工具。
  - Phase 3：Hooks 3 级过滤 + `hooks/hook_forwarder.py` + PySide6 迷你悬浮球与状态隔离。
  - Phase 4：`/healthz`、启动悬挂任务恢复、3 天 TTL 定时清理、优雅退出、WS `boot_id + last_seq` 追帧、`scripts/start_advisor.py` 一键启停。
- L2 同账号强化隔离已完成：
  - `default_gem_url` 默认固定入口 `https://gemini.google.com/app`；`tunnel_idle_timeout_minutes=30`；`ephemeral_chat_mode=true`。
  - 悬浮球剪贴板口令统一为 Skills + 远程 MCP 应用名格式：`/ag-advisor @antigravity-gemini-advisor-remote <审改动|接续|封存>`。
  - 隧道闲置自动关闭（60 秒巡检，写 `tunnel_idle_auto_closed` 日志并广播 WS 状态）。
  - `session_fork_snapshot(action="get")` 支持省略/`latest` 按工作区拉取最新快照与确定性兜底；`get_review_package` 与快照读取返回顶部带 `[ISOLATION]` 提示。
  - 本机 `POST /api/sessions/{advisor_session_id}/seal_cloud_chat`（未封存快照时返回 409 `SNAPSHOT_NOT_SAVED`）。
- OAuth 授权页跨域重定向修复已完成：
  - 移除授权页 CSP `form-action 'self'`；PIN 确认后返回 `303 See Other` 跳转 Google `redirect_uri`。
  - `/oauth/token` 兼容 `client_secret_post` + PKCE，并写入 `auth: token_issued` / `auth: token_failed` 审计日志。
  - `/.well-known/oauth-authorization-server` 优先返回公网 HTTPS 隧道地址。
  - 已通过 Gemini Developer Mode 验证 Connected / Account linked 与 6 个远程工具挂载。
- OAuth 状态持久化免重复配置已完成：
  - 动态注册客户端与 access/refresh token 以 SHA-256 哈希形式原子落盘到 `~/.ag-advisor/remote_oauth_state.json`（仅当前用户可读写；不保存明文 secret、token 或 PIN）。
  - Daemon 重启自动恢复客户端与有效令牌，刷新轮换后继续持久化；单令牌撤销 / 全部吊销 / 带吊销的 PIN 重置仍会同步落盘。
- 测试结果（最近一次全量）：`pytest -v` → **85 passed**（退出码 0）。
- 已初始化 Git 仓库并提交当前稳定基线（见 `git log`）；运行时缓存与 `ag_env_report.json` 已在 `.gitignore` 中忽略。

## 2. 已完成的安装与本机配置

- `config.json`（项目根目录，运行时配置）：白名单包含本项目与 scratch 下受管 Git 仓库；`local_port=28799`、`remote_port=28800`、`db_path=~/.ag-advisor/advisor.sqlite3`、`tunnel_provider=tailscale`、`log_ttl_days=3`、`default_gem_url=https://gemini.google.com/app`。
- 隧道：Tailscale Funnel 固定地址 `https://desktop-6621eff.tail7bba81.ts.net`（仅映射远程端口 28800，不映射 28799）。
- `C:\Users\Chirnelle\.gemini\config\mcp_config.json`：已添加 `gemini-advisor` Stdio MCP（启动 `mcp_bridge/server.py`）。
- `C:\Users\Chirnelle\.gemini\config\hooks.json`：已添加 `gemini-advisor` 组，调用 `hooks/hook_forwarder.py`（timeout 3s）。
- 本机依赖已可用：fastapi、uvicorn、httpx、pydantic、mcp、websockets、PySide6、tailscale。

## 3. 常用命令与入口

```powershell
cd C:\Users\Chirnelle\.gemini\antigravity\scratch\Gemini-Advisor
python scripts/start_advisor.py --config config.json          # Daemon + 迷你悬浮球
python scripts/start_advisor.py --config config.json --no-ui  # 仅 Daemon
pytest -v                                                     # 全量测试
```

- 本机管理台：`http://127.0.0.1:28799/console`
- 健康检查：`http://127.0.0.1:28799/healthz`
- 远程 MCP 地址：`https://desktop-6621eff.tail7bba81.ts.net/mcp`（公网固定）
- 远程 MCP 本机地址：`http://127.0.0.1:28800/mcp`

## 4. 关键文件

- `SPEC_V3_1.md`、`MASTER_PLAN.md`
- `daemon/main.py`、`daemon/remote_mcp.py`、`daemon/remote_auth.py`、`daemon/hook_filter.py`、`daemon/tunnel_manager.py`
- `mcp_bridge/server.py`（AG 侧 6 工具）
- `hooks/hook_forwarder.py`
- `ui/app.py`、`ui/orb_widget.py`、`ui/state_store.py`
- `scripts/start_advisor.py`
- `docs/AGENTS_TEMPLATE.md`、`docs/GEMINI_GEM_PROMPT.md`
- `tests/test_l2_isolation.py`、`tests/test_oauth_redirect.py`、`tests/test_oauth_persistence.py`

## 5. 运维提醒与待办

1. **OAuth 凭据持久化**：Daemon 重启会自动从 `~/.ag-advisor/remote_oauth_state.json` 恢复已注册客户端与有效 access/refresh token（refresh token 有效期 30 天，轮换后自动更新落盘）；仅当令牌过期/被吊销、或在管理台重置 PIN 并吊销令牌时才需重新在 Gemini 开发者模式走一次 OAuth（PIN）授权。仅重启悬浮球 UI 不影响授权。
2. **隧道闲置自动断开**：默认 30 分钟无合法远程 MCP 请求自动关闭；重新开启只需调用本机管理台/悬浮球“开启隧道”（或 `POST /api/tunnel/start`），固定域名不变，无需重新绑定 Gem MCP。
3. **双端闭环验收**：在 Antigravity 调用 `advisor_push` 后，在全新 Gemini 对话发送 `/ag-advisor @antigravity-gemini-advisor-remote 审改动`（或 `查收件箱`），核对悬浮球 `GEMINI_READING`、管理台审计日志读取耗时，完成 `submit_verdict` 后由 Antigravity `advisor_pull` 拉取结构化裁决。
4. **里程碑封存**：Gemini 侧执行封存（`session_fork_snapshot(action="save", ...)`）后，在本机悬浮球/管理台点击封存重置调用 `seal_cloud_chat`，返回 `safe_to_delete_cloud_chat=true` 后再删除旧云端对话。

## 6. 约束与红线

- 严禁修改 Antigravity 安装目录；只通过本机 Stdio MCP、全局 Hooks、公网隧道接入。
- 双端口物理隔离：28799 仅本机；28800 仅 `/mcp` 与 OAuth 2.1 端点。
- 不改动现有 SQLite 表结构；新增能力复用既有表。
- 任何 `STALE` / `ERROR` / `BLOCK` / `WARN` 不得静默降级为 `PASS`。
- 不将密钥、Token、`.env` 写入任务、记忆或日志；SQLite 仅 Daemon 可写。
- 不要新增 `scripts/start_tunnel.py`；仅在用户明确要求时执行 `git commit`。
