"""Select local, course-scoped evidence for a single model request."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from contextlib import closing

from src.runtime.local_store import LocalStore


MATERIAL_BUDGET = 15_000  # Characters, including an allowance for each source label.
PASSAGE_SIZE = 1_000


def _source(row, kind, text, page_num=None):
    return {"sub_id": row["sub_id"], "sub_title": (row["sub_title"] or row["sub_id"])[:120],
            "date": (row["date"] or "")[:32],
            "kind": kind, "page_num": page_num, "text": text}


def _read_course(store, course_id):
    by_lecture = {}
    with closing(store.connect()) as conn:
        course = conn.execute("SELECT title FROM courses WHERE course_id=?", (course_id,)).fetchone()
        if course is None:
            raise ValueError("找不到这门课程。")
        for row in conn.execute("""
            SELECT sub_id, sub_title, date, summary, transcript FROM lectures
            WHERE course_id=? ORDER BY date, sub_title, sub_id
        """, (course_id,)):
            by_lecture[row["sub_id"]] = [
                _source(row, kind, row[kind]) for kind in ("summary", "transcript")
                if (row[kind] or "").strip()
            ]
        for row in conn.execute("""
            SELECT l.sub_id, l.sub_title, l.date, p.page_num, p.text
            FROM ppt_pages p JOIN lectures l USING(sub_id)
            WHERE l.course_id=? AND p.ocr_status='done' AND p.text IS NOT NULL
            ORDER BY l.sub_id, p.page_num
        """, (course_id,)):
            if row["text"].strip():
                by_lecture[row["sub_id"]].append(_source(row, "pages", row["text"], row["page_num"]))
    groups = [docs for docs in by_lecture.values() if docs]
    if not groups:
        raise ValueError("这门课还没有可用于问答的资料。请先解析至少一节课。")
    return (course["title"] or course_id)[:180], groups


def _header_size(doc):
    return 80 + len(doc["sub_title"]) + len(doc["sub_id"]) + len(doc["date"])


# Remove question phrasing before taking Chinese character pairs. This retains
# short subject terms such as 熵 and avoids ranking lectures by words like 如何.
_QUESTION_WORDS = re.compile(
    "为什么|是什么|有什么|有哪些|怎么样|怎么|如何|哪些|什么|请问|请你|"
    "这门课(?:程)?|本课程|这学期|整个学期|整门课(?:程)?|整学期|各课次|课程|全课|"
    "帮我|一下|梳理|概述|概括|回顾|总结|复习|大纲|知识框架|框架|知识点|主要|内容|"
    "核心思想|核心概念|核心主题|知识体系|知识脉络|重点|要点|列出|整理|"
    "讲了|讲过|讲的|介绍了|老师|我们|请|的|了"
)
_ENGLISH_STOP = set(
    "a an the is are was were what how why where when who which in on by for of to do does "
    "and or can could would you me give explain please this that course lecture lectures "
    "class semester overview summarize summary main topics outline review entire whole covered".split()
)


def _query_terms(question):
    terms = set()
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z0-9_]+|[α-ω]+",
                           _QUESTION_WORDS.sub(" ", question.casefold())):
        if len(word) > 1 and "\u3400" <= word[0] <= "\u9fff":
            terms.update(word[i:i + 2] for i in range(len(word) - 1))
        elif word not in _ENGLISH_STOP:
            terms.add(word)
    return terms


def _spread(items, count):
    if len(items) <= count:
        return items
    if count == 1:
        return items[:1]
    return [items[round(i * (len(items) - 1) / (count - 1))] for i in range(count)]


def _overview(groups):
    # Cover the semester in date order. Each lecture contributes its summary
    # when available, otherwise its transcript or passages across its OCR pages.
    groups = _spread(groups, 32)
    remaining = MATERIAL_BUDGET
    selected = []
    for index, group in enumerate(groups):
        room = remaining // (len(groups) - index)
        docs = [doc for doc in group if doc["kind"] == group[0]["kind"]]
        if sum(_header_size(doc) + len(doc["text"]) for doc in docs) > room:
            header = _header_size(docs[0])
            count = max(1, room // (700 + header))
            width = max(1, room // count - header)
            parts = [{**doc, "text": doc["text"][start:start + width]} for doc in docs
                     for start in range(0, len(doc["text"]), width)]
            docs = _spread(parts, count)
        selected.extend(docs)
        remaining -= sum(_header_size(doc) + len(doc["text"]) for doc in docs)
    return selected


def _relevant(groups, weights):
    # Modest overlap keeps terms split by a passage boundary searchable, even
    # in unpunctuated ASR. Count the number of passages containing each query term.
    passages = []
    frequencies = Counter()
    count = 0
    for group in groups:
        for doc in group:
            text = doc["text"]
            title = doc["sub_title"].casefold()
            for start in range(0, len(text), PASSAGE_SIZE - 100):
                excerpt = text[start:start + PASSAGE_SIZE]
                folded = excerpt.casefold()
                hits = {term for term in weights if term in folded or term in title}
                if hits:
                    passages.append(({**doc, "text": excerpt}, hits))
                    frequencies.update(hits)
                count += 1
                if start + PASSAGE_SIZE >= len(text):
                    break
    if not passages:
        return _overview(groups)

    importance = {term: weights[term] * math.log1p(count / frequency)
                  for term, frequency in frequencies.items()}
    by_lecture = defaultdict(list)
    for index, (doc, hits) in enumerate(passages):
        by_lecture[doc["sub_id"]].append((sum(importance[t] for t in hits), index))
    ranked = []
    for matches in by_lecture.values():
        # Repeated hits in a single long transcript should leave room for
        # relevant explanations from other lectures.
        matches.sort(key=lambda item: (-item[0], item[1]))
        for rank, (score, index) in enumerate(matches):
            ranked.append((score / (1 + 0.3 * rank), index))

    selected = []
    seen = set()
    remaining = MATERIAL_BUDGET
    for _, index in sorted(ranked, key=lambda item: (-item[0], item[1])):
        doc = passages[index][0]
        identity = (doc["sub_id"], doc["text"])
        cost = _header_size(doc) + len(doc["text"])
        if cost <= remaining and identity not in seen:
            selected.append(doc)
            seen.add(identity)
            remaining -= cost
    return selected


def select_material(store: LocalStore, course_id: str, question: str, previous_question: str = "") -> dict:
    title, groups = _read_course(store, course_id)
    docs = [doc for group in groups for doc in group]
    complete = sum(len(doc["text"]) + _header_size(doc) for doc in docs) <= MATERIAL_BUDGET
    if not complete:
        current_terms = _query_terms(question)
        # An explicit overview starts afresh even after a topical question.
        broad = re.search(r"整门课|这门课|全课|大纲|概述|总结|overview|outline|summar", question, re.I)
        weights = {} if broad and not current_terms else dict.fromkeys(_query_terms(previous_question), 0.35)
        weights.update(dict.fromkeys(current_terms, 1.0))
        docs = _relevant(groups, weights) if weights else _overview(groups)
    return {"course_title": title, "lecture_count": len(groups), "complete": complete,
            "sources": [{"id": i, **doc} for i, doc in enumerate(docs, 1)]}
