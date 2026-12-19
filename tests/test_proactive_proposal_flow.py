"""End-to-end regressions for proactive proposals (`propose`) across store, Qt, and WebEngine.

All network traffic stays on localhost MockApiServer, and all SQLite/INI/credentials
live in temporary directories and memory backends.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from PySide6.QtCore import QEvent, QSettings, QThreadPool, Qt
from PySide6.QtGui import QColor, QImage, QPalette
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication

from desktop_pet.agents import AgentResult, AgentService
from desktop_pet.application_controller import ApplicationController
from desktop_pet.chat_controller import ChatController
from desktop_pet.config import PetConfig
from desktop_pet.conversations import ConversationStore, StoreError
from desktop_pet.perception.camera_controller import CameraController
from desktop_pet.perception.controller import PerceptionController
from desktop_pet.perception.screen_observer import ForegroundInfo, ScreenObserver
from desktop_pet.perception.settings import CameraSettings, PerceptionSettings
from desktop_pet.pet_controller import PetController
from desktop_pet.pet_window import PetWindow
from desktop_pet.settings_manager import ApiSettings
from desktop_pet.ui.theme import ThemeManager, theme_manager
from tests.mock_api import MockApiServer
from tests.test_application import (
    LOCAL_TEST_KEY, MemoryCredentialBackend, isolated_settings, spin_until,
)
from tests.test_assistant_ui import click_dom, eval_js, make_panel, wait_js, wait_until
from tests.test_camera_controller import SyntheticCameraObserver


def _sample_image(color: str = "#1f3246") -> QImage:
    image = QImage(320, 180, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    return image


def _proposal_payload(**overrides) -> dict:
    payload = {
        "intent": "diagnose_error",
        "title": "排查并修复 Python 依赖缺失",
        "draft_prompt": "检查报错的 Python 模块并核对依赖配置，给出最小修复方案。",
        "risk_hint": "仅在确认后读取项目配置并执行环境检查命令",
        "status": "pending",
    }
    payload.update(overrides)
    return payload


def _context_response(*, kind: str = "error", proposal: dict | None = None,
                      reply: str = "看到终端出现缺失模块报错了，要我帮你排查吗？",
                      key: str = "missing-mod") -> str:
    body = {
        "kind": kind,
        "summary": "终端出现 ModuleNotFoundError",
        "reply": reply,
        "emotion": "thinking" if kind == "error" else "curious",
        "importance": 0.88,
        "confidence": 0.94,
        "event_key": key,
        "express": True,
        "suggested_action": proposal,
    }
    return json.dumps(body, ensure_ascii=False)


class _StubAgentService:
    def __init__(self, reply_text: str = "已核对环境配置，定位到缺失的第三方依赖包。"):
        self.calls = []
        self.reply_text = reply_text
        self.closed = False

    def execute(self, settings, key, request, context, cancellation_event=None, progress_callback=None):
        self.calls.append({
            "settings": settings,
            "key": key,
            "request": request,
            "context": context,
        })
        if callable(progress_callback):
            progress_callback("thinking")
        return AgentResult(self.reply_text, "happy")

    def cancel_request(self, event):
        event.set()

    def shutdown(self):
        self.closed = True


class _FixedClock:
    def __init__(self, initial: float = 2000.0):
        self.value = float(initial)

    def __call__(self) -> float:
        return self.value


class ProactiveProposalBackendIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="aura-proposal-backend-")
        self.dir = Path(self.temp.name)
        self.vault = MemoryCredentialBackend()
        self.settings = isolated_settings(self.dir / "settings.ini", self.vault)
        self.store = ConversationStore(self.dir / "isolated.sqlite3")

    def tearDown(self):
        spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.temp.cleanup()

    def test_store_proposal_status_transition_is_atomic_and_idempotent(self):
        cid = str(uuid4())
        mid = str(uuid4())
        proposal = _proposal_payload()
        self.store.append_screen_comment(
            cid,
            "检测到依赖报错。",
            event_id=str(uuid4()),
            app_name="pwsh.exe",
            context_summary="终端依赖缺失",
            event_type="error",
            message_id=mid,
            metadata={"emotion": "thinking", "proposal": proposal},
            source_kind="screen",
        )
        with self.assertRaises(StoreError):
            self.store.update_screen_event_proposal_status(cid, mid, "unknown_state")

        linked_id = str(uuid4())
        updated = self.store.update_screen_event_proposal_status(
            cid, mid, "accepted_agent",
            resolved_at="2026-11-21T10:00:00.000000+00:00",
            linked_user_message_id=linked_id,
        )
        self.assertIsNotNone(updated)
        saved_prop = updated["metadata"]["proposal"]
        self.assertEqual(saved_prop["status"], "accepted_agent")
        self.assertEqual(saved_prop["resolved_at"], "2026-11-21T10:00:00.000000+00:00")
        self.assertEqual(saved_prop["linked_user_message_id"], linked_id)

        # Second transition attempt on an already-resolved proposal returns None.
        second = self.store.update_screen_event_proposal_status(cid, mid, "dismissed")
        self.assertIsNone(second)
        loaded = self.store.load_messages(cid)
        self.assertEqual(loaded[0]["screen_event"]["metadata"]["proposal"]["status"], "accepted_agent")

    def test_perception_auto_propose_and_manual_proposal_persist_and_drive_bubble(self):
        with MockApiServer() as server:
            self.settings.save_api_settings(ApiSettings(server.base_url, "vision-model", 5))
            self.settings.save_api_key(LOCAL_TEST_KEY)
            self.settings.save_perception_settings(PerceptionSettings(enabled=True, allow_remote=True))

            pet = PetWindow(PetConfig())
            character = PetController(pet, self.settings, animation_directory=self.dir / "empty-anim")
            chat = ChatController(self.settings, store=self.store, metadata_client_factory=lambda: None)
            info = ForegroundInfo(111, 222, "pwsh.exe", "PowerShell - demo.py", 0, True)
            img = _sample_image("#1e293b")
            observer = ScreenObserver(metadata_provider=lambda: info, capture=lambda _i: QImage(img))
            clock = _FixedClock()
            controller = PerceptionController(self.settings, character, chat, observer=observer, clock=clock)
            pet.show()
            self.app.processEvents()
            try:
                server.enqueue(_context_response(kind="error", proposal=_proposal_payload()))
                controller.poll()
                spin_until(lambda: not controller.busy)
                spin_until(lambda: pet.bubble.isVisible() and pet.bubble._proposal is not None)

                self.assertEqual(controller.history[-1]["动作"], "propose")
                self.assertEqual(controller.history[-1]["原因"], "proactive_proposal")
                self.assertEqual(controller.history[-1]["建议动作"], "排查并修复 Python 依赖缺失")

                saved = self.store.load_messages(chat.current_conversation_id)
                self.assertEqual(len(saved), 1)
                saved_prop = saved[0]["screen_event"]["metadata"]["proposal"]
                self.assertEqual(saved_prop["intent"], "diagnose_error")
                self.assertEqual(saved_prop["status"], "pending")

                # Click "交给 Agent 执行" right on the desktop SpeechBubble.
                spy = QSignalSpy(pet.bubble.proposal_action_requested)
                btn_pos = pet.bubble.proposal_button_rect("agent").center().toPoint()
                QTest.mouseClick(pet.bubble, Qt.MouseButton.LeftButton, pos=btn_pos)
                self.assertEqual(spy.count(), 1)
                self.assertEqual(spy.at(0), [chat.current_conversation_id, saved[0]["id"], "agent"])

                # Manual "评论当前画面" also promotes valid work/error action to manual_proposal.
                clock.value += 400.0
                img2 = _sample_image("#264653")
                observer._capture = lambda _i: QImage(img2)
                controller.observe_now()
                spin_until(lambda: controller.comment_available)
                work_prop = _proposal_payload(
                    intent="organize_files",
                    title="整理项目目录文件",
                    draft_prompt="整理当前目录下的临时输出文件。",
                )
                server.enqueue(_context_response(
                    kind="work",
                    proposal=work_prop,
                    reply="当前目录文件有点杂乱，需要我帮你整理归类吗？",
                    key="tidy-files",
                ))
                self.assertTrue(controller.comment_current_preview())
                spin_until(lambda: not controller.busy)
                spin_until(lambda: pet.bubble.isVisible() and pet.bubble._proposal is not None)
                self.assertEqual(controller.history[-1]["动作"], "propose")
                self.assertEqual(controller.history[-1]["原因"], "manual_proposal")
                self.assertTrue(pet.bubble.isVisible())
                self.assertEqual(pet.bubble._proposal["title"], "整理项目目录文件")
            finally:
                controller.shutdown()
                chat.shutdown()
                pet.close()
                spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
                for obj in (controller, chat, character, pet):
                    obj.deleteLater()

    def test_camera_never_emits_or_saves_proposal(self):
        with MockApiServer() as server:
            self.settings.save_api_settings(ApiSettings(server.base_url, "vision-model", 5))
            self.settings.save_api_key(LOCAL_TEST_KEY)
            self.settings.save_camera_settings(CameraSettings(enabled=True, allow_remote=True))

            pet = PetWindow(PetConfig())
            character = PetController(pet, self.settings, animation_directory=self.dir / "empty-anim")
            chat = ChatController(self.settings, store=self.store, metadata_client_factory=lambda: None)
            cam_obs = SyntheticCameraObserver()
            controller = CameraController(self.settings, character, chat, observer=cam_obs, clock=_FixedClock())
            cam_obs.start()
            cam_obs.produce()
            pet.show()
            self.app.processEvents()
            try:
                server.enqueue(_context_response(
                    kind="work",
                    proposal=_proposal_payload(),
                    reply="桌面上看起来放着笔记本和咖啡杯。",
                    key="desk-view",
                ))
                controller.poll()
                spin_until(lambda: not controller.busy)
                spin_until(lambda: pet.bubble.isVisible())
                self.assertEqual(controller.history[-1]["动作"], "speak")
                self.assertIsNone(pet.bubble._proposal)
                saved = self.store.load_messages(chat.current_conversation_id)
                self.assertNotIn("proposal", saved[0]["screen_event"]["metadata"])
            finally:
                controller.shutdown()
                chat.shutdown()
                pet.close()
                spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
                for obj in (controller, chat, character, pet):
                    obj.deleteLater()

    def test_chat_controller_respond_to_proactive_proposal_paths(self):
        with MockApiServer() as server:
            self.settings.save_api_settings(ApiSettings(server.base_url, "chat-model", 5))
            self.settings.save_api_key(LOCAL_TEST_KEY)
            agent = _StubAgentService()
            chat = ChatController(self.settings, store=self.store, agent_service=agent, metadata_client_factory=lambda: None)
            try:
                cid = chat.current_conversation_id

                def add_proposal(key_suffix: str) -> str:
                    ref = chat.record_screen_comment(
                        cid, f"检测到情境 {key_suffix}",
                        event_id=str(uuid4()), app_name="vscode.exe",
                        context_summary="终端模块缺失报错", event_type="error",
                        proposal=_proposal_payload(title=f"提案 {key_suffix}"),
                    )
                    spin_until(lambda: chat._pending_screen_count.get(cid, 0) == 0)
                    spin_until(lambda: not chat._runner._tasks)
                    return ref["message_id"]

                # 1. Dismiss
                mid_dismiss = add_proposal("dismiss")
                res_dismiss = chat.respond_to_proactive_proposal(cid, mid_dismiss, "dismiss")
                self.assertEqual(res_dismiss, {"ok": True, "status": "dismissed"})
                spin_until(lambda: not chat._runner._tasks)
                self.assertEqual(server.requests, [])
                # Duplicate dismiss is rejected.
                dup = chat.respond_to_proactive_proposal(cid, mid_dismiss, "dismiss")
                self.assertFalse(dup["ok"])
                loaded = {m["id"]: m for m in self.store.load_messages(cid)}
                self.assertEqual(loaded[mid_dismiss]["screen_event"]["metadata"]["proposal"]["status"], "dismissed")

                # 2. Explain
                mid_explain = add_proposal("explain")
                server.enqueue(json.dumps({"reply": "这是因为当前虚拟环境缺少该依赖包，可用 pip 安装。", "emotion": "calm"},
                                          ensure_ascii=False))
                res_explain = chat.respond_to_proactive_proposal(cid, mid_explain, "explain")
                self.assertEqual(res_explain, {"ok": True, "status": "accepted_explain"})
                spin_until(lambda: not chat.busy and not chat._runner._tasks)
                self.assertFalse(chat.agent_mode)
                self.assertEqual(agent.calls, [])
                self.assertEqual(len(server.requests), 1)
                loaded = {m["id"]: m for m in self.store.load_messages(cid)}
                prop_exp = loaded[mid_explain]["screen_event"]["metadata"]["proposal"]
                self.assertEqual(prop_exp["status"], "accepted_explain")
                self.assertIn(prop_exp["linked_user_message_id"], loaded)
                self.assertIn("仅做说明分析", loaded[prop_exp["linked_user_message_id"]]["content"])

                # 3. Agent unavailable stays pending
                mid_agent = add_proposal("agent")
                with patch.object(AgentService, "readiness", return_value={
                    "available": False, "reason_code": "disabled", "reason": "电脑 Agent 尚未开启。",
                }):
                    res_unavail = chat.respond_to_proactive_proposal(cid, mid_agent, "agent")
                self.assertEqual(res_unavail, {
                    "ok": False, "error": "电脑 Agent 尚未开启。", "errorCode": "agent_unavailable",
                })
                self.assertEqual(agent.calls, [])
                loaded = {m["id"]: m for m in self.store.load_messages(cid)}
                self.assertEqual(loaded[mid_agent]["screen_event"]["metadata"]["proposal"]["status"], "pending")

                # 4. Agent available -> executes and resolves
                with patch.object(AgentService, "readiness", return_value={
                    "available": True, "reason_code": "", "reason": "", "tools": ["bash"],
                }):
                    res_agent = chat.respond_to_proactive_proposal(cid, mid_agent, "agent")
                self.assertEqual(res_agent, {"ok": True, "status": "accepted_agent"})
                spin_until(lambda: not chat.busy and not chat._runner._tasks)
                self.assertFalse(chat.agent_mode)
                self.assertEqual(len(agent.calls), 1)
                self.assertIn("来自屏幕情境主动提案 · vscode.exe", agent.calls[0]["request"].task)
                loaded = {m["id"]: m for m in self.store.load_messages(cid)}
                prop_ag = loaded[mid_agent]["screen_event"]["metadata"]["proposal"]
                self.assertEqual(prop_ag["status"], "accepted_agent")
                self.assertIn(prop_ag["linked_user_message_id"], loaded)
            finally:
                chat.shutdown()
                spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
                chat.deleteLater()

    def test_application_controller_routes_bubble_clicks_and_conversation_switches(self):
        with MockApiServer() as server:
            self.settings.save_api_settings(ApiSettings(server.base_url, "chat-model", 5))
            self.settings.save_api_key(LOCAL_TEST_KEY)
            session = ApplicationController(PetConfig(), settings=self.settings)
            from tests.test_perception_integration import SyntheticScene
            session.perception.observer = SyntheticScene().observer()
            self.assertTrue(session.perception.update_settings(PerceptionSettings(enabled=True, allow_remote=True)))
            session.perception._timer.stop()
            session.pet_controller.asset_player.directory = self.dir / "empty-animations"
            session.show()
            self.app.processEvents()
            try:
                old_cid = session.chat.current_conversation_id
                ref_dismiss = session.chat.record_screen_comment(
                    old_cid, "提案一", event_id=str(uuid4()),
                    app_name="app.exe", context_summary="工作流可优化",
                    event_type="work", proposal=_proposal_payload(title="提案 dismiss"),
                )
                ref_explain = session.chat.record_screen_comment(
                    old_cid, "提案二", event_id=str(uuid4()),
                    app_name="pwsh.exe", context_summary="终端依赖缺失",
                    event_type="error", proposal=_proposal_payload(title="提案 explain"),
                )
                spin_until(lambda: session.chat._pending_screen_count.get(old_cid, 0) == 0)
                spin_until(lambda: not session.chat._runner._tasks)

                # Switch away to a brand new conversation before handling bubble actions.
                session.chat.new_conversation()
                self.assertNotEqual(session.chat.current_conversation_id, old_cid)

                # Dismiss does not open the chat window.
                session.handle_proactive_proposal(old_cid, ref_dismiss["message_id"], "dismiss")
                spin_until(lambda: not session.chat._runner._tasks)
                self.assertIsNone(session.chat_window)
                old_msgs = {m["id"]: m for m in session.chat.store.load_messages(old_cid)}
                self.assertEqual(old_msgs[ref_dismiss["message_id"]]["screen_event"]["metadata"]["proposal"]["status"], "dismissed")

                # Explain opens chat window, switches back to old_cid, and dispatches after history loads.
                reply = "解释完毕：缺少模块。"
                server.enqueue(json.dumps({"reply": reply, "emotion": "calm"}, ensure_ascii=False))
                focus = QSignalSpy(session.chat.message_focus_requested)
                session.handle_proactive_proposal(old_cid, ref_explain["message_id"], "explain")
                self.assertEqual(session.chat.current_conversation_id, old_cid)
                # A cold WebEngine window can delay delivery of the queued Qt signal
                # even when the SQLite worker has already finished.
                spin_until(lambda: not session.chat.history_loading and focus.count() > 0, timeout=12)
                self.assertEqual(focus.count(), 1)
                self.assertEqual(focus.at(0), [ref_explain["message_id"]])
                spin_until(lambda: not session.chat.busy and not session.chat._runner._tasks and bool(server.requests))
                self.assertIsNotNone(session.chat_window)
                self.assertTrue(session.chat_window.isVisible())
                self.assertEqual(session.chat.current_conversation_id, old_cid)
                self.assertEqual(len(server.requests), 1)
                old_msgs = {m["id"]: m for m in session.chat.store.load_messages(old_cid)}
                self.assertEqual(sum(m["content"] == reply for m in old_msgs.values()), 1)
                self.assertEqual(old_msgs[ref_explain["message_id"]]["screen_event"]["metadata"]["proposal"]["status"], "accepted_explain")
            finally:
                session.shutdown()
                spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
                for window in (session.pet, session.debug_panel, session.chat_window):
                    if window is not None:
                        window.deleteLater()
                session.deleteLater()


class ProactiveProposalWebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.previous_theme_manager = theme_manager()
        if self.previous_theme_manager is not None:
            self.previous_theme_manager.dispose()
        self.saved_palette = QPalette(self.app.palette())
        self.temp = tempfile.TemporaryDirectory(prefix="aura-proposal-web-")
        self.dir = Path(self.temp.name)
        self.vault = MemoryCredentialBackend()
        self.settings = isolated_settings(self.dir / "settings.ini", self.vault)
        self.server = MockApiServer()
        self.server.__enter__()
        self.settings.save_api_settings(ApiSettings(self.server.base_url, "chat-model", 5))
        self.settings.save_api_key(LOCAL_TEST_KEY)
        self.theme = ThemeManager(self.settings)
        self.store = ConversationStore(self.dir / "isolated.sqlite3")
        self.agent = _StubAgentService()
        self.chat = ChatController(
            self.settings, store=self.store, agent_service=self.agent, metadata_client_factory=lambda: None,
        )
        self.opened_settings_pages = []
        self.panel = None

    def tearDown(self):
        self.chat.shutdown()
        spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
        if self.panel is not None:
            self.panel.hide()
            self.panel.deleteLater()
        self.chat.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.theme.dispose()
        self.theme.deleteLater()
        self.app.setPalette(self.saved_palette)
        self.app.processEvents()
        self.server.__exit__(None, None, None)
        self.temp.cleanup()

    def _add_screen_event(self, content: str, *, proposal: dict | None = None,
                          source_kind: str = "screen", event_type: str = "error") -> str:
        cid = self.chat.current_conversation_id
        ref = self.chat.record_screen_comment(
            cid, content, event_id=str(uuid4()), app_name="pwsh.exe",
            context_summary="终端依赖缺失报错", event_type=event_type,
            source_kind=source_kind, proposal=proposal,
        )
        spin_until(lambda: self.chat._pending_screen_count.get(cid, 0) == 0)
        spin_until(lambda: not self.chat._runner._tasks)
        return ref["message_id"]

    def test_web_proposal_card_render_themes_actions_and_camera_exclusion(self):
        cid = self.chat.current_conversation_id
        mid_dismiss = self._add_screen_event(
            "看到构建输出有冗余日志，需要清理吗？",
            proposal=_proposal_payload(intent="organize_files", title="整理构建产物目录",
                                       risk_hint="仅移动测试目录中的临时产物"),
            event_type="work",
        )
        mid_explain = self._add_screen_event(
            "终端报错 ModuleNotFoundError，先看看原因还是让 Agent 修？",
            proposal=_proposal_payload(title="排查依赖缺失报错"),
            event_type="error",
        )
        mid_agent = self._add_screen_event(
            "依赖配置需要核对，我可以帮你定位。",
            proposal=_proposal_payload(intent="fix_issue", title="定位并核对依赖配置"),
            event_type="error",
        )
        mid_camera = self._add_screen_event(
            "桌面放着杯子。",
            proposal=_proposal_payload(title="不应出现的摄像头提案"),
            source_kind="camera",
            event_type="work",
        )

        self.panel = make_panel(
            self.chat,
            settings_page_opener=lambda page: self.opened_settings_pages.append(page),
        )

        wait_js(self.panel, "document.querySelectorAll('[data-testid=proactive-proposal-card]').length === 3")

        # 1. Camera message never renders a proposal card, and .markdown stays isolated from card chrome.
        self.assertEqual(eval_js(
            self.panel,
            f"document.querySelectorAll('[data-message-id={json.dumps(mid_camera)}] [data-testid=proactive-proposal-card]').length",
        ), 0)
        self.assertEqual(eval_js(
            self.panel,
            f"document.querySelector('[data-message-id={json.dumps(mid_explain)}] .markdown').textContent",
        ), "终端报错 ModuleNotFoundError，先看看原因还是让 Agent 修？")

        # 2. Expand draft_prompt disclosure & toggle dark/light theme.
        click_dom(self.panel, f"[data-message-id={json.dumps(mid_explain)}] .proposal-draft-disclosure > summary")
        wait_js(self.panel, f"document.querySelector('[data-message-id={json.dumps(mid_explain)}] .proposal-draft-disclosure').open === true")
        self.theme.set_theme("dark", persist=False)
        wait_js(self.panel, "document.documentElement.dataset.theme === 'dark'")
        self.theme.set_theme("light", persist=False)
        wait_js(self.panel, "document.documentElement.dataset.theme === 'light'")

        # 3. Dismiss action resolves without API request.
        click_dom(self.panel, f"[data-message-id={json.dumps(mid_dismiss)}] [data-testid=proposal-action-dismiss]")
        wait_js(self.panel, (
            f"document.querySelector('[data-message-id={json.dumps(mid_dismiss)}] "
            "[data-testid=proactive-proposal-card]')?.dataset.proposalStatus === 'dismissed'"
        ))
        self.assertEqual(self.server.requests, [])

        # 4. Explain action triggers non-agent reply and marks accepted_explain.
        self.server.enqueue(json.dumps({"reply": "原因 explanation：当前虚拟环境未安装该包。", "emotion": "calm"},
                                       ensure_ascii=False))
        click_dom(self.panel, f"[data-message-id={json.dumps(mid_explain)}] [data-testid=proposal-action-explain]")
        wait_js(self.panel, (
            f"document.querySelector('[data-message-id={json.dumps(mid_explain)}] "
            "[data-testid=proactive-proposal-card]')?.dataset.proposalStatus === 'accepted_explain'"
        ))
        spin_until(lambda: not self.chat.busy and not self.chat._runner._tasks)
        wait_js(self.panel, "document.body.innerText.includes('当前虚拟环境未安装该包')")
        self.assertFalse(self.chat.agent_mode)
        self.assertEqual(self.agent.calls, [])

        # 5. Agent unavailable keeps card pending and offers "前往设置" button.
        with patch.object(AgentService, "readiness", return_value={
            "available": False, "reason_code": "disabled", "reason": "电脑 Agent 尚未开启。",
        }):
            click_dom(self.panel, f"[data-message-id={json.dumps(mid_agent)}] [data-testid=proposal-action-agent]")
            wait_js(self.panel, f"Boolean(document.querySelector('[data-message-id={json.dumps(mid_agent)}] [data-testid=proposal-error]'))")
        self.assertEqual(eval_js(
            self.panel,
            f"document.querySelector('[data-message-id={json.dumps(mid_agent)}] [data-testid=proactive-proposal-card]').dataset.proposalStatus",
        ), "pending")
        click_dom(self.panel, f"[data-message-id={json.dumps(mid_agent)}] [data-testid=proposal-open-agent-settings]")
        wait_until(lambda: self.opened_settings_pages == ["agent"])

        # 6. Agent available executes and resolves card to accepted_agent.
        with patch.object(AgentService, "readiness", return_value={
            "available": True, "reason_code": "", "reason": "", "tools": ["bash"],
        }):
            click_dom(self.panel, f"[data-message-id={json.dumps(mid_agent)}] [data-testid=proposal-action-agent]")
            wait_js(self.panel, (
                f"document.querySelector('[data-message-id={json.dumps(mid_agent)}] "
                "[data-testid=proactive-proposal-card]')?.dataset.proposalStatus === 'accepted_agent'"
            ))
        spin_until(lambda: not self.chat.busy and not self.chat._runner._tasks)
        wait_js(self.panel, "document.body.innerText.includes('已核对环境配置')")
        self.assertEqual(len(self.agent.calls), 1)
        stored = {m["id"]: m for m in self.store.load_messages(cid)}
        self.assertEqual(stored[mid_dismiss]["screen_event"]["metadata"]["proposal"]["status"], "dismissed")
        self.assertEqual(stored[mid_explain]["screen_event"]["metadata"]["proposal"]["status"], "accepted_explain")
        self.assertEqual(stored[mid_agent]["screen_event"]["metadata"]["proposal"]["status"], "accepted_agent")


if __name__ == "__main__":
    unittest.main()
