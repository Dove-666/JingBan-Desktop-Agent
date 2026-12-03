"""Synthetic, device-free regressions for consent, bounded feedback and decision evidence."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QApplication

from desktop_pet.animation_controller import AnimationState
from desktop_pet.application_controller import ApplicationController
from desktop_pet.perception.change_detector import ChangeDetector
from desktop_pet.perception.adaptive_engine import EpisodicEntry
from desktop_pet.perception.controller import PerceptionController
from desktop_pet.perception.decision_replay import DecisionReplay
from desktop_pet.perception.decision_trace import public_decision_trace
from desktop_pet.perception.settings import PerceptionSettings
from tests.test_perception_integration import SyntheticScene, synthetic_image
from tests.test_perception_permissions import PermissionStore, QuietChat


def alert_frame(x=16, width=65):
    image = synthetic_image("#f4f4f4")
    painter = QPainter(image)
    painter.fillRect(x, 20, width, 8, QColor("#ad172e"))
    painter.end()
    return image


class PerceptionDecisionReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_selected_window_blocks_capture_before_selection_after_restart_and_in_other_windows(self):
        settings = PerceptionSettings(enabled=True, allow_remote=True, selected_window_only=True)
        scene = SyntheticScene()
        observer = scene.observer()
        self.assertIsNone(observer.observe(settings).image)
        self.assertIsNone(observer.observe_explicit(settings).image)
        self.assertEqual(scene.capture_calls, 0)
        self.assertIsNotNone(observer.choose_for_local_preview(settings).image)
        self.assertIsNotNone(observer.observe(settings).image)
        picture_count = scene.capture_calls
        scene.info = replace(scene.info, hwnd=scene.info.hwnd + 1)
        self.assertIsNone(observer.observe(settings).image)
        self.assertEqual(scene.capture_calls, picture_count)
        self.assertIsNone(scene.observer().observe(settings).image)
        scene.info = replace(scene.info, title="登录")
        self.assertIsNone(observer.choose_for_local_preview(settings).image)
        self.assertEqual(scene.capture_calls, picture_count)

    def test_stable_small_alert_keeps_real_cell_values_but_flicker_and_motion_do_not_pass(self):
        baseline = synthetic_image("#f4f4f4")
        detector = ChangeDetector()
        detector.accept(baseline, "editor", now=0)
        initial = detector.evaluate(alert_frame(), "editor", now=10)
        self.assertFalse(initial.changed)
        self.assertEqual(len(initial.grid_scores), 16)
        self.assertGreater(initial.grid_scores[0], .045)
        self.assertAlmostEqual(sum(initial.grid_scores) / 16, initial.score)
        sustained = detector.evaluate(alert_frame(), "editor", now=20)
        self.assertTrue(sustained.changed)
        self.assertEqual(sustained.reason, "persistent_local_change")
        self.assertFalse(detector.evaluate(baseline, "editor", now=30).changed)
        for index, x in enumerate((16, 180, 16, 180)):
            self.assertFalse(detector.evaluate(alert_frame(x), "editor", now=40+index*10).changed)
        for now in (80, 90):
            self.assertFalse(detector.evaluate(alert_frame(), "editor", now=now, allow_persistent_local=False).changed)
        detector.reset()
        self.assertEqual(detector.evaluate(baseline, "editor", now=90).grid_scores, ())

    def test_replay_compares_same_event_without_live_effects_and_trace_drops_private_values(self):
        replay = DecisionReplay.example()
        before, after = replay.compare("mute_similar", 3)
        self.assertEqual(before["action"], "propose")
        self.assertEqual(after["action"], "motion")
        self.assertGreater(after["threshold"], before["threshold"])
        _, weak = replay.compare("dismiss", 1)
        self.assertGreater(weak["preference"], after["preference"])
        self.assertEqual(replay.context.preference.trial_count, 0)
        self.assertEqual(len(replay.policy._speeches), 0)
        self.assertIsNone(replay.policy.last_decision_detail)
        hostile = dict(before, path="private", confidence=float("nan"), grid_scores=[True]*16)
        trace = public_decision_trace(hostile)
        self.assertFalse({"path", "confidence", "grid_scores"} & trace.keys())
        self.assertNotIn("score", public_decision_trace(dict(before, manual=True)))
        self.assertEqual(public_decision_trace(dict(before, reason="<private title>")), {})

    def test_app_quiet_uses_original_expiry_across_restore_and_same_category_other_app_is_unaffected(self):
        scene = SyntheticScene()
        scene.info = replace(scene.info, process_name="code.exe")
        settings = PermissionStore()
        chat = QuietChat()
        now = datetime.now(timezone.utc)
        rows = {"code.exe": (now + timedelta(minutes=14)).isoformat()}
        chat.store = SimpleNamespace(get_app_snooze=rows.get, list_app_snoozes=lambda: dict(rows),
                                     clear_app_snooze=lambda name: rows.pop(name, None))
        pet = SimpleNamespace(pet=SimpleNamespace(animation=SimpleNamespace(state=AnimationState.IDLE)))
        for _ in range(2):
            controller = PerceptionController(settings, pet, chat, observer=scene.observer())
            controller._timer.stop()
            try:
                with patch.object(controller, "_start_analysis", return_value=True) as send:
                    controller._load_preferences_async()
                    self.assertEqual(controller.active_snoozes(), rows)
                    controller.poll()
                    send.assert_not_called()
                    self.assertFalse(controller._is_app_quiet("cursor.exe"))
                    self.assertTrue(controller.snooze_app("CODE.EXE", (now+timedelta(days=5)).isoformat()))
                    self.assertEqual(controller.active_snoozes(), rows)
            finally:
                controller.shutdown()
        controller = PerceptionController(settings, pet, chat, observer=scene.observer())
        try:
            rows["code.exe"] = (now-timedelta(seconds=1)).isoformat()
            self.assertFalse(controller._is_app_quiet("code.exe"))
            self.assertTrue(controller.clear_app_snooze("code.exe"))
            self.assertEqual(rows, {})
        finally:
            controller.shutdown()

    def test_agent_bubble_opens_matching_confirmation_without_accepting(self):
        window = Mock(_shutting_down=False)
        ApplicationController.handle_proactive_proposal(window, "conversation", "proposal", "agent")
        window.open_linked_conversation.assert_called_once_with("conversation", "proposal")
        window.chat.respond_to_proactive_proposal.assert_not_called()
        self.assertIsNone(window._pending_proposal_action)

    def test_new_scope_discards_other_window_context_and_service_change_blocks_analysis(self):
        scene, settings, chat = SyntheticScene(), PermissionStore(), QuietChat()
        pet = SimpleNamespace(pet=SimpleNamespace(animation=SimpleNamespace(state=AnimationState.IDLE)))
        controller = PerceptionController(settings, pet, chat, observer=scene.observer())
        entry = EpisodicEntry("test", 0, "editor.exe", "coding", "error", "其他窗口摘要")
        try:
            controller.episodic_buffer.record(entry)
            restricted = replace(controller.settings, selected_window_only=True, remote_origin=controller.remote_origin())
            self.assertTrue(controller.update_settings(restricted))
            self.assertEqual(len(controller.episodic_buffer), 0)
            self.assertTrue(controller.observe_now())
            controller.episodic_buffer.record(entry)
            scene.info = replace(scene.info, hwnd=scene.info.hwnd+1)
            self.assertTrue(controller.observe_now())
            self.assertEqual(len(controller.episodic_buffer), 0)
            with patch.object(controller, "remote_origin", return_value="https://other.example"):
                self.assertFalse(controller.comment_current_preview())
            self.assertIn("接收服务已变化", controller.status)
            self.assertIsNone(controller._worker)
        finally:
            controller.shutdown()
