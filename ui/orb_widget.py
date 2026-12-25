"""PySide6 44x44 transparent floating orb and non-activating hover capsule.

Design highlights (SPEC v3.1 §3.4 and MASTER_PLAN §6):
- Transparent frameless, always-on-top, tool window that never steals focus.
- 5-state visual light: IDLE / PENDING_REVIEW / GEMINI_READING / BLOCKED / OFFLINE.
- 3-line hover capsule rendered in a separate click-through tool window.
- Left click emits ``left_click_requested``; drag moves across screens and snaps
  to screen edge on release.
- Right click shows the 7-item compact menu matching the spec.
"""

from __future__ import annotations

import ctypes
import math
import os
from typing import Any, Callable, Iterable

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QGuiApplication,
    QPainter,
    QPen,
    QRegion,
)
from PySide6.QtWidgets import QLabel, QMenu, QVBoxLayout, QWidget

try:  # supports both ``python -m ui.app`` and direct module import
    from .state_store import (
        ORB_BLOCKED,
        ORB_GEMINI_READING,
        ORB_IDLE,
        ORB_OFFLINE,
        ORB_PENDING_REVIEW,
        normalize_orb_state,
    )
except ImportError:  # pragma: no cover
    from state_store import (  # type: ignore[no-redef]
        ORB_BLOCKED,
        ORB_GEMINI_READING,
        ORB_IDLE,
        ORB_OFFLINE,
        ORB_PENDING_REVIEW,
        normalize_orb_state,
    )

ORB_SIZE = 44
EDGE_MARGIN = 12
DRAG_THRESHOLD_SQ = 16

STATE_COLORS: dict[str, QColor] = {
    ORB_IDLE: QColor("#8A94A6"),
    ORB_PENDING_REVIEW: QColor("#22D3EE"),
    ORB_GEMINI_READING: QColor("#60A5FA"),
    ORB_BLOCKED: QColor("#F59E0B"),
    ORB_OFFLINE: QColor("#EF4444"),
}

MODE_LABELS: dict[str, str] = {
    "auto": "全自动",
    "key_only": "仅关键",
    "paused": "暂停",
}


class HoverCapsule(QWidget):
    """Frameless click-through 3-line status capsule (never activates)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(None)
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        transparent_flag = getattr(Qt.WindowType, "WindowTransparentForInput", None)
        if transparent_flag is not None:
            flags |= transparent_flag
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._lines = ["", "", ""]
        self._labels: list[QLabel] = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(2)
        font = QFont()
        font.setPointSize(9)
        for _ in range(3):
            label = QLabel("", self)
            label.setFont(font)
            label.setStyleSheet("color: #E5E7EB; background: transparent;")
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
            layout.addWidget(label)
            self._labels.append(label)
        self.setFixedWidth(320)

    @property
    def lines(self) -> list[str]:
        return list(self._lines)

    def set_lines(self, lines: Iterable[str]) -> None:
        normalized = [str(item) for item in list(lines)[:3]]
        while len(normalized) < 3:
            normalized.append("")
        self._lines = normalized
        for label, text in zip(self._labels, normalized):
            label.setText(text)
        self.adjustSize()
        self.setFixedWidth(min(420, max(240, self.sizeHint().width())))

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        _ = event
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
            painter.setPen(QPen(QColor(255, 255, 255, 45), 1.0))
            painter.setBrush(QColor(15, 18, 26, 226))
            painter.drawRoundedRect(rect, 10.0, 10.0)
        finally:
            painter.end()

    def show_near(self, orb_rect: QRect, *, margin: int = 8) -> None:
        self.adjustSize()
        screen = QGuiApplication.screenAt(orb_rect.center()) or QGuiApplication.primaryScreen()
        width = max(self.width(), 240)
        height = max(self.height(), 60)
        if screen is not None:
            avail = screen.availableGeometry()
            x = orb_rect.left() - width - margin
            if x < avail.left() + 4:
                x = orb_rect.right() + margin
            if x + width > avail.x() + avail.width() - 4:
                x = max(avail.x() + 4, avail.x() + avail.width() - width - 4)
            y = orb_rect.top() + (orb_rect.height() - height) // 2
            max_y = avail.y() + avail.height() - height - 4
            y = max(avail.y() + 4, min(y, max_y))
        else:
            x = orb_rect.left() - width - margin
            y = orb_rect.top()
        self.move(x, y)
        self.show()
        self.raise_()


class OrbWidget(QWidget):
    """Transparent 44x44 status orb with non-activating interactions."""

    left_click_requested = Signal()
    tunnel_toggle_requested = Signal()
    open_console_requested = Signal()
    workspace_add_current_requested = Signal()
    bind_clipboard_requested = Signal()
    copy_pending_prompt_requested = Signal()
    copy_fork_prompt_requested = Signal()
    copy_seal_prompt_requested = Signal()
    seal_cloud_chat_requested = Signal()
    auto_submit_mode_requested = Signal(str)
    hide_to_tray_requested = Signal()
    quit_requested = Signal()
    drag_finished = Signal(int, int)
    desktop_approval_open_requested = Signal()

    def __init__(
        self,
        *,
        hover_lines_provider: Callable[[], Iterable[str]] | None = None,
        initial_state: str = ORB_IDLE,
        l2_isolation_enabled: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(None)
        self._hover_lines_provider = hover_lines_provider
        self._l2_isolation_enabled = bool(l2_isolation_enabled)
        self._notice_text: str | None = None
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedSize(ORB_SIZE, ORB_SIZE)
        self.setMouseTracking(True)

        self._state = ORB_IDLE
        self._phase = 0.0
        self._allow_close = False
        self._win32_style_applied = False
        self._tunnel_running = False
        self._auto_submit_mode = "key_only"
        self._workspace_info: dict[str, Any] = {}
        self._pending_desktop_approvals: list[dict[str, Any]] = []
        self._menu_open = False
        self._last_menu: QMenu | None = None

        self._press_global: QPoint | None = None
        self._press_window: QPoint | None = None
        self._dragging = False
        self._dragged = False

        self.hover_capsule = HoverCapsule()
        self._timer = QTimer(self)
        self._timer.setInterval(80)
        self._timer.timeout.connect(self._tick)
        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._notice_timer.timeout.connect(self._clear_notice)

        self._apply_circular_mask()
        self._position_initial()
        self.set_orb_state(initial_state)

    # ------------------------------------------------------------------
    # Geometry / window style
    # ------------------------------------------------------------------
    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(ORB_SIZE, ORB_SIZE)

    def _apply_circular_mask(self) -> None:
        try:
            self.setMask(QRegion(QRect(0, 0, ORB_SIZE, ORB_SIZE), QRegion.RegionType.Ellipse))
        except Exception:
            pass

    def _position_initial(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            self.move(80, 120)
            return
        avail = screen.availableGeometry()
        x = avail.x() + avail.width() - ORB_SIZE - 16
        y = min(avail.y() + 120, avail.y() + avail.height() - ORB_SIZE - EDGE_MARGIN)
        self.move(x, max(avail.y() + EDGE_MARGIN, y))

    def _apply_win32_noactivate(self) -> bool:
        if os.name != "nt":
            return False
        if self._win32_style_applied:
            return True
        try:
            from ctypes import wintypes

            hwnd = int(self.winId())
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            GWL_EXSTYLE = -20
            WS_EX_NOACTIVATE = 0x08000000
            WS_EX_TOOLWINDOW = 0x00000080
            get_fn = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
            set_fn = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
            get_fn.argtypes = [wintypes.HWND, ctypes.c_int]
            get_fn.restype = ctypes.c_longlong if hasattr(user32, "GetWindowLongPtrW") else ctypes.c_long
            set_fn.argtypes = [wintypes.HWND, ctypes.c_int, get_fn.restype]
            set_fn.restype = get_fn.restype
            style = int(get_fn(hwnd, GWL_EXSTYLE))
            new_style = style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
            set_fn(hwnd, GWL_EXSTYLE, new_style)
            self._win32_style_applied = True
            return True
        except Exception:
            self._win32_style_applied = False
            return False

    def show_without_activating(self) -> None:
        self._apply_circular_mask()
        self.show()
        self._apply_win32_noactivate()
        self._sync_animation()
        try:
            self.raise_()
        except Exception:
            pass

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        self._apply_circular_mask()
        self._apply_win32_noactivate()
        self._sync_animation()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        self._hide_hover()
        self._timer.stop()
        super().hideEvent(event)

    def force_close(self) -> None:
        self._allow_close = True
        self._hide_hover()
        try:
            self.hover_capsule.close()
        except Exception:
            pass
        self.close()

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        if self._allow_close:
            self._hide_hover()
            try:
                self.hover_capsule.close()
            except Exception:
                pass
            event.accept()
            return
        event.ignore()
        self.hide_without_tray_signal()

    def hide_without_tray_signal(self) -> None:
        self._hide_hover()
        self.hide()
        self.hide_to_tray_requested.emit()

    # ------------------------------------------------------------------
    # State and painting
    # ------------------------------------------------------------------
    @property
    def orb_state(self) -> str:
        return self._state

    @property
    def state(self) -> str:
        return self._state

    def set_orb_state(self, state: Any) -> None:
        if hasattr(state, "value"):
            state = state.value
        normalized = normalize_orb_state(state) or ORB_IDLE
        self._state = normalized
        self._update_tooltip()
        self._sync_animation()
        self.update()

    def _update_tooltip(self) -> None:
        try:
            self.setToolTip(f"Gemini Advisor · {self._state}")
        except Exception:
            pass

    def _sync_animation(self) -> None:
        animated = self._state in (ORB_PENDING_REVIEW, ORB_GEMINI_READING)
        if animated and self.isVisible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            if self._timer.isActive():
                self._timer.stop()
            if not animated:
                self._phase = 0.0

    def _tick(self) -> None:
        self._phase = (self._phase + 12.0) % 360.0
        self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        _ = event
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            color = STATE_COLORS.get(self._state, STATE_COLORS[ORB_IDLE])
            center = QPointF(ORB_SIZE / 2.0, ORB_SIZE / 2.0)
            outer_rect = QRectF(2.0, 2.0, ORB_SIZE - 4.0, ORB_SIZE - 4.0)
            painter.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 160), 1.5))
            painter.setBrush(QColor(16, 19, 27, 228))
            painter.drawEllipse(outer_rect)

            if self._state == ORB_IDLE:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawEllipse(center, 7.0, 7.0)
            elif self._state == ORB_PENDING_REVIEW:
                pulse = 0.5 + 0.5 * math.sin(math.radians(self._phase * 2.0))
                halo_alpha = int(70 + 110 * pulse)
                halo = QColor(color.red(), color.green(), color.blue(), halo_alpha)
                painter.setPen(QPen(halo, 2.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                radius = 12.0 + 2.5 * pulse
                painter.drawEllipse(center, radius, radius)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawEllipse(center, 7.5, 7.5)
            elif self._state == ORB_GEMINI_READING:
                arc_rect = QRectF(9.0, 9.0, 26.0, 26.0)
                pen = QPen(color, 3.0)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                start_angle = int((360.0 - self._phase) * 16)
                painter.drawArc(arc_rect, start_angle, 250 * 16)
                dot = QColor(color.red(), color.green(), color.blue(), 220)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(dot)
                painter.drawEllipse(center, 4.5, 4.5)
            elif self._state == ORB_BLOCKED:
                painter.setPen(QPen(QColor(255, 196, 120, 190), 1.5))
                painter.setBrush(QColor("#FB923C"))
                painter.drawEllipse(center, 9.0, 9.0)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#7C2D12"))
                painter.drawEllipse(center, 3.5, 3.5)
            elif self._state == ORB_OFFLINE:
                painter.setPen(QPen(QColor(254, 202, 202, 120), 1.5))
                painter.setBrush(color)
                painter.drawEllipse(center, 6.5, 6.5)
            else:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawEllipse(center, 7.0, 7.0)
        finally:
            painter.end()

    # ------------------------------------------------------------------
    # Hover capsule
    # ------------------------------------------------------------------
    def _current_hover_lines(self) -> list[str]:
        if self._notice_text:
            return [self._notice_text, "", ""]
        provider = self._hover_lines_provider
        if provider is not None:
            try:
                lines = [str(item) for item in list(provider())[:3]]
                while len(lines) < 3:
                    lines.append("")
                if self._pending_desktop_approvals:
                    lines[2] = f"桌面端待确认: {len(self._pending_desktop_approvals)} 项（右键审批）"
                return lines
            except Exception:
                pass
        return [
            f"Gemini Advisor · {self._state}",
            f"待审: 0 (后台其他会话待审: 0)",
            (
                f"桌面端待确认: {len(self._pending_desktop_approvals)} 项（右键审批）"
                if self._pending_desktop_approvals
                else "终审: 无有效 PASS"
            ),
        ]

    def show_hover(self, lines: Iterable[str] | None = None) -> None:
        if lines is not None:
            self.hover_capsule.set_lines(lines)
        else:
            self.hover_capsule.set_lines(self._current_hover_lines())
        self.hover_capsule.show_near(self.frameGeometry())

    def refresh_hover(self) -> None:
        if self.hover_capsule.isVisible():
            self.show_hover()

    def show_notice(self, message: str, *, duration_ms: int = 5000) -> None:
        text = str(message)
        self._notice_text = text
        try:
            self._notice_timer.start(max(250, int(duration_ms)))
        except Exception:
            pass
        try:
            self.show_hover([text, "", ""])
        except Exception:
            pass

    def _clear_notice(self) -> None:
        self._notice_text = None
        try:
            self._hide_hover()
        except Exception:
            pass

    def _hide_hover(self) -> None:
        try:
            self.hover_capsule.hide()
        except Exception:
            pass

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        super().enterEvent(event)
        self.show_hover()

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        super().leaveEvent(event)
        if not self._menu_open:
            self._hide_hover()

    # ------------------------------------------------------------------
    # Mouse interaction and context menu
    # ------------------------------------------------------------------
    def set_tunnel_running(self, running: bool) -> None:
        self._tunnel_running = bool(running)

    def set_workspace_info(self, info: Any) -> None:
        self._workspace_info = dict(info) if isinstance(info, dict) else {}

    @property
    def workspace_info(self) -> dict[str, Any]:
        return dict(self._workspace_info)

    def set_l2_isolation_enabled(self, enabled: bool = True) -> None:
        self._l2_isolation_enabled = bool(enabled)

    @property
    def tunnel_running(self) -> bool:
        return self._tunnel_running

    def set_auto_submit_mode(self, mode: str) -> None:
        value = str(mode or "key_only").strip().lower()
        if value not in MODE_LABELS:
            value = "key_only"
        self._auto_submit_mode = value

    @property
    def auto_submit_mode(self) -> str:
        return self._auto_submit_mode

    def set_desktop_approvals(self, approvals: Iterable[dict[str, Any]]) -> None:
        self._pending_desktop_approvals = [
            dict(item) for item in approvals if isinstance(item, dict) and item.get("approval_id")
        ]
        try:
            self._update_tooltip()
        except Exception:
            pass
        if self.hover_capsule.isVisible():
            self.refresh_hover()

    def desktop_approval_count(self) -> int:
        return len(self._pending_desktop_approvals)

    def build_context_menu(self) -> QMenu:
        """Build the compact 7-item context menu."""

        menu = QMenu(self)
        try:
            menu.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        except Exception:
            pass

        tunnel_label = "关闭公网隧道" if self._tunnel_running else "开启公网隧道"
        tunnel_action = menu.addAction(tunnel_label)
        tunnel_action.setData("tunnel_toggle")
        tunnel_action.triggered.connect(lambda _checked=False: self.tunnel_toggle_requested.emit())

        if self._pending_desktop_approvals:
            apr_action = menu.addAction(
                f"桌面端待确认 ({len(self._pending_desktop_approvals)})…"
            )
            apr_action.setData("desktop_approval_open")
            apr_action.triggered.connect(
                lambda _checked=False: self.desktop_approval_open_requested.emit()
            )

        ws_info = self._workspace_info if isinstance(self._workspace_info, dict) else {}
        ws_path = str(ws_info.get("path") or "").strip()
        ws_status = str(ws_info.get("status") or "unbound")
        ws_can_add = bool(ws_info.get("can_add")) and ws_status == "can_add"
        ws_labels = {
            "allowed": "已放行",
            "can_add": "可加入",
            "path_missing": "路径不存在",
            "unbound": "未绑定目录",
            "offline": "服务离线",
        }
        ws_label = ws_labels.get(ws_status, "未绑定目录")
        if ws_status == "can_add" and not ws_can_add:
            ws_label = "不可加入"
        ws_basename = ws_path.replace("\\", "/").rstrip("/").split("/")[-1] if ws_path else "未绑定"
        ws_meta = menu.addAction(f"当前工作区：{ws_basename} · {ws_label}")
        ws_meta.setData("workspace_info")
        ws_meta.setEnabled(False)
        if ws_path:
            ws_meta.setToolTip(ws_path)
        if ws_can_add:
            ws_action_label = "将当前工作区加入白名单…"
        elif ws_status == "allowed":
            ws_action_label = "当前工作区已在白名单"
        elif ws_status == "path_missing":
            ws_action_label = "工作区路径不存在，无法加入白名单"
        elif ws_status == "offline":
            ws_action_label = "Daemon 离线，无法加入白名单"
        elif ws_status == "unbound":
            ws_action_label = "当前会话未绑定工作区"
        else:
            ws_action_label = "当前工作区不可加入白名单"
        ws_action = menu.addAction(ws_action_label)
        ws_action.setData("workspace_add_current")
        ws_action.setEnabled(bool(ws_can_add))
        if ws_can_add:
            ws_action.setToolTip(ws_path)
        else:
            ws_action.setToolTip(str(ws_info.get("reason_message") or ws_label))
        ws_action.triggered.connect(
            lambda _checked=False: self.workspace_add_current_requested.emit()
        )
        menu.addSeparator()

        console_action = menu.addAction("打开本机网页管理台")
        console_action.setData("open_console")
        console_action.triggered.connect(lambda _checked=False: self.open_console_requested.emit())

        bind_action = menu.addAction("绑定剪贴板中的 Gemini 链接到当前会话")
        bind_action.setData("bind_clipboard")
        bind_action.triggered.connect(lambda _checked=False: self.bind_clipboard_requested.emit())

        copy_menu = menu.addMenu("复制口令")
        copy_menu.setObjectName("copy_prompts_menu")
        copy_menu.menuAction().setData("copy_prompts")
        pending_action = copy_menu.addAction("复制当前待审口令")
        pending_action.setData("copy_pending_prompt")
        pending_action.triggered.connect(
            lambda _checked=False: self.copy_pending_prompt_requested.emit()
        )
        fork_action = copy_menu.addAction("复制交接保存口令")
        fork_action.setData("copy_fork_prompt")
        fork_action.triggered.connect(
            lambda _checked=False: self.copy_fork_prompt_requested.emit()
        )

        if self._l2_isolation_enabled:
            copy_seal_action = menu.addAction("复制「封存」口令")
            copy_seal_action.setData("copy_seal_prompt")
            copy_seal_action.triggered.connect(
                lambda _checked=False: self.copy_seal_prompt_requested.emit()
            )
            seal_action = menu.addAction("确认已封存并重置云端链接")
            seal_action.setData("seal_cloud_chat")
            seal_action.triggered.connect(
                lambda _checked=False: self.seal_cloud_chat_requested.emit()
            )

        mode_label = MODE_LABELS.get(self._auto_submit_mode, self._auto_submit_mode)
        mode_menu = menu.addMenu(f"切换 Hooks 自动模式（当前: {mode_label}）")
        mode_menu.setObjectName("auto_mode_menu")
        mode_menu.menuAction().setData("auto_mode")
        for value, label in MODE_LABELS.items():
            action = mode_menu.addAction(f"{label} ({value})")
            action.setData(f"mode_{value}")
            action.setCheckable(True)
            action.setChecked(value == self._auto_submit_mode)
            action.triggered.connect(
                lambda _checked=False, mode=value: self.auto_submit_mode_requested.emit(mode)
            )

        hide_action = menu.addAction("隐藏至托盘")
        hide_action.setData("hide_to_tray")
        hide_action.triggered.connect(lambda _checked=False: self.hide_to_tray_requested.emit())

        quit_action = menu.addAction("优雅退出")
        quit_action.setData("quit")
        quit_action.triggered.connect(lambda _checked=False: self.quit_requested.emit())
        return menu

    def _show_context_menu(self, global_pos: QPoint) -> None:
        self._hide_hover()
        self._menu_open = True
        menu = self.build_context_menu()
        self._last_menu = menu
        try:
            menu.exec(global_pos)
        finally:
            self._menu_open = False
            self._last_menu = None

    def contextMenuEvent(self, event: Any) -> None:  # noqa: N802
        # Menu is opened on right-button release for reliable cross-platform
        # behavior without activating the orb window on press.
        event.accept()

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        button = event.button()
        if button == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            self._press_window = self.pos()
            self._dragging = False
            self._dragged = False
            event.accept()
            return
        if button == Qt.MouseButton.RightButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:  # noqa: N802
        if (
            self._press_global is not None
            and self._press_window is not None
            and (event.buttons() & Qt.MouseButton.LeftButton)
        ):
            delta = event.globalPosition().toPoint() - self._press_global
            if not self._dragging and (
                delta.x() * delta.x() + delta.y() * delta.y() > DRAG_THRESHOLD_SQ
            ):
                self._dragging = True
                self._dragged = True
                self._hide_hover()
            if self._dragging:
                self.move(self._press_window + delta)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802
        button = event.button()
        if button == Qt.MouseButton.LeftButton:
            was_dragging = self._dragged
            self._press_global = None
            self._press_window = None
            self._dragging = False
            self._dragged = False
            if was_dragging:
                self.snap_to_edge()
                self.drag_finished.emit(self.x(), self.y())
            else:
                self.left_click_requested.emit()
            event.accept()
            return
        if button == Qt.MouseButton.RightButton:
            self._show_context_menu(event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def snap_to_edge(self) -> None:
        screen = QGuiApplication.screenAt(self.frameGeometry().center()) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        center_x = self.x() + self.width() / 2.0
        if center_x < avail.x() + avail.width() / 2.0:
            x = avail.x() + EDGE_MARGIN
        else:
            x = avail.x() + avail.width() - self.width() - EDGE_MARGIN
        max_y = avail.y() + avail.height() - self.height() - EDGE_MARGIN
        y = max(avail.y() + EDGE_MARGIN, min(self.y(), max_y))
        self.move(x, y)
