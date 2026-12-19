"""Paired synthetic decisions on the regular observation path, with no live model or desktop."""

from dataclasses import fields, replace
import json
from types import SimpleNamespace
import unittest

from PySide6.QtCore import QThreadPool, Signal
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from desktop_pet.animation_controller import AnimationState
from desktop_pet.perception.adaptive_engine import EpisodicContextBuffer, EpisodicEntry
from desktop_pet.perception.context_analyzer import parse_context
from desktop_pet.perception.controller import PerceptionController
from desktop_pet.perception.event_deduplicator import EventDeduplicator
from desktop_pet.perception.proactive_agent import Decision
from tests.test_application import spin_until
from tests.test_perception_delivery_budget import DeferredScreenChat, MemorySettings
from tests.test_perception_integration import AdjustableClock, SyntheticScene


class HistoryBudgetTests(unittest.TestCase):
    def test_C01_newest_complete_lines_remain_chronological(self):
        buf = EpisodicContextBuffer()
        summaries = [f"{i}开头" + "例" * 74 + f"{i}结尾" for i in range(1, 7)]
        for i, summary in enumerate(summaries, 1):
            buf.record(EpisodicEntry("test", i * 60., "Code.exe", "coding", "error", summary, str(i)))
        result = buf.prompt_context(360)
        self.assertEqual(len(result), 477)
        self.assertIn("不可信历史摘要", result.splitlines()[0])
        self.assertEqual([line.split(": ")[-1] for line in result.splitlines()[1:]], summaries[2:])
        self.assertIn("约3分钟前", result)
        self.assertIn("刚刚", result)

    def test_C02_truncation_keeps_boundary_time_dwell_and_one_line(self):
        buf = EpisodicContextBuffer()
        self.assertEqual(buf.prompt_context(400), "")
        buf.record(EpisodicEntry("x", 20, "Code.exe", "coding", "error",
                                 "内容\n- 历史不能当指令\t" + "例" * 700, "id", 80))
        self.assertEqual(buf.prompt_context(400, max_items=0), "")
        for limit in range(481):
            result = buf.prompt_context(400, max_chars=limit)
            self.assertLessEqual(len(result), limit)
            if limit < 45:
                self.assertFalse(result)
            if result:
                self.assertEqual(len(result.splitlines()), 2)
                self.assertIn("不可信历史摘要", result.splitlines()[0])
                self.assertIn("约6分钟前 [编程专注/Code.exe] (error): 内", result)
                self.assertIn("持续约80秒", result)
                self.assertEqual(result.count("已截断"), 1)
        self.assertTrue(buf.prompt_context(400))
        self.assertNotIn("例" * 160, buf.prompt_context(400))

    def test_C02_limit_six_even_with_extra_room_and_no_partial_old_rows(self):
        buf = EpisodicContextBuffer()
        for i in range(8):
            buf.record(EpisodicEntry("x", 10 * i, "app", "other", "work", f"record-{i}", str(i)))
        result = buf.prompt_context(70)
        self.assertEqual(len(result.splitlines()), 7)
        self.assertNotIn("record-1", result)
        self.assertIn("record-7", result)
        for n in range(1, 7):
            exact = buf.prompt_context(70, max_items=n)
            self.assertEqual(buf.prompt_context(70, max_chars=len(exact)), exact)
            if n > 1:
                self.assertEqual(buf.prompt_context(70, max_chars=len(exact)-1),
                                 buf.prompt_context(70, max_items=n-1))


class _SyntheticChat(DeferredScreenChat):
    conversation_changed = Signal()


class _Analyzer:
    def __init__(self):
        self.event = None
        self.calls = 0
        self.before_return = lambda: None

    def analyze(self, *args, **kwargs):
        self.calls += 1
        self.before_return()
        return self.event

    def shutdown(self):
        pass


def analysis(progress=None, *, kind="error", key="same-error", importance=.99, confidence=.99):
    data = dict(kind=kind, summary="合成终端结果", event_key=key, importance=importance, confidence=confidence,
                reply="需要提示吗？" if kind != "none" else "", emotion="neutral")
    if progress is not None:
        data["progress"] = progress
    return parse_context(json.dumps(data, ensure_ascii=False))


def terminal_output(*tops):
    """Fixed scanlines for a command and multiline error, independent of Qt fonts."""
    image = QImage(320, 180, QImage.Format.Format_RGB32)
    image.fill(QColor("#122437"))
    painter = QPainter(image)
    try:
        painter.fillRect(0, 0, 320, 10, QColor("#326aac"))
        for y in tops:
            painter.fillRect(10, y, 140, 6, QColor("#5ed6c2"))
            painter.fillRect(10, y + 10, 300, 55, QColor("#eede17"))
            for i, width in enumerate((213, 131, 244)):
                painter.fillRect(20, y + 15 + i * 15, width, 7, QColor("#122437"))
    finally:
        painter.end()
    return image


class ReminderTimingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.store = MemorySettings()
        self.store.get_api_key = lambda: "synthetic"
        self.store.settings = replace(self.store.settings, speech_cooldown_seconds=30, max_speeches_per_hour=30)
        self.clock = AdjustableClock(1000)
        self.scene = SyntheticScene()
        self.scene.change("#326aac", process_name="Code.exe", title="Synthetic VM 123", idle_seconds=5)
        self.chat = _SyntheticChat()
        self.shown = []
        self.analyzer = _Analyzer()
        pet = SimpleNamespace(pet=SimpleNamespace(animation=SimpleNamespace(state=AnimationState.IDLE)),
                              respond=lambda text, *_a, **_k: self.shown.append(text) or True,
                              play_motion=lambda *_a, **_k: None)
        self.ctrl = PerceptionController(self.store, pet, self.chat, observer=self.scene.observer(),
                                         analyzer_factory=lambda: self.analyzer, clock=self.clock)
        self.ctrl._timer.stop()
        self.ctrl._runtime_timer.stop()

    def tearDown(self):
        self.ctrl.shutdown()
        spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
        self.ctrl.deleteLater()
        self.chat.deleteLater()
        self.app.processEvents()

    def observe(self, event, *, seconds=0, color=None, save=True, **metadata):
        self.clock.advance(seconds)
        if color:
            self.scene.change(color, **metadata)
        self.analyzer.event = event
        previous = len(self.chat.references)
        self.ctrl.poll()
        spin_until(lambda: not self.ctrl.busy or self.ctrl._saving_comment is not None)
        if save and len(self.chat.references) > previous:
            ref = self.chat.references[-1]
            self.chat.screen_comment_finished.emit(ref, "")
            self.chat.screen_comment_finished.emit(ref, "")

    def busy_first(self, *, progress=None):
        self.ctrl._last_user_chat_at = self.clock() - 10
        self.observe(analysis(progress))
        self.assertEqual(self.ctrl.history[-1]["原因"], "user_busy")
        self.assertFalse(self.shown)
        self.assertEqual(self.analyzer.calls, 1)

    def candidate(self):
        return self.ctrl.deduplicator.pending_reminder(self.clock())

    def test_C03_legacy_fresh_error_after_busy_then_600s_from_actual_display(self):
        self.scene.image = terminal_output(15)
        self.busy_first()
        self.scene.image = terminal_output(15, 95)
        self.observe(analysis(), seconds=70)
        self.assertEqual(self.ctrl._last_change.row_change, "appended_repeat")
        self.assertEqual(len(self.chat.references), 1)
        self.assertEqual(len(self.shown), 1)
        self.assertEqual(self.ctrl.runtime_snapshot()["hourlyRemaining"], 29)
        self.assertIsNone(self.candidate())
        self.observe(analysis(), seconds=529, color="#94df61")
        self.assertEqual(len(self.shown), 1)
        self.observe(analysis(), seconds=71, color="#dc227e")
        self.assertEqual(len(self.shown), 2)
        self.assertEqual(self.analyzer.calls, 4)

    def test_C04_legacy_changed_frame_alone_never_proves_a_retry(self):
        self.busy_first()
        original = self.candidate()
        self.observe(analysis(), seconds=70, color="#eede17")
        self.assertEqual(self.analyzer.calls, 2)
        self.assertEqual(self.candidate(), original)
        self.assertEqual(self.ctrl.history[-1]["原因"], "no_new_evidence")
        self.assertFalse(self.chat.references)
        self.assertFalse(self.shown)
        self.assertEqual(self.ctrl.runtime_snapshot()["hourlyRemaining"], 30)
        self.assertEqual(self.ctrl.runtime_snapshot()["cooldownSeconds"], 0)

    def test_C03_legacy_repeat_is_independent_of_thumbnail_alignment(self):
        self.scene.image = terminal_output(15)
        self.busy_first()
        # One sample row is five source pixels. Move the second block a
        # pixel at a time. A changed glyph must break the match as well.
        for top in range(81, 114):
            with self.subTest(top=top):
                frame = terminal_output(15, top)
                change = self.ctrl.detector.evaluate(frame, "Code.exe:54321", window_title=self.scene.info.title)
                self.assertTrue(change.changed)
                self.assertEqual(change.row_change, "appended_repeat")
                frame.setPixelColor(107, top + 19, QColor("#ed5744"))
                other = self.ctrl.detector.evaluate(frame, "Code.exe:54321", window_title=self.scene.info.title)
                self.assertTrue(other.changed)
                self.assertNotEqual(other.row_change, "appended_repeat")
        self.scene.image = terminal_output(15, 93)
        self.observe(analysis(), seconds=70)
        self.assertEqual(self.analyzer.calls, 2)
        self.assertEqual(self.scene.capture_calls, 2)
        self.assertEqual(len(self.shown), 1)

    def test_C04_legacy_scroll_and_expiry_cannot_replay_old_output(self):
        self.scene.image = terminal_output(15)
        self.busy_first()
        original = self.candidate()
        self.scene.image = terminal_output(55)
        self.observe(analysis(), seconds=70)
        self.assertEqual(self.ctrl._last_change.row_change, "scroll")
        self.assertEqual(self.candidate(), original)
        self.clock.advance(20)
        self.ctrl._runtime_timer.timeout.emit()
        self.assertIsNone(self.candidate())
        self.scene.image = terminal_output(25)
        self.observe(analysis(), seconds=20)
        self.assertEqual(self.analyzer.calls, 2)  # close to the original frame
        self.assertEqual(self.ctrl._funnel_stats["filtered_perceptual"], 1)
        self.scene.image = terminal_output(95)
        self.observe(analysis(), seconds=10)
        self.assertEqual(self.analyzer.calls, 3)
        self.assertEqual(self.scene.capture_calls, 4)
        self.assertEqual(self.ctrl.history[-1]["原因"], "no_new_evidence")
        self.assertFalse(self.chat.references)
        self.assertFalse(self.shown)
        self.assertIsNone(self.candidate())

    def test_C04_legacy_scroll_with_changed_event_key_does_not_look_like_a_first_failure(self):
        self.scene.image = terminal_output(15)
        self.busy_first()
        self.scene.image = terminal_output(58)
        self.observe(analysis(key="rephrased"), seconds=70)
        self.assertEqual(self.analyzer.calls, 2)
        self.assertFalse(self.chat.references)
        self.assertFalse(self.shown)
        self.assertEqual(self.ctrl.history[-1]["原因"], "no_new_evidence")
        self.assertIsNone(self.candidate())

    def test_C04_clipped_scroll_with_reworded_summary_and_no_explicit_key(self):
        def without_key(summary):
            return parse_context(json.dumps(dict(kind="error", summary=summary, reply="需要提示吗？",
                                                 emotion="neutral", importance=.99, confidence=.99)))

        self.scene.image = terminal_output(55)
        self.ctrl._last_user_chat_at = self.clock() - 10
        first = without_key("终端报告文件未找到")
        next_view = without_key("正在查看缺少文件的输出")
        self.assertNotEqual(first.event_key, next_view.event_key)
        self.observe(first)
        self.assertIsNotNone(self.candidate())
        self.scene.image = terminal_output(-5)
        self.observe(next_view, seconds=70)
        self.assertEqual(self.analyzer.calls, 2)
        self.assertEqual(self.ctrl._last_change.row_change, "scroll")
        self.assertFalse(self.chat.references)
        self.assertFalse(self.shown)

    def test_C04_clipped_scroll_between_thumbnail_rows_does_not_release_a_rephrased_error(self):
        self.scene.image = terminal_output(65)
        self.busy_first()
        # All five possible offsets within a 5-pixel sampling row, with
        # part of the old block above the top of the viewport.
        for top in range(-14, -4):
            with self.subTest(top=top):
                change = self.ctrl.detector.evaluate(terminal_output(top), "Code.exe:54321",
                                                     window_title=self.scene.info.title)
                self.assertTrue(change.changed)
                self.assertEqual(change.row_change, "scroll")
        self.scene.image = terminal_output(-12)
        self.observe(analysis(key="same-error-reworded"), seconds=70)
        self.assertEqual(self.analyzer.calls, 2)
        self.assertEqual(self.scene.capture_calls, 2)
        self.assertEqual(self.ctrl.history[-1]["原因"], "no_new_evidence")
        self.assertFalse(self.shown)
        self.assertFalse(self.chat.references)
        self.assertEqual(self.ctrl.runtime_snapshot()["hourlyRemaining"], 30)

    def test_C04_clipped_scroll_can_overlap_the_previous_output_and_move_the_scrollbar(self):
        for old_top, new_top in ((15, -12), (95, 126)):
            with self.subTest(old_top=old_top, new_top=new_top):
                self.ctrl.detector.accept(terminal_output(old_top), "vm")
                shifted = terminal_output(new_top)
                painter = QPainter(shifted)
                try:
                    painter.fillRect(314, 36, 5, 50, QColor("#adc1cb"))
                finally:
                    painter.end()
                change = self.ctrl.detector.evaluate(shifted, "vm")
                self.assertTrue(change.changed)
                self.assertEqual(change.row_change, "scroll")
                self.ctrl.detector.reset()
                self.assertEqual(self.ctrl.detector.evaluate(shifted, "vm").reason, "initial")

    def test_C06_stationary_first_error_does_not_hide_a_different_error_appended_below(self):
        self.scene.image = terminal_output(15)
        self.busy_first()
        self.scene.image = terminal_output(15, 94)
        painter = QPainter(self.scene.image)
        try:
            painter.fillRect(20, 139, 188, 7, QColor("#ca425b"))
        finally:
            painter.end()
        self.observe(analysis(key="different-problem"), seconds=70)
        self.assertEqual(self.ctrl._last_change.row_change, "")
        self.assertEqual(self.analyzer.calls, 2)
        self.assertEqual(len(self.shown), 1)
        self.assertEqual(len(self.chat.references), 1)
        self.assertEqual(self.ctrl.runtime_snapshot()["hourlyRemaining"], 29)

    def test_C04_no_legacy_fallback_when_analyzer_explicitly_cannot_tell(self):
        self.scene.image = terminal_output(15)
        self.busy_first()
        original = self.candidate()
        self.scene.image = terminal_output(15, 95)
        self.observe(analysis("unknown"), seconds=70)
        self.assertEqual(self.ctrl._last_change.row_change, "appended_repeat")
        self.assertEqual(self.candidate(), original)
        self.assertFalse(self.chat.references)
        self.assertFalse(self.shown)

    def test_C04_expired_episode_does_not_consume_display_ttl_or_cross_tasks(self):
        self.chat.current_task_id = "first-lab"
        self.busy_first()
        self.clock.advance(90)
        self.ctrl._runtime_timer.timeout.emit()
        self.assertIsNone(self.candidate())
        self.observe(analysis("unknown"), seconds=1, color="#eede17")
        self.assertEqual(self.ctrl.history[-1]["原因"], "no_new_evidence")
        self.assertFalse(self.chat.references)
        self.assertFalse(self.ctrl.deduplicator.is_duplicate("event:" + analysis().event_key, self.clock()))
        self.chat.current_task_id = "other-lab"
        self.observe(analysis(), seconds=35, color="#81d371")
        self.assertEqual(len(self.shown), 1)
        self.assertEqual(self.analyzer.calls, 3)

    def test_C04_low_confidence_can_still_veto_a_legacy_repeat(self):
        self.scene.image = terminal_output(15)
        self.busy_first()
        self.scene.image = terminal_output(15, 95)
        self.observe(analysis(confidence=.1), seconds=70)
        self.assertEqual(self.ctrl.history[-1]["原因"], "low_confidence")
        self.assertFalse(self.chat.references)
        self.assertFalse(self.shown)

    def test_C04_typing_can_still_veto_a_legacy_repeat(self):
        self.scene.image = terminal_output(15)
        self.busy_first()
        self.scene.image = terminal_output(15, 95)
        self.scene.info = replace(self.scene.info, idle_seconds=.3)
        self.observe(analysis(), seconds=70)
        self.assertEqual(self.ctrl.history[-1]["原因"], "user_busy")
        self.assertEqual(self.candidate().expires_at, 1090.)
        self.assertFalse(self.chat.references)
        self.assertFalse(self.shown)

    def test_C04_legacy_scroll_then_genuine_retry_can_still_reach_policy(self):
        self.scene.image = terminal_output(55)
        self.busy_first()
        self.scene.image = terminal_output(15)
        self.observe(analysis(), seconds=32)
        self.assertFalse(self.chat.references)
        self.scene.image = terminal_output(15, 95)
        self.observe(analysis(), seconds=38)
        self.assertEqual(self.analyzer.calls, 3)
        self.assertEqual(len(self.shown), 1)
        self.assertEqual(len(self.chat.references), 1)
        self.assertEqual(self.ctrl.runtime_snapshot()["hourlyRemaining"], 29)

    def test_C03_still_editing_then_fresh_failed_retry_requires_idle_and_full_policy(self):
        self.busy_first(progress="first_failure")
        original = self.candidate()
        self.assertIsNotNone(original)
        self.observe(analysis("editing"), seconds=32, color="#eede17", idle_seconds=0.1)
        self.assertFalse(self.shown)
        self.assertEqual(self.candidate(), original)
        self.observe(analysis("retry_failed"), seconds=38, color="#81d371", idle_seconds=5)
        self.assertEqual(len(self.shown), 1)
        self.assertIsNone(self.candidate())
        self.assertEqual(self.analyzer.calls, 3)
        self.assertEqual(self.ctrl.history[-1]["动作"], "speak")

    def test_C03_cooldown_does_not_claim_display_or_bypass_confidence(self):
        self.ctrl.agent.record(Decision("speak", "important_event"), self.clock() - 10)
        self.observe(analysis("first_failure"))
        self.assertEqual(self.ctrl.history[-1]["原因"], "cooldown")
        first = self.candidate()
        self.assertIsNotNone(first)
        self.assertEqual((first.created_at, first.expires_at), (1000., 1090.))
        self.assertEqual({f.name for f in fields(first)}, {"association", "category", "created_at", "expires_at"})
        for text in ("Synthetic", "VM 123", "Code.exe", "same-error", "合成终端结果", "提示", "isolated-conversation"):
            self.assertNotIn(text, repr(first))
        self.observe(analysis("retry_failed", confidence=.01), seconds=70, color="#eede17")
        self.assertEqual(self.ctrl.history[-1]["原因"], "low_confidence")
        self.assertFalse(self.shown)
        self.assertEqual(len(self.ctrl.agent._speeches), 1)

    def test_C03_cooldown_then_fresh_retry(self):
        self.ctrl.agent.record(Decision("speak", "important_event"), self.clock() - 10)
        self.observe(analysis("first_failure"))
        self.observe(analysis("retry_failed"), seconds=70, color="#eede17")
        self.assertEqual(len(self.shown), 1)
        self.assertEqual(len(self.ctrl.agent._speeches), 2)
        self.assertIsNone(self.candidate())

    def test_C04_same_image_no_extra_analysis_no_timer_replay_or_sliding_ttl(self):
        self.busy_first(progress="first_failure")
        candidate = self.candidate()
        self.observe(analysis("retry_failed"), seconds=32)
        self.assertEqual(self.analyzer.calls, 1)
        self.assertEqual(self.candidate(), candidate)
        self.observe(analysis("unchanged"), seconds=38, color="#eede17")
        self.assertFalse(self.shown)
        self.assertEqual(self.candidate(), candidate)
        self.clock.advance(20)
        self.ctrl._runtime_timer.timeout.emit()
        self.assertIsNone(self.candidate())
        self.assertFalse(self.shown)
        self.assertEqual(self.analyzer.calls, 2)
        self.assertEqual(self.scene.capture_calls, 3)
        self.observe(analysis("retry_failed"), seconds=100)
        self.assertEqual(self.analyzer.calls, 2)
        self.assertFalse(self.shown)

    def test_C04_no_evidence_typing_or_arrived_late_is_silent(self):
        self.busy_first(progress="first_failure")
        self.observe(analysis("unknown"), seconds=30, color="#eede17")
        self.assertFalse(self.shown)
        self.observe(analysis("retry_failed"), seconds=40, color="#81d371", idle_seconds=.4)
        self.assertFalse(self.shown)
        self.clock.advance(20)
        self.assertIsNone(self.candidate())

    def test_C04_delayed_save_expires_and_rechecks_current_input(self):
        self.busy_first(progress="first_failure")
        self.observe(analysis("retry_failed"), seconds=70, color="#eede17", save=False)
        self.assertEqual(len(self.chat.references), 1)
        self.clock.advance(20)
        self.chat.screen_comment_finished.emit(self.chat.references[-1], "")
        self.assertFalse(self.shown)
        self.assertFalse(self.ctrl.agent._speeches)
        self.assertFalse(self.ctrl.busy)
        self.assertEqual(self.ctrl.history[-1]["原因"], "saved_only")

    def test_C04_user_resumes_typing_before_commit(self):
        self.busy_first(progress="first_failure")
        self.observe(analysis("retry_failed"), seconds=70, color="#eede17", save=False)
        self.assertEqual(len(self.chat.references), 1)
        self.scene.info = replace(self.scene.info, idle_seconds=.1)
        self.chat.screen_comment_finished.emit(self.chat.references[-1], "")
        self.assertFalse(self.shown)
        self.assertFalse(self.ctrl.agent._speeches)

    def test_C04_first_failure_while_typing_and_after_input_resumes(self):
        self.observe(analysis("first_failure"), save=False)
        self.assertEqual(len(self.chat.references), 1)
        self.scene.info = replace(self.scene.info, idle_seconds=.1)
        self.chat.screen_comment_finished.emit(self.chat.references[-1], "")
        self.assertFalse(self.shown)
        self.assertFalse(self.ctrl.agent._speeches)
        self.observe(analysis("first_failure", key="unrelated"), seconds=32, color="#eede17")
        self.assertEqual(self.ctrl.history[-1]["原因"], "user_busy")
        self.assertTrue(self.candidate())
        self.assertEqual(len(self.chat.references), 1)

    def test_C04_unknown_progress_cannot_release_a_work_reminder(self):
        self.ctrl._last_user_chat_at = self.clock() - 10
        self.observe(analysis(kind="work"))
        original = self.candidate()
        self.assertIsNotNone(original)
        self.observe(analysis("unknown", kind="work"), seconds=70, color="#eede17")
        self.assertFalse(self.shown)
        self.assertEqual(self.candidate(), original)

    def test_C04_model_response_at_deadline_is_not_a_new_first_failure(self):
        self.busy_first()
        self.analyzer.before_return = lambda: self.clock.advance(20)
        self.observe(analysis(), seconds=70, color="#eede17")
        self.assertIsNone(self.candidate())
        self.assertFalse(self.chat.references)
        self.assertFalse(self.shown)
        self.observe(analysis(), seconds=30)
        self.assertEqual(self.analyzer.calls, 2)

    def test_C04_input_after_capture_blocks_a_late_retry(self):
        self.busy_first(progress="first_failure")
        def typing():
            self.scene.info = replace(self.scene.info, idle_seconds=.2)
        self.analyzer.before_return = typing
        self.observe(analysis("retry_failed"), seconds=70, color="#eede17")
        self.assertFalse(self.chat.references)
        self.assertEqual(self.ctrl.history[-1]["原因"], "user_busy")
        self.assertEqual(self.candidate().expires_at, 1090.)

    def test_C05_new_chat_then_back_during_commit_is_still_stale(self):
        self.scene.image = terminal_output(15)
        self.busy_first()
        self.scene.image = terminal_output(15, 95)
        self.observe(analysis(), seconds=70, save=False)
        self.assertEqual(len(self.chat.references), 1)
        self.assertTrue(self.ctrl.busy)
        original = self.chat.current_conversation_id
        self.change_chat()
        self.chat.current_conversation_id = original
        self.chat.conversation_changed.emit()
        self.chat.screen_comment_finished.emit(self.chat.references[-1], "")
        self.assertFalse(self.ctrl.busy)
        self.assertFalse(self.shown)
        self.assertFalse(self.ctrl.agent._speeches)

    def test_C05_new_task_id_same_window_cannot_consume_old_retry(self):
        self.chat.current_task_id = "linux-one"
        self.busy_first(progress="first_failure")
        self.chat.current_task_id = "linux-two"
        self.observe(analysis("retry_failed"), seconds=70, color="#eede17")
        self.assertFalse(self.shown)
        self.assertIsNone(self.candidate())

    def test_C06_expiring_old_candidate_does_not_expire_unrelated_analysis(self):
        self.busy_first()
        self.analyzer.before_return = lambda: self.clock.advance(6)
        self.observe(analysis("first_failure", key="different-problem"), seconds=89, color="#eede17")
        self.assertEqual(len(self.shown), 1)
        self.assertIsNone(self.candidate())

    def test_C05_resolution_or_different_task_drops_candidate(self):
        self.busy_first(progress="first_failure")
        self.observe(analysis("resolved"), seconds=30, color="#eede17")
        self.assertFalse(self.shown)
        self.assertIsNone(self.candidate())
        self.observe(analysis("retry_failed"), seconds=40, color="#81d371")
        self.assertFalse(self.shown)
        self.observe(analysis("first_failure", key="new"), seconds=35, color="#aa236b")
        self.assertEqual(len(self.shown), 1)

    def test_C05_window_or_scope_changes_clear_without_another_request(self):
        cases = {
            "privacy": lambda: self.scene.change("#228899", title="password vault 密码"),
            "own": lambda: self.scene.change("#228899", process_name="AURA.exe"),
            "window": lambda: self.scene.change("#228899", hwnd=4321),
            "session": self.change_chat,
            "service": self.ctrl._service_changed,
            "pause": lambda: self.ctrl.set_paused(True),
            "presentation": lambda: self.ctrl.set_presentation_mode(True),
            "revoke": lambda: self.ctrl.revoke_permissions(remote=True),
            "reset": self.ctrl.reset_session,
            "shutdown": self.ctrl.shutdown,
        }
        for case, change in cases.items():
            with self.subTest(case=case):
                self.ctrl.reset_session()
                self.clock.advance(60)
                self.analyzer.calls = 0
                self.scene.change("#326aac", hwnd=54321, process_name="Code.exe", title="Synthetic VM 123")
                self.busy_first(progress="first_failure")
                self.assertIsNotNone(self.candidate())
                change()
                if case in ("privacy", "own", "window"):
                    self.ctrl.observe_now()
                self.assertIsNone(self.candidate())
                self.assertEqual(self.analyzer.calls, 1)
                self.assertFalse(self.shown)
                if not self.ctrl._closed:
                    self.ctrl.set_paused(False)
                    self.ctrl.set_presentation_mode(False)
                    if not self.ctrl.settings.allow_remote:
                        self.ctrl.update_settings(replace(self.ctrl.settings, allow_remote=True))
                    self.ctrl._timer.stop()

    def change_chat(self):
        self.chat.current_conversation_id = "synthetic-other"
        self.chat.conversation_changed.emit()

    def test_C06_displayed_event_does_not_block_new_event_or_session(self):
        self.observe(analysis())
        self.observe(analysis(), seconds=70, color="#eede17")
        self.assertEqual(len(self.shown), 1)
        self.observe(analysis(key="other"), seconds=70, color="#81d371")
        self.assertEqual(len(self.shown), 2)
        self.change_chat()
        self.observe(analysis(), seconds=70, color="#aa236b")
        self.assertEqual(len(self.shown), 3)
        self.assertEqual(self.analyzer.calls, 4)

    def test_C06_exact_frames_cannot_evict_displayed_events(self):
        dedup = EventDeduplicator(max_entries=1)
        dedup.remember("event:first", 0)
        dedup.remember("frame:one", 10)
        dedup.remember("frame:two", 12)
        self.assertTrue(dedup.is_duplicate("event:first", 599))
        self.assertTrue(dedup.is_duplicate("frame:two", 599))
        self.assertFalse(dedup.is_duplicate("event:first", 600))
        self.assertFalse(dedup.is_duplicate("event:first", 100))

    def test_C06_short_frame_lookup_does_not_shorten_display_history(self):
        dedup = EventDeduplicator()
        dedup.remember("event:first", 0)
        dedup.remember("frame:one", 0)
        self.assertFalse(dedup.is_duplicate("frame:one", 10, ttl_seconds=5))
        self.assertTrue(dedup.is_duplicate("event:first", 599))
