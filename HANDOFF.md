# Ask-Neon (Gemini-Advisor) — Project Overview & Opus Review Handoff

> **Date**: 2026-12-25  
> **Target Audience**: Claude Opus (Architecture Review, Security/Concurrency Audit, Next-Phase Design)  
> **Repository**: `https://github.com/Hazyfrost/Ask-Neon` (clean runtime mirror; excludes local `config.json`, SQLite DBs, test scratch, and private host metadata)  
> **Companion Repository**: `https://github.com/Hazyfrost/Queengravity-s-subjects` (Subject Harness / Subagent Hub — multi-provider worker orchestrator, BOSS/Demiurge guardrails, and R46 native subagent routing)

---

## 1. Project Overview

**Ask-Neon (`Gemini-Advisor`)** is a local-first orchestration and review bridge connecting **Gemini** (official Windows Desktop client or isolated Chrome/CfT PWA) with the **Antigravity IDE** and **Subject Harness** without requiring Gemini API keys.

### Core Design Principles
1. **Zero Gemini API Key**: Drives the user's existing Gemini Web/Desktop session via Remote MCP (Streamable HTTP + OAuth 2.1) or an isolated browser extension (`browser_bridge/`).
2. **Physical Dual-Port Isolation**:
   - `127.0.0.1:28799` — **Local-only control plane**: FastAPI HTTP + WebSocket hub for Antigravity Overlay, desktop orb/tray companion, local Stdio MCP bridge, IDE hooks, and local-only approval endpoints (`/api/desktop/*`, `/api/tunnel/*`, `/api/harness/*`).
   - `127.0.0.1:28800` — **Remote MCP plane**: Exposes strictly `/mcp` and OAuth 2.1 discovery/auth endpoints, forwarded externally via Tailscale Funnel (preferred) or Cloudflare Tunnel (`daemon/tunnel_manager.py`). Remote callers are forbidden from passing `user_confirmed=true` or `force=true`.
3. **Single-Writer SQLite + Application-Layer Safety Arbiter**:
   - Only the Daemon accesses SQLite (`PRAGMA user_version = 15` across `daemon/migrations/001..015`).
   - All workspace file access, approvals, redaction, Savepoint rollbacks, and Kill Switch enforcement live centrally in the Daemon (explicitly treated as an application-layer control boundary, not an OS sandbox).
4. **Context-Free Session Handoff (R43 + R45)**:
   - Instead of replaying full chat histories across sessions, projects store structured numbered session memory under `.agent/memory/sessions/Sxxx/` (`00_manifest.json` + bounded markdown docs).

---

## 2. Architecture & Module Map

```text
[User @ Gemini Windows Desktop (Electron + GeminiConnector)]
   │
   ├── (Primary · Governed) HTTPS Remote MCP (Tailscale Funnel -> 127.0.0.1:28800/mcp)
   │      ├─ workspace_read_op     (T0 bounded read/search/stat/git_status + redaction)
   │      ├─ workspace_edit_op     (T1/T2 preview/atomic patch/Savepoint/rollback/idempotency)
   │      ├─ project_session_op    (T2 project bootstrap + 3-tier AG binding/switch/archive)
   │      ├─ lead_command_op       (R44/R46 heavy command routing -> Antigravity / Harness)
   │      └─ offload_file_analysis (R47 read-only broad analysis offload to cheap workers)
   │
   └── (Fallback) Isolated CfT PWA + browser_bridge MV3 extension -> 127.0.0.1:28799
                 │
                 ▼
[Ask-Neon Local Daemon (127.0.0.1:28799 / 28800)]
   ├─ daemon/file_ops.py          : Path canonicalization, reparse/symlink block, sensitive denylist,
   │                                Savepoint backup/rollback, Windows lock-retry atomic write
   ├─ daemon/desktop_service.py   : R45 T1/T2 classifier, client_op_id dedup, T1 grant TTL/cap,
   │                                3-strike error circuit breaker, WorkspaceWriteLock, WS broadcast
   ├─ daemon/desktop_store.py     : SQLite persistence for bindings, approvals, and file-op audit
   ├─ daemon/project_bootstrap.py : Safe project creation under allowed roots + optional runtime subdir
   │                                + 3-tier Antigravity session/window launch & handshake
   ├─ daemon/command_router.py    : R44 T0-T3 command state machine + active_writer mutex
   ├─ daemon/advisor_lead.py      : REQ-010/BOSS Gemini-lead directive queue + active_writer mutex
   ├─ daemon/loop_executor.py     : WorkspaceWriteLock (in-process + cross-process msvcrt) & deep loop
   ├─ daemon/file_analysis_offload.py : R47 redacted/fenced external worker analysis
   ├─ daemon/redactor.py          : Secret/PII scrubbing & <untrusted_data> XML fencing
   ├─ daemon/remote_mcp.py        : Streamable HTTP Remote MCP server (23 tools) + soft-gate guards
   ├─ daemon/tunnel_manager.py    : Tailscale Funnel / cloudflared lifecycle & idle auto-close
   ├─ daemon/window_shell.py      : Windows Win32 HWND management for isolated CfT PWA shell
   └─ daemon/main.py              : FastAPI local app, WS OverlayHub, hooks ingress, desktop routes
                 │
   ┌─────────────┴───────────────────────────────────────────┐
   ▼                                                         ▼
[Antigravity Overlay (ui/overlay -> static/overlay/bundle.js)]  [Desktop Orb/Tray Companion (ui/orb_widget.py + ui/app.py)]
   - Embedded React panel inside Antigravity                    - Non-focus-stealing tray & hover notices
   - R45 approval diff cards, takeover/release, handshake       - Context-menu diff approval modal synced via WS
   - R46 billing domain usage badges & BOSS controls
```

### Repository Directory Summary
| Path | Role |
| :--- | :--- |
| `daemon/` | FastAPI daemon, SQLite migrations (`001`–`015`), Remote MCP gateway, R43–R47 engines, Overlay static bundle |
| `ui/overlay/` | React overlay UI (`src/main.jsx`, `src/r45_r46_logic.mjs`, built via esbuild to `daemon/static/overlay/bundle.js`) |
| `ui/` | PySide6 desktop floating orb/tray companion (`app.py`, `orb_widget.py`, `ws_client.py`, `state_store.py`) |
| `browser_bridge/` | Chrome/CfT MV3 extension for isolated Gemini PWA fallback & page-focus skinning |
| `mcp_bridge/` | Local Stdio MCP server + L1 MCP App (`advisor_app.html`) |
| `plugins/gemini-advisor/` | Antigravity plugin bundle (skills, MCP wiring, BOSS PreToolUse hook) |
| `hooks/` | Antigravity hook forwarder & filters |
| `scripts/` | Launcher (`start_advisor.py`), guardian (`advisor_autostart.py`), daemon control (`daemon_ctl.py`), diagnostics |
| `docs/` | Host compatibility matrix, Gem prompt template, Overlay implementation docs |

---

## 3. Current Roadmap & Feature Status (R43–R47)

| ID | Feature | Status | Notes |
| :--- | :--- | :--- | :--- |
| **R43** | Session-numbered, context-free project memory (`Sxxx/`) | Implemented (offline tested) | `.agent/memory/sessions/Sxxx/` manifest + bounded read/write APIs |
| **R44** | Gemini-as-Lead command router & T0–T3 governance | Implemented & integrated | `command_router.py`, `lead_api.py`, `advisor_lead.py`, PAUSE/TAKEOVER/Kill Switch |
| **R45** | **Gemini Windows Desktop Client direct drive + project/session binding** | **Implemented, hardened & enabled locally (live `Gemini.exe` click-through pending)** | Completed Phase 0–3 hardening on 2026-12-25; Tailscale Funnel & live Daemon verified healthy (`HTTP 200`) |
| **R46** | Subject Harness native Antigravity subagents + cheap-first quota ledger + BOSS guard | Offline implemented (`false` by default) | Blocked on real-machine PoC because host has no standalone `agy` CLI binary |
| **R47** | Read-only broad file analysis offload to cheap external workers | Offline implemented (`false` by default) | Reuses R45 path/redaction guards; snapshot SHA-256 drift detection |

---

## 4. What Was Just Completed Today (2026-12-25 R45 Hardening)

### Live Machine Phase 0 Findings
- Official **Gemini Windows Desktop client (`app-1.29.x`)** is Electron-based and ships a Go sidecar **`GeminiConnector.exe` (v1.8.0)** with native Windows **Connected Folders** + OS sandbox (`connected_folders.json`, currently 0 mounted folders).
  - Because native Connected Folders bypasses Daemon's `WorkspaceWriteLock`, Savepoints, and Antigravity writer exclusion, R45 locks **Remote MCP as the sole governed write plane** and treats native Connected Folders as optional read-only only.
- Host Antigravity installation has no standalone `agy` CLI (`Antigravity.exe` + `language_server.exe` only), and `ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN` are not injected into external Daemon processes.

### Code Changes Landed & Verified
1. **T1 vs T2 Limit Split (`daemon/config.py`, `daemon/desktop_service.py`)**:
   - Fixed a bug where `request_write` passed `r45_t1_max_lines (120)` into `preview_patch`, prematurely rejecting legitimate T2 edits (>120 lines) before approval card creation.
   - Added `r45_t2_max_files=10` and `r45_t2_max_lines=600` as hard preview bounds while keeping T1 classification at `<=3 files / <=120 lines`.
2. **Idempotency, T1 Grant TTL/Cap & Error Circuit Breaker (`daemon/desktop_store.py`, `daemon/desktop_service.py`, `daemon/remote_mcp.py`, `daemon/main.py`)**:
   - Wired `client_op_id` deduplication across `workspace_edit_op` and `project_session_op(bootstrap_project)`.
   - Enforced `r45_t1_max_consecutive_auto` (default 3) + per-binding T1 session grant TTL (`r45_t1_grant_ttl_s=1800`) via `POST /api/desktop/bindings/{id}/t1-grant` (requires `user_confirmed=true`).
   - Added 3-strike consecutive same-error circuit breaker forcing fallback to manual approval.
3. **Global Write Lock & Cross-Subsystem `active_writer` Mutex (`daemon/desktop_service.py`, `daemon/command_router.py`, `daemon/advisor_lead.py`)**:
   - Wrapped `_execute_write`, rollback, and `execute_bootstrap` in `WorkspaceWriteLock(timeout_s=3.0)` (`409 WORKSPACE_WRITE_LOCKED` on contention) and temporary `active_writer="gemini"`.
   - Wired `command_router.py` (`mark_running` / terminal states) and `advisor_lead.py` (`claim_directive` / `report_directive`) to enforce `local_user` (`423 USER_TAKEN_OVER`) and `gemini` (`409 WORKSPACE_BUSY_BY_GEMINI`), acquiring/releasing `active_writer="antigravity"`.
4. **Windows Atomic Write Lock Retries (`daemon/file_ops.py`)**:
   - Hardened `_atomic_write` with 5-attempt exponential backoff on `PermissionError` and Windows sharing/AV lock errors (`WinError 5/32/33`), surfacing `423 WINDOWS_FILE_LOCKED` if exhausted.
5. **3-Tier Antigravity Project Bootstrap & Handshake (`daemon/project_bootstrap.py`, `daemon/main.py`, `ui/overlay/src/main.jsx`)**:
   - Added safe relative `r45_project_runtime_subdir` support (rejects drive letters, absolute paths, `..`, NUL) to isolate project runtime files inside each newly bootstrapped project.
   - Added 3-tier launch strategy: Tier 1 injectable `session_launcher` -> Tier 2 detached `Antigravity.exe <dir>` + `binding_state="pending_handshake"` + `POST /api/desktop/bindings/{id}/handshake` (with Overlay button) -> Tier 3 workspace-only fallback.
6. **Dual-Client Local Approval Sync (`ui/orb_widget.py`, `ui/app.py`, `ui/overlay/src/main.jsx`, `daemon/static/overlay/bundle.js`)**:
   - Added WS handling for `desktop_approval_required` / `desktop_approval_decided` / `desktop_file_op_done` in `ui/app.py` and `ui/orb_widget.py` (non-focus-stealing notice + right-click diff confirmation dialog) and synchronized dismissal in Overlay.

### Verification Evidence (Local Pre-Push)
- R45 + R44 + REQ-010 Python suite (`test_r45_file_ops.py`, `test_r45_project_binding.py`, `test_r45_remote_tools.py`, `test_r45_direct_drive_hardening.py`, `test_r44_command_router.py`, `test_req010_gemini_lead.py`): **51 passed**.
- R46 + R47 + Remote MCP annotations suite: **23 passed**.
- Overlay build (`esbuild` -> `daemon/static/overlay/bundle.js`) + `node --check` + `tests/js/r45_r46_ui.test.mjs`: **5 passed**.
- Live local Daemon restart + Tailscale Funnel probe: `/.well-known/oauth-protected-resource` returned **HTTP 200**; `/api/harness/status` confirmed R45 flags active with `t1_allow_session_grant: false`.

---

## 5. Known Issues & Specific Questions for Opus Review

### Q1. Isolated CfT PWA Fallback Still Pops Up / Disrupts Focus
When Desktop Remote MCP is unavailable and the user falls back to the isolated CfT PWA, the browser window still occasionally appears or steals attention.
- **Observed root causes in `daemon/window_shell.py`**:
  1. `shell_hidden_mode="offscreen_toolwindow"` keeps the Chrome window mapped via `ShowWindow(SW_SHOWNOACTIVATE)` (to avoid Chromium background throttling) while `shell_hide_taskbar=false` leaves it restorable from taskbar/Alt-Tab/DPI events.
  2. Cold-start window creation briefly flashes before HWND capture moves it offscreen.
  3. Several restore/sync code paths (`window_shell.py` around lines 2815, 3395–3398, 3491–3495, 3755–3758) invoke `SW_RESTORE` / `SetForegroundWindow`.
- **Question for Opus**: Should the fallback path (a) apply a focused quiet-mode patch to `window_shell.py` (`shell_hide_taskbar=true`, launch with `--window-position=-32000,-32000`, `WS_EX_TOOLWINDOW|WS_EX_NOACTIVATE`, gate all `SetForegroundWindow` strictly behind `explicit_user_action=True`), or (b) adopt a different background driver architecture? (Note: Antigravity's built-in browser subagent is visible/interactive and cannot load the custom `browser_bridge` MV3 extension.)

### Q2. Concurrency & Lock-Ordering Audit
Please review lock ordering and edge cases across:
- `daemon/desktop_service.py` (`WorkspaceWriteLock` -> SQLite `db._lock` -> `active_writer` transitions)
- `daemon/command_router.py` & `daemon/advisor_lead.py` (`_desktop_writer_acquire` / `_desktop_writer_release` crash recovery if Daemon restarts mid-execution — currently stale `active_writer="antigravity"` or `"gemini"` across crash needs startup reconciliation!).
- `daemon/file_ops.py` (TOCTOU window between `validate_safe_path` and `_atomic_write`, symlink/junction reparse-point checks on Windows, multi-file partial rollback integrity).

### Q3. Security & Anti-Bypass Boundary Audit
Please inspect:
- `daemon/remote_mcp.py`: Can any Remote MCP tool parameter smuggle `user_confirmed`, bypass `allowed_workspaces`, or leak sensitive data past `redactor.py`?
- `daemon/main.py`: Are all `/api/desktop/*` local confirmation routes adequately protected against cross-origin browser CSRF or non-local callers?
- Dual-channel boundary with Gemini Desktop's native `Connected Folders` (`GeminiConnector.exe`): Is `expected_sha256` optimistic locking sufficient to protect against out-of-band edits, or should `workspace_edit_op` also check workspace git dirty state / warn on drift?

### Q4. Tier 1 Antigravity Session Creation vs Tier 2 Handshake
Because `Antigravity` only exposes `ConversationService` (`ANTIGRAVITY_LS_ADDRESS` + `ANTIGRAVITY_CSRF_TOKEN`) to internal child processes/plugins, `project_bootstrap.py` currently relies on Tier 2 (`Antigravity.exe <dir>` + Overlay handshake button) unless a `session_launcher` is injected.
- **Question for Opus**: Is Tier 2 explicit Overlay handshake preferable for security simplicity, or is it worth building a signed local relay from `plugins/gemini-advisor` to Daemon for zero-click Tier 1 conversation creation?

### Q5. Architectural Debt (`daemon/main.py` Monolith)
`daemon/main.py` has grown to ~20,000 lines combining FastAPI routing, OverlayHub WebSocket orchestration, session management, and lifecycle wiring. Suggestions for low-risk incremental router extraction (`APIRouter` slices for `/api/desktop/*`, `/api/harness/*`, `/api/lead/*`) are welcome.

---

## 6. Suggested Reading Order for Opus

1. `HANDOFF.md` (this file) & `README.md`
2. **R45 core**: `daemon/file_ops.py` -> `daemon/desktop_store.py` -> `daemon/desktop_service.py` -> `daemon/project_bootstrap.py`
3. **Remote MCP & Security**: `daemon/remote_mcp.py` (search `workspace_read_op`, `workspace_edit_op`, `project_session_op`) & `daemon/redactor.py`
4. **Cross-subsystem mutex & BOSS lead**: `daemon/command_router.py`, `daemon/advisor_lead.py`, `daemon/loop_executor.py` (`WorkspaceWriteLock`)
5. **Local HTTP/WS routes & UI**: `daemon/main.py` (around `/api/desktop/`), `ui/overlay/src/r45_r46_logic.mjs`, `ui/orb_widget.py`, `ui/app.py`
6. **PWA popup diagnosis**: `daemon/window_shell.py`
