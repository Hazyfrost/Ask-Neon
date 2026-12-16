#!/usr/bin/env python3
"""
Phase 0 迷你透明悬浮球手感与不抢焦点 POC（Windows 11 + PySide6）
运行方式：
  python scripts/poc_transparent_orb.py                  # 默认跟踪标题含 Antigravity 的窗口
  python scripts/poc_transparent_orb.py --target Notepad # 可用记事本先测不抢焦点
"""

from __future__ import annotations

import argparse
import ctypes
import sys
from ctypes import wintypes

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QPainter, QPen
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

# Win32 常量（用于彻底禁止点击抢占底层编辑器焦点）
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080

IS_WIN = sys.platform == "win32"

if IS_WIN:
    user32 = ctypes.windll.user32
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    user32.SetWindowLongW.restype = ctypes.c_long
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL


def find_target_hwnd(title_keyword: str) -> int | None:
    """按标题关键字查找目标窗口句柄（只读）。"""
    if not IS_WIN or not title_keyword:
        return None
    matched: list[int] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd: int, _lparam: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if title_keyword.lower() in buf.value.lower():
                    matched.append(hwnd)
                    return False
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return matched[0] if matched else None


class MiniOrbPOC(QWidget):
    STATES = [
        ("IDLE", QColor(120, 130, 145, 220), "空闲待机"),
        ("PENDING_REVIEW", QColor(56, 189, 248, 240), "AG 有新待审任务"),
        ("GEMINI_READING", QColor(168, 85, 247, 240), "Gemini 正在读取代码"),
        ("BLOCKED", QColor(245, 158, 11, 245), "收到 BLOCK / 需人工处理"),
        ("OFFLINE", QColor(239, 68, 68, 235), "隧道关闭或守护进程离线"),
    ]

    def __init__(self, target_keyword: str) -> None:
        super().__init__()
        self.target_keyword = target_keyword
        self.follow_target = True
        self.state_idx = 0
        self.drag_offset: QPoint | None = None
        self.click_start_pos: QPoint | None = None
        self.pulse_step = 0

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(56, 56)
        self.setToolTip("左键：切换测试状态并复制口令 | 拖动：自由移动 | 右键：菜单")

        # 放到主屏右侧偏下
        screen = QApplication.primaryScreen().availableGeometry()
        self.move(screen.right() - 90, screen.bottom() - 140)

        # 动画定时与窗口最小化跟踪定时器
        self.anim_timer = QTimer(self)
        self.anim_timer.timeout.connect(self._tick_anim)
        self.anim_timer.start(80)

        self.track_timer = QTimer(self)
        self.track_timer.timeout.connect(self._track_target_window)
        self.track_timer.start(400)

        # 系统托盘（测试隐藏/唤出）
        self.tray = QSystemTrayIcon(self)
        tray_menu = QMenu()
        act_show = QAction("显示悬浮球", self)
        act_show.triggered.connect(self.show)
        act_quit = QAction("退出 POC", self)
        act_quit.triggered.connect(QApplication.quit)
        tray_menu.addAction(act_show)
        tray_menu.addAction(act_quit)
        self.tray.setContextMenu(tray_menu)
        self.tray.setToolTip("Gemini 顾问悬浮球 POC")
        self.tray.show()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if IS_WIN:
            hwnd = int(self.winId())
            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)

    def _tick_anim(self) -> None:
        self.pulse_step = (self.pulse_step + 1) % 36
        self.update()

    def _track_target_window(self) -> None:
        if not self.follow_target or not IS_WIN:
            return
        hwnd = find_target_hwnd(self.target_keyword)
        if hwnd is None:
            return
        if user32.IsIconic(hwnd):
            if self.isVisible():
                self.hide()
        else:
            if not self.isVisible():
                self.show()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        state_code, color, _ = self.STATES[self.state_idx]
        center = self.rect().center()

        # 球体底色（圆外区域 100% 透明且 Qt/Win32 自动鼠标穿透）
        painter.setPen(QPen(QColor(255, 255, 255, 70), 1.5))
        painter.setBrush(QColor(24, 28, 36, 225))
        painter.drawEllipse(center, 22, 22)

        # 状态外环
        pen = QPen(color, 2.5)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if state_code == "GEMINI_READING":
            start_angle = self.pulse_step * 10 * 16
            painter.drawArc(center.x() - 22, center.y() - 22, 44, 44, start_angle, 120 * 16)
        else:
            painter.drawEllipse(center, 22, 22)

        # 中心标识
        painter.setPen(QColor(240, 244, 255))
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "✦")

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self.click_start_pos = event.globalPosition().toPoint()
        elif event.button() == Qt.MouseButton.RightButton:
            self._open_context_menu(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event) -> None:
        if self.drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self.drag_offset)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.click_start_pos is not None:
            moved = (event.globalPosition().toPoint() - self.click_start_pos).manhattanLength()
            if moved <= 4:
                self.state_idx = (self.state_idx + 1) % len(self.STATES)
                code, _, desc = self.STATES[self.state_idx]
                QApplication.clipboard().setText(f"@顾问 审阅当前任务 [POC状态:{code}]")
                self.setToolTip(f"当前状态：{desc}（已复制模拟口令，检查底层光标是否未丢失）")
                print(f"[Click] 切换状态 -> {code} ({desc})，未抢夺焦点")
                self.update()
        self.drag_offset = None
        self.click_start_pos = None

    def _open_context_menu(self, global_pos: QPoint) -> None:
        menu = QMenu(self)
        act_follow = QAction(
            f"跟随窗口最小化 ({self.target_keyword}): {'开' if self.follow_target else '关'}",
            self,
        )
        act_follow.triggered.connect(self._toggle_follow)
        act_hide = QAction("隐藏至托盘", self)
        act_hide.triggered.connect(self.hide)
        act_quit = QAction("退出 POC", self)
        act_quit.triggered.connect(QApplication.quit)
        menu.addAction(act_follow)
        menu.addAction(act_hide)
        menu.addSeparator()
        menu.addAction(act_quit)
        menu.exec(global_pos)

    def _toggle_follow(self) -> None:
        self.follow_target = not self.follow_target
        print(f"[Option] follow_target = {self.follow_target}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", default="Antigravity", help="跟随最小化的目标窗口标题关键字")
    args = parser.parse_args()

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    orb = MiniOrbPOC(args.target)
    orb.show()
    print(f"[OK] 悬浮球 POC 已启动（目标窗口关键字：{args.target}）。")
    print("请测试：1) 在底层编辑器打字的同时左键点击悬浮球，确认光标不丢失；2) 拖到屏幕任意位置；3) 最小化目标窗口看球是否同步隐藏。")
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
