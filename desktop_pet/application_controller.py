"""Own the pet, active persistent conversation and lazy independent panels."""

from pathlib import Path
from PySide6.QtCore import QObject, Signal

from .chat_controller import ChatController
from .config import PetConfig
from .pet_controller import PetController
from .pet_window import PetWindow
from .settings_manager import SettingsManager
from .perception.controller import PerceptionController
from .perception.camera_controller import CameraController
from .memory.service import MemoryService
from .memory_controller import MemoryController, LazyMemoryService
from .ui.debug_panel import ChatWindow, DebugPanel
from .tray import DesktopTray
from .ui.window_state import WindowPlacement
from .remote.controller import RemoteController
from .selection.ipc import SelectionInbox
from .selection.context import SelectionContext
from .startup_manager import StartupManager


class ApplicationController(QObject):
    finished = Signal()

    def __init__(self, config: PetConfig, settings: SettingsManager | None = None,
                 api_client=None, parent=None, startup_manager=None) -> None:
        super().__init__(parent)
        self.settings = settings if settings is not None else SettingsManager()
        self.startup_manager = startup_manager if startup_manager is not None else StartupManager(
            profile_dir=getattr(self.settings, "profile_dir", None))
        self._startup_config = config
        self.pet = PetWindow(config)
        self.pet_controller = PetController(self.pet, self.settings, parent=self)
        self.pet._placement = WindowPlacement(self.pet, self.settings.config_path, "pet", remember_size=False,
                                              fit_to_screen=self.pet._fit_to_screen,
                                              placement_bounds=lambda: self.pet.character_placement_bounds)
        memory_dir = Path(self.settings.config_path).parent / "memory"
        self.memory_service = LazyMemoryService(lambda: MemoryService(self.settings, memory_dir))
        self.memory = MemoryController(self.memory_service, parent=self)
        self.chat = ChatController(self.settings, api_client=api_client, parent=self,
                                   memory_service=self.memory_service)
        self.chat.busy_changed.connect(self.pet_controller.set_conversation_busy)
        self.chat.work_active_changed.connect(self.pet_controller.set_task_working)
        self.chat.emotion_requested.connect(self._set_chat_expression)
        self.chat.reply_received.connect(self._show_chat_reply)
        self.chat.conversation_invalidated.connect(self._dismiss_invalidated_speech)
        self.chat.memory_status_changed.connect(self.memory.handle_chat_memory_status)
        self.chat.memory_saved.connect(self.memory.notify_memories_saved)
        self.perception = PerceptionController(self.settings, self.pet_controller, self.chat, parent=self)
        self.chat.perception_controller = self.perception
        self.perception.settings_requested.connect(self.open_perception_settings)
        self.camera = CameraController(self.settings, self.pet_controller, self.chat, parent=self)
        self.camera.agent = self.perception.agent
        self.camera.other_visual_controller = self.perception
        self.perception.other_visual_controller = self.camera
        self.chat.camera_controller = self.camera
        self.camera.settings_requested.connect(self.open_camera_settings)
        self.debug_panel: DebugPanel | None = None
        self.chat_window: ChatWindow | None = None
        self.memory_panel = None
        self._image_storage_dialog = None
        self.xiangqi = None
        self.xiangqi_window = None
        self.xiangqi_commentary = None
        self.gomoku = None
        self.gomoku_window = None
        self.gomoku_commentary = None
        self._shutting_down = False
        self.shutdown_errors = []
        self._pending_proposal_action = None
        self.perception.presentation_changed.connect(self._presentation_changed)
        self.perception.paused_changed.connect(self._pause_proposals)
        self.perception.service_changed.connect(self._cancel_pending_proposal)
        self.perception.settings_changed.connect(self._cancel_pending_proposal)
        self.pet.debug_requested.connect(self.open_settings)
        self.pet.chat_requested.connect(self.open_chat_window)
        self.pet.xiangqi_requested.connect(self.open_xiangqi_window)
        self.pet.gomoku_requested.connect(self.open_gomoku_window)
        self.pet.closed.connect(self.shutdown)
        self.pet.bubble.conversation_requested.connect(self.open_linked_conversation)
        if hasattr(self.pet.bubble, "proposal_action_requested"):
            self.pet.bubble.proposal_action_requested.connect(self.handle_proactive_proposal)
        if hasattr(self.pet.bubble, "feedback_observed"):
            self.pet.bubble.feedback_observed.connect(self._handle_bubble_feedback)
        self.pet.click_handler = self._pet_clicked
        self.tray = DesktopTray(self, config.image_path, self)
        self.pet.context_menu = self.tray.menu
        self.remote = RemoteController(self, parent=self)
        self._selection_dialogs = {}
        self.selection_inbox = None
        if getattr(self.settings, "config_path", ""):
            self.selection_inbox = SelectionInbox(self.settings.config_path, self.open_selection_question, self)
            self.selection_inbox.start()

    def open_selection_question(self, context, request_id):
        if self._shutting_down:
            return False
        if request_id in self._selection_dialogs:
            self._selection_dialogs[request_id].show()
            return True
        if len(self._selection_dialogs) >= 3:
            return False
        from .ui.selection_ask_dialog import SelectionAskDialog
        context = SelectionContext.from_payload(context)
        dialog = SelectionAskDialog(context, parent=self.pet, icon_path=self.pet.config.image_path)
        self._selection_dialogs[request_id] = dialog
        dialog.ask_requested.connect(lambda question, source, dialog=dialog:
                                     self._send_selection_question(dialog, question, source))
        dialog.chat_requested.connect(self.open_chat_window)
        def released(_result):
            self._selection_dialogs.pop(request_id, None)
            dialog.deleteLater()
        dialog.finished.connect(released)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        dialog.input.setFocus()
        return True

    def _send_selection_question(self, dialog, question, context):
        if self._shutting_down:
            dialog.show_error("桌宠正在退出，请重新启动后再提问。")
            return
        if self.chat.busy or self.chat.history_loading:
            dialog.show_error("聊天正在处理其他请求，问题与选区已保留，请稍后重试。")
            return
        dialog.set_busy(True)
        conversation_id = self.chat.current_conversation_id
        if not self.chat.send(question, conversation_id=conversation_id, selection_context=context):
            dialog.show_error(self.chat.error or "提问未能提交，问题与选区已保留，请稍后再试。")
            return
        self.open_chat_window()
        dialog.accept()

    def _set_chat_expression(self, emotion: str) -> None:
        if not self._shutting_down:
            # Chat progress and emotions must not speak the expression demo's
            # fixed phrases in place of the actual assistant response.
            self.pet_controller.apply_context_expression(emotion, source="chat")

    def _show_chat_reply(self, text: str, emotion: str, conversation_link) -> None:
        if not self._shutting_down and not self.perception.presenting:
            self.pet_controller.respond(text, emotion, conversation_link=conversation_link)

    def _cancel_pending_proposal(self):
        self._pending_proposal_action = None

    def _pause_proposals(self, paused):
        if paused:
            self._cancel_pending_proposal()

    def _presentation_changed(self, presenting):
        if presenting:
            self.pet.bubble.dismiss()

    def _dismiss_invalidated_speech(self, conversation_id: str) -> None:
        link = self.pet.bubble._conversation_link
        if link and link.get("conversation_id") == conversation_id:
            self.pet.bubble.dismiss()

    def _pet_clicked(self, expression):
        self.pet_controller.set_expression(expression)
        self.open_chat_window()

    def open_debug_panel(self) -> None:
        if self._shutting_down:
            return
        if self.debug_panel is None:
            self.debug_panel = DebugPanel(
                self.pet_controller, self.settings, self.chat,
                perception_controller=self.perception, memory_controller=self.memory,
                memory_opener=self.open_memory_window, settings_opener=self.open_api_settings,
                camera_controller=self.camera, open_settings_page=self.open_settings,
            )
            self.debug_panel._placement = WindowPlacement(self.debug_panel, self.settings.config_path, "debug")
        self.debug_panel.present()

    def _ensure_chat_window(self):
        if self.chat_window is None:
            self.chat_window = ChatWindow(self.chat, memory_controller=self.memory,
                                          memory_opener=self.open_memory_window, settings_opener=self.open_api_settings,
                                          settings_factory=self._make_settings_page)
            self.chat_window._placement = WindowPlacement(self.chat_window, self.settings.config_path, "chat")
            self.chat_window.chat_panel.xiangqi_opener = self.open_xiangqi_window
            self.chat_window.chat_panel.tools_menu.addAction("和鲸鱼娘下象棋", self.open_xiangqi_window)
            self.chat_window.chat_panel.gomoku_opener = self.open_gomoku_window
            self.chat_window.chat_panel.tools_menu.addAction("和鲸鱼娘下五子棋", self.open_gomoku_window)
        return self.chat_window

    def _make_settings_page(self, parent):
        from .ui.settings_page import SettingsPage
        return SettingsPage(self.pet_controller, self.settings, self.chat, parent,
                            perception_controller=self.perception, camera_controller=self.camera,
                            remote_controller=self.remote, memory_controller=self.memory,
                            startup_manager=self.startup_manager,
                            image_storage_opener=self.open_image_storage)

    def open_image_storage(self, parent=None):
        if self._shutting_down:
            return
        from shiboken6 import isValid
        from .ui.image_storage_dialog import ImageStorageDialog
        dialog = self._image_storage_dialog
        if dialog is None or not isValid(dialog):
            dialog = ImageStorageDialog(self.chat.image_storage_manager, parent or self.chat_window)
            self._image_storage_dialog = dialog

            def released(_result):
                if self._image_storage_dialog is dialog:
                    self._image_storage_dialog = None
            dialog.finished.connect(released)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def open_chat_window(self) -> None:
        if self._shutting_down:
            return
        self._ensure_chat_window().show_chat()
        self.chat_window.present()

    def open_xiangqi_window(self) -> None:
        if self._shutting_down:
            return
        if self.xiangqi is None:
            from .games.xiangqi_controller import XiangqiController
            from .games.xiangqi_commentary import XiangqiCommentary
            from .ui.xiangqi_panel import XiangqiWindow
            self.xiangqi = XiangqiController(self.settings, parent=self)
            self.xiangqi_commentary = XiangqiCommentary(self.settings, self.xiangqi, parent=self)
            self.xiangqi.move_selector_factory = self.xiangqi_commentary.move_selector
            self.xiangqi.speech.connect(self._show_game_reply)
            self.xiangqi_window = XiangqiWindow(self.xiangqi, icon_path=self.pet.config.image_path)
            self.xiangqi_window._placement = WindowPlacement(
                self.xiangqi_window, self.settings.config_path, "xiangqi")
            self.xiangqi.start()
        self.xiangqi_window.present()

    def open_gomoku_window(self) -> None:
        if self._shutting_down:
            return
        if self.gomoku is None:
            from .games.gomoku_controller import GomokuController
            from .games.gomoku_commentary import GomokuCommentary
            from .ui.gomoku_panel import GomokuWindow
            self.gomoku = GomokuController(self.settings, parent=self)
            self.gomoku_commentary = GomokuCommentary(self.settings, self.gomoku, parent=self)
            self.gomoku.move_selector_factory = self.gomoku_commentary.move_selector
            self.gomoku.speech.connect(self._show_game_reply)
            self.gomoku_window = GomokuWindow(self.gomoku, icon_path=self.pet.config.image_path)
            self.gomoku_window._placement = WindowPlacement(
                self.gomoku_window, self.settings.config_path, "gomoku")
            self.gomoku.start()
        self.gomoku_window.present()

    def _show_game_reply(self, text, emotion):
        if (self._shutting_down or self.perception.presenting or not self.pet.isVisible() or self.chat.busy
                or not isinstance(text, str) or not text.strip()):
            return
        self.pet_controller.apply_context_expression(emotion, source="game")
        self.pet.bubble.say(text, max(6000, min(18000, 1800 + len(text) * 140)))

    def open_settings(self, section="general"):
        if self._shutting_down:
            return
        window = self._ensure_chat_window()
        window.show_settings(section if isinstance(section, str) else "general")
        window.present()

    def open_api_settings(self):
        self.open_settings("api")

    def open_perception_settings(self):
        self.open_settings("perception")

    def open_camera_settings(self):
        self.open_settings("camera")

    def open_remote_settings(self):
        self.open_settings("remote")

    def open_linked_conversation(self, conversation_id, message_id):
        if self._shutting_down:
            return
        self.open_chat_window()
        self.chat.open_conversation(conversation_id, focus_message_id=message_id)

    def handle_proactive_proposal(self, conversation_id: str, message_id: str, choice: str) -> None:
        if self._shutting_down or choice not in {"agent", "explain", "dismiss", "snooze_app", "less_often"}:
            return
        self._pending_proposal_action = None
        if choice == "agent":
            self._handle_bubble_feedback(conversation_id, message_id, "bubble_click")
            self.open_linked_conversation(conversation_id, message_id)
            return
        if choice in {"dismiss", "snooze_app", "less_often"}:
            self.chat.respond_to_proactive_proposal(conversation_id, message_id, choice)
            return
        self.open_chat_window()
        if conversation_id == self.chat.current_conversation_id and not self.chat.history_loading:
            self.chat.respond_to_proactive_proposal(conversation_id, message_id, choice)
            return
        # The busy flag also clears on failed reads and abandoned navigation.
        # Bind the choice to this successful load only, never a future reopen.
        action = self._pending_proposal_action = object()

        def loaded():
            if self._shutting_down or self._pending_proposal_action is not action:
                return
            self._pending_proposal_action = None
            self.chat.respond_to_proactive_proposal(conversation_id, message_id, choice)

        if not self.chat.open_conversation(conversation_id, focus_message_id=message_id, on_loaded=loaded):
            self._pending_proposal_action = None

    def _handle_bubble_feedback(self, conversation_id: str, message_id: str, outcome: str) -> None:
        if self._shutting_down:
            return
        link = getattr(self.pet.bubble, "_conversation_link", None) or {}
        source = self.camera if link.get("source_kind") == "camera" else self.perception
        recorder = getattr(source, "record_user_feedback", None)
        if callable(recorder):
            recorder(message_id, outcome, conversation_id=conversation_id)

    def open_memory_window(self):
        if self._shutting_down:
            return
        self.open_settings("memory")
        self.memory_panel = self.chat_window.settings_page.memory_panel

    def open_memory_conversation(self, conversation_id):
        if not conversation_id or self._shutting_down:
            return
        self.open_chat_window()
        self.chat.open_conversation(conversation_id)

    def toggle_pet_visibility(self):
        # Hiding is offered only by an existing tray, so the pet remains reachable.
        if self._shutting_down or not self.tray.available:
            return
        self.pet.setVisible(not self.pet.isVisible())
        self.tray.refresh()

    def show_pet(self) -> None:
        """An explicit launch restores the pet even after a silent start/hide."""
        if self._shutting_down:
            return
        self.pet._placement.fit()
        self.pet.show()
        self.pet.raise_()
        self.tray.refresh()

    def show(self) -> None:
        silent = self._startup_config.silent_start
        if silent is None:
            loader = getattr(self.settings, "load_silent_start", None)
            # Opening the application explicitly must always reveal the pet.
            # Saved tray-only startup applies to automatic login launches.
            silent = bool(self._startup_config.autostart and callable(loader) and loader())
        if silent and not self._startup_config.show_debug_panel and self.tray.available:
            self.pet.hide()
        else:
            # A missing system tray must never create an unreachable process.
            self.pet.show()
        self.tray.refresh()

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._pending_proposal_action = None
        def safely(label, operation):
            try:
                operation()
            except Exception:
                # Provider/credential exceptions may echo sensitive material.
                # Keep only a static component label for diagnostics.
                self.shutdown_errors.append(label)
        try:
            if self.xiangqi_commentary is not None:
                safely("xiangqi_commentary", self.xiangqi_commentary.shutdown)
            if self.xiangqi is not None:
                safely("xiangqi", self.xiangqi.shutdown)
            if self.gomoku_commentary is not None:
                safely("gomoku_commentary", self.gomoku_commentary.shutdown)
            if self.gomoku is not None:
                safely("gomoku", self.gomoku.shutdown)
            if self.selection_inbox is not None:
                safely("selection", self.selection_inbox.shutdown)
            for dialog in list(self._selection_dialogs.values()):
                safely("selection_dialog", dialog.close)
            if self._image_storage_dialog is not None:
                safely("image_storage_dialog", self._image_storage_dialog.close)
            for label, component in (("remote", self.remote), ("tray", self.tray), ("perception", self.perception),
                                     ("camera", self.camera),
                                     ("chat", self.chat), ("memory", self.memory)):
                safely(label, component.shutdown)
            for panel in (self.debug_panel, self.chat_window, self.memory_panel, self.xiangqi_window, self.gomoku_window):
                if panel is not None:
                    safely("panel", panel.hide)
            safely("pet", self.pet.close)
        finally:
            # One failed optional service must not leave an invisible process
            # holding the single-instance lock forever.
            self.finished.emit()
