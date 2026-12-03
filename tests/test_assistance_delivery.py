"""Regression checks for explicit proposal feedback and the host's domain-specific receipt."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from desktop_pet.agents.assist_delivery import ordinary_since_agent, expected_kind
from desktop_pet.conversations import ConversationStore
from tests import test_dsh_host as dsh


CSV_FIXTURE = dsh.FIXTURE.replace("if(frame.task==='context')", """
   if(frame.task.startsWith('csv-') || frame.context.confirmed_files?.length) {
     const totals = new Map();
     for (const file of frame.context.confirmed_files) {
       for (const row of readFileSync(file.path, 'utf8').trim().split('\\n').slice(1)) {
         const [key, count] = row.trim().split(',');
         totals.set(key, (totals.get(key) || 0) + Number(count));
       }
     }
     if (frame.task === 'csv-wrong') totals.set('写作', 1);
     const path=join(frame.options.workspace, 'result.csv');
     writeFileSync(path, '类别,分钟数\\n' + Array.from(totals).map(row=>row.join(',')).join('\\n'));
     const bytes=readFileSync(path);
     final('输出已登记',{artifacts:[{path,sha256:createHash('sha256').update(bytes).digest('hex'),size_bytes:bytes.length}]}); return;
   }
   if(frame.task==='context')""")


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = ConversationStore(Path(folder.name) / "audit.sqlite3")
        self.cid = str(uuid4())

    def event(self, text, name="Code.exe"):
        mid = str(uuid4())
        self.db.append_screen_comment(self.cid, text, event_id=str(uuid4()), app_name=name,
            context_summary=text, event_type="error", message_id=mid,
            metadata={"proposal": {"status": "pending"}})
        return mid

    def test_snooze_is_persistent_per_app_and_never_trains(self):
        mid = self.event("异常")
        with ThreadPoolExecutor(2) as pool:
            result = list(pool.map(lambda _: self.db.update_screen_event_proposal_status(
                self.cid, mid, "snoozed"), range(2)))
        self.assertEqual(sum(item is not None for item in result), 1)
        self.assertTrue(self.db.get_app_snooze("Code.exe"))
        self.assertFalse(self.db.get_app_snooze("other.exe"))
        self.assertFalse(self.db.list_interaction_preferences())
        self.assertEqual(self.db.clear_app_snooze("CODE.EXE"), 1)
        self.assertFalse(self.db.list_app_snoozes())

    def test_one_explicit_feedback_and_individual_reset(self):
        one, two = self.event("终端错误"), self.event("图表异常", "winword.exe")
        for mid, choice in [(one, "less_often"), (two, "dismissed")]:
            self.assertIsNotNone(self.db.update_screen_event_proposal_status(self.cid, mid, choice))
            self.assertIsNone(self.db.update_screen_event_proposal_status(self.cid, mid, "accepted_agent"))
        coding = self.db.get_interaction_preference("coding", "error")
        writing = self.db.get_interaction_preference("writing", "error")
        self.assertEqual(coding["trial_count"], 1)
        self.assertLess(coding["ema_reward"], writing["ema_reward"])
        self.db.delete_interaction_preference("coding", "error")
        self.assertEqual(self.db.list_interaction_preferences(), [writing])

    def test_chinese_sentence_finds_older_specific_error(self):
        first = self.event("Python 模块缺失，导入失败")
        for i in range(35):
            self.event(f"普通窗口切换 {i}")
        self.assertEqual(self.db.recent_screen_events(self.cid, "帮我解释刚才出现的模块缺失是怎么回事", 1)[0]["message_id"], first)

    def test_resume_excludes_prior_actions_and_attachments(self):
        def row(id, role, content, **metadata):
            return dict(id=id, role=role, source=role, content=content, metadata=metadata)
        result = ordinary_since_agent([row("a","user","旧"),
            row("b","user","运行", agent_execution_started=True),
            row("c","assistant","完成", reply_to="b"), row("d","user","附件",file_id="abc"),
            row("e","user","改为 47"),row("f","assistant","收到"),row("g","user","当前")], "g", str)
        self.assertEqual([r["content"] for r in result], ["改为 47", "收到"])
        self.assertEqual(expected_kind("auto","Create the requested local report."), "file")
        self.assertEqual(expected_kind("auto","读取这份 CSV 并解释差异"), "auto")
        self.assertEqual(expected_kind("text","请解释怎样生成 CSV"), "text")


class ReceiptTests(unittest.TestCase):
    # Share the production-process host fixture setup without inheriting its unrelated tests.
    setUp = dsh.DshHostTests.setUp
    tearDown = dsh.DshHostTests.tearDown
    run_task = dsh.DshHostTests.run_task

    def test_missing_delivery_after_successful_run(self):
        result = self.run_task("Create the requested local report.")
        self.assertEqual(result.status, "needs_user")
        self.assertEqual((result.delivery["run"], result.delivery["availability"]), ("completed", "missing"))

    def test_confirmed_card_records_result_and_artifact_against_same_turn(self):
        from PySide6.QtWidgets import QApplication
        from desktop_pet.chat_controller import ChatController
        from desktop_pet.settings_manager import ApiSettings
        from tests.test_application import MemoryCredentialBackend, isolated_settings, spin_until
        from unittest.mock import patch

        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        manager = isolated_settings(self.root / "user.ini", MemoryCredentialBackend())
        manager.save_api_settings(ApiSettings("http://127.0.0.1:9977/v1", "fixture-model", 5))
        manager.save_api_key("fixture-only-local")
        manager.save_agent_settings(self.settings)
        self.worker.write_text(CSV_FIXTURE, encoding="utf-8")
        archive = ConversationStore(self.root / "conversation.sqlite3")
        chat = ChatController(manager, store=archive, agent_service=self.service, metadata_client_factory=lambda: None)
        try:
            cid = chat.current_conversation_id
            ref = chat.record_screen_comment(cid, "整理学习记录", event_id=str(uuid4()),
                app_name="Excel.exe", context_summary="两个学习时长表", event_type="work",
                proposal={"intent":"organize_files","title":"按类别汇总学习时长","draft_prompt":"合并选定来源文件，并交付 CSV。",
                          "risk_hint":"读取本次选择的文件。"})
            spin_until(lambda: not chat._runner._tasks)
            mid = ref["message_id"]
            inputs = [(Path(__file__).resolve().parents[1] / "examples" / "学习时长" / name)
                      for name in ("上午.csv","下午.csv")]
            self.assertFalse(chat.respond_to_proactive_proposal(cid, mid, "agent")["ok"])
            with patch.object(chat, "agent_readiness", return_value={"available":True}):
                self.assertTrue(chat.respond_to_proactive_proposal(cid, mid, "agent", selected_files=inputs,
                    expected_delivery="file", verification="category_minutes")["ok"])
                spin_until(lambda: not chat.busy and not chat._runner._tasks, timeout=15)
            rows = archive.load_messages(cid)
            self.assertEqual(len(rows), 3, [(m["role"],m.get("metadata")) for m in rows])
            event, request, reply = rows
            self.assertEqual(event["screen_event"]["metadata"]["proposal"]["linked_user_message_id"], request["id"])
            self.assertEqual(reply["metadata"]["reply_to"], request["id"])
            self.assertEqual(request["metadata"]["input_names"], [p.name for p in inputs])
            self.assertFalse(chat.agent_mode)
            self.assertNotIn("两个学习时长表", request["content"])
            from desktop_pet.remote.sync import sanitize_message
            self.assertNotIn("两个学习时长表", str(sanitize_message(request)))
            self.assertEqual(reply["metadata"]["emotion"], "happy")
            delivery = reply["metadata"]["delivery"]
            self.assertEqual((delivery["verification"], delivery["total_minutes"]), ("passed",180))
            self.assertEqual(reply["metadata"]["artifact_refs"], [delivery["verified_reference"]])
            self.assertIn(b"60", self.service.artifact_snapshot(cid, delivery["verified_reference"])[1])
            self.assertEqual(chat.agent_artifacts_for(cid)[0]["content_check"], "category_minutes_passed")
            self.assertFalse(chat.respond_to_proactive_proposal(cid,mid,"agent")["ok"])
        finally:
            chat.shutdown()
            spin_until(lambda: not chat._runner._tasks)

    def test_changed_input_is_recomputed_and_wrong_results_remain_distinguishable(self):
        self.worker.write_text(CSV_FIXTURE, encoding="utf-8")
        a, b = self.root/"上午.csv", self.root/"下午.csv"
        a.write_text("类别,分钟数\n阅读,60\n写作,35\n", encoding="utf-8")
        self.context.update(selected_files=(a,b), verification="category_minutes", expected_delivery="file")
        for minutes, task, expected in [(40,"csv-run",180),(47,"csv-run",187),(47,"csv-wrong",None)]:
            b.write_text(f"类别,分钟数\n写作,{minutes}\n练习,45\n", encoding="utf-8")
            result = self.run_task(task)
            self.assertEqual(result.delivery["availability"], "available")
            self.assertEqual(result.delivery["verification"], "passed" if expected else "failed")
            self.assertEqual(result.status, "completed" if expected else "needs_user")
            if expected:
                self.assertEqual(result.delivery["total_minutes"], expected)
                ref = result.delivery["verified_reference"]
                self.assertEqual(self.service.artifact_snapshot(self.cid,ref)[0]["name"], "result.csv")
            self.assertFalse(list(self.workspace.glob(".aura-input-*")))
