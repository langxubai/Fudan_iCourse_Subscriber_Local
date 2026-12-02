"""Regenerate one saved lecture, publishing replacement materials in a single transaction."""

from __future__ import annotations

import re
import sqlite3
from contextlib import ExitStack, closing
from datetime import datetime

from src.data.database import Database
from src.runtime.local_store import LocalStore
from src.runtime.reporter import Reporter


class RegenerationError(RuntimeError):
    """A regeneration failure whose message is safe to display in the local UI."""


_SILENCE_NOTICE = re.compile(r"\[注意：从 [^\]\n]*?分钟未检测到语音，[^\]\n]*\]")
_PAGE_FIELDS = "sub_id,page_num,created_sec,pptimgurl,text,ocr_status,ocr_at,dhash"


def _usable_speech(text: str, duration: float) -> bool:
    """Reject empty ASR and a handful of syllables across a classroom-length recording."""
    speech, notices = _SILENCE_NOTICE.subn("", text)
    letters = sum(char.isalnum() for char in speech)
    if notices or duration >= 600:
        return letters >= 30
    return bool(letters)


def _pages(conn, sub_id):
    return [dict(row) for row in conn.execute(
        f"SELECT {_PAGE_FIELDS} FROM ppt_pages WHERE sub_id=? ORDER BY page_num", (sub_id,))]


def _snapshot(conn, course_id, sub_id):
    row = conn.execute("""
        SELECT l.course_id,l.sub_id,l.sub_title,l.date,l.transcript,l.summary,l.summary_model,
               l.processed_at,c.title AS course_title
        FROM lectures l JOIN courses c USING(course_id) WHERE l.course_id=? AND l.sub_id=?
    """, (course_id, sub_id)).fetchone()
    if row is None:
        raise RegenerationError("在所选课程中找不到这节课。")
    return dict(row), _pages(conn, sub_id)


def _recognized_pages(pages):
    return [p for p in pages if p["ocr_status"] == "done" and (p["text"] or "").strip()]


def _recognize(staged: Database, lecture: dict, reporter: Reporter):
    from main import login_with_retry
    from src.ai.transcriber import Transcriber
    from src.api.icourse import ICourseClient
    from src.pipeline.lecture_runner import LectureRunner
    from src.pipeline.ppt_pipeline import PPTPipeline
    from src.runtime.scheduler import Scheduler

    course_id, sub_id = lecture["course_id"], lecture["sub_id"]
    reporter.progress("login", "正在登录并读取本节录播")
    with ExitStack() as resources:
        vpn = login_with_retry()
        resources.callback(vpn.session.close)
        client = ICourseClient(vpn)
        video = client.get_published_video_url(course_id, sub_id)
        if not video:
            raise RegenerationError("iCourse 当前没有向此账号提供本课次可播放的录播。")

        reporter.progress("prepare", "正在重新读取本节课件")
        scheduler = Scheduler(reporter=reporter)
        resources.callback(scheduler.shutdown)
        scheduler.image_cache.schedule(client, course_id, sub_id, strict_list=True)
        slides = PPTPipeline(staged, scheduler, reporter).submit(client, course_id, sub_id, defer_ocr=True)

        reporter.progress("transcribe", "正在重新转写录播音频")
        url, headers = client.get_stream_params(video)
        transcriber = Transcriber(on_audio_progress=reporter.audio_progress)
        transcript, segments = "", None
        try:
            transcript, segments = transcriber.transcribe_url(url, http_headers=headers)
        except Exception as exc:
            # A decoding failure and an incomplete stream can both be
            # recovered if iCourse supplies complete subtitles for this lecture.
            print("Regeneration: audio transcription failed:", type(exc).__name__, flush=True)
        duration = max(staged.get_max_ppt_created_sec(sub_id), transcriber.audio_duration)
        if not _usable_speech(transcript, duration):
            reporter.progress("transcribe", "音频转写不足，正在检查本节官方字幕")
            segments = client.get_transcript_segments(sub_id)
            if not LectureRunner._official_transcript_usable(segments, duration_hint_s=duration):
                raise RegenerationError("未能取得足够的课堂语音或完整的官方字幕，已保留原记录。")
            transcript = " ".join(s["text"] for s in segments)
            if not _usable_speech(transcript, duration):
                raise RegenerationError("本节可识别的课堂讲话过少，已保留原记录。")

        reporter.progress("ocr", "正在重新识别课件文字")
        if slides.drain().failed:
            raise RegenerationError("部分课件图片下载或识别失败，已保留原记录。")
    return transcript, segments


def run_regeneration(store: LocalStore, course_id: str, sub_id: str, mode: str,
                     on_progress=None, *, provider_label: str | None = None) -> int:
    from src.ai import bucketer
    from src.ai.summarizer import Summarizer

    if mode not in ("summary", "recognize"):
        raise RegenerationError("请选择有效的重新生成方式。")
    with closing(store.connect()) as conn:
        lecture, old_pages = _snapshot(conn, course_id, sub_id)
    course_title = lecture["course_title"] or course_id
    reporter = Reporter(on_progress)
    reporter.set_progress_context(0, 1, course_id=course_id, course_title=course_title,
                                  sub_id=sub_id, sub_title=lecture["sub_title"] or sub_id)
    transcript, segments = lecture["transcript"] or "", None
    pages = old_pages

    if mode == "recognize":
        staged = Database(":memory:")
        with closing(staged.conn):
            staged.upsert_course(course_id, course_title, "")
            staged.insert_lecture(sub_id, course_id, lecture["sub_title"], lecture["date"])
            try:
                transcript, segments = _recognize(staged, lecture, reporter)
            except RegenerationError:
                raise
            except Exception as exc:
                print("Regeneration: recording processing failed:", type(exc).__name__, flush=True)
                raise RegenerationError("重新读取或识别录播失败，请检查学校登录、录播和本机识别环境。") from None
            pages = _pages(staged.conn, sub_id)
        if any(p["ocr_status"] in ("pending", "failed") for p in pages):
            raise RegenerationError("课件识别未全部完成，已保留原记录。")
        if (old_pages and not pages) or (_recognized_pages(old_pages) and not _recognized_pages(pages)):
            raise RegenerationError("本次未能读回原有课件文字，已保留原记录。")

    duration = max((p["created_sec"] or 0 for p in pages), default=0) if mode == "recognize" else 0
    if not _usable_speech(transcript, duration):
        if mode == "recognize":
            raise RegenerationError("本节可识别的课堂讲话过少，已保留原记录。")
        transcript = ""
    content, _ = bucketer.assemble(transcript, segments, _recognized_pages(pages))
    if not content.strip():
        raise RegenerationError("本节没有可用于生成摘要的转录或课件文字，可以选择重新识别录播。")
    if not transcript:
        content = "本节材料仅包含课件文字。请在摘要开头注明依据，并避免推测老师的口头补充。\n\n" + content
    reporter.progress("summarize", "正在使用所选 API 重新生成摘要")
    try:
        summary, model = Summarizer().summarize(course_title, content)
        if not summary or not summary.strip():
            raise ValueError("Empty summary")
    except Exception as exc:
        print("Regeneration: summary request failed:", type(exc).__name__, flush=True)
        raise RegenerationError("所选 API 未生成可用摘要，请检查 API 设置或稍后重试。") from None

    with closing(sqlite3.connect(store.db)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        if _snapshot(conn, course_id, sub_id) != (lecture, old_pages):
            raise RegenerationError("生成期间这节课的资料已更新，请刷新后重新选择。")
        if mode == "recognize":
            conn.execute("UPDATE lectures SET transcript=? WHERE sub_id=?", (transcript, sub_id))
            conn.execute("DELETE FROM ppt_pages WHERE sub_id=?", (sub_id,))
            conn.executemany(f"INSERT INTO ppt_pages ({_PAGE_FIELDS}) VALUES "
                             "(:sub_id,:page_num,:created_sec,:pptimgurl,:text,:ocr_status,:ocr_at,:dhash)", pages)
        conn.execute("""UPDATE lectures SET summary=?, summary_model=?, processed_at=?,
                        error_stage=NULL, error_msg=NULL, error_count=0 WHERE sub_id=?""",
                     (summary, provider_label or model, datetime.now().isoformat(), sub_id))
    reporter.progress("done", "本节新笔记已保存", completed=1)
    return 0
