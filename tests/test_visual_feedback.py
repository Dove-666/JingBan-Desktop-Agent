"""Actual Qt bubble, chat bridge and SQLite feedback; only synthetic observations."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from PySide6.QtCore import QEvent, QThreadPool, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from desktop_pet.application_controller import ApplicationController
from desktop_pet.config import PetConfig
from desktop_pet.conversations import ConversationStore, StoreError
from desktop_pet.perception.adaptive_engine import update_preference
from desktop_pet.perception.camera_controller import CameraController
from desktop_pet.perception.settings import PerceptionSettings
from desktop_pet.settings_manager import ApiSettings
from tests.mock_api import MockApiServer
from tests.test_application import LOCAL_TEST_KEY, MemoryCredentialBackend, isolated_settings, spin_until
from tests.test_assistant_ui import bridge_action, click_dom, wait_js
from tests.test_camera_controller import SyntheticCameraObserver
from tests.test_perception_integration import AdjustableClock, SyntheticScene, event_json


class FeedbackArchiveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="aura-feedback-")
        self.addCleanup(folder.cleanup)
        self.db = ConversationStore(Path(folder.name) / "feedback.sqlite")
        self.cid = str(uuid4())

    def add_event(self, *, app="Code.exe", proposal=False, source="screen"):
        row = self.db.append_screen_comment(
            self.cid, "合成评论", event_id=str(uuid4()), app_name=app, source_kind=source,
            event_type="error", context_summary="合成结果",
            metadata={"proposal": {"status": "pending"}} if proposal else {})
        return row["id"]

    def test_B01_weak_inputs_do_not_even_create_a_weight(self):
        for signal in ("bubble_click", "natural_expire"):
            self.db.record_interaction_feedback("coding", "error", signal)
            self.assertEqual(self.db.list_interaction_preferences(), [])
            self.assertEqual(update_preference(None, "coding", "error", signal).trial_count, 0)

    def test_B03_atomic_explicit_feedback_race_reopen_and_reset(self):
        mid = self.add_event()
        def record(_):
            return ConversationStore(self.db.path).record_message_feedback(mid, "mute_similar", conversation_id=self.cid)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(record, range(8)))
        self.assertEqual(sum(row is not None for row in results), 1)
        self.assertEqual(self.db.get_interaction_preference("coding", "error")["trial_count"], 1)
        self.assertIsNone(record(0))
        self.db.reset_interaction_preferences()
        self.assertIsNone(record(0))
        self.assertEqual(self.db.list_interaction_preferences(), [])

    def test_B03_ordinary_callback_cannot_claim_a_proposal_or_unknown_origin(self):
        mid = self.add_event(proposal=True)
        for other in (mid, self.add_event(app=""), self.add_event(source="camera"), str(uuid4())):
            self.assertIsNone(self.db.record_message_feedback(other, "mute_similar", conversation_id=self.cid))
        self.assertIsNone(self.db.record_message_feedback(self.add_event(), "dismiss", conversation_id="wrong"))
        self.assertFalse(self.db.list_interaction_preferences())
        self.assertIsNotNone(self.db.update_screen_event_proposal_status(self.cid, mid, "accepted_explain"))
        self.assertIsNone(self.db.record_message_feedback(mid, "dismiss", conversation_id=self.cid))
        self.assertIsNone(self.db.update_screen_event_proposal_status(self.cid, mid, "dismissed"))
        self.assertEqual(self.db.get_interaction_preference("coding", "error")["trial_count"], 1)
        self.assertEqual(self.db.load_messages(self.cid)[0]["screen_event"]["metadata"]["proposal"]["status"],
                         "accepted_explain")

    def test_B06_rollback_leaves_feedback_available_and_deletion_cascades(self):
        mid = self.add_event()
        with patch.object(self.db, "_feedback_in_transaction", side_effect=sqlite3.OperationalError("fixture")):
            with self.assertRaises(StoreError):
                self.db.record_message_feedback(mid, "dismiss", conversation_id=self.cid)
        self.assertEqual(self.db.list_interaction_preferences(), [])
        self.assertIsNotNone(self.db.record_message_feedback(mid, "dismiss", conversation_id=self.cid))
        self.db.delete_conversation(self.cid)
        with closing(sqlite3.connect(self.db.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM visual_receipts").fetchone()[0], 0)


class BubbleFeedbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="aura-qt-feedback-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.backend = MemoryCredentialBackend()
        self.server = MockApiServer()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)
        settings = self.settings()
        settings.save_api_settings(ApiSettings(self.server.base_url, "fixture", 5))
        settings.save_api_key(LOCAL_TEST_KEY)
        settings.save_perception_settings(PerceptionSettings(enabled=True, allow_remote=True))
        self.sessions = []
        self.clock = AdjustableClock()
        self.scene = SyntheticScene()
        self.launch()

    def settings(self):
        return isolated_settings(self.root / "settings.ini", self.backend)

    def launch(self):
        self.camera = SyntheticCameraObserver()
        with patch("desktop_pet.application_controller.CameraController",
                   side_effect=lambda *a, **k: CameraController(*a, observer=self.camera, **k)):
            self.session = ApplicationController(PetConfig(), settings=self.settings())
        self.sessions.append(self.session)
        self.session.pet_controller.asset_player.directory = self.root / "empty-animations"
        self.ctrl = self.session.perception
        self.ctrl._timer.stop()
        self.ctrl.observer = self.scene.observer()
        self.ctrl._clock = self.session.camera._clock = self.clock
        self.db = self.session.chat.store
        self.session.show()
        self.app.processEvents()
        spin_until(lambda: not self.ctrl._store_tasks)

    def tearDown(self):
        for session in self.sessions:
            session.shutdown()
        spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
        for session in self.sessions:
            for obj in (session.chat_window, session.pet, session):
                if obj is not None:
                    obj.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def deliver(self, i=0):
        self.scene.change(color=("#347ec4", "#d89e2a", "#329875")[i], process_name="Code.exe", idle_seconds=5)
        self.server.enqueue(event_json(key=f"fixture-{i}", kind="error", importance=1))
        self.assertTrue(self.ctrl.poll())
        spin_until(lambda: not self.ctrl.busy)
        self.assertEqual(len(self.session.chat.messages), i + 1)
        return self.session.chat.messages[-1]["id"]

    def receipt(self, mid):
        with closing(sqlite3.connect(self.db.path)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute("SELECT * FROM visual_receipts WHERE message_id=?", (mid,)).fetchone()
            return dict(row) if row else {}

    def test_B01_three_real_expiries_preserve_nonzero_preference_across_restart(self):
        original = self.db.record_interaction_feedback("coding", "error", "accept_explain")
        self.ctrl.apply_persisted_preference(original)
        before = self.ctrl._preferences.copy()
        mids = []
        for i in range(3):
            mids.append(self.deliver(i))
            bubble = self.session.pet.bubble
            self.assertTrue(bubble.isVisible())
            bubble.hide_timer.start(1)
            spin_until(lambda: not bubble.isVisible())
            self.clock.advance(70)
        self.assertEqual(self.ctrl._preferences, before)
        self.assertEqual(self.db.list_interaction_preferences(), [original])
        for mid in mids:
            receipt = self.receipt(mid)
            self.assertTrue(receipt["displayed_at"])
            self.assertTrue(receipt["expired_at"])
            self.assertIsNone(receipt["opened_at"])
            self.assertIsNone(receipt["feedback_type"])
        self.assertEqual(len(self.server.requests), 3)
        self.session.shutdown()
        spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
        self.launch()
        self.assertEqual(self.ctrl._preferences, before)
        self.assertEqual(self.db.list_interaction_preferences(), [original])

    def test_B02_body_click_then_rendered_less_often_updates_once(self):
        mid = self.deliver()
        cid = self.session.chat.current_conversation_id
        bubble = self.session.pet.bubble
        QTest.mouseClick(bubble, Qt.MouseButton.LeftButton, pos=bubble.rect().center())
        self.assertEqual(self.db.list_interaction_preferences(), [])
        self.assertTrue(self.receipt(mid)["opened_at"])
        self.assertNotIn(mid, self.ctrl._feedback_recorded)
        panel = self.session.chat_window.chat_panel
        spin_until(lambda: panel._frontend_ready)
        selector = '[data-testid="screen-less-often"]'
        wait_js(panel, f"Boolean(document.querySelector('{selector}'))")
        for changes in ({"conversationId": "different"}, {"choice": "accept_agent"}, {"extra": 1}):
            payload = {"conversationId": cid, "messageId": mid, "choice": "mute_similar", **changes}
            self.assertFalse(bridge_action(panel, "screenReminderFeedback", **payload)["ok"])
        self.assertEqual(self.db.list_interaction_preferences(), [])
        click_dom(panel, selector)
        wait_js(panel, "document.body.innerText.includes('已减少同类提醒')")
        rows = self.db.list_interaction_preferences()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["app_category"], rows[0]["trial_count"]), ("coding", 1))
        self.assertLess(rows[0]["ema_reward"], 0)
        self.assertFalse(bridge_action(panel, "screenReminderFeedback", conversationId=cid,
                                       messageId=mid, choice="mute_similar")["ok"])
        self.assertEqual(ConversationStore(self.db.path).load_messages(cid)[0]["screen_event"]["reminder_feedback"],
                         "mute_similar")
        self.ctrl._feedback_recorded.clear()
        self.ctrl._message_context_map.clear()
        self.assertIsNone(self.ctrl.record_user_feedback(mid, "mute_similar", conversation_id=cid))
        self.assertEqual(self.db.list_interaction_preferences(), rows)
        self.assertEqual(len(self.server.requests), 1)

    def test_B02_explicit_history_choice_during_pause_is_local_and_applied_once(self):
        mid = self.deliver()
        chat = self.session.chat
        cid = chat.current_conversation_id
        self.ctrl.set_paused(True)
        self.assertTrue(chat.respond_to_screen_comment(cid, mid, "mute_similar"))
        self.assertFalse(chat.respond_to_screen_comment(cid, mid, "mute_similar"))
        self.assertEqual(self.db.get_interaction_preference("coding", "error")["trial_count"], 1)
        self.assertTrue(self.ctrl.paused)
        self.assertEqual(len(self.server.requests), 1)

    def test_B04_hidden_saved_without_show_or_cooldown(self):
        self.session.pet.hide()
        with patch.object(self.session.pet.bubble, "show", wraps=self.session.pet.bubble.show) as show:
            mid = self.deliver()
            self.assertEqual(show.call_count, 0)
        self.assertEqual(len(self.db.load_messages(self.session.chat.current_conversation_id)), 1)
        self.assertEqual(self.ctrl.runtime_snapshot()["hourlyRemaining"], 30)
        self.assertEqual(self.ctrl.runtime_snapshot()["cooldownSeconds"], 0)
        self.assertNotIn("已保存并显示", self.ctrl.history[-1]["状态"])
        self.assertEqual(self.ctrl.history[-1]["原因"], "saved_only")
        self.assertNotIn("鲸鱼娘", self.ctrl.history[-1])
        self.assertEqual(self.ctrl.adaptive_snapshot()["decision"]["decision_action"], "quiet")
        self.assertFalse(self.receipt(mid).get("displayed_at"))
        self.session.show_pet()
        self.app.processEvents()
        self.assertFalse(self.session.pet.bubble.isVisible())

    def test_B05_visible_counts_once_in_shared_policy(self):
        with patch.object(self.session.pet.bubble, "show", wraps=self.session.pet.bubble.show) as show:
            mid = self.deliver()
            self.assertEqual(show.call_count, 1)
            self.assertTrue(self.session.pet.bubble.isVisible())
            self.session.chat.screen_comment_finished.emit(self.session.pet.bubble._conversation_link, "")
            self.assertEqual(show.call_count, 1)
        self.assertEqual(self.ctrl.runtime_snapshot()["hourlyRemaining"], 29)
        self.assertEqual(self.ctrl.runtime_snapshot()["cooldownSeconds"], 30)
        self.assertIs(self.session.camera.agent, self.ctrl.agent)
        self.assertEqual(len(self.session.camera.agent._speeches), 1)
        self.assertTrue(self.receipt(mid)["displayed_at"])
        self.assertIsNone(self.receipt(mid)["opened_at"])

    def test_B06_missing_message_has_no_foreground_fallback(self):
        mid = self.deliver()
        self.assertIsNone(self.ctrl.record_user_feedback("missing", "dismiss"))
        self.assertFalse(self.db.list_interaction_preferences())
        self.ctrl._message_context_map.clear()
        self.scene.change(process_name="winword.exe")
        self.ctrl.observe_now()
        self.assertIsNotNone(self.ctrl.record_user_feedback(mid, "dismiss"))
        self.assertEqual(self.db.list_interaction_preferences()[0]["app_category"], "coding")

    def test_B06_repeated_worker_callback_cannot_underflow_or_republish_a_commit(self):
        chat = self.session.chat
        cid = chat.current_conversation_id
        self.server.enqueue(event_json(importance=1))
        held = []
        with patch.object(chat._runner, "submit", side_effect=lambda op, done: held.append((op, done))):
            self.assertTrue(self.ctrl.poll())
            spin_until(lambda: self.ctrl._saving_comment is not None)
        save, finish = next(pair for pair in held if pair[0].__name__ == "save")
        result = save()
        with patch.object(chat, "_schedule_metadata") as followup:
            finish(result, "")
            finish(result, "")
            finish(None, "迟到的重复失败")
            self.assertEqual(chat._pending_screen_count.get(cid, 0), 0)
            followup.assert_called_once()
        self.assertFalse(chat.error)
        self.assertEqual(len(chat.messages), 1)
        self.assertEqual(self.ctrl.runtime_snapshot()["hourlyRemaining"], 29)
        self.assertFalse(self.db.list_interaction_preferences())

    def test_B06_hide_then_restore_before_save_never_replays(self):
        held = []
        self.server.enqueue(event_json(importance=1))
        with patch.object(self.session.chat._runner, "submit", side_effect=lambda op, done: held.append((op, done))):
            self.assertTrue(self.ctrl.poll())
            spin_until(lambda: self.ctrl._saving_comment is not None)
        save, finished = next(pair for pair in held if pair[0].__name__ == "save")
        result = save()
        self.session.pet.hide()
        self.session.show_pet()
        self.assertTrue(self.session.pet.isVisible())
        with patch.object(self.session.pet.bubble, "show", wraps=self.session.pet.bubble.show) as show:
            finished(result, "")
            show.assert_not_called()
        self.assertEqual(self.ctrl.history[-1]["原因"], "saved_only")
        self.assertEqual(len(self.session.chat.messages), 1)
        self.assertEqual(self.ctrl.runtime_snapshot()["hourlyRemaining"], 30)
        self.assertEqual(self.ctrl.runtime_snapshot()["cooldownSeconds"], 0)

    def test_B06_camera_and_screen_share_one_charge_and_keep_separate_receipts(self):
        camera = self.session.camera
        self.assertTrue(camera.set_enabled(True, allow_remote=True))
        camera._timer.stop()
        self.camera.produce()
        self.server.enqueue(event_json(key="camera", importance=1))
        self.assertTrue(camera.poll())
        spin_until(lambda: not camera.busy)
        link = self.session.pet.bubble._conversation_link
        self.assertEqual(link["source_kind"], "camera")
        self.assertTrue(self.receipt(link["message_id"])["displayed_at"])
        self.session.chat.screen_comment_finished.emit(link, "")
        self.session.pet.bubble._timeout_dismiss()
        self.assertTrue(self.receipt(link["message_id"])["expired_at"])
        self.assertEqual(self.ctrl.runtime_snapshot()["hourlyRemaining"], 29)
        self.assertEqual(len(camera.agent._speeches), 1)
        self.server.enqueue(event_json(key="screen", importance=1))
        self.assertTrue(self.ctrl.poll())
        spin_until(lambda: not self.ctrl.busy)
        self.assertEqual(self.ctrl.history[-1]["原因"], "cooldown")
        self.assertEqual(len(self.session.chat.messages), 1)
        self.assertEqual(len(camera.agent._speeches), 1)
        self.assertEqual(self.db.list_interaction_preferences(), [])
