# 悬浮球 / 悬浮窗能力覆盖与例外清单（R23）

本文件固化「所有适合的高频能力进入悬浮球 / 悬浮窗，系统级高风险能力提供明确 fallback」的覆盖基线，供后续 UI 改造与验收对照。

## 安全与交互约束

- 高频、可逆能力优先在悬浮球与悬浮窗完成；审批路线图、放行工单、阶段验收、GC 真删、高风险确认、工作区加白名单等本地人工阀门，必须由本地用户在界面显式点击并记录 `user_confirmed`，Agent / Remote MCP 不得自动代点或伪造本地阀门键。
- 保留 R19 约束：消息到达只做未读红点 / 抖闪与可关闭提示，不因消息被动弹出悬浮窗；待处理项通过顶部 `PendingActionBanner` 与悬浮球精确数字徽标引导用户查看。
- 所有操作按钮统一走 `ui/overlay/src/loop/action_feedback.mjs`：展示 `disabledReason`（悬停与行内小字说明原因及下一步）、loading 与等待计时（>1s 显示已等待 Xs）、15s 超时转重试、成功按 `state_rev` 刷新 `loop_state` / `blocking` / 进度并 toast；切会话、重连、重开面板通过 `overlay_init` 与分桶 store 保持一致。

## 悬浮球 / 悬浮窗已覆盖能力

| 能力域 | 入口与交互 | 关键行为与安全边界 |
| --- | --- | --- |
| 待确认强提示聚合 | 顶部 `PendingActionBanner` + 悬浮球右上角 `pending_count` 徽标 | 汇总 7 类阻塞态：`ROADMAP_PENDING_APPROVAL`、`ORDER_PENDING_CONFIRM`、`PHASE_PENDING_ACCEPT`、`DATA_REQUEST_PENDING`、`ESCALATION_PENDING`、`DECISION_POINT_PENDING`、`WORKSPACE_NOT_ALLOWED`；展示原因与下一步，可直达对应操作 |
| 咨询与对话 | 主面板对话区、历史会话列表、后台胶囊与插话入口 | 发送 / 停止 / 重试 / 撤回 / 修改 / 附件上传 / 模型与思考强度显式选择；R22 默认按最高级推理模型与最高思考强度（当前 Neon + High）校验，实际不匹配则切换确认，失败即中止并报错，不静默降级；R19 未读红点不被动弹窗 |
| 深度合作生命周期 | 单开关（日常咨询 / 深度合作）+ 阶段主操作与确认弹层 | 审方案（Plan Gate）→ 审批路线图 → 放行执行 → 审改动（Diff Gate）→ 阶段验收 / 打回；主界面只呈现当前最必要主操作，禁止越级；支持暂停、取消、恢复、Kill Switch |
| 自动模式与高级诊断 | 「更多 / 高级」折叠分组（折叠态不挂载子树） | 策略 / 盲审 / GC / 快照 / 接续 / 指标 / 事件历史；GC 默认 dry-run，真删需本地显式确认；R27 自动模式默认关闭且可由用户显式启停 |
| 路线图与 2D 计划图 | 独立路线图 / 计划图查看入口 | 由结构化 roadmap 与 `plan_graph` 确定性渲染阶段、依赖、当前进度与阻塞，禁止 AI 自由摘要替代；R31 决策点节点显示待决 / 已决徽标与决策卡片 |
| 项目记忆（高级） | 「更多 / 高级」→ 项目记忆 | 展示活跃条目、一键停用、快捷新增（单条 <=600 字符）；仅当前工作区已放行且符合权限时可用，否则显示禁用原因 |
| 封存 / 接续（高级） | 「更多 / 高级」→ 封存 / 接续 | 一键「封存当前阶段」「生成接续快照」与复制 / 查看 6 字段摘要 |
| 白名单核对与一键加入（R33） | 面板顶部工作区 chip、待确认 Banner、悬浮球右键 / 旧版 Qt orb 菜单 | 展示当前会话 `workspace_path` 与状态（已放行 / 可加入 / 路径不存在 / 未绑定会话 / daemon 离线）；点击后弹出本机确认框展示完整绝对路径，提交时携带 `expected_workspace_path` 做 TOCTOU 校验；只能加入当前绑定会话工作区，不接受任意手输路径；成功后热更新 `allowed_workspaces`、刷新状态并 toast 反馈 |
| 白名单清单只读核对（高级） | 「更多 / 高级」→ 白名单清单 | 只读展示 `allowed_workspaces` 与当前会话匹配态，变更仍走 R33 本地确认或管理台 / CLI |
| 统一反馈与连接态 | 全按钮 + 顶部连接状态 | 禁用原因、加载计时、超时重试、`state_rev` 刷新、toast；Daemon 在线 / 离线与实际 WS 状态一致，断线自动重连；旧版 overlay 提示升级并说明需重建 bundle |

## 明确例外清单与 Fallback 路径

以下系统级、高危或低频能力不放入悬浮球主流程，避免扩大攻击面或引入不可恢复的宿主操作；悬浮窗中仅展示状态与明确指引，不静默缺失：

| 例外项 | 不适合放入悬浮球的原因 | Fallback 路径 |
| --- | --- | --- |
| Daemon 脱离重启与 DB 备份 | 进程脱离、Job 清理与 SQLite 在线备份属于宿主运维；重启会中断当前 WS 连接 | `scripts/daemon_ctl.py`（`status` / `start` / `restart` / `stop`）及必要时在线备份脚本 / 命令 |
| Tailscale 首次登录与隧道配置 | 需要浏览器账号登录、控制台授权或本机 Tailscale CLI 交互，不适合嵌入悬浮层 | `console.html` 管理台或 Tailscale CLI |
| Antigravity `app.asar` 手工补丁 / 还原 | 需处理外部应用文件占用与重启差异，失败可能影响宿主应用启动 | `scripts/patch_ag_workbench.py` CLI（及离线安装任务） |
| `mode_b_runners` 可执行文件路径注册与原始 `config.json` 编辑 | 涉及本机可执行文件信任注册与严格 schema 配置修改，风险高且需人工核对完整上下文 | 本地编辑 `config.json` 或 `console.html` 管理台 |
| >100KB 原始归档 diff 浏览 | 超出悬浮窗阅读区域与渲染预算，属低频排障；强行加载会拖慢面板 | 在本地编辑器 / 文件查看器中打开归档文件（悬浮窗只显示摘要、路径与 GC 提示） |

## 兼容与验证

- 悬浮窗源码位于 `ui/overlay/src/`，修改后需在 `ui/overlay` 执行 `npm run build` 生成 `daemon/static/overlay/bundle.js`。
- 相关回归测试：`tests/test_r23_overlay_coverage.py`、`tests/js/r23_pending_cta.test.mjs`、`tests/test_r33_workspace_whitelist.py`、`tests/test_r15_loop_mvp.py` 及 JS 隔离 / R19 回归测试。
- 除上表例外外，若新增 daemon 能力仅能在管理台或 MCP 触达，应在评审时补悬浮入口，或在例外表登记原因与 fallback 路径。
