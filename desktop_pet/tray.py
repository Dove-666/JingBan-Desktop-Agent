"""Shared, compact pet and tray controls; no duplicate application state."""

from dataclasses import replace
from PySide6.QtCore import QObject
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon
from .ui.styles import MENU_STYLE
from .branding import APP_NAME, application_icon_path
from .ui.theme import style_widget


class DesktopTray(QObject):
    def __init__(self, session, image_path, parent=None):
        super().__init__(parent)
        self.session = session
        self.icon = QSystemTrayIcon(QIcon(str(application_icon_path())), self)
        self.icon.setToolTip(f"{APP_NAME} · 双击打开聊天")
        self.menu = QMenu(session.pet)
        style_widget(self.menu, MENU_STYLE)
        self.settings_action = self.menu.addAction("设置", session.open_settings)
        self.remote_action = self.menu.addAction("远程连接", session.open_remote_settings)
        self.visibility_action = self.menu.addAction("隐藏桌宠", session.toggle_pet_visibility)
        self.screen_action = self.menu.addAction("", self._toggle_screen_perception)
        self.presentation_action = self.menu.addAction("演示模式")
        self.presentation_action.setCheckable(True)
        self.presentation_action.triggered.connect(self._toggle_presentation)
        self.exit_action = self.menu.addAction("退出", session.shutdown)
        self.menu.aboutToShow.connect(self.refresh)
        self.icon.setContextMenu(self.menu)
        self.icon.activated.connect(self._activated)
        session.perception.paused_changed.connect(lambda _paused: self.refresh())
        session.perception.settings_changed.connect(lambda _settings: self.refresh())
        for source in (session.perception, getattr(session, "camera", None)):
            changed = getattr(source, "presentation_changed", None)
            if changed is not None:
                changed.connect(self.refresh)
        if getattr(session, "camera", None) is not None:
            session.camera.paused_changed.connect(self.refresh)
            session.camera.settings_changed.connect(self.refresh)
        self.available = QSystemTrayIcon.isSystemTrayAvailable()
        if self.available:
            self.icon.show()
        self.refresh()

    def refresh(self):
        self.visibility_action.setText("隐藏桌宠" if self.session.pet.isVisible() else "显示桌宠")
        self.visibility_action.setEnabled(self.available)
        controller = self.session.perception
        presenting = getattr(controller, "presenting", False)
        self.presentation_action.setChecked(presenting)
        self.presentation_action.setText("演示中（点击结束）" if presenting else "演示模式（暂停屏幕和摄像头）")
        self.screen_action.setText("屏幕感知已关闭" if presenting and not controller.settings.enabled else
                                   "屏幕感知已暂停" if presenting else
                                   "开启屏幕感知" if not controller.settings.enabled else
                                   "恢复屏幕感知" if controller.paused else "关闭屏幕感知")
        self.screen_action.setEnabled(not presenting and not getattr(controller, "_closed", False))
        states = ["角色可见" if self.session.pet.isVisible() else "角色已隐藏"]
        if presenting:
            states.append("演示中")
        for label, source in (("屏幕", controller), ("摄像头", getattr(self.session, "camera", None))):
            if source is not None:
                states.append(label + ("已关闭" if not source.settings.enabled else "已暂停" if source.paused else "观察中"))
        self.icon.setToolTip(f"{APP_NAME} · " + " · ".join(states) + "\n双击打开聊天")

    def _toggle_presentation(self):
        self.session.perception.set_presentation_mode(self.presentation_action.isChecked())
        self.refresh()

    def _toggle_screen_perception(self):
        controller = self.session.perception
        if getattr(controller, "_closed", False) or getattr(controller, "presenting", False):
            return
        if controller.settings.enabled and not controller.paused:
            # Stop capture immediately even when saving the preference fails.
            controller.revoke_permissions(local=True)
        elif controller.settings.enabled or controller.update_settings(replace(controller.settings, enabled=True)):
            controller.set_paused(False)
        self.refresh()

    def _activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.session.open_chat_window()

    def shutdown(self):
        self.icon.hide()
        self.menu.close()
        self.menu.setEnabled(False)
