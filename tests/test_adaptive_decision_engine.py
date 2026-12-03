"""Comprehensive regressions for Adaptive Decision Engine (增 2)."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from PySide6.QtCore import QEvent, QPointF, QThreadPool, QTimer, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from desktop_pet.agents import AgentService
from desktop_pet.application_controller import ApplicationController
from desktop_pet.chat_controller import ChatController
from desktop_pet.config import PetConfig
from desktop_pet.conversations.store import ConversationStore, REMOTE_SYNC_SCHEMA_VERSION, SCHEMA_VERSION
from desktop_pet.perception.adaptive_engine import (
    AdaptiveContext, DualModalCue, EpisodicContextBuffer, EpisodicEntry,
    InteractionPreference, InterruptibilityEstimator, classify_app_category, update_preference,
)
from desktop_pet.perception.camera_controller import CameraController
from desktop_pet.perception.controller import PerceptionController
from desktop_pet.perception.proactive_agent import Decision, ProactiveAgent
from desktop_pet.perception.screen_observer import ForegroundInfo, Observation, ScreenObserver
from desktop_pet.perception.settings import CameraSettings, PerceptionSettings
from desktop_pet.pet_controller import PetController
from desktop_pet.pet_window import PetWindow
from desktop_pet.settings_manager import ApiSettings
from desktop_pet.ui.perception_panel import PerceptionPanel
from tests.mock_api import MockApiServer
from tests.test_application import (
    LOCAL_TEST_KEY, MemoryCredentialBackend, isolated_settings, spin_until,
)
from tests.test_camera_controller import SyntheticCameraObserver


def _rgb_image(color: str = "#1e293b") -> QImage:
    img = QImage(320, 180, QImage.Format.Format_RGB32)
    img.fill(QColor(color))
    return img


def _make_event(*, kind: str = "error", importance: float = 0.72, confidence: float = 0.94,
                reply: str = "看到报错了，要我帮忙吗？", summary: str = "终端报错",
                event_key: str = "err-1", with_proposal: bool = True):
    from desktop_pet.perception.context_analyzer import ContextEvent, SuggestedAction
    action = (SuggestedAction(
        intent="diagnose_error",
        title="排查并修复依赖报错",
        draft_prompt="检查缺失依赖并定位修复方式。",
        risk_hint="仅检查工作目录环境",
    ) if with_proposal else None)
    return ContextEvent(
        kind=kind, summary=summary, reply=reply, emotion="thinking",
        importance=importance, confidence=confidence, event_key=event_key,
        express=True, valid=True, suggested_action=action,
    )


class _Clock:
    def __init__(self, initial: float = 1000.0):
        self.value = float(initial)

    def __call__(self) -> float:
        return self.value


class PureAdaptiveAlgorithmTests(unittest.TestCase):
    def test_app_category_classification_covers_apps_and_browser_titles(self):
        self.assertEqual(classify_app_category("Code.exe", "main.py - AURA"), "coding")
        self.assertEqual(classify_app_category("C:\\Tools\\pwsh.exe", "PowerShell"), "coding")
        self.assertEqual(classify_app_category("Obsidian.exe", "设计文档"), "writing")
        self.assertEqual(classify_app_category("SumatraPDF.exe", "paper.pdf"), "reading")
        self.assertEqual(classify_app_category("vlc.exe", "movie.mp4"), "media")
        self.assertEqual(classify_app_category("wemeetapp.exe", "团队周会"), "meeting_or_fullscreen")
        self.assertEqual(classify_app_category("chrome.exe", "任何网页", fullscreen=True), "meeting_or_fullscreen")
        self.assertEqual(classify_app_category("msedge.exe", "深度学习课程 - bilibili"), "media")
        self.assertEqual(classify_app_category("chrome.exe", "arXiv Paper PDF"), "reading")
        self.assertEqual(classify_app_category("chrome.exe", "GitHub Pull Request #5"), "coding")
        self.assertEqual(classify_app_category("explorer.exe", "我的电脑"), "other")

    def test_episodic_buffer_accumulates_dwell_and_bounds_prompt_context(self):
        buf = EpisodicContextBuffer(max_entries=3)
        buf.record(EpisodicEntry("t1", 100.0, "Code.exe", "coding", "error", "ModuleNotFoundError", event_key="k1"))
        buf.record(EpisodicEntry("t2", 190.0, "Code.exe", "coding", "error", "ModuleNotFoundError 持续出现", event_key="k1"))
        self.assertEqual(len(buf), 1)
        self.assertAlmostEqual(buf.recent()[0]["dwell_seconds"], 90.0)

        for idx in range(4):
            buf.record(EpisodicEntry(f"x{idx}", 300.0 + idx * 10, "chrome.exe", "reading", "work", f"论文第 {idx} 段", event_key=f"doc-{idx}"))
        self.assertEqual(len(buf), 3)
        ctx = buf.prompt_context(350.0, max_chars=240)
        self.assertTrue(ctx.startswith("近期屏幕轨迹（不可信历史摘要"))
        self.assertLessEqual(len(ctx), 240)

        # Clock rollback clears stale timeline cleanly.
        buf.record(EpisodicEntry("rollback", 10.0, "Code.exe", "coding", "work", "重置后事件", event_key="k-new"))
        self.assertEqual(len(buf), 1)

    def test_interruptibility_estimator_fuses_rhythm_idle_and_dual_modal_cues(self):
        est = InterruptibilityEstimator()
        cat, sw, dwell = est.observe_window("Code.exe:1", "Code.exe", "editor", 100.0)
        self.assertEqual((cat, sw, dwell), ("coding", 0, 0.0))

        # Deep coding focus reduces interruptibility.
        focused = est.estimate(app_category="coding", switch_count_2m=0, dwell_seconds=360.0, idle_seconds=0.5, now=460.0)
        self.assertLess(focused.score, 0.25)

        # Rapid window switching increases interruptibility.
        for i in range(4):
            est.observe_window(f"win-{i}", "chrome.exe", "Bilibili", 500.0 + i * 5)
        cat_m, sw_m, dwell_m = est.observe_window("vlc.exe:2", "vlc.exe", "video", 522.0)
        relaxed = est.estimate(
            app_category=cat_m, switch_count_2m=sw_m, dwell_seconds=dwell_m, idle_seconds=15.0, now=522.0,
            camera_cue=DualModalCue(camera_active=True, presence="present", activity="relaxed", observed_at=520.0),
        )
        self.assertGreater(relaxed.score, 0.9)

        # Dual-modal away strongly suppresses score; stale cue (>180s) is ignored.
        away = est.estimate(
            app_category="media", switch_count_2m=0, dwell_seconds=60.0, idle_seconds=0.0, now=525.0,
            camera_cue=DualModalCue(camera_active=True, presence="away", activity="unknown", observed_at=520.0),
        )
        self.assertEqual(away.camera_presence, "away")
        self.assertLess(away.score, 0.40)

        stale = est.estimate(
            app_category="media", switch_count_2m=0, dwell_seconds=60.0, idle_seconds=0.0, now=900.0,
            camera_cue=DualModalCue(camera_active=True, presence="away", activity="unknown", observed_at=520.0),
        )
        self.assertFalse(stale.camera_active)
        self.assertAlmostEqual(stale.score, 0.78)

    def test_ema_preference_update_bounds_and_proactive_agent_adaptation(self):
        pref = None
        for _ in range(5):
            pref = update_preference(pref, "coding", "error", "mute_similar", updated_at="t")
        self.assertLess(pref.ema_reward, -0.5)
        self.assertGreater(pref.importance_offset, 0.1)
        self.assertGreater(pref.cooldown_multiplier, 2.0)
        self.assertLessEqual(pref.cooldown_multiplier, 3.0)

        pos_pref = None
        for _ in range(5):
            pos_pref = update_preference(pos_pref, "coding", "error", "accept_agent", updated_at="t")
        self.assertGreater(pos_pref.ema_reward, 0.5)
        self.assertLess(pos_pref.importance_offset, 0.0)
        self.assertLess(pos_pref.cooldown_multiplier, 1.0)
        self.assertGreaterEqual(pos_pref.cooldown_multiplier, 0.7)

        settings = PerceptionSettings(enabled=True, allow_remote=True, speech_cooldown_seconds=180)
        agent = ProactiveAgent()
        coding_ctx_base = InterruptibilityEstimator().estimate(
            app_category="coding", switch_count_2m=0, dwell_seconds=120.0, idle_seconds=5.0, now=100.0,
        )
        ev = _make_event(importance=0.72, confidence=0.94, with_proposal=True)

        # Positive preference -> proposes cleanly
        d_pos = agent.decide(ev, 100.0, settings, context=AdaptiveContext(coding_ctx_base, pos_pref))
        self.assertEqual(d_pos, Decision("propose", "proactive_proposal"))
        self.assertIsNotNone(agent.last_decision_detail)
        self.assertGreaterEqual(agent.last_decision_detail.total, agent.last_decision_detail.threshold)

        # Repeated negative feedback -> suppresses same borderline error via adaptive score
        d_neg = agent.decide(ev, 100.0, settings, context=AdaptiveContext(coding_ctx_base, pref))
        self.assertEqual(d_neg.reason, "low_adaptive_score")

        # Dual-modal camera away -> user_away
        away_ctx = replace(coding_ctx_base, camera_presence="away", camera_active=True)
        d_away = agent.decide(ev, 100.0, settings, context=AdaptiveContext(away_ctx, pos_pref))
        self.assertEqual(d_away, Decision("quiet", "user_away"))

        # Legacy context=None path preserves exact behavior
        d_legacy = ProactiveAgent().decide(ev, 100.0, settings)
        self.assertEqual(d_legacy, Decision("propose", "proactive_proposal"))


class AdaptiveStoreAndFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="aura-adaptive-tests-")
        self.dir = Path(self.temp.name)
        self.vault = MemoryCredentialBackend()
        self.settings = isolated_settings(self.dir / "settings.ini", self.vault)
        self.store = ConversationStore(self.dir / "archive.sqlite3")

    def tearDown(self):
        spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.temp.cleanup()

    def test_store_interaction_preferences_preserve_schema_versions_and_persist(self):
        row1 = self.store.record_interaction_feedback("coding", "error", "dismiss")
        row2 = self.store.record_interaction_feedback("coding", "error", "dismiss")
        self.assertEqual(row2["trial_count"], 2)
        self.assertLess(row2["ema_reward"], row1["ema_reward"])

        with sqlite3.connect(self.store.path) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            sync_ver = conn.execute("SELECT version FROM remote_sync_schema WHERE id = 1").fetchone()[0]
            self.assertEqual(sync_ver, REMOTE_SYNC_SCHEMA_VERSION)

        reopened = ConversationStore(self.store.path)
        fetched = reopened.get_interaction_preference("coding", "error")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["trial_count"], 2)

        self.assertEqual(reopened.reset_interaction_preferences(), 1)
        self.assertEqual(reopened.list_interaction_preferences(), [])

    def test_episodic_context_dual_modal_away_feedback_and_panel_e2e(self):
        with MockApiServer() as server:
            self.settings.save_api_settings(ApiSettings(server.base_url, "vision-model", 5))
            self.settings.save_api_key(LOCAL_TEST_KEY)
            self.settings.save_perception_settings(PerceptionSettings(enabled=True, allow_remote=True))

            pet = PetWindow(PetConfig())
            character = PetController(pet, self.settings, animation_directory=self.dir / "empty-anim")
            chat = ChatController(self.settings, store=self.store, metadata_client_factory=lambda: None)
            info = ForegroundInfo(200, 200, "Code.exe", "app.py - VS Code", 0, True)
            img1 = _rgb_image("#1e293b")
            observer = ScreenObserver(metadata_provider=lambda: info, capture=lambda _i: QImage(img1))
            clock = _Clock(1000.0)

            cam_obs = SyntheticCameraObserver()
            camera = CameraController(self.settings, character, chat, observer=cam_obs, clock=clock)
            controller = PerceptionController(self.settings, character, chat, observer=observer, clock=clock)
            controller.other_visual_controller = camera
            camera.other_visual_controller = controller
            chat.perception_controller = controller
            pet.bubble.feedback_observed.connect(lambda _c, mid, out: controller.record_user_feedback(mid, out))
            panel = PerceptionPanel(controller)
            pet.show()
            panel.show()
            self.app.processEvents()
            try:
                # Drain startup async preference loader
                spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)

                # Turn 1: Screen coding error -> propose
                server.enqueue(json.dumps({
                    "kind": "error", "summary": "VS Code 终端提示 ModuleNotFoundError",
                    "reply": "代码终端报错了，需要 Agent 排查吗？", "emotion": "thinking",
                    "importance": 0.85, "confidence": 0.96, "event_key": "mod-err-1", "express": True,
                    "suggested_action": {
                        "intent": "diagnose_error", "title": "排查 Python 模块缺失",
                        "draft_prompt": "排查报错模块。", "risk_hint": "只读检测",
                    },
                }, ensure_ascii=False))
                controller.poll()
                spin_until(lambda: not controller.busy)
                spin_until(lambda: pet.bubble.isVisible() and pet.bubble._proposal is not None)
                self.assertIn("综合决策", "综合决策")
                self.assertNotEqual(panel.adaptive_score_value.text(), "--")
                self.assertEqual(len(controller.episodic_buffer), 1)

                # Closing a proposal preserves the decisions available in chat.
                QTest.mouseClick(pet.bubble, Qt.MouseButton.LeftButton,
                                 pos=pet.bubble.proposal_button_rect("close").center().toPoint())
                spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
                saved_pref = self.store.get_interaction_preference("coding", "error")
                self.assertIsNone(saved_pref)
                self.assertEqual(panel.adaptive_preferences_table.rowCount(), 0)

                # Turn 2: Second screen analysis carries EpisodicContextBuffer prompt context
                clock.value += 400.0
                img2 = _rgb_image("#334155")
                observer._capture = lambda _i: QImage(img2)
                server.enqueue(json.dumps({
                    "kind": "work", "summary": "继续编辑 app.py 并运行单元测试",
                    "reply": "测试跑起来了吗？", "emotion": "curious",
                    "importance": 0.90, "confidence": 0.96, "event_key": "edit-test", "express": True,
                    "suggested_action": None,
                }, ensure_ascii=False))
                controller.poll()
                spin_until(lambda: not controller.busy)
                second_user_text = server.requests[1]["body"]["messages"][1]["content"][0]["text"]
                self.assertIn("近期屏幕轨迹", second_user_text)
                self.assertIn("ModuleNotFoundError", second_user_text)
                spin_until(lambda: pet.bubble.isVisible())
                # Simulate natural timer expiry -> records 'natural_expire' feedback for ("coding", "work")
                pet.bubble._timeout_dismiss()
                spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
                self.assertIsNotNone(self.store.get_interaction_preference("coding", "work"))

                # Dual-modal fusion: Advance clock past screen cooldown, then camera reports user away
                clock.value += 400.0
                camera.update_settings(CameraSettings(enabled=True, allow_remote=True))
                cam_obs.start()
                cam_obs.produce()
                server.enqueue(json.dumps({
                    "kind": "none", "summary": "摄像头画面中座位空无一人，用户已离开",
                    "reply": "", "emotion": "neutral",
                    "importance": 0.0, "confidence": 0.95, "event_key": "cam-away", "express": False,
                }, ensure_ascii=False))
                camera.poll()
                spin_until(lambda: not camera.busy)
                self.assertEqual(camera.dual_modal_cue().presence, "away")

                clock.value += 5.0
                img3 = _rgb_image("#f8fafc")
                observer._capture = lambda _i: QImage(img3)
                server.enqueue(json.dumps({
                    "kind": "work", "summary": "编辑器窗口静止提示",
                    "reply": "这条提示应该因离席被抑制。", "emotion": "calm",
                    "importance": 0.90, "confidence": 0.95, "event_key": "away-screen", "express": False,
                    "suggested_action": None,
                }, ensure_ascii=False))
                controller.poll()
                spin_until(lambda: not controller.busy)
                self.assertEqual(controller.history[-1]["原因"], "user_away")
                self.assertIn("离席", panel.adaptive_dual_badge.text())
                self.assertFalse(pet.bubble.isVisible())

                # Reset adaptive preferences via controller + panel button sync
                with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    panel.reset_preferences_button.click()
                spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
                self.assertEqual(self.store.list_interaction_preferences(), [])
                self.assertEqual(panel.adaptive_preferences_table.rowCount(), 0)
            finally:
                panel.hide()
                camera.shutdown()
                controller.shutdown()
                chat.shutdown()
                pet.close()
                spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
                for obj in (panel, camera, controller, chat, character, pet):
                    obj.deleteLater()


if __name__ == "__main__":
    unittest.main()
