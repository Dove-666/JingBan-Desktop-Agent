"""Host-owned file selection and the public assistance-card projection."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from desktop_pet.ui.assistant_panel import AssistantChatPanel, _web_delivery


class AssistancePanelScopeTests(unittest.TestCase):
    def setUp(self):
        self.handler = Mock(return_value={"ok": True, "status": "accepted_agent"})
        messages = [{"id": mid, "source": "proactive_screen", "screen_event": {"source_kind": "screen",
                     "metadata": {"proposal": {"status": "pending"}}}} for mid in ("first", "second")]
        self.chat = SimpleNamespace(current_conversation_id="cid", messages=messages,
                                    respond_to_proactive_proposal=self.handler)
        self.panel = SimpleNamespace(controller=self.chat, _proposal_scope=None, _web_document_token="doc")
        self.owner = {"conversationId": "cid", "messageId": "first"}

    def test_chosen_paths_remain_in_host_and_token_is_scoped_and_consumed(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "课程记录.csv"
            source.write_text("类别,分钟数\n阅读,30", encoding="utf-8")
            with patch("desktop_pet.ui.assistant_panel.QFileDialog.getOpenFileNames", return_value=([str(source)], "")):
                chosen = AssistantChatPanel._choose_proposal_inputs(self.panel, self.owner)
            self.assertEqual(chosen["fileNames"], [source.name])
            self.assertNotIn(directory, json.dumps(chosen, ensure_ascii=False))
            payload = {**self.owner, "choice": "agent", "scopeToken": chosen["scopeToken"],
                       "expectedDelivery": "file", "verification": "category_minutes"}
            respond = lambda data: AssistantChatPanel._respond_proactive_proposal_result(self.panel, data)
            self.assertFalse(respond({**payload, "messageId": "second"})["ok"])
            self.assertFalse(respond({**payload, "conversationId": "other"})["ok"])
            self.assertFalse(respond({**payload, "selected_files": [str(source)]})["ok"])
            self.handler.assert_not_called()
            self.assertTrue(respond(payload)["ok"])
            self.handler.assert_called_once_with("cid", "first", "agent", selected_files=(str(source),),
                                                 expected_delivery="file", verification="category_minutes")
            self.assertEqual(respond(payload)["errorCode"], "scope_expired")

    def test_cancelled_picker_and_resolved_proposal_supply_no_token(self):
        with patch("desktop_pet.ui.assistant_panel.QFileDialog.getOpenFileNames", return_value=([], "")) as picker:
            self.assertEqual(AssistantChatPanel._choose_proposal_inputs(self.panel, self.owner)["status"], "cancelled")
            self.chat.messages[0]["screen_event"]["metadata"]["proposal"]["status"] = "dismissed"
            self.assertFalse(AssistantChatPanel._choose_proposal_inputs(self.panel, self.owner)["ok"])
            self.assertEqual(picker.call_count, 1)
            self.assertIsNone(self.panel._proposal_scope)

    def test_verification_table_requires_a_passed_domain_check_and_valid_fields(self):
        base = {"expected": "file", "run": "completed", "availability": "available", "verification": "passed",
                "verified_reference": "artifact_" + "a" * 64, "totals": [{"category": "阅读", "minutes": 30}],
                "total_minutes": 30, "private_input_path": "secret"}
        self.assertEqual(_web_delivery(base, str)["total_minutes"], 30)
        self.assertNotIn("private_input_path", _web_delivery(base, str))
        for override in ({"verification": "failed"}, {"verified_reference": "bad"}, {"total_minutes": float("nan")}):
            self.assertNotIn("totals", _web_delivery({**base, **override}, str))
