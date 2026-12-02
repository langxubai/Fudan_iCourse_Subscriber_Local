"""Offline checks for replacing a lecture's notes using temporary SQLite databases."""

import http.client
import io
import json
import os
import socket
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from local_app import LocalHandler
from src.data.database import Database
from src.pipeline import regenerate
from src.runtime import local_sync
from src.runtime.local_providers import LocalProviders
from src.runtime.local_store import LocalStore


COURSE, LECTURE = "41", "101"
OLD_TRANSCRIPT = "The original lecture covers the definition of projective measurement."
NEW_TRANSCRIPT = "The new recording derives the measurement probabilities from the Born rule. " * 6
WARNING = ("No\n\n[注意：从 36 分钟处起已超过 30 分钟未检测到语音，"
           "音频可能已中断或录音设备出现故障。以下内容可能不完整。]")


class RegenerationTest(unittest.TestCase):
    def setUp(self):
        self.env = {"DATA_DIR": self.enterContext(tempfile.TemporaryDirectory())}
        self.store = LocalStore(self.env)
        self.db = Database(str(self.store.db))
        self.addCleanup(self.db.conn.close)
        self.db.upsert_course(COURSE, "量子计算", "课程教师")
        self.db.insert_lecture(LECTURE, COURSE, "第一讲", "2026-09-11")
        self.db.update_transcript(LECTURE, OLD_TRANSCRIPT)
        self.db.update_summary(LECTURE, "旧摘要", "旧模型")
        self.db.mark_processed(LECTURE)
        self.db.mark_emailed(LECTURE)
        self.write_page(self.db, 1, "旧课件引用的投影公设。")
        self.model = self.enterContext(patch("src.ai.summarizer.Summarizer")).return_value
        self.model.summarize.return_value = "新摘要", "选定的模型"

    @staticmethod
    def write_page(db, number, text, status="done"):
        db.insert_ppt_pages_pending(LECTURE, [{"page_num": number, "created_sec": number * 60}])
        db.update_ppt_page(LECTURE, number, text, status)

    def stage_fresh(self, db, lecture, reporter):
        self.assertIsNone(db.get_lecture(LECTURE)["transcript"])
        self.assertEqual(db.count_total_ppt_pages(LECTURE), 0)
        self.write_page(db, 1, "新课件重新推导了测量概率。")
        self.write_page(db, 2, "第二页举例说明 Born rule。")
        return NEW_TRANSCRIPT, None

    def run_mode(self, mode):
        return regenerate.run_regeneration(self.store, COURSE, LECTURE, mode, on_progress=lambda event: None)

    def test_summary_only_can_recover_a_failed_lecture_from_cached_slides(self):
        with self.db.conn:
            self.db.conn.execute("UPDATE lectures SET transcript='', summary=NULL WHERE sub_id=?", (LECTURE,))
        self.db.update_error(LECTURE, "transcribe", "上次转录失败")
        self.write_page(self.db, 2, "失败页占位符", "failed")
        original = self.store.lecture(LECTURE)
        with patch.object(regenerate, "_recognize") as recognize:
            self.assertEqual(self.run_mode("summary"), 0)
        recognize.assert_not_called()
        self.model.summarize.assert_called_once()
        prompt = self.model.summarize.call_args.args[1]
        self.assertIn("旧课件引用的投影公设", prompt)
        self.assertNotIn("失败页占位符", prompt)
        updated = self.store.lecture(LECTURE)
        self.assertEqual(updated["transcript"], original["transcript"])
        self.assertEqual(updated["pages"], original["pages"])
        self.assertEqual((updated["summary"], updated["summary_model"]), ("新摘要", "选定的模型"))
        self.assertIsNone(updated["error_msg"])

    def test_rerecognition_keeps_previous_version_visible_until_summary_succeeds(self):
        original = self.store.lecture(LECTURE)
        emailed_at = self.db.get_lecture(LECTURE)["emailed_at"]

        def summarize(title, prompt):
            self.assertEqual(self.store.lecture(LECTURE), original)
            self.assertIn("Born rule", prompt)
            self.assertIn("新课件重新推导", prompt)
            self.assertNotIn(OLD_TRANSCRIPT, prompt)
            self.assertNotIn("旧课件引用", prompt)
            return "新摘要", "选定的模型"

        self.model.summarize.side_effect = summarize
        with patch.object(regenerate, "_recognize", side_effect=self.stage_fresh):
            self.assertEqual(self.run_mode("recognize"), 0)
        updated = self.store.lecture(LECTURE)
        self.assertEqual(updated["transcript"].strip(), NEW_TRANSCRIPT.strip())
        self.assertEqual((updated["summary"], updated["summary_model"]), ("新摘要", "选定的模型"))
        self.assertEqual([p["page_num"] for p in updated["pages"]], [1, 2])
        self.assertEqual(self.db.get_lecture(LECTURE)["emailed_at"], emailed_at)

    def test_empty_or_warning_only_rerecognition_preserves_good_notes(self):
        original = self.store.lecture(LECTURE)
        for text in ("", WARNING):
            with self.subTest(result=text), patch.object(regenerate, "_recognize") as recognize:
                def scant_audio(db, lecture, reporter):
                    self.stage_fresh(db, lecture, reporter)
                    return text, None

                recognize.side_effect = scant_audio
                with self.assertRaises(regenerate.RegenerationError):
                    self.run_mode("recognize")
                self.model.summarize.assert_not_called()
                self.assertEqual(self.store.lecture(LECTURE), original)

    def test_sparse_audio_uses_official_captions_and_newly_recognized_slides(self):
        # Run the real recognition orchestration and OCR worker with local fixtures.
        school = self.enterContext(patch("src.api.icourse.ICourseClient")).return_value
        login = self.enterContext(patch("main.login_with_retry"))
        asr = self.enterContext(patch("src.ai.transcriber.Transcriber")).return_value
        self.enterContext(patch("src.runtime.config.AUDIO_DIR", str(self.store.data / "audio")))
        self.enterContext(patch("src.api.icourse.fetch_ppt_image", return_value=b"fixture slide"))
        ocr = self.enterContext(patch("src.pipeline.ppt_pipeline.ocr_image_text",
                                      return_value="The new slide gives the spectral decomposition of this operator."))
        school.get_published_video_url.return_value = "fixture-recording"
        school.get_stream_params.return_value = ("fixture-recording", "")
        school.get_ppt_list.return_value = [{"created_sec": 80, "pptimgurl": "fixture-slide"}]
        caption = "The official captions explain successive quantum measurements and their probabilities."
        school.get_transcript_segments.return_value = [{"start_ms": 0, "end_ms": 690000, "text": caption}]
        asr.transcribe_url.return_value = WARNING, []
        asr.audio_duration = 700
        self.assertEqual(self.run_mode("recognize"), 0)
        school.get_published_video_url.assert_called_once_with(COURSE, LECTURE)
        school.get_transcript_segments.assert_called_once_with(LECTURE)
        ocr.assert_called_once_with(b"fixture slide")
        self.assertEqual(self.store.lecture(LECTURE)["transcript"], caption)
        prompt = self.model.summarize.call_args.args[1]
        self.assertIn(caption, prompt)
        self.assertIn("spectral decomposition", prompt)
        login.return_value.session.close.assert_called_once()

    def test_model_failure_preserves_all_previous_material(self):
        original = self.store.lecture(LECTURE)
        self.model.summarize.side_effect = RuntimeError("fixture-only provider detail")
        with patch.object(regenerate, "_recognize", side_effect=self.stage_fresh):
            for mode in ("summary", "recognize"):
                with self.subTest(mode=mode), self.assertRaises(regenerate.RegenerationError):
                    self.run_mode(mode)
                self.assertEqual(self.store.lecture(LECTURE), original)

    def test_transaction_rolls_back_lecture_and_pages_if_one_insert_fails(self):
        original = self.store.lecture(LECTURE)
        with self.db.conn:
            self.db.conn.execute("""CREATE TRIGGER reject_second_page BEFORE INSERT ON ppt_pages
                WHEN NEW.page_num=2 BEGIN SELECT RAISE(ABORT, 'fixture disk failure'); END""")
        with patch.object(regenerate, "_recognize", side_effect=self.stage_fresh):
            with self.assertRaises((sqlite3.DatabaseError, regenerate.RegenerationError)):
                self.run_mode("recognize")
        self.model.summarize.assert_called_once()
        self.assertEqual(self.store.lecture(LECTURE), original)

    def test_partial_ocr_preserves_old_lecture(self):
        original = self.store.lecture(LECTURE)

        def incomplete_slides(db, lecture, reporter):
            transcript, segments = self.stage_fresh(db, lecture, reporter)
            db.update_ppt_page(LECTURE, 1, "", "failed")
            return transcript, segments

        with patch.object(regenerate, "_recognize", side_effect=incomplete_slides):
            with self.assertRaises(regenerate.RegenerationError):
                self.run_mode("recognize")
        self.assertEqual(self.store.lecture(LECTURE), original)

    def test_worker_pins_selected_api_and_keeps_discovery_plan_for_unsubscribed_course(self):
        self.env.update(StuId="fixture-user", UISPsw="fixture-password", UIS_TOTP_SECRET="fixture-totp",
                        GEMINI_API_KEY="unselected-key")
        self.store.save_subscriptions([])
        profiles = LocalProviders(self.store)

        def profile(name):
            return profiles.save(dict(name=name, model="model-v2", base_url="https://model.invalid/v1",
                                      api_key=name + "-key"), {})["selected_id"]

        selected = profile("first")
        profile("second")
        body = dict(course_id=COURSE, sub_id=LECTURE, provider_id=selected, mode="summary")
        plan_path = self.store.data / "sync-plan.json"
        original_plan = json.dumps(dict(local_sync.empty_plan(), plan_id="existing-plan"))
        plan_path.write_text(original_plan)

        def launch(command, *, env, stdin, **kwargs):
            self.assertEqual(command[-1], "_worker")
            self.assertEqual((env["LLM_MODEL"], env["LLM_API_KEY"]), ("model-v2", "first-key"))
            for key in ("GEMINI_API_KEY", "StuId", "UISPsw", "UIS_TOTP_SECRET"):
                self.assertFalse(env.get(key))
            with patch.dict(os.environ, env, clear=True), patch.object(sys, "stdin", io.StringIO(stdin.read())):
                self.assertEqual(local_sync.worker(), 0)
            return Mock()

        with patch.object(local_sync, "read_environment", side_effect=lambda **kw: self.env.copy()), \
             patch.object(local_sync.subprocess, "Popen", side_effect=launch), \
             patch.object(regenerate, "_recognize") as recognize:
            client, server = socket.socketpair()
            with client, server:
                payload = json.dumps(body).encode()
                client.sendall(b"POST /api/regenerate HTTP/1.0\r\nHost: localhost:8765\r\n"
                               b"Content-Type: application/json\r\nContent-Length: "
                               + str(len(payload)).encode() + b"\r\n\r\n" + payload)
                LocalHandler(server, ("127.0.0.1", 50000), SimpleNamespace(store=self.store, server_port=8765))
                with http.client.HTTPResponse(client) as response:
                    response.begin()
                    initial = json.load(response)
                    self.assertEqual(response.status, 202, initial)
        self.assertEqual(initial["operation"], "regenerate")
        self.assertEqual((initial["mode"], initial["progress"]["course_id"], initial["progress"]["sub_id"]),
                         ("summary", COURSE, LECTURE))
        self.assertEqual(local_sync.status(self.store)["phase"], "finished")
        self.assertEqual(plan_path.read_text(), original_plan)
        saved = self.store.lecture(LECTURE)
        self.assertEqual((saved["summary"], saved["summary_model"]), ("新摘要", "first · model-v2"))
        recognize.assert_not_called()

    def test_invalid_or_busy_request_cannot_start_a_job(self):
        provider = LocalProviders(self.store).save(dict(name="模型", model="fixture",
            base_url="https://model.invalid/v1", api_key="test-only"), {})["selected_id"]
        body = dict(course_id=COURSE, sub_id=LECTURE, provider_id=provider, mode="summary")
        with patch.object(local_sync, "read_environment", return_value=self.env), \
             patch.object(local_sync.subprocess, "Popen") as popen:
            for change in (dict(course_id="42"), dict(sub_id="102"), dict(provider_id="missing"),
                           dict(mode="invalid"), dict(mode="recognize")):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    local_sync.start_sync(self.store, background=False, regeneration={**body, **change})
            with local_sync._lock(self.store), self.assertRaises(local_sync.SyncBusy):
                local_sync.start_sync(self.store, background=False, regeneration=body)
            popen.assert_not_called()


class EnglishTranscriptTest(unittest.TestCase):
    def test_english_words_and_sentence_boundaries_survive_cleanup(self):
        from src.ai.transcriber import _postprocess_segment
        sentence = "This is the state of a qubit. It can be measured."
        self.assertEqual(_postprocess_segment(sentence), sentence)
        self.assertEqual(_postprocess_segment("apply<sil>the gate"), "apply the gate")


if __name__ == "__main__":
    unittest.main()
