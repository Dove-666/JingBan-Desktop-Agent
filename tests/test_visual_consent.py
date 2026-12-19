"""Visual consent boundaries with an isolated application, simulated camera and loopback API."""

from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PySide6.QtCore import QEvent, QThreadPool
from PySide6.QtWidgets import QApplication, QMessageBox

from desktop_pet.application_controller import ApplicationController
from desktop_pet.api_client import ApiClient, ApiError
from desktop_pet.config import PetConfig
from desktop_pet.perception.camera_controller import CameraController
from desktop_pet.perception.context_analyzer import ContextAnalyzer
from desktop_pet.perception.settings import CameraSettings, PerceptionSettings
from desktop_pet.settings_manager import ApiSettings, CredentialStore, SettingsManager
from desktop_pet.ui.camera_panel import CameraPanel
from desktop_pet.ui.perception_panel import PerceptionPanel
from tests.mock_api import MockApiServer
from tests.test_application import LOCAL_TEST_KEY, MemoryCredentialBackend, spin_until
from tests.test_camera_controller import SyntheticCameraObserver
from tests.test_perception_integration import AdjustableClock, SyntheticScene, event_json
from tests.test_perception_permissions import ControlledAnalyzer


class VisualConsentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="aura-visual-")
        self.addCleanup(directory.cleanup)
        self.profile = Path(directory.name)
        self.vault = MemoryCredentialBackend()
        self.manager = self.make_manager()
        self.scene = SyntheticScene()
        self.camera = SyntheticCameraObserver()
        self.clock = AdjustableClock()
        self.sessions = []
        self.panels = []

    def make_manager(self):
        return SettingsManager(profile_dir=self.profile, credential_store=CredentialStore(backend=self.vault))

    def launch(self):
        manager = self.make_manager()
        with patch("desktop_pet.application_controller.CameraController",
                   side_effect=lambda *a, **k: CameraController(*a, observer=self.camera, **k)):
            session = ApplicationController(PetConfig(profile_dir=self.profile), settings=manager)
        self.sessions.append(session)
        session.pet_controller.asset_player.directory = self.profile / "empty-animations"
        session.perception.observer = self.scene.observer()
        session.perception._clock = session.camera._clock = self.clock
        session.show()
        self.app.processEvents()
        self.assertEqual(Path(manager.config_path).parent, self.profile)
        self.assertTrue(Path(session.chat.store.path).is_relative_to(self.profile))
        return session

    def tearDown(self):
        for session in self.sessions:
            session.shutdown()
        spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
        for session in self.sessions:
            session.pet.deleteLater()
            session.deleteLater()
        for panel in self.panels:
            panel.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def configure(self, server, *, timeout=5):
        self.manager.save_api_settings(ApiSettings(server.base_url, "fixture", timeout))
        self.manager.save_api_key(LOCAL_TEST_KEY)

    def test_A01_api_alone_never_opts_in(self):
        with MockApiServer() as server:
            self.configure(server)
            session = self.launch()
            for cls, controller in ((PerceptionPanel, session.perception), (CameraPanel, session.camera)):
                panel = cls(controller)
                self.panels.append(panel)
                self.assertFalse(controller.settings.enabled)
                self.assertFalse(controller.settings.allow_remote)
                self.assertFalse(panel.remote_checkbox.isChecked())
                self.assertFalse(controller.poll())
            self.assertFalse(self.panels[0].enabled_checkbox.isChecked())
            self.assertFalse(self.panels[1].enabled_button.isChecked())
            self.assertEqual((self.scene.capture_calls, self.camera.starts), (0, []))
            self.assertEqual((server.requests, server.metadata_requests), ([], []))

    def test_A02_legacy_off_survives_startup_and_restart(self):
        with MockApiServer() as server:
            self.configure(server)
            for prefix in ("perception", "camera"):
                self.manager._settings.setValue(prefix + "/enabled", False)
                self.manager._settings.setValue(prefix + "/allow_remote", False)
            self.manager._settings.sync()
            for _ in range(2):
                self.camera = SyntheticCameraObserver()
                session = self.launch()
                for controller in (session.perception, session.camera):
                    self.assertFalse(controller.settings.enabled)
                    self.assertFalse(controller._timer.isActive())
                    self.assertFalse(controller.poll())
                self.assertEqual(self.camera.starts, [])
                session.shutdown()
            self.assertEqual(self.scene.capture_calls, 0)
            self.assertEqual((server.requests, server.metadata_requests), ([], []))

    def test_A03_both_sources_bound_to_confirmed_service_across_restart(self):
        with MockApiServer() as first, MockApiServer() as second:
            # The first SDK import shares the HTTP deadline. Allow for cold startup.
            self.configure(first, timeout=15)
            session = self.launch()
            screen, camera = session.perception, session.camera
            self.assertTrue(screen.update_settings(PerceptionSettings(enabled=True, allow_remote=True)))
            self.assertTrue(camera.set_enabled(True, allow_remote=True))
            screen._timer.stop()
            camera._timer.stop()
            for index, ctrl in enumerate((screen, camera), 1):
                first.enqueue(event_json(kind="none", reply=""))
                self.camera.produce()
                self.assertTrue(ctrl.poll(), (ctrl.source_kind, ctrl.status))
                spin_until(lambda: not ctrl.busy, timeout=20)
                self.assertFalse(ctrl._analysis_error, (ctrl.source_kind, ctrl.status))
                self.assertEqual(len(first.requests), index, (ctrl.source_kind, ctrl.status))
            self.assertFalse(first.metadata_requests)
            session.settings.save_api_settings(ApiSettings(second.base_url, "fixture"))
            self.scene.change()
            self.clock.advance(65)
            self.camera.produce()
            for ctrl in (screen, camera):
                ctrl._timer.stop()
                second.enqueue(event_json(kind="none", reply=""))
                ctrl.observe_now()
                ctrl.comment_current_preview()
                spin_until(lambda: not ctrl.busy)
            self.assertEqual(len(second.requests), 0)
            session.shutdown()
            self.camera = SyntheticCameraObserver()
            next_session = self.launch()
            self.camera.produce()
            for ctrl in (next_session.perception, next_session.camera):
                ctrl._timer.stop()
                ctrl.poll()
                spin_until(lambda: not ctrl.busy)
                self.assertFalse(ctrl.runtime_snapshot()["allowRemote"])
            self.assertEqual((second.requests, second.metadata_requests), ([], []))

    def test_A03_legacy_explicit_default_port_keeps_the_same_authorized_service(self):
        address = "https://fixture.invalid:443"
        self.manager.save_api_settings(ApiSettings(address + "/v1", "fixture", 5))
        self.manager.save_api_key(LOCAL_TEST_KEY)
        for prefix in ("perception", "camera"):
            self.manager._settings.setValue(prefix + "/enabled", True)
            self.manager._settings.setValue(prefix + "/allow_remote", True)
            self.manager._settings.setValue(prefix + "/remote_origin", address)
        self.manager._settings.sync()
        session = self.launch()
        session.settings.save_api_settings(ApiSettings("https://fixture.invalid/v1", "same-gateway"))
        for source in (session.perception, session.camera):
            source._timer.stop()
            self.assertTrue(source.remote_authorized)
            analyzer = ControlledAnalyzer()
            analyzer.release.set()
            source._analyzer_factory = lambda: analyzer
            self.camera.produce()
            self.assertTrue(source.poll())
            spin_until(lambda: not source.busy)
            self.assertTrue(analyzer.started.is_set())
        session.settings.save_api_settings(ApiSettings(address + "/different/v1", "fixture"))
        self.assertFalse(session.perception.remote_authorized or session.camera.remote_authorized)

    def test_A03_legacy_unbound_grant_does_not_follow_api_or_parameter_edits(self):
        with MockApiServer() as server:
            self.configure(server)
            for prefix in ("perception", "camera"):
                self.manager._settings.setValue(prefix + "/enabled", True)
                self.manager._settings.setValue(prefix + "/allow_remote", True)
            self.manager._settings.sync()
            session = self.launch()
            self.camera.produce()
            for ctrl in (session.perception, session.camera):
                self.assertFalse(ctrl.remote_authorized)
                self.assertTrue(ctrl.update_settings(replace(ctrl.settings, analysis_interval_seconds=90)))
                self.assertFalse(ctrl._settings_loader().remote_origin)
                ctrl.poll()
                self.assertFalse(ctrl.busy)
            self.assertEqual(server.requests, [])

    def test_A03_panels_recheck_approval_and_preserve_unrelated_drafts(self):
        with MockApiServer() as first, MockApiServer() as second:
            self.configure(first)
            session = self.launch()
            panel = PerceptionPanel(session.perception)
            camera = CameraPanel(session.camera)
            self.panels.extend((panel, camera))
            panel.enabled_checkbox.setChecked(True)
            panel.observation_interval_input.setValue(23)
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                panel.remote_checkbox.setChecked(True)
                camera.remote_checkbox.setChecked(True)
            session.settings.save_api_settings(ApiSettings(second.base_url, "fixture"))
            for form in self.panels:
                self.assertFalse(form.remote_checkbox.isChecked())
                self.assertIn(second.base_url.removesuffix("/v1"), form.consent_hint.text())
                self.assertNotIn(LOCAL_TEST_KEY, form.consent_hint.text())
            self.assertEqual(panel.observation_interval_input.value(), 23)
            panel.save_button.click()
            self.assertFalse(session.perception.remote_authorized)
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                panel.remote_checkbox.setChecked(True)
                panel.save_button.click()
                self.assertTrue(session.perception.remote_authorized)
                self.assertFalse(session.camera.remote_authorized)
                camera.remote_checkbox.setChecked(True)
            self.assertTrue(session.camera.remote_authorized)
            for ctrl in (session.perception, session.camera):
                self.assertEqual(ctrl._settings_loader().remote_origin, second.base_url.removesuffix("/v1"))
            self.assertFalse(first.requests or second.requests)

    def test_A03_visual_transport_never_forwards_a_redirected_frame(self):
        with MockApiServer() as second:
            class Redirect(BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

                def do_POST(self):
                    self.rfile.read(int(self.headers["Content-Length"]))
                    self.send_response(307)
                    self.send_header("Location", second.base_url + "/chat/completions")
                    self.end_headers()

            with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as first:
                worker = threading.Thread(target=first.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
                worker.start()
                second.enqueue(event_json())
                analyzer = ContextAnalyzer()
                try:
                    obs = self.scene.observer().observe(PerceptionSettings(enabled=True))
                    config = ApiSettings(f"http://127.0.0.1:{first.server_port}/v1", "fixture", 5)
                    rejected = False
                    try:
                        analyzer.analyze(obs, config, LOCAL_TEST_KEY)
                    except ApiError:
                        rejected = True
                    self.assertEqual(len(second.requests), 0)
                    self.assertTrue(rejected)
                    with self.assertRaises(ApiError):
                        ApiClient().complete_context(config, LOCAL_TEST_KEY,
                            [{"role": "user", "content": "合成画面摘要"}],
                            visual_grants=(threading.Event(),), on_delta=lambda _: None)
                    self.assertFalse(second.requests)
                finally:
                    analyzer.shutdown()
                    first.shutdown()
                    worker.join(timeout=2)

    def test_A04_switch_during_analysis_drops_result_before_any_followup(self):
        with MockApiServer() as first, MockApiServer() as second:
            self.configure(first)
            session = self.launch()
            ctrl = session.perception
            self.assertTrue(ctrl.update_settings(PerceptionSettings(enabled=True, allow_remote=True)))
            analyzer = ControlledAnalyzer()
            ctrl._analyzer_factory = lambda: analyzer
            ctrl.poll()
            spin_until(analyzer.started.is_set)
            session.settings.save_api_settings(ApiSettings(second.base_url, "fixture"))
            analyzer.release.set()
            spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0 and not ctrl.busy)
            self.app.processEvents()
            self.assertFalse(session.pet.bubble.isVisible())
            self.assertEqual(session.chat.messages, [])
            self.assertFalse(ctrl._preferences)
            self.assertFalse(second.requests or second.metadata_requests)

    def _saved_visual_turn(self, service):
        self.configure(service)
        session = self.launch()
        screen = session.perception
        self.assertTrue(screen.update_settings(PerceptionSettings(enabled=True, allow_remote=True)))
        screen._timer.stop()
        service.enqueue(event_json(reply="合成视觉内容V123", importance=1))
        self.assertTrue(screen.poll())
        spin_until(lambda: not screen.busy and not session.chat._runner._tasks)
        self.assertEqual(len(session.chat.messages), 1)
        return session

    def _check_plain_text(self, session, service, *, permitted=False):
        event_id = session.chat.messages[0]["screen_event_id"]
        service.enqueue('{"reply":"纯文字可以继续","emotion":"neutral"}')
        self.assertTrue(session.chat.send("合成普通文字问题"))
        spin_until(lambda: not session.chat.busy and not session.chat._runner._tasks)
        self.assertEqual(session.chat.messages[-1]["content"], "纯文字可以继续")
        body = json.dumps(service.requests[-1]["body"], ensure_ascii=False)
        self.assertIn("合成普通文字问题", body)
        for marker in ("合成视觉内容V123", "合成画面出现新图表", event_id):
            self.assertEqual(marker in body, permitted, "visual context in ordinary text")
        self.assertNotIn("image_url", body)
        self.assertFalse(service.metadata_requests)
        self.assertEqual(session.chat.messages[0]["source"], "proactive_screen")

    def test_A03_new_service_does_not_inherit_automatic_visual_text_context(self):
        with MockApiServer() as first, MockApiServer() as second:
            session = self._saved_visual_turn(first)
            session.settings.save_api_settings(ApiSettings(second.base_url, "fixture"))
            self._check_plain_text(session, second)
            self.assertEqual((len(first.requests), len(second.requests)), (1, 1))

    def test_A03_pending_card_cannot_resend_an_old_summary_to_another_service(self):
        from tests.test_proactive_proposal_flow import _proposal_payload
        with MockApiServer() as first, MockApiServer() as second:
            session = self._saved_visual_turn(first)
            chat = session.chat
            cid = chat.current_conversation_id
            ref = chat.record_screen_comment(cid, "合成提案", event_id="proposal-A",
                                             app_name="Code.exe", context_summary="合成报错A",
                                             event_type="error", proposal=_proposal_payload())
            spin_until(lambda: not chat._runner._tasks)
            mid = ref["message_id"]
            session.settings.save_api_settings(ApiSettings(second.base_url, "fixture"))
            for choice in ("explain", "agent"):
                self.assertFalse(chat.respond_to_proactive_proposal(cid, mid, choice)["ok"])
            self.assertFalse(chat.busy)
            self.assertFalse(second.requests)
            self.assertEqual(chat.store.list_interaction_preferences(), [])
            self.assertTrue(chat.respond_to_proactive_proposal(cid, mid, "dismiss")["ok"])
            self.assertFalse(second.requests)

    def test_A03_same_gateway_different_path_requires_its_own_consent(self):
        with MockApiServer() as server:
            self.configure(server)
            session = self.launch()
            for source, config in ((session.perception, PerceptionSettings), (session.camera, CameraSettings)):
                self.assertTrue(source.update_settings(config(enabled=True, allow_remote=True)))
                source._timer.stop()
            session.settings.save_api_settings(ApiSettings(server.base_url + "/", "other-model"))
            self.assertTrue(session.perception.remote_authorized and session.camera.remote_authorized)
            path = server.base_url.removesuffix("/v1") + "/another-service/v1"
            session.settings.save_api_settings(ApiSettings(path, "fixture"))
            self.assertFalse(session.perception.remote_authorized or session.camera.remote_authorized)
            self.assertNotIn("another-service", session.perception.remote_origin())
            session.perception.poll()
            session.camera.poll()
            self.assertFalse(server.requests)
            self.assertFalse(session.perception.busy or session.camera.busy)
            session.shutdown()
            restarted = self.launch()
            self.assertFalse(restarted.perception.remote_authorized or restarted.camera.remote_authorized)

    def test_A04_abandoned_or_failed_history_load_cannot_release_a_pending_explanation(self):
        from tests.test_proactive_proposal_flow import _proposal_payload
        with MockApiServer() as server:
            self.configure(server)
            session = self.launch()
            self.assertTrue(session.perception.update_settings(PerceptionSettings(enabled=True, allow_remote=True)))
            session.perception._timer.stop()
            chat = session.chat
            cid = chat.current_conversation_id
            ref = chat.record_screen_comment(cid, "合成提案", event_id="delayed-proposal",
                                             app_name="Code.exe", context_summary="合成报错",
                                             event_type="error", proposal=_proposal_payload())
            spin_until(lambda: not chat._runner._tasks)
            mid = ref["message_id"]
            chat.new_conversation()
            with patch.object(session, "open_chat_window"), patch.object(chat, "respond_to_proactive_proposal") as dispatch:
                for interruption in ("switch", "failed", "pause", "reopen", "success"):
                    with self.subTest(interruption=interruption):
                        dispatch.reset_mock()
                        with patch.object(chat._runner, "submit") as submit:
                            session.handle_proactive_proposal(cid, mid, "explain")
                            self.assertTrue(chat.history_loading)
                            read, finished = submit.call_args.args
                        if interruption == "switch":
                            chat.new_conversation()
                        if interruption == "reopen":
                            chat.new_conversation()
                            self.assertTrue(chat.open_conversation(cid, focus_message_id=mid))
                            spin_until(lambda: not chat.history_loading)
                        if interruption == "pause":
                            session.perception.set_presentation_mode(True)
                            session.perception.set_presentation_mode(False)
                        if interruption == "failed":
                            finished(None, "合成读取失败")
                        else:
                            finished(read(), "")
                        self.assertFalse(chat.history_loading)
                        if interruption == "success":
                            dispatch.assert_called_once_with(cid, mid, "explain")
                        else:
                            dispatch.assert_not_called()
                        chat.new_conversation()
            self.assertEqual(server.requests, [])

    def test_A04_pause_during_chat_preparation_invalidates_prior_context_even_after_resume(self):
        with MockApiServer() as server:
            session = self._saved_visual_turn(server)
            entered, released = threading.Event(), threading.Event()
            def blocked_search(*_args, **_kwargs):
                entered.set()
                released.wait(6)
                return []
            memory = SimpleNamespace(search_for_request=blocked_search, extract=lambda *_a, **_k: [])
            with patch.object(session.chat, "_memory", memory):
                server.enqueue('{"reply":"合成文字答复","emotion":"neutral"}')
                try:
                    self.assertTrue(session.chat.send("仍可发文字"))
                    spin_until(entered.is_set)
                    session.perception.set_presentation_mode(True)
                    session.perception.set_presentation_mode(False)
                    session.perception._timer.stop()
                finally:
                    released.set()
                spin_until(lambda: not session.chat.busy and not session.chat._runner._tasks)
            self.assertEqual(session.chat.messages[-1]["content"], "合成文字答复")
            self.assertEqual(len(server.requests), 2)
            body = json.dumps(server.requests[-1]["body"], ensure_ascii=False)
            self.assertIn("仍可发文字", body)
            self.assertNotIn("合成视觉内容V123", body)
            self.assertNotIn("合成画面出现新图表", body)
            self.assertFalse(server.metadata_requests)

    def test_A05_mixed_history_checks_both_grants_and_omits_mixed_summary(self):
        with MockApiServer() as server:
            session = self._saved_visual_turn(server)
            chat = session.chat
            chat.record_screen_comment(chat.current_conversation_id, "合成镜头C123", event_id="cam-test",
                                       app_name="合成相机", context_summary="相机摘要C456",
                                       event_type="interesting", source_kind="camera")
            spin_until(lambda: not chat._runner._tasks)
            chat.store.update_metadata(chat.current_conversation_id, summary="混合历史M789")
            self._check_plain_text(session, server, permitted=True)
            body = json.dumps(server.requests[-1]["body"], ensure_ascii=False)
            for marker in ("合成镜头C123", "相机摘要C456", "混合历史M789", "cam-test"):
                self.assertNotIn(marker, body)
            self.assertEqual(chat.messages[1]["source"], "proactive_camera")

    def test_A05_presentation_excludes_automatic_visual_history_from_ordinary_chat(self):
        with MockApiServer() as server:
            session = self._saved_visual_turn(server)
            session.perception.set_presentation_mode(True)
            self._check_plain_text(session, server)
            self.assertFalse(session.pet.bubble.isVisible())
            session.perception.set_presentation_mode(False)
            self._check_plain_text(session, server, permitted=True)

    def test_A05_presentation_blocks_both_sources_even_after_resume_attempt_and_keeps_text(self):
        with MockApiServer() as server:
            self.configure(server)
            session = self.launch()
            screen, camera = session.perception, session.camera
            self.assertTrue(screen.update_settings(PerceptionSettings(enabled=True, allow_remote=True)))
            self.assertTrue(camera.set_enabled(True, allow_remote=True))
            self.camera.produce()
            analyzer = ControlledAnalyzer()
            screen._analyzer_factory = lambda: analyzer
            screen.poll()
            spin_until(analyzer.started.is_set)
            capture_count = self.scene.capture_calls
            session.tray.presentation_action.trigger()
            self.assertIn("演示中", session.tray.icon.toolTip())
            self.assertIn("摄像头已暂停", session.tray.icon.toolTip())
            analyzer.release.set()
            spin_until(lambda: QThreadPool.globalInstance().activeThreadCount() == 0)
            self.camera.produce()
            for ctrl in (screen, camera):
                ctrl.set_paused(False)
                self.assertTrue(ctrl.paused)
                self.assertFalse(ctrl.poll())
                self.assertFalse(ctrl.observe_now())
                self.assertFalse(ctrl.comment_current_preview())
                self.assertTrue(ctrl.preview.isNull())
            self.assertFalse(self.camera.running)
            self.assertEqual(self.scene.capture_calls, capture_count)
            self.assertEqual((server.requests, server.metadata_requests), ([], []))
            self.assertFalse(session.pet.bubble.isVisible())
            self.assertFalse(session.chat.messages)
            server.enqueue('{"reply":"文字回复","emotion":"neutral"}')
            self.assertTrue(session.chat.send("合成文字"))
            spin_until(lambda: not session.chat.busy)
            self.assertEqual(session.chat.messages[-1]["content"], "文字回复")
            self.assertEqual(len(server.requests), 1)
            self.assertNotIn("image_url", str(server.requests[0]["body"]))
            self.assertTrue(camera.revoke_permissions(local=True))
            self.assertIn("摄像头已关闭", session.tray.icon.toolTip())
            session.tray.presentation_action.trigger()
            self.assertFalse(screen.paused)
            self.assertFalse(self.camera.running)
            self.assertFalse(camera.settings.enabled)

    def test_A04_cancel_during_commit_suppresses_snapshot_bubble_and_metadata(self):
        with MockApiServer() as server:
            self.configure(server)
            session = self.launch()
            ctrl = session.perception
            self.assertTrue(ctrl.update_settings(PerceptionSettings(enabled=True, allow_remote=True)))
            held = []
            server.enqueue(event_json(importance=1))
            with patch.object(session.chat._runner, "submit", side_effect=lambda op, done: held.append((op, done))):
                ctrl.poll()
                spin_until(lambda: ctrl._saving_comment is not None)
            save, finished = next(pair for pair in held if pair[0].__name__ == "save")
            result = save()
            ctrl.set_presentation_mode(True)
            ctrl.set_presentation_mode(False)
            with patch.object(session.chat, "_schedule_metadata") as followup:
                finished(result, "")
                followup.assert_not_called()
            self.assertEqual(session.chat.messages, [])
            self.assertFalse(session.pet.bubble.isVisible())
            self.assertEqual(len(session.chat.store.load_messages(session.chat.current_conversation_id)), 1)
            self.assertEqual(ctrl.runtime_snapshot()["hourlyRemaining"], 30)
            self.assertFalse(ctrl._preferences)
            self.assertEqual((len(server.requests), len(server.metadata_requests)), (1, 0))

    def test_A05_preexisting_pause_and_revocation_survive_presentation(self):
        with MockApiServer() as server:
            self.configure(server)
            session = self.launch()
            screen, camera = session.perception, session.camera
            self.assertTrue(screen.update_settings(PerceptionSettings(enabled=True, allow_remote=True)))
            self.assertTrue(camera.set_enabled(True, allow_remote=True))
            camera.set_paused(True)
            screen.set_presentation_mode(True)
            session.settings.save_perception_settings(replace(screen.settings, enabled=False))
            screen.set_presentation_mode(False)
            self.assertFalse(screen.settings.enabled)
            self.assertFalse(screen.poll())
            self.assertTrue(camera.paused)
            self.assertFalse(self.camera.running)
            self.assertEqual((self.scene.capture_calls, server.requests), (0, []))

    def test_A06_hide_restore_does_not_change_pause_or_replay(self):
        session = self.launch()
        session.tray.available = True
        ctrl = session.perception
        self.assertTrue(ctrl.update_settings(PerceptionSettings(enabled=True)))
        session.pet.bubble.say("合成测试", 3000)
        self.assertTrue(session.pet.bubble.isVisible())
        session.tray.visibility_action.trigger()
        self.assertFalse(session.pet.isVisible())
        self.assertFalse(ctrl.paused)
        self.assertIn("已隐藏", session.tray.icon.toolTip())
        self.assertTrue(ctrl.observe_now())
        ctrl.set_paused(True)
        self.assertIn("已暂停", session.tray.icon.toolTip())
        session.tray.visibility_action.trigger()
        self.assertTrue(session.pet.isVisible())
        self.assertTrue(ctrl.paused)
        self.assertFalse(session.pet.bubble.isVisible())
        self.assertIn("恢复", session.tray.screen_action.text())
