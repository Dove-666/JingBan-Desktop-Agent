"""Comprehensive tests for 改 1 (3-layer visual pre-filter funnel & dHash dedup)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from PySide6.QtCore import QEvent, QThreadPool
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from desktop_pet.chat_controller import ChatController
from desktop_pet.config import PetConfig
from desktop_pet.perception.change_detector import (
    ChangeDetector,
    compute_dhash,
    hamming_distance,
    normalize_window_title,
)
from desktop_pet.perception.controller import PerceptionController
from desktop_pet.perception.event_deduplicator import EventDeduplicator
from desktop_pet.perception.screen_observer import ForegroundInfo, ScreenObserver
from desktop_pet.perception.settings import PerceptionSettings
from desktop_pet.pet_controller import PetController
from desktop_pet.pet_window import PetWindow
from desktop_pet.settings_manager import ApiSettings
from desktop_pet.ui.perception_panel import PerceptionPanel
from tests.mock_api import MockApiServer
from tests.test_application import (
    LOCAL_TEST_KEY,
    MemoryCredentialBackend,
    isolated_settings,
    spin_until,
)


def _solid_image(color: str = "#111827", width: int = 320, height: int = 180) -> QImage:
    img = QImage(width, height, QImage.Format.Format_RGB32)
    img.fill(QColor(color))
    return img


def _structured_ui_image(*, scroll_y: int = 0, accent: str = "#38bdf8",
                         corner_flash: bool = False, alt_layout: bool = False) -> QImage:
    """Render a deterministic rich-gradient synthetic UI frame for dHash & 4x4 grid tests."""
    img = QImage(320, 180, QImage.Format.Format_RGB32)
    img.fill(QColor("#0f172a"))
    painter = QPainter(img)
    # Left dark sidebar vs brighter editor canvas gives strong horizontal dHash gradients.
    painter.fillRect(0, 0, 72, 180, QColor("#020617" if not alt_layout else "#1e1b4b"))
    painter.fillRect(72, 0, 248, 28, QColor("#1e293b"))
    painter.fillRect(90, 8, 120, 10, QColor(accent))

    if not alt_layout:
        # Stacked high-contrast content blocks whose positions shift only slightly when scrolled.
        for idx in range(5):
            y = 40 + idx * 26 - scroll_y
            painter.fillRect(92, y, 200, 16, QColor("#e2e8f0" if idx % 2 == 0 else "#94a3b8"))
            painter.fillRect(92, y + 4, 60, 8, QColor("#38bdf8"))
    else:
        # Completely inverted layout (bright right column + center modal) for structural mismatch.
        painter.fillRect(100, 36, 180, 128, QColor("#f8fafc"))
        painter.fillRect(116, 52, 148, 36, QColor("#ef4444"))
        painter.fillRect(220, 108, 44, 40, QColor("#22c55e"))

    if corner_flash:
        # Bright overlay affecting only bottom-right 2x1 cells (< 2 cells in 4x4 grid).
        painter.fillRect(256, 140, 64, 40, QColor("#ffffff"))
    painter.end()
    return img


def _corner_motion_image(active_corner: bool = False, multi_cell: bool = False) -> QImage:
    """Create a non-black frame where changing corner produces MAD >= 0.08 within 2 cells."""
    img = QImage(320, 180, QImage.Format.Format_RGB32)
    img.fill(QColor("#334155"))
    painter = QPainter(img)
    if active_corner:
        # Bottom-right 2 cells (cols 2-3, row 3 => x: 160..320, y: 135..180 = 2/16 of area):
        # 12.5% area * ~0.73 delta = ~0.091 global MAD (> 0.08 threshold) in strictly 2 cells!
        painter.fillRect(160, 135, 160, 45, QColor("#ffffff"))
    if multi_cell:
        # Spread bright panels across >= 6 cells
        painter.fillRect(20, 20, 280, 95, QColor("#ffffff"))
    painter.end()
    return img


class VisualFunnelPureTests(unittest.TestCase):
    def test_window_title_normalization_and_semantic_title_gate(self):
        self.assertEqual(normalize_window_title("*main.py - VS Code"), "main.py - vs code")
        self.assertEqual(normalize_window_title("(12) Slack | #dev 14:22"), "slack | #dev")
        self.assertEqual(normalize_window_title("• report.pdf 75% [3]"), "report.pdf")
        self.assertNotEqual(normalize_window_title("GitHub PR #5"), normalize_window_title("GitHub PR #6"))

        detector = ChangeDetector(threshold=0.08, title_jitter_seconds=2.0)
        base = _structured_ui_image()
        detector.accept(base, "Code.exe:1", window_title="app.py - VS Code", now=100.0)

        # Subtle pixel tweak (MAD ~0.045 < 0.08): noise-only title update stays filtered
        subtle = _structured_ui_image(accent="#f59e0b")
        res_noise = detector.evaluate(subtle, "Code.exe:1", window_title="*app.py - VS Code (2)", now=110.0)
        self.assertFalse(res_noise.changed)
        self.assertEqual(res_noise.reason, "stable")

        # Real semantic tab change passes Layer 1 even if visual change is below standard 0.08
        subtle_panel = QImage(base)
        painter = QPainter(subtle_panel)
        painter.fillRect(90, 40, 180, 42, QColor("#475569"))
        painter.end()
        # Rapid jitter (< 2.0s) still suppressed as non-semantic
        res_jitter = detector.evaluate(subtle_panel, "Code.exe:1", window_title="test_app.py - VS Code", now=101.0)
        self.assertFalse(res_jitter.changed)
        # After 2.0s jitter window, semantic title switch passes Layer 1
        res_tab = detector.evaluate(subtle_panel, "Code.exe:1", window_title="test_app.py - VS Code", now=110.0)
        self.assertTrue(res_tab.changed)
        self.assertEqual(res_tab.reason, "title_changed")
        self.assertEqual(res_tab.funnel_layer, "metadata")

    def test_spatial_grid_suppresses_localized_corner_motion_but_passes_global_change(self):
        detector = ChangeDetector(threshold=0.08, max_localized_cells=2)
        base = _corner_motion_image(active_corner=False)
        detector.accept(base, "vlc.exe:1", window_title="lecture.mp4", now=100.0)

        corner = _corner_motion_image(active_corner=True)
        res_local = detector.evaluate(corner, "vlc.exe:1", window_title="lecture.mp4 01:23", now=120.0)
        self.assertFalse(res_local.changed)
        self.assertEqual(res_local.reason, "localized_motion")
        self.assertEqual(res_local.funnel_layer, "spatial_grid")
        self.assertGreaterEqual(res_local.score, 0.08)
        self.assertLessEqual(res_local.active_cells, 2)
        self.assertEqual(res_local.total_cells, 16)

        wide = _corner_motion_image(multi_cell=True)
        res_wide = detector.evaluate(wide, "vlc.exe:1", window_title="lecture.mp4 01:30", now=130.0)
        self.assertTrue(res_wide.changed)
        self.assertEqual(res_wide.reason, "scene_changed")
        self.assertGreater(res_wide.active_cells, 2)

    def test_dhash_guards_solid_frames_and_suppresses_micro_scroll(self):
        h_solid, hex_solid, usable_solid = compute_dhash(_solid_image("#1e293b"))
        self.assertFalse(usable_solid)
        self.assertEqual(len(hex_solid), 16)
        self.assertGreaterEqual(h_solid, 0)

        ui_a = _structured_ui_image(scroll_y=0)
        ui_scroll = _structured_ui_image(scroll_y=3)
        ui_alt = _structured_ui_image(alt_layout=True)

        ha, _, ua = compute_dhash(ui_a)
        hb, _, ub = compute_dhash(ui_scroll)
        hc, _, uc = compute_dhash(ui_alt)
        self.assertTrue(ua and ub and uc)
        self.assertLessEqual(hamming_distance(ha, hb), 5)
        self.assertGreater(hamming_distance(ha, hc), 5)

        # Force high MAD (~0.10-0.16) on small scroll shift by also shifting contrast slightly
        detector = ChangeDetector(threshold=0.05)
        detector.accept(ui_a, "chrome.exe:1", window_title="SE Paper - Reader", now=100.0)
        res_scroll = detector.evaluate(ui_scroll, "chrome.exe:1", window_title="SE Paper - Reader", now=120.0)
        self.assertFalse(res_scroll.changed)
        self.assertIn(res_scroll.reason, ("perceptual_similar", "stable"))

        res_alt = detector.evaluate(ui_alt, "chrome.exe:1", window_title="SE Paper - Reader", now=130.0)
        self.assertTrue(res_alt.changed)
        self.assertEqual(res_alt.reason, "scene_changed")

    def test_deduplicator_perceptual_frame_ttl_lru_and_reset(self):
        dedup = EventDeduplicator(max_entries=2, ttl_seconds=100.0)
        dedup.remember_frame("code.exe:1|main.py", 0b10101010, (20, 30, 40), now=10.0)
        dedup.remember_frame("chrome.exe:2|docs", 0b11110000, (200, 200, 210), now=20.0)

        # Near hash (distance = 1 <= 5) + similar RGB hits scope
        self.assertTrue(dedup.is_similar_frame("CODE.EXE:1|main.py", 0b10101011, (24, 30, 42), now=30.0))
        # Different scope misses even with exact hash
        self.assertFalse(dedup.is_similar_frame("code.exe:1|other.py", 0b10101010, (20, 30, 40), now=30.0))
        # Major brightness difference misses even with matching hash
        self.assertFalse(dedup.is_similar_frame("code.exe:1|main.py", 0b10101010, (120, 120, 120), now=30.0))

        # Adding 3rd entry evicts LRU ("chrome.exe:2|docs" because "code.exe:1|main.py" was touched at t=30)
        dedup.remember_frame("vlc.exe:3|clip", 0b00001111, (10, 10, 10), now=40.0)
        self.assertFalse(dedup.is_similar_frame("chrome.exe:2|docs", 0b11110000, (200, 200, 210), now=45.0))
        self.assertTrue(dedup.is_similar_frame("code.exe:1|main.py", 0b10101010, (20, 30, 40), now=45.0))

        # Expires cleanly past TTL without extension
        self.assertFalse(dedup.is_similar_frame("code.exe:1|main.py", 0b10101010, (20, 30, 40), now=115.0))

        dedup.remember_frame("a|b", 12345, (10, 10, 10), now=200.0)
        dedup.reset()
        self.assertFalse(dedup.is_similar_frame("a|b", 12345, (10, 10, 10), now=201.0))


class VisualFunnelControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="aura-funnel-test-")
        self.dir = Path(self.temp.name)
        self.settings = isolated_settings(self.dir / "settings.ini", MemoryCredentialBackend())

    def tearDown(self):
        spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.temp.cleanup()

    def test_controller_funnel_saves_redundant_vlm_calls_and_updates_panel(self):
        with MockApiServer() as server:
            self.settings.save_api_settings(ApiSettings(server.base_url, "vision-model", 5))
            self.settings.save_api_key(LOCAL_TEST_KEY)
            self.settings.save_perception_settings(PerceptionSettings(
                enabled=True, allow_remote=True, analysis_interval_seconds=30,
            ))
            pet = PetWindow(PetConfig())
            character = PetController(pet, self.settings, animation_directory=self.dir / "empty-anim")
            chat = ChatController(self.settings, metadata_client_factory=lambda: None)

            clock_now = [1000.0]
            info_box = [ForegroundInfo(101, 101, "Code.exe", "main.py - AURA", 5.0, True)]
            img_base = _structured_ui_image(scroll_y=0)
            img_corner = _corner_motion_image(active_corner=True)
            frame_box = [img_base]

            observer = ScreenObserver(
                metadata_provider=lambda: info_box[0],
                capture=lambda _i: QImage(frame_box[0]),
            )
            controller = PerceptionController(
                self.settings, character, chat, observer=observer, clock=lambda: clock_now[0],
            )
            panel = PerceptionPanel(controller)
            try:
                # Poll 1: Initial Code.exe structured UI frame -> calls VLM (#1)
                server.enqueue(json.dumps({
                    "kind": "work", "summary": "正在编辑 main.py",
                    "reply": "", "emotion": "neutral",
                    "importance": 0.2, "confidence": 0.9, "event_key": "edit-main", "express": False,
                }, ensure_ascii=False))
                controller.poll()
                spin_until(lambda: not controller.busy)
                self.assertEqual(len(server.requests), 1)
                self.assertEqual(controller.details["预筛选层级"], "元数据语义门")
                self.assertEqual(controller.details["活跃网格"], "0/16")

                # Poll 2: Localized corner motion on VLC player after switching baseline to VLC
                clock_now[0] += 60.0
                info_box[0] = ForegroundInfo(202, 202, "vlc.exe", "course.mp4", 5.0, True)
                frame_box[0] = _corner_motion_image(active_corner=False)
                server.enqueue(json.dumps({
                    "kind": "media", "summary": "播放课程视频",
                    "reply": "", "emotion": "calm",
                    "importance": 0.2, "confidence": 0.9, "event_key": "play-vid", "express": False,
                }, ensure_ascii=False))
                controller.poll()
                spin_until(lambda: not controller.busy)
                self.assertEqual(len(server.requests), 2)

                # Progress bar corner pops up (>0.08 global MAD, <=2 active cells) -> BLOCKED by Layer 2
                clock_now[0] += 60.0
                frame_box[0] = img_corner
                controller.poll()
                self.assertFalse(controller.busy)
                self.assertEqual(len(server.requests), 2)
                self.assertEqual(controller._funnel_stats["filtered_localized"], 1)
                self.assertEqual(panel.adaptive_funnel_badge.text(), "4×4 网格拦截微动")

                # Poll 4: Switch back to Code.exe with near-identical micro-scrolled frame -> BLOCKED by Layer 3 frame dedup
                clock_now[0] += 60.0
                info_box[0] = ForegroundInfo(101, 101, "Code.exe", "(2) main.py - AURA 20:15", 5.0, True)
                frame_box[0] = _structured_ui_image(scroll_y=3)
                controller.poll()
                self.assertFalse(controller.busy)
                self.assertEqual(len(server.requests), 2)
                self.assertEqual(controller._funnel_stats["filtered_perceptual"], 1)
                self.assertEqual(panel.adaptive_funnel_savings_label.text(), "本地拦截 2 / 4 次 (50%)")

                snap = controller.adaptive_snapshot()["funnel"]
                self.assertAlmostEqual(snap["saved_ratio"], 0.5)

                controller.reset_session()
                self.assertEqual(controller._funnel_stats["evaluated"], 0)
                self.assertEqual(panel.adaptive_funnel_savings_label.text(), "本地拦截 0 / 0 次")
            finally:
                panel.hide()
                controller.shutdown()
                chat.shutdown()
                pet.close()
                spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
                for obj in (panel, controller, chat, character, pet):
                    obj.deleteLater()


if __name__ == "__main__":
    unittest.main()
