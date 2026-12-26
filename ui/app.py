"""PySide6 mini orb application entrypoint (``python -m ui.app``).

Wires the Qt-free state store, WebSocket client, window tracker, orb widget and
system tray together. All daemon access goes through the local HTTP API or
WebSocket using the bearer token from ``runtime.json``.
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import threading
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

if __package__ in (None, ""):
    _PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
    if _PROJECT_ROOT not in sys.path:
        sys.path.insert(0, _PROJECT_ROOT)

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from ui.orb_widget import OrbWidget
from ui.state_store import AdvisorStateStore, ORB_OFFLINE
from ui.window_tracker import (
    DEFAULT_ANTIGRAVITY_KEYWORD,
    DEFAULT_GEMINI_URL,
    WindowTracker,
    open_gemini_url,
)
from ui.ws_client import AdvisorWsClient, RuntimeNotAvailableError, load_runtime

DEFAULT_API_TIMEOUT = 4.0
TUNNEL_API_TIMEOUT = 50.0
SKILL_PREFIX = "/ag-advisor"
REMOTE_MCP_APP_NAME = "antigravity-gemini-advisor-remote"


def build_skill_prompt(command: str) -> str:
    """Build the Gemini Skills clipboard prompt for the fixed remote MCP app."""

    return f"{SKILL_PREFIX} @{REMOTE_MCP_APP_NAME} {command}"


SEAL_CLOUD_CHAT_PROMPT = build_skill_prompt("封存")
UNBOUND_REVIEW_PROMPT = build_skill_prompt("审改动")
SEALED_CONTINUE_PROMPT = build_skill_prompt("接续")
SEAL_SUCCESS_NOTICE = "本地已存档，可安全删除旧云端对话"


def local_api_request(
    method: str,
    path: str,
    body: Any = None,
    *,
    runtime_path: str | Path | None = None,
    timeout: float = DEFAULT_API_TIMEOUT,
    extra_headers: dict[str, str] | None = None,
) -> Any:
    """Perform an authenticated request to the local daemon API.

    Raises RuntimeError with a sanitized message on non-2xx responses or
    connectivity failures (never includes the bearer token).
    """

    if not isinstance(path, str) or not path.startswith("/"):
        raise RuntimeError("invalid local API path")
    runtime = load_runtime(runtime_path)
    port = int(runtime["local_port"])
    token = str(runtime["local_token"])
    method_upper = str(method or "GET").upper()
    body_bytes: bytes | None = None
    headers = {
        "Host": f"127.0.0.1:{port}",
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Connection": "close",
        # The orb is a UI surface: decisions made in it count as the user's.
        "Origin": f"http://127.0.0.1:{port}",
    }
    if isinstance(extra_headers, dict):
        for key, value in extra_headers.items():
            headers[str(key)] = str(value)
    if body is not None:
        body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=float(timeout))
    try:
        conn.request(method_upper, path, body=body_bytes, headers=headers)
        response = conn.getresponse()
        raw = response.read(1024 * 1024)
        status = int(response.status)
    except Exception as exc:
        message = f"local API unavailable: {type(exc).__name__}: {exc}"
        raise RuntimeError(message.replace(token, "[REDACTED]")[:300]) from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass
    parsed: Any = None
    if raw:
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            parsed = raw.decode("utf-8", errors="replace")[:500]
    if status < 200 or status >= 300:
        detail = ""
        if isinstance(parsed, dict):
            code = str(parsed.get("error") or "").strip()
            detail = str(parsed.get("message") or code or "")
            if code and detail and detail != code:
                detail = f"{code}: {detail}"
            elif code:
                detail = code
        elif parsed:
            detail = str(parsed)
        raise RuntimeError(f"local API error {status}: {detail or 'request failed'}"[:400])
    return parsed if parsed is not None else {}


class _UiBridge(QObject):
    message_received = Signal(object)
    ws_status_changed = Signal(str, object)
    action_succeeded = Signal(str, object)
    action_failed = Signal(str, str)


class AdvisorOrbApp(QObject):
    """Main-thread coordinator for the orb UI."""

    def __init__(
        self,
        runtime_path: str | Path | None = None,
        *,
        start_ws: bool = True,
        window_tracker: WindowTracker | None = None,
        url_opener: Callable[[str], Any] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.runtime_path = runtime_path
        self._url_opener = url_opener
        self._start_ws = bool(start_ws)
        self._started = False
        self._shutting_down = False
        self._manual_hidden = False

        self.bridge = _UiBridge()
        self.state_store = AdvisorStateStore()
        self.orb = OrbWidget(
            hover_lines_provider=self.state_store.hover_lines,
            l2_isolation_enabled=True,
        )
        self.orb.set_orb_state(ORB_OFFLINE)
        self._default_gem_url = ""
        self._ephemeral_chat_mode = True
        self._workspace_info: dict[str, Any] = {}
        self._sealed_session_ids: set[str] = set()
        self._pending_seal_session_id: str | None = None
        self._pending_seal_generation: int | None = None

        self.tracker = window_tracker or WindowTracker(
            DEFAULT_ANTIGRAVITY_KEYWORD,
            on_change=self._on_tracker_change,
        )
        self._tracker_timer = QTimer(self)
        self._tracker_timer.setInterval(max(150, int(self.tracker.interval * 1000)))
        self._tracker_timer.timeout.connect(self.tracker.poll_once)

        self.tray: QSystemTrayIcon | None = None
        self._tray_menu: QMenu | None = None
        self._init_tray()

        self.bridge.message_received.connect(self._apply_ws_message)
        self.bridge.ws_status_changed.connect(self._apply_ws_status)
        self.bridge.action_succeeded.connect(self._on_action_succeeded)
        self.bridge.action_failed.connect(self._on_action_failed)

        self.orb.left_click_requested.connect(self._handle_left_click)
        self.orb.tunnel_toggle_requested.connect(self._handle_tunnel_toggle)
        self.orb.open_console_requested.connect(self._handle_open_console)
        self.orb.workspace_add_current_requested.connect(self._handle_workspace_add_current)
        self.orb.bind_clipboard_requested.connect(self._handle_bind_clipboard)
        self.orb.copy_pending_prompt_requested.connect(self._copy_pending_prompt)
        self.orb.copy_fork_prompt_requested.connect(self._copy_fork_prompt)
        self.orb.copy_seal_prompt_requested.connect(self._copy_seal_prompt)
        self.orb.seal_cloud_chat_requested.connect(self._handle_seal_cloud_chat_action)
        self.orb.auto_submit_mode_requested.connect(self._handle_mode_change)
        self.orb.hide_to_tray_requested.connect(self._hide_to_tray)
        self.orb.quit_requested.connect(self.shutdown)
        self.orb.desktop_approval_open_requested.connect(self._handle_desktop_approval_open)
        self._desktop_approvals: dict[str, dict[str, Any]] = {}

        self.ws_client = AdvisorWsClient(
            runtime_path=self.runtime_path,
            on_message=lambda message: self.bridge.message_received.emit(message),
            on_status=lambda status, detail=None: self.bridge.ws_status_changed.emit(
                str(status), detail if isinstance(detail, str) else None
            ),
        )

    # ------------------------------------------------------------------
    # Tray and startup
    # ------------------------------------------------------------------
    def _make_tray_icon(self) -> QIcon:
        pixmap = QPixmap(32, 32)
        pixmap.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pixmap)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#22D3EE"))
            painter.drawEllipse(4, 4, 24, 24)
            painter.setBrush(QColor("#0F172A"))
            painter.drawEllipse(11, 11, 10, 10)
        finally:
            painter.end()
        return QIcon(pixmap)

    def _init_tray(self) -> None:
        try:
            if not QSystemTrayIcon.isSystemTrayAvailable():
                return
            tray = QSystemTrayIcon(self._make_tray_icon(), self)
            menu = QMenu()
            show_action = menu.addAction("显示悬浮球")
            show_action.triggered.connect(lambda _checked=False: self.restore_orb())
            console_action = menu.addAction("打开本机管理台")
            console_action.triggered.connect(lambda _checked=False: self._handle_open_console())
            quit_action = menu.addAction("优雅退出")
            quit_action.triggered.connect(lambda _checked=False: self.shutdown())
            tray.setContextMenu(menu)
            tray.activated.connect(self._on_tray_activated)
            tray.setToolTip("Gemini Advisor")
            self.tray = tray
            self._tray_menu = menu
        except Exception:
            self.tray = None
            self._tray_menu = None

    def _on_tray_activated(self, reason: Any) -> None:
        try:
            if reason in (
                QSystemTrayIcon.ActivationReason.Trigger,
                QSystemTrayIcon.ActivationReason.DoubleClick,
            ):
                self.restore_orb()
        except Exception:
            pass

    def _notify(self, title: str, message: str) -> None:
        tray = self.tray
        if tray is None:
            return
        try:
            tray.showMessage(title, str(message)[:240], self._make_tray_icon(), 4000)
        except Exception:
            pass

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.orb.show_without_activating()
        self._refresh_daemon_meta()
        self._refresh_ui()
        self._tracker_timer.start()
        try:
            self.tracker.poll_once()
        except Exception:
            pass
        if self.tray is not None:
            try:
                self.tray.show()
            except Exception:
                pass
        if self._start_ws:
            self.ws_client.start()

    # ------------------------------------------------------------------
    # State / WS updates
    # ------------------------------------------------------------------
    def _apply_daemon_meta(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        if isinstance(data.get("default_gem_url"), str):
            self._default_gem_url = data["default_gem_url"]
        if "ephemeral_chat_mode" in data:
            self._ephemeral_chat_mode = bool(data.get("ephemeral_chat_mode"))
        workspace_info = data.get("workspace_info")
        if isinstance(workspace_info, dict):
            self._set_workspace_info(workspace_info)

    def _set_workspace_info(self, info: Any) -> None:
        if not isinstance(info, dict):
            return
        cleaned = dict(info)
        self._workspace_info = cleaned
        if not self.state_store.is_connected:
            offline = dict(cleaned)
            offline.update(
                status="offline",
                can_add=False,
                reason_code="DAEMON_OFFLINE",
                reason_message="Daemon 离线，恢复连接后可重试",
            )
            self.orb.set_workspace_info(offline)
        else:
            self.orb.set_workspace_info(cleaned)

    def _refresh_daemon_meta(self) -> None:
        try:
            status = local_api_request(
                "GET",
                "/api/status",
                runtime_path=self.runtime_path,
                timeout=2.0,
            )
        except Exception:
            return
        self._apply_daemon_meta(status)

    @property
    def default_gem_url(self) -> str:
        return self._default_gem_url

    def _valid_default_gem_url(self) -> str | None:
        url = str(self._default_gem_url or "").strip()
        if url.startswith("https://gemini.google.com/"):
            return url
        return None

    def _refresh_ui(self) -> None:
        self.orb.set_orb_state(self.state_store.orb_state)
        self.orb.set_tunnel_running(self.state_store.tunnel_running)
        self.orb.set_auto_submit_mode(self.state_store.auto_submit_mode)
        if self.orb.hover_capsule.isVisible():
            self.orb.refresh_hover()
        if self.tray is not None:
            try:
                self.tray.setToolTip(
                    f"Gemini Advisor · {self.state_store.orb_state} · 待审 {self.state_store.pending_count}"
                )
            except Exception:
                pass

    def _apply_ws_message(self, message: Any) -> None:
        if isinstance(message, dict):
            self.state_store.apply_message(message)
            self._apply_daemon_meta(message)
            msg_type = str(message.get("type") or "")
            if msg_type in {"session_switched", "auth_ok", "full_resync"}:
                try:
                    self._refresh_daemon_meta()
                except Exception:
                    pass
            if msg_type == "desktop_approval_required":
                apr = message.get("approval") if isinstance(message.get("approval"), dict) else {}
                aid = str(message.get("approval_id") or apr.get("approval_id") or "").strip()
                if aid:
                    merged = dict(apr)
                    merged.setdefault("approval_id", aid)
                    merged.setdefault("op_type", str(message.get("op_type") or ""))
                    merged.setdefault("op_tier", str(message.get("op_tier") or "T2"))
                    merged.setdefault("workspace_path", str(message.get("workspace_path") or ""))
                    if isinstance(message.get("preview"), dict):
                        merged["preview"] = message.get("preview")
                    self._desktop_approvals[aid] = merged
                    self.orb.set_desktop_approvals(self._desktop_approvals.values())
                    tier = str(merged.get("op_tier") or "T2")
                    op_type = str(merged.get("op_type") or "workspace_edit")
                    notice = f"桌面端待确认 [{tier}] {op_type}（右键悬浮球审批）"
                    self.orb.show_notice(notice, duration_ms=8000)
                    self._notify("Gemini 桌面端待确认", notice)
            elif msg_type in {"desktop_approval_decided", "desktop_file_op_done"}:
                aid = str(message.get("approval_id") or "").strip()
                if aid and aid in self._desktop_approvals:
                    self._desktop_approvals.pop(aid, None)
                    self.orb.set_desktop_approvals(self._desktop_approvals.values())
            if str(message.get("type") or "") == "tunnel_state_changed":
                payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
                auto_restarted = bool(
                    message.get("auto_restarted") or payload.get("auto_restarted")
                )
                auto_closed = bool(
                    message.get("auto_closed") or payload.get("auto_closed")
                )
                reason = message.get("reason") or payload.get("reason")
                if auto_closed or reason == "idle_timeout":
                    self._notify("Gemini Advisor", "公网隧道因闲置已自动关闭")
                    self.orb.show_notice("公网隧道因闲置已自动关闭")
                elif auto_restarted:
                    running = bool(
                        message.get("running")
                        if "running" in message
                        else payload.get("running")
                    )
                    url = message.get("remote_mcp_url") or payload.get("remote_mcp_url")
                    error = message.get("error") or payload.get("error")
                    if running:
                        self._notify(
                            "Gemini Advisor",
                            f"网络代理已变更，隧道已自动重启: {url}"
                            if url
                            else "网络代理已变更，隧道已自动重启",
                        )
                    else:
                        self._notify(
                            "Gemini Advisor",
                            f"网络代理已变更，隧道自动重启失败: {error or '未知错误'}",
                        )
            self._refresh_ui()

    def _apply_ws_status(self, status: str, detail: Any) -> None:
        error = detail if status in {"disconnected", "error"} and isinstance(detail, str) else None
        self.state_store.set_connection_status(status, error=error)
        if not self.state_store.is_connected:
            offline = dict(self._workspace_info)
            offline.update(
                status="offline",
                can_add=False,
                reason_code="DAEMON_OFFLINE",
                reason_message="Daemon 离线，恢复连接后可重试",
            )
            self.orb.set_workspace_info(offline)
        else:
            try:
                self._refresh_daemon_meta()
            except Exception:
                pass
            self.orb.set_workspace_info(self._workspace_info)
        self._refresh_ui()

    # ------------------------------------------------------------------
    # Window tracking
    # ------------------------------------------------------------------
    def _on_tracker_change(self, should_show: bool) -> None:
        if self._manual_hidden:
            return
        try:
            if should_show:
                if not self.orb.isVisible():
                    self.orb.show_without_activating()
            else:
                self.orb.hide()
                self.orb.hover_capsule.hide()
        except Exception:
            pass

    def _hide_to_tray(self) -> None:
        self._manual_hidden = True
        self.orb.hover_capsule.hide()
        self.orb.hide()
        self._notify("Gemini Advisor", "悬浮球已隐藏至托盘，双击托盘图标可恢复")

    def restore_orb(self) -> None:
        self._manual_hidden = False
        self.orb.show_without_activating()
        self._refresh_ui()
        try:
            self.tracker.poll_once()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Clipboard and Gemini PWA trigger
    # ------------------------------------------------------------------
    def _clipboard(self) -> Any | None:
        try:
            return QApplication.clipboard()
        except Exception:
            return None

    def _set_clipboard(self, text: str) -> bool:
        clipboard = self._clipboard()
        if clipboard is None:
            return False
        try:
            clipboard.setText(str(text))
            return True
        except Exception:
            return False

    def _get_clipboard(self) -> str:
        clipboard = self._clipboard()
        if clipboard is None:
            return ""
        try:
            return str(clipboard.text() or "").strip()
        except Exception:
            return ""

    def _open_url_in_background(self, url: str) -> None:
        opener = self._url_opener
        safe_url = url if isinstance(url, str) and url.startswith("https://") else DEFAULT_GEMINI_URL

        def worker() -> None:
            try:
                if opener is not None:
                    opener(safe_url)
                else:
                    open_gemini_url(safe_url)
            except Exception:
                pass

        threading.Thread(target=worker, name="advisor-open-url", daemon=True).start()

    def _handle_left_click(self) -> None:
        advisor_session_id = self.state_store.active_session_id
        bound_url = self.state_store.gemini_chat_url
        just_sealed = bool(
            advisor_session_id and advisor_session_id in self._sealed_session_ids
        )
        default_url = self._valid_default_gem_url()
        if bound_url and not just_sealed:
            prompt = self.state_store.current_trigger_prompt()
            url = bound_url
        elif default_url is not None:
            prompt = SEALED_CONTINUE_PROMPT if just_sealed else UNBOUND_REVIEW_PROMPT
            url = default_url
        else:
            prompt = (
                SEALED_CONTINUE_PROMPT
                if just_sealed
                else self.state_store.current_trigger_prompt()
            )
            url = bound_url or DEFAULT_GEMINI_URL
        if not self._set_clipboard(prompt):
            self._notify("Gemini Advisor", "无法写入系统剪贴板")
        self._open_url_in_background(url)

    def _copy_pending_prompt(self) -> None:
        prompt = self.state_store.current_trigger_prompt()
        if self._set_clipboard(prompt):
            self._notify("Gemini Advisor", f"已复制: {prompt}")
        else:
            self._notify("Gemini Advisor", "无法写入系统剪贴板")

    def _copy_fork_prompt(self) -> None:
        prompt = self.state_store.fork_handoff_prompt()
        if self._set_clipboard(prompt):
            self._notify("Gemini Advisor", f"已复制: {prompt}")
        else:
            self._notify("Gemini Advisor", "无法写入系统剪贴板")

    def _copy_seal_prompt(self) -> None:
        prompt = SEAL_CLOUD_CHAT_PROMPT
        if self._set_clipboard(prompt):
            self._notify("Gemini Advisor", f"已复制: {prompt}")
        else:
            self._notify("Gemini Advisor", "无法写入系统剪贴板")

    def _handle_seal_cloud_chat_action(self) -> None:
        session = self.state_store.active_session
        advisor_session_id = self.state_store.active_session_id
        if not advisor_session_id or not session:
            self._notify("Gemini Advisor", "当前没有活跃会话可封存重置")
            return
        self._pending_seal_session_id = advisor_session_id
        try:
            self._pending_seal_generation = int(session.get("current_generation") or 1) + 1
        except Exception:
            self._pending_seal_generation = None

        def call() -> Any:
            return local_api_request(
                "POST",
                f"/api/sessions/{quote(advisor_session_id, safe='')}/seal_cloud_chat",
                {},
                runtime_path=self.runtime_path,
            )

        self._run_background("seal_cloud_chat", call)

    # ------------------------------------------------------------------
    # Background local API actions
    # ------------------------------------------------------------------
    def _run_background(self, action: str, fn: Callable[[], Any]) -> None:
        def worker() -> None:
            try:
                result = fn()
            except Exception as exc:
                self.bridge.action_failed.emit(action, str(exc)[:400])
            else:
                self.bridge.action_succeeded.emit(action, result)

        threading.Thread(target=worker, name=f"advisor-action-{action}", daemon=True).start()

    def _handle_tunnel_toggle(self) -> None:
        if self.state_store.tunnel_running:
            action = "tunnel_stop"
            path = "/api/tunnel/stop"
        else:
            action = "tunnel_start"
            path = "/api/tunnel/start"

        def call() -> Any:
            return local_api_request(
                "POST", path, {}, runtime_path=self.runtime_path, timeout=TUNNEL_API_TIMEOUT
            )

        self._run_background(action, call)

    def _handle_open_console(self) -> None:
        try:
            runtime = load_runtime(self.runtime_path)
            base = str(runtime.get("local_base_url") or f"http://127.0.0.1:{runtime['local_port']}")
            url = base.rstrip("/") + "/console"
        except Exception as exc:
            self._notify("Gemini Advisor", f"守护进程离线: {exc}")
            return
        opener = self._url_opener

        def worker() -> None:
            try:
                if opener is not None:
                    opener(url)
                else:
                    import webbrowser

                    webbrowser.open(url)
            except Exception:
                pass

        threading.Thread(target=worker, name="advisor-open-console", daemon=True).start()

    def _handle_workspace_add_current(self) -> None:
        if not self.state_store.is_connected:
            self._notify("Gemini Advisor", "Daemon 离线，无法加入白名单")
            self.orb.show_notice("Daemon 离线，无法加入白名单")
            return
        info = self._workspace_info if isinstance(self._workspace_info, dict) else {}
        path = str(info.get("path") or "").strip()
        if not path or info.get("status") != "can_add" or not info.get("can_add"):
            self._notify("Gemini Advisor", str(info.get("reason_message") or "当前工作区不可加入白名单"))
            return
        try:
            from PySide6.QtWidgets import QMessageBox

            box = QMessageBox(self.orb)
            box.setWindowTitle("将当前工作区加入白名单")
            box.setIcon(QMessageBox.Icon.Question)
            box.setText("将当前工作区加入白名单")
            box.setInformativeText(f"{path}\n\n仅开放受控读取与审阅，脱敏与安全路径规则保持生效")
            yes = box.addButton("确认加入", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is not yes:
                return
        except Exception as exc:
            self._notify("Gemini Advisor", f"无法弹出本地确认框: {exc}")
            return
        session = self.state_store.active_session or {}
        payload = {
            "advisor_session_id": self.state_store.active_session_id,
            "ag_session_id": session.get("ag_session_id"),
            "expected_workspace_path": path,
            "user_confirmed": True,
            "client_action_id": "qt-ws-add",
        }

        def call() -> Any:
            return local_api_request(
                "POST",
                "/api/workspaces/add-current",
                payload,
                runtime_path=self.runtime_path,
                timeout=5.0,
                extra_headers={"X-Advisor-Local-UI": "qt-orb"},
            )

        self._run_background("workspace_add_current", call)

    def _handle_desktop_approval_open(self) -> None:
        if not self._desktop_approvals:
            self.orb.show_notice("当前无待确认的桌面端请求")
            return
        aid, item = next(iter(self._desktop_approvals.items()))
        op_type = str(item.get("op_type") or "workspace_edit")
        op_tier = str(item.get("op_tier") or "T2")
        ws_path = str(item.get("workspace_path") or "")
        preview = item.get("preview") if isinstance(item.get("preview"), dict) else {}
        diff_text = str(preview.get("diff") or preview.get("diff_preview") or "")
        if not diff_text and isinstance(preview.get("files"), list):
            parts = [
                str(f.get("diff") or f.get("rel_path") or "")
                for f in preview.get("files", [])[:3]
                if isinstance(f, dict)
            ]
            diff_text = "\n".join(p for p in parts if p)
        detail = f"操作类型：{op_type} ({op_tier})\n工作区：{ws_path or '(未指定)'}"
        if diff_text:
            detail += f"\n\n预览（截断）：\n{diff_text[:1200]}"
        decision = ""
        try:
            from PySide6.QtWidgets import QMessageBox

            box = QMessageBox(self.orb)
            box.setWindowTitle(f"Gemini 桌面端审批 · {op_tier}")
            box.setIcon(QMessageBox.Icon.Question)
            box.setText(f"是否批准桌面端 {op_type} 请求？")
            box.setInformativeText(detail)
            btn_approve = box.addButton("批准执行", QMessageBox.ButtonRole.AcceptRole)
            btn_reject = box.addButton("拒绝", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("稍后", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            clicked = box.clickedButton()
            if clicked is btn_approve:
                decision = "approve"
            elif clicked is btn_reject:
                decision = "reject"
            else:
                return
        except Exception as exc:
            self._notify("Gemini Advisor", f"无法打开桌面审批窗: {exc}")
            return

        payload = {
            "decision": decision,
            "user_confirmed": True,
            "decided_by": "qt_orb",
            "note": "orb_local_confirmed",
        }

        def call() -> Any:
            return local_api_request(
                "POST",
                f"/api/desktop/approvals/{aid}/decide",
                payload,
                runtime_path=self.runtime_path,
                timeout=15.0,
                extra_headers={"X-Advisor-Local-UI": "qt-orb"},
            )

        self._run_background("desktop_approval_decide", call)

    def _handle_bind_clipboard(self) -> None:
        url = self._get_clipboard()
        if not url:
            self._notify("Gemini Advisor", "剪贴板为空，请先复制 Gemini 对话链接")
            return
        session = self.state_store.active_session
        advisor_session_id = self.state_store.active_session_id
        if not advisor_session_id or not session:
            self._notify("Gemini Advisor", "当前没有活跃会话可绑定")
            return

        def call() -> Any:
            return local_api_request(
                "POST",
                f"/api/sessions/{quote(advisor_session_id, safe='')}/bind-gemini",
                {"gemini_chat_url": url},
                runtime_path=self.runtime_path,
            )

        self._run_background("bind_url", call)

    def _handle_mode_change(self, mode: str) -> None:
        session = self.state_store.active_session
        advisor_session_id = self.state_store.active_session_id
        ag_session_id = (session or {}).get("ag_session_id")
        if not advisor_session_id and not ag_session_id:
            self._notify("Gemini Advisor", "当前没有活跃会话可切换模式")
            return
        command: dict[str, Any] = {"type": "set_auto_submit_mode", "mode": str(mode)}
        if advisor_session_id:
            command["advisor_session_id"] = advisor_session_id
        if ag_session_id:
            command["ag_session_id"] = ag_session_id
        try:
            self.ws_client.send_command(command)
            self.orb.set_auto_submit_mode(str(mode))
        except Exception as exc:
            self._notify("Gemini Advisor", f"切换模式失败: {exc}")

    def _on_action_succeeded(self, action: str, result: Any) -> None:
        if action in {"tunnel_start", "tunnel_stop"}:
            if isinstance(result, dict):
                tunnel = result.get("tunnel")
                if isinstance(tunnel, dict):
                    self.state_store.apply_tunnel_payload(tunnel)
                elif "running" in result:
                    self.state_store.apply_tunnel_payload(result)
                url = result.get("remote_mcp_url")
                if action == "tunnel_start" and url:
                    self._notify("Gemini Advisor", f"隧道已开启: {url}")
                elif action == "tunnel_stop":
                    self._notify("Gemini Advisor", "公网隧道已关闭")
            self._refresh_ui()
        elif action == "bind_url":
            if isinstance(result, dict) and isinstance(result.get("session"), dict):
                bound_session = result["session"]
                bound_id = bound_session.get("advisor_session_id")
                if isinstance(bound_id, str) and bound_id:
                    self._sealed_session_ids.discard(bound_id)
                self.state_store.apply_session_update(bound_session)
                self._notify("Gemini Advisor", "已绑定当前会话的 Gemini 对话链接")
            self._refresh_ui()
        elif action == "seal_cloud_chat":
            session_id = self._pending_seal_session_id or self.state_store.active_session_id
            generation = self._pending_seal_generation
            self._pending_seal_session_id = None
            self._pending_seal_generation = None
            if session_id:
                self._sealed_session_ids.add(session_id)
                if self.state_store.active_session_id in (None, session_id):
                    switch_message: dict[str, Any] = {
                        "type": "session_switched",
                        "advisor_session_id": session_id,
                        "gemini_chat_url": None,
                    }
                    if generation is not None:
                        switch_message["current_generation"] = generation
                    self.state_store.apply_message(switch_message)
            self.orb.show_notice(SEAL_SUCCESS_NOTICE)
            self._notify("Gemini Advisor", SEAL_SUCCESS_NOTICE)
            self._refresh_ui()
        elif action == "workspace_add_current":
            if isinstance(result, dict):
                info = result.get("workspace_info")
                if isinstance(info, dict):
                    self._set_workspace_info(info)
                path = str(info.get("path") or "") if isinstance(info, dict) else ""
                name = path.replace("\\", "/").rstrip("/").split("/")[-1] if path else "当前工作区"
                msg = f"已放行 {name}，白名单已热更新"
                self.orb.show_notice(msg)
                self._notify("Gemini Advisor", msg)
            self._refresh_ui()
        elif action == "desktop_approval_decide":
            if isinstance(result, dict):
                aid = str((result.get("approval") or {}).get("approval_id") or "")
                if aid:
                    self._desktop_approvals.pop(aid, None)
                    self.orb.set_desktop_approvals(self._desktop_approvals.values())
                status_text = str(result.get("status") or "DONE")
                msg = f"桌面端审批已处理：{status_text}"
                self.orb.show_notice(msg)
                self._notify("Gemini Advisor", msg)
            self._refresh_ui()

    def _on_action_failed(self, action: str, error: str) -> None:
        if action == "tunnel_start":
            self._notify("Gemini Advisor", f"开启隧道失败: {error}")
        elif action == "tunnel_stop":
            self._notify("Gemini Advisor", f"关闭隧道失败: {error}")
        elif action == "bind_url":
            self._notify("Gemini Advisor", f"绑定失败: {error}")
        elif action == "seal_cloud_chat":
            self._pending_seal_session_id = None
            self._pending_seal_generation = None
            if "SNAPSHOT_NOT_SAVED" in error or "409" in error:
                self._notify(
                    "Gemini Advisor",
                    "尚未封存快照：请先让 Gemini 执行「封存」后再重置云端对话",
                )
                self.orb.show_notice("尚未封存快照，请先让 Gemini 执行「封存」")
            else:
                self._notify("Gemini Advisor", f"封存重置失败: {error}")
        elif action == "workspace_add_current":
            self._notify("Gemini Advisor", f"加入白名单失败: {error}")
            self.orb.show_notice(f"加入白名单失败: {error}"[:120])
        elif action == "desktop_approval_decide":
            self._notify("Gemini Advisor", f"桌面审批执行失败: {error}")
            self.orb.show_notice(f"桌面审批失败: {error}"[:120])
            try:
                self._refresh_daemon_meta()
            except Exception:
                pass
        else:
            self._notify("Gemini Advisor", error)
        self._refresh_ui()

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------
    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        try:
            self._tracker_timer.stop()
        except Exception:
            pass
        try:
            self.ws_client.stop(timeout=1.5)
        except Exception:
            pass
        try:
            local_api_request(
                "POST",
                "/api/tunnel/stop",
                {},
                runtime_path=self.runtime_path,
                timeout=3.0,
            )
        except Exception:
            pass
        try:
            self.orb.force_close()
        except Exception:
            pass
        if self.tray is not None:
            try:
                self.tray.hide()
            except Exception:
                pass
        try:
            QApplication.quit()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gemini Advisor mini orb")
    parser.add_argument("--runtime", default=None, help="Path to runtime.json override")
    args = parser.parse_args(argv)

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Gemini Advisor Orb")
    app.setQuitOnLastWindowClosed(False)
    controller = AdvisorOrbApp(runtime_path=args.runtime, start_ws=True)
    app.aboutToQuit.connect(controller.shutdown)
    controller.start()
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
