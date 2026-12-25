# Antigravity 宿主兼容与低维护架构说明

本文档说明 **Gemini-Advisor** 如何降低 Antigravity 升级带来的维护成本，把原本脆弱的宿主耦合收敛到单一适配层、极薄热更新注入与 L1 官方扩展通道。

## 1. 三步防破坏架构

### 第 1 步：单一宿主适配层 + 一键升级自检
- **统一适配层**：`daemon/ag_host_adapter.py` 收口全部 Antigravity 宿主探测逻辑：
  - 安装根目录探测（`resolve_install_root` / `locate_install_targets`）
  - 版本与运行时版本读取（`read_antigravity_version` 读 `app.asar` / `package.json`；`read_runtime_version` 读 `<root>/version`）
  - Electron ASAR 完整性 Fuse 检测（`inspect_electron_fuses` 扫描 `Antigravity.exe` 的 `EnableEmbeddedAsarIntegrityValidation` 与 `OnlyLoadAppFromAsar`）
  - 真实 `Antigravity.exe` 进程识别（`is_antigravity_app_process`，排除 `.gemini\antigravity` 路径下的 `python.exe` / `node.exe`）
  - ASAR 特征扫描（`detect_asar_features`：检测 `dist/preload.js`、辅助 `*Preload.js`、`WCV_THREE_LAYER_STACK`、`mcpAppViews`、`customScheme`、`modelPatch`）
  - 配置文件路径清单（`config_paths`：`~/.gemini/config/{mcp_config,hooks,config}.json` 等）
- **调用方收口**：`scripts/status_snapshot.py`、`scripts/inspect_ag.py`、`scripts/ag_compat_probe.py` 统一委托 `daemon/ag_host_adapter.py`（保留独立执行降级回退）。
- **升级一键红绿灯探针**：每次 Antigravity 升级后运行：

```powershell
python scripts/ag_compat_probe.py
# 机器可读输出
python scripts/ag_compat_probe.py --json
```

探针只读检测安装目录、Electron Fuse、ASAR 布局、隔离临时副本打补丁 + `node --check` + 还原闭环、bootstrap 极薄约束、热更新 WCV 标记、配置文件与运行进程，**绝不修改实机 `app.asar`**。

### 第 2 步：极薄 Bootstrap + 热更新兼容层
- `scripts/patch_ag_workbench.py` 写入 `dist/preload.js` 末尾的 `JS_BOOTSTRAP` 强制保持 **≤ 2048 字节**，只做 top-frame / loopback origin 守卫并加载 `http://127.0.0.1:28799/overlay/loader.js?v=1`，**禁止引用 Antigravity 内部私有符号**（`installWcvThreeLayerHoleReporter`、`wcvZOrderController`、`ipcRenderer`、`contextBridge`）。
- 所有宿主行为适配（例如 2.42.0 三层 `WebContentsView` 需要的 `#ag-advisor-root` 宿主属性 `data-ag-overlay-interactive` / `data-ag-overlay-surface-rev` 同步、Shadow DOM 事件隔离、防重挂载）均留在 Daemon 热更新下发的 `daemon/static/overlay/loader.js` 与 `bundle.js` 中，业务/UI 迭代无需反复重打 `app.asar`。
- 自动化护栏由 `tests/test_ag_host_adapter.py` 与 `scripts/ag_compat_probe.py` 持续校验。

### 第 3 步：L1 官方扩展通道（MCP App + 插件包，防 Fuse 锁死）
- 当未来 Antigravity 开启 `EnableEmbeddedAsarIntegrityValidation` Fuse（`ag_compat_probe.py` 会直接亮红灯 `FAIL`）时，`app.asar` 补丁将不可用。
- 核心面板通过 Antigravity 官方 L1 **MCP App**（SEP-1865 `ui://advisor/panel.html` + `com.google.antigravity/ui` 的 `aux_pane` / `global` 入口）与插件包（`plugins/gemini-advisor/`）提供侧栏与全局视图，完全不依赖 `app.asar` 注入，且保持严格本地阀门边界（仅暴露只读白名单动作 `advisor_app_action`，不得伪造 `user_confirmed`/`auto_approved`/`conversation_authorized`）。
- 面板工具：`advisor_open_panel`（入口与默认快照）与 `advisor_app_action`（仅 App 可见的只读刷新）；资源 MIME 为 `text/html;profile=mcp-app`，HTML 自包含且离线时显示离线横幅并快速返回 `ADVISOR_DAEMON_OFFLINE`。
- 插件包位置：`plugins/gemini-advisor/`（`plugin.json`、`mcp_config.json`、`skills/gemini-advisor/SKILL.md`）。仓库内直接加载时 `${PLUGIN_ROOT}/../..` 即仓库根目录；若复制到 `%USERPROFILE%\.gemini\config\plugins\gemini-advisor`，请将 `mcp_config.json` 的 `PYTHONPATH` 改为本仓库根目录绝对路径（或使用目录联接指向仓库内的 `plugins\gemini-advisor`）。
- 若本机 `%USERPROFILE%\.gemini\config\mcp_config.json` 已存在 `gemini-advisor` 服务条目（指向仓库 `mcp_bridge/server.py`），重启 Antigravity 后该 Stdio 服务会直接暴露 `advisor_open_panel` 及其 `ui://` 资源，无需重复安装插件副本；插件包用于独立分发或全局条目缺失时的 L1 官方扩展接入。

## 2. 宿主升级后的标准操作清单

1. 运行 `python scripts/ag_compat_probe.py`，确认 8 项检查全为 `PASS`（若 `electron_fuses` 为 `FAIL`，直接切用 L1 MCP App 面板，不再强改 `app.asar`）。
2. 如需恢复内嵌悬浮球且 `electron_fuses` 为 `PASS`，在关闭 Antigravity 后执行：

```powershell
python scripts/patch_ag_workbench.py --apply --json
python scripts/patch_ag_workbench.py --status --require-patched
```
