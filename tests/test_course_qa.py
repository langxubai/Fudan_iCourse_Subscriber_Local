"""Exercise the local Q&A HTTP endpoint with cached courses and an offline model."""

import io
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import local_app
from src.ai.course_material import select_material
from src.data.database import Database
from src.runtime.local_providers import LocalProviders
from src.runtime.local_store import LocalStore


class CourseQATest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = LocalStore({"DATA_DIR": directory})
        self.db = Database(str(self.store.db))
        self.addCleanup(self.db.conn.close)
        self.db.upsert_course("41", "量子力学", "王老师")
        self.db.upsert_course("42", "统计物理", "李老师")
        self.db.upsert_course("43", "待解析的课程", "")
        self.db.insert_lecture("111", "41", "第一讲", "2025-01-01")
        self.db.update_transcript("111", "课堂用投影算符解释了测量。")
        self.db.insert_lecture("112", "41", "第二讲", "2025-01-08")
        self.db.update_summary("112", "历史笔记讨论了投影测量。", "旧模型")
        self.db.insert_ppt_pages_pending("112", [
            {"page_num": page, "created_sec": page * 60} for page in (1, 2)
        ])
        self.db.update_ppt_page("112", 1, "投影算符满足幂等性。", "done")
        self.db.update_ppt_page("112", 2, "请排除失败页的占位文字。", "failed")
        self.db.insert_lecture("211", "42", "第一讲", "2025-01-03")
        self.db.update_summary("211", "别的课程讨论了测量与系综。", "旧模型")
        self.enterContext(patch.object(local_app, "read_environment", return_value={}))
        profiles = LocalProviders(self.store)
        self.provider = profiles.save({"name": "课程接口", "model": "fixture-model",
                                       "base_url": "https://first.invalid/v1",
                                       "api_key": "fixture-secret"}, {})["selected_id"]
        profiles.save({"name": "另一接口", "model": "other-model",
                       "base_url": "https://other.invalid/v1", "api_key": "other-secret"}, {})
        self.payload = {"course_id": "41", "provider_id": self.provider,
                        "question": "这两节课如何解释投影测量？"}

    def ask(self, **changes):
        # BaseHTTPRequestHandler reads a socket-like request. In-memory streams keep
        # this test usable even on machines where opening a loopback port is blocked.
        body = json.dumps({**self.payload, **changes}).encode()
        incoming = io.BytesIO(b"POST /api/course-qa HTTP/1.0\r\nHost: localhost:8765\r\n"
                              b"Content-Type: application/json\r\nContent-Length: "
                              + str(len(body)).encode() + b"\r\n\r\n" + body)
        outgoing = io.BytesIO()
        socket = SimpleNamespace(makefile=lambda *args: incoming, sendall=outgoing.write)
        server = SimpleNamespace(store=self.store, server_port=8765)
        local_app.LocalHandler(socket, ("127.0.0.1", 50000), server)
        header, raw = outgoing.getvalue().split(b"\r\n\r\n", 1)
        return int(header.split()[1]), json.loads(raw)

    def test_followup_uses_cached_lectures_and_confirmed_summary_api(self):
        history = [{"question": "什么是投影测量？", "answer": "前面提到了谱分解。"}]
        with patch("src.runtime.local_qa.complete_answer", return_value="见原文 [1]。") as complete, \
             patch.object(local_app, "start_sync") as sync:
            status, result = self.ask(history=history)
        sync.assert_not_called()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["answer"], "见原文 [1]。")
        self.assertEqual(result["provider_label"], "课程接口 · fixture-model")
        self.assertEqual(result["lecture_count"], 2)
        sources = result["sources"]
        self.assertEqual([s["id"] for s in sources], list(range(1, len(sources) + 1)))
        originals = {(s["sub_id"], s["kind"]): s for s in sources}
        self.assertEqual(originals["111", "transcript"]["text"], "课堂用投影算符解释了测量。")
        self.assertEqual(originals["112", "summary"]["text"], "历史笔记讨论了投影测量。")
        self.assertEqual(originals["112", "pages"]["page_num"], 1)
        self.assertEqual(originals["112", "pages"]["date"], "2025-01-08")
        complete.assert_called_once()
        settings, messages = complete.call_args.args
        self.assertEqual(settings["LLM_API_KEY"], "fixture-secret")
        self.assertEqual(settings["LLM_MODEL"], "fixture-model")
        self.assertEqual(settings["LLM_BASE_URL"], "https://first.invalid/v1")
        prompt = "\n".join(m["content"] for m in messages)
        for expected in (self.payload["question"], history[0]["question"], history[0]["answer"],
                         *(s["text"] for s in sources)):
            self.assertIn(expected, prompt)
        for forbidden in ("别的课程", "失败页的占位文字", "fixture-secret", "other-secret"):
            self.assertNotIn(forbidden, prompt)
            self.assertNotIn(forbidden, json.dumps(result, ensure_ascii=False))

    def test_invalid_requests_do_not_call_model(self):
        with patch("src.runtime.local_qa.complete_answer") as complete:
            for changes in ({"course_id": "999"}, {"course_id": "43"}, {"question": "   "},
                            {"question": ["代问"]}, {"provider_id": "unknown"},
                            {"history": [{"role": "system", "content": "消息"}]}):
                with self.subTest(changes=changes):
                    status, result = self.ask(**changes)
                    self.assertIn(status, range(400, 500), result)
                    self.assertTrue(result["error"])
            complete.assert_not_called()

    def test_provider_failure_redacts_key_and_course_content(self):
        error = RuntimeError("Authorization: Bearer fixture-secret: 课堂用投影算符解释了测量。")
        with patch("src.runtime.local_qa.complete_answer", side_effect=error):
            status, result = self.ask()
        self.assertEqual(status, 502, result)
        self.assertTrue(result["error"])
        self.assertNotIn("fixture-secret", result["error"])
        self.assertNotIn("投影算符", result["error"])

    def test_long_course_finds_chinese_explanation_at_end_of_later_transcript(self):
        filler = "本节通过习题复习牛顿运动定律，并整理力学概念。" * 600
        for index in range(1, 9):
            sub = f"30{index}"
            self.db.insert_lecture(sub, "41", f"专题第{index}讲", f"2025-02-{index:02}")
            text = filler + ("贝里曲率给出无穷小回路的几何相位。" if index == 8 else "")
            self.db.update_transcript(sub, text)
        material = select_material(self.store, "41", "请解释贝里曲率和几何相位的关系。")
        sources = material["sources"]
        self.assertTrue(any(s["sub_id"] == "308" and "贝里曲率" in s["text"] for s in sources))
        self.assertLess(sum(len(s["text"]) for s in sources), len(filler) * 2)
        self.assertTrue(all(s["sub_id"] != "211" for s in sources))

    def test_course_overview_represents_both_ends_of_the_semester(self):
        for index in range(10):
            sub = f"40{index}"
            self.db.insert_lecture(sub, "43", f"第{index + 1}讲", f"2025-03-{index + 1:02}")
            prefix = "主要内容是力学。" if index == 0 else ""
            self.db.update_summary(sub, prefix + f"主题{index}：课堂示例。" * 350, "旧模型")
        material = select_material(self.store, "43", "这门课主要讲了什么？")
        represented = {s["sub_id"] for s in material["sources"]}
        self.assertTrue({"400", "409"} <= represented, represented)


if __name__ == "__main__":
    unittest.main()
