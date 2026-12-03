"""Independent controls, credential settings, and synchronized chat windows."""

from PySide6.QtCore import QEvent, QRectF, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QStackedWidget, QTabWidget, QVBoxLayout, QWidget,
)

from .theme import apply_titlebar, color, current_theme, style_widget
from .assistant_panel import ASSISTANT_STYLE, AssistantChatPanel as ChatPanel
from .styles import PANEL_STYLE
from .settings_controls import SettingsControlsMixin, _hint
from .window_chrome import WindowChrome




class _HideOnCloseWindow(QWidget):
    def showEvent(self, event) -> None:
        super().showEvent(event)
        apply_titlebar(self)

    def closeEvent(self, event) -> None:
        self.hide()
        event.ignore()

    def present(self) -> None:
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()


class DebugPanel(SettingsControlsMixin, _HideOnCloseWindow):
    def __init__(self, pet_controller, settings_manager, chat_controller, parent=None,
                 perception_controller=None, memory_controller=None, memory_opener=None, settings_opener=None,
                 camera_controller=None, remote_controller=None, open_settings_page=None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        del remote_controller  # 远程连接配置已统一收敛至聊天窗内「设置」页。
        self.pet_controller = pet_controller
        self.settings_manager = settings_manager
        self.chat_controller = chat_controller
        inspector_mode = perception_controller is not None
        self.setObjectName("debugPanel")
        self.setWindowTitle("鲸伴")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setMinimumSize(620, 580)
        self.resize(780, 760)
        style_widget(self, PANEL_STYLE + """
QPushButton#openSettingsPageButton {
    background: #eaf2fa;
    border: 1px solid #c4d7ec;
    border-radius: 8px;
    padding: 6px 12px;
    color: #1f5382;
    font-weight: 600;
}
QPushButton#openSettingsPageButton:hover {
    background: #dceaf7;
    border-color: #a9c6e4;
}
QWidget#debugPanel[auraTheme="dark"] QPushButton#openSettingsPageButton {
    background: #1d2d42;
    border-color: #344d6b;
    color: #b7d6f5;
}
QWidget#debugPanel[auraTheme="dark"] QPushButton#openSettingsPageButton:hover {
    background: #273b56;
    border-color: #46668d;
}
""")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(14)
        title = QLabel("感知与决策透视台" if inspector_mode else "鲸伴控制台")
        title.setObjectName("title")
        heading = QHBoxLayout()
        heading.addWidget(title, 1)
        self.open_settings_button = None
        settings_target = open_settings_page if callable(open_settings_page) else (
            settings_opener if callable(settings_opener) else None
        )
        if inspector_mode and settings_target is not None:
            self.open_settings_button = QPushButton("打开设置页")
            self.open_settings_button.setObjectName("openSettingsPageButton")
            self.open_settings_button.clicked.connect(lambda: settings_target("general") if open_settings_page else settings_target())
            heading.addWidget(self.open_settings_button, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(heading)
        subtitle = QLabel(
            "聚焦三层视觉预筛选、双模态专注度与自适应主动决策；日常配置已收敛至聊天窗内「设置」页。"
            if inspector_mode else "调整角色、配置聊天服务，随时回到桌面继续互动。"
        )
        subtitle.setObjectName("subtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("debugTabs")
        layout.addWidget(self.tabs, 1)
        self.chat_panel = ChatPanel(chat_controller, memory_controller=memory_controller,
                                    memory_opener=memory_opener, settings_opener=settings_opener)
        self.perception_panel = None
        self.camera_panel = None
        self.remote_panel = None
        self.diagnostic_tabs = None
        self._diagnostic_tab_widget = None
        if inspector_mode:
            from .perception_panel import PerceptionPanel
            self.perception_panel = PerceptionPanel(perception_controller)
            self.tabs.addTab(self.perception_panel, "感知与决策透视")
            if camera_controller is not None:
                from .camera_panel import CameraPanel
                self.camera_panel = CameraPanel(camera_controller)
                self.tabs.addTab(self.camera_panel, "双模态摄像头")
            diagnostic_container = QWidget()
            diag_layout = QVBoxLayout(diagnostic_container)
            diag_layout.setContentsMargins(10, 10, 10, 10)
            diag_layout.setSpacing(8)
            diag_hint = _hint("日常角色、API 与远程设置请统一在聊天窗「设置」页中操作；此处仅保留开发联调工具。")
            diag_hint.setObjectName("diagnosticScopeBanner")
            diag_layout.addWidget(diag_hint)
            self.diagnostic_tabs = QTabWidget()
            self.diagnostic_tabs.setObjectName("debugDiagnosticTabs")
            self.diagnostic_tabs.addTab(self._make_pet_tab(), "角色控制")
            self.diagnostic_tabs.addTab(self._make_api_tab(), "API 设置")
            self.diagnostic_tabs.addTab(self.chat_panel, "聊天联调")
            diag_layout.addWidget(self.diagnostic_tabs, 1)
            self._diagnostic_tab_widget = diagnostic_container
            self.tabs.addTab(diagnostic_container, "联调诊断")
        else:
            self.tabs.addTab(self._make_pet_tab(), "角色控制")
            self.tabs.addTab(self._make_api_tab(), "API 设置")
            self.tabs.addTab(self.chat_panel, "聊天测试")
        layout.addWidget(_hint(
            "关闭此透视台会保留桌宠和当前会话。日常配置请前往聊天窗内「设置」页。"
            if inspector_mode else "关闭此面板会保留桌宠和当前会话。退出桌宠请使用角色右键菜单。"
        ))

    def show_chat_tab(self) -> None:
        if self.diagnostic_tabs is not None and self._diagnostic_tab_widget is not None:
            self.tabs.setCurrentWidget(self._diagnostic_tab_widget)
            self.diagnostic_tabs.setCurrentWidget(self.chat_panel)
        else:
            self.tabs.setCurrentWidget(self.chat_panel)
        self.present()

    def hideEvent(self, event) -> None:
        # Reopening settings must not expose a temporary key left in reveal mode.
        # Keep the draft itself so closing the panel never discards user input.
        self.show_key_button.setChecked(False)
        super().hideEvent(event)



class ChatWindow(_HideOnCloseWindow):
    def __init__(self, chat_controller, parent=None, memory_controller=None, memory_opener=None, settings_opener=None,
                 settings_factory=None) -> None:
        super().__init__(parent, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setProperty("auraCustomChrome", True)
        self._restore_maximized = False
        self.setObjectName("chatWindow")
        self.setWindowTitle("和鲸鱼娘聊天 - 鲸伴")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setMinimumSize(420, 420)
        self.resize(1060, 760)
        style_widget(self, PANEL_STYLE + ASSISTANT_STYLE + "\nQWidget#chatWindow { background: transparent; }\n")
        layout = QVBoxLayout(self)
        margin = WindowChrome.FRAME_MARGIN
        layout.setContentsMargins(margin, margin, margin, margin)
        layout.setSpacing(0)
        self._settings_factory = settings_factory
        self.settings_page = None
        self.pages = QStackedWidget(self)
        self.pages.setObjectName("mainPages")
        self.chat_panel = ChatPanel(chat_controller, memory_controller=memory_controller,
                                    memory_opener=memory_opener, settings_opener=settings_opener,
                                    settings_page_opener=self.show_settings if settings_factory is not None else None)
        self.pages.addWidget(self.chat_panel)
        layout.addWidget(self.pages)
        self.chat_panel._native_header_row.setContentsMargins(0, 0, 132, 0)
        self.chrome = WindowChrome(self)
        self.chrome.add_drag_region(self.chat_panel.title_label)

    def paintEvent(self, _event):
        painter = QPainter(self)
        # Clear old corner pixels after a resize or a maximized/normal change.
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(self.rect(), Qt.GlobalColor.transparent)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color("window")))
        radius = 0 if self.isMaximized() or self.isFullScreen() else WindowChrome.CORNER_RADIUS
        painter.drawRoundedRect(QRectF(self.rect()), radius, radius)

    def nativeEvent(self, event_type, message):
        chrome = getattr(self, "chrome", None)
        result = chrome.native_event(event_type, message) if chrome is not None else None
        return result if result is not None else super().nativeEvent(event_type, message)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.WindowStateChange:
            if self.isMinimized():
                self._restore_maximized = bool(event.oldState() & Qt.WindowState.WindowMaximized)
            else:
                self._restore_maximized = self.isMaximized()
            if self.layout() is not None:
                margin = 0 if self.isMaximized() or self.isFullScreen() else WindowChrome.FRAME_MARGIN
                self.layout().setContentsMargins(margin, margin, margin, margin)
        super().changeEvent(event)

    def present(self):
        if self.isMinimized():
            if self._restore_maximized:
                self.showMaximized()
            else:
                self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def show_settings(self, section="general"):
        if self._settings_factory is None:
            return False
        if self.settings_page is None:
            self.settings_page = self._settings_factory(self)
            self.settings_page.set_window_chrome(True)
            self.chrome.add_drag_region(self.settings_page.section_title)
            self.chrome.add_drag_region(self.settings_page.compact_header)
            self.settings_page.closed.connect(self.show_chat)
            self.settings_page.conversation_requested.connect(self._open_settings_conversation)
            self.pages.addWidget(self.settings_page)
        self.settings_page.show_section(section)
        self.pages.setCurrentWidget(self.settings_page)
        self.chrome.raise_controls()
        self.setWindowTitle("设置 · 鲸伴")
        return True

    def show_chat(self):
        # Keep the same web view, history, scroll position and per-session drafts.
        self.pages.setCurrentWidget(self.chat_panel)
        self.chrome.raise_controls()
        self.setWindowTitle("和鲸鱼娘聊天 - 鲸伴")

    def _open_settings_conversation(self, conversation_id):
        if conversation_id:
            self.show_chat()
            self.chat_panel.controller.open_conversation(conversation_id)
