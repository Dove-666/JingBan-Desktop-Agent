"""Render the native perception review using synthetic pixels and no network or devices."""

import argparse
from dataclasses import replace
import os
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

from desktop_pet.animation_controller import AnimationState
from desktop_pet.config import PetConfig
from desktop_pet.pet_window import PetWindow
from desktop_pet.perception.controller import PerceptionController
from desktop_pet.perception.decision_replay import DecisionReplay
from desktop_pet.ui.perception_panel import PerceptionPanel
from desktop_pet.ui.styles import PANEL_STYLE
from desktop_pet.ui.theme import ThemeManager, style_widget
from tests.test_perception_decision_review import alert_frame
from tests.test_perception_integration import SyntheticScene, synthetic_image
from tests.test_perception_permissions import PermissionStore, QuietChat


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    directory = parser.parse_args().output
    directory.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication([])
    if not QFontDatabase.families():
        font_dir = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        for filename in ("msyh.ttc", "msyhbd.ttc"):
            QFontDatabase.addApplicationFont(str(font_dir / filename))
    if "Microsoft YaHei UI" in QFontDatabase.families():
        app.setFont(QFont("Microsoft YaHei UI", 9))
    scene = SyntheticScene()
    scene.info = replace(scene.info, process_name="code.exe", title="本地合成示例 · 编辑器")
    scene.image = synthetic_image("#f4f4f4")
    chat = QuietChat()
    chat.record_screen_comment = lambda *args, **kwargs: {"message_id": "example", "content": "查看报错", "emotion": "neutral"}
    pet = SimpleNamespace(pet=SimpleNamespace(animation=SimpleNamespace(state=AnimationState.IDLE)),
                          play_motion=lambda *args: None, respond=lambda *args, **kwargs: None)
    manager = PermissionStore()
    theme = ThemeManager(manager)
    controller = PerceptionController(manager, pet, chat, observer=scene.observer(), clock=lambda: 100)
    controller._timer.stop()
    controller.observe_now()
    key = f"{scene.info.process_name}:{scene.info.hwnd}"
    controller.detector.accept(scene.image, key, now=60)
    scene.image = alert_frame()
    controller.detector.evaluate(scene.image, key, now=80)
    controller.observe_now()
    change = controller._last_change
    controller._pending = (controller._last_observation, key, change.fingerprint, False, 0,
                           chat.current_conversation_id, "2026-12-02T10:00:00+08:00")
    controller._pending_change = change
    controller._finished(controller._request_id, DecisionReplay.example().event, "")
    controller._screen_comment_finished({"message_id": "example", "content": "查看报错", "emotion": "neutral"}, "")
    panel = PerceptionPanel(controller)
    style_widget(panel, PANEL_STYLE)
    panel.resize(800, 940)
    panel.show()
    panel.replay_section.setExpanded(True)
    panel.replay.source.setCurrentIndex(1)
    panel.evidence_section.setExpanded(True)
    character = PetWindow(PetConfig())
    character.refresh_timer.stop()
    character.show()
    proposal = {"conversation_id": "sample", "message_id": "sample", "source_kind": "screen", "event_type": "error",
                "proposal": {"status": "pending", "title": "一起排查构建失败", "risk_hint": "确认后可检查你选择的文件"}}
    for name in ("light", "dark"):
        theme.set_theme(name, persist=False)
        character.bubble.say("这条报错连续出现了两次，要看看排查方案吗？", 16000, conversation_link=proposal)
        app.processEvents()
        assert panel.adaptive_card.grab().save(str(directory / f"decision-{name}.png"))
        assert panel.grab().save(str(directory / f"permissions-{name}.png"))
        assert character.bubble.grab().save(str(directory / f"proposal-{name}.png"))
    panel.resize(540, 780)
    app.processEvents()
    viewport, content = panel.scroll.viewport().width(), panel.scroll.widget().width()
    print(f"Narrow viewport {viewport}, content {content}, maximum horizontal scroll {panel.scroll.horizontalScrollBar().maximum()}")
    assert content <= viewport
    assert panel.adaptive_card.grab().save(str(directory / "decision-narrow.png"))
    panel.close()
    character.close()
    controller.shutdown()
    theme.dispose()


if __name__ == "__main__":
    main()
