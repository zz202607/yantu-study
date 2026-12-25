"""Turn a checked day sheet into grades, wrong-book entries and practice totals.

The print already knows which questions were review and which were new, so the
user only marks the exceptions ("this one was wrong, cause = calc").  This
module owns the derivation:

* review items run through the normal scheduling path (7/15/30 ladder);
* new wrong items become wrong-book rows with their tags and photo;
* new answers become one practice row, so the four totals are never typed;
* everything not flagged is treated as done correctly.
"""

import re
from datetime import datetime
from pathlib import Path

RESULTS = ("correct", "wrong", "skipped", "overtime")
VALID_TAGS = ("concept", "calc", "standard", "misread")

PRINT_FILE_RE = re.compile(r"^岩土-(.+)-(\d{8})-(\d{6})\.pdf$")
QID_TOKEN_RE = re.compile(
    r"^(?:W\d{4}-\d{2}-\d{2}(?:-\d+)?|[CZ]\d{1,2}-\d{1,3}"
    r"|[AK]\d{4}-[A-Z]-\d{1,3}|M\d{1,2}-\d{1,3})$"
)


def _lines_to_qids(lines):
    """Qids on the cover tick table or the question-page headers.

    Answer pages put "答案" between the qid and the separator, so they are
    skipped.  Cover rows read "C3-12  对□ 错□ 放弃□ 超时□" and question pages
    read "C3-12  ∙  来源：…"; first-seen order is kept.
    """
    out = []
    for raw in lines:
        line = str(raw or "").replace("\xa0", " ").strip()
        head = line.split(None, 1)
        if not head or not QID_TOKEN_RE.match(head[0]):
            continue
        rest = (head[1] if len(head) > 1 else "").strip()
        if not (rest.startswith("对") or rest.startswith("∙")
                or rest.startswith("·") or rest.startswith("来源")):
            continue
        if head[0] not in out:
            out.append(head[0])
    return out


def parse_printed_pdf(path):
    """The qids actually printed on one generated sheet, in order."""
    import pymupdf

    doc = pymupdf.open(str(path))
    try:
        lines = []
        for page in doc:
            lines.extend(page.get_text().splitlines())
    finally:
        doc.close()
    return _lines_to_qids(lines)


def _infer_scope(title):
    if title == "今日卷":
        return "today"
    if title == "本周任务卷" or re.match(r"^第\s*\d+\s*周任务卷$", title):
        return "plan"
    if "复习卷" in title:
        return "review"
    return "printed"


def sheet_items(scope, qids, sections, failed=(), session=None,
                today_session_id=None):
    """Which qids were on a printed sheet and which ride a review session.

    Review items are graded through the frozen session (7/15/30 schedule);
    everything else counts as a new question for practice totals.  A weekly
    task sheet is all new; a review print uses the open session's queue;
    a hand-picked print splits by membership in that queue.
    """
    failed = {str(qid) for qid in failed or () if qid}
    if scope == "today":
        items = []
        for section in sections or ():
            role = "review" if section.get("short") == "复" else "new"
            items.extend({"qid": qid, "role": role} for qid in section["qids"])
        return ([item for item in items if item["qid"] not in failed],
                today_session_id)
    items = [
        {"qid": qid, "role": "new"}
        for qid in qids or () if qid not in failed
    ]
    if scope == "plan":
        return items, None
    session_id, queue = None, []
    if session and session.get("id") and not session.get("finished"):
        graded = set((session.get("graded") or {}).keys())
        queue = [q for q in session.get("queue") or () if q not in graded]
        if queue:
            session_id = session["id"]
    in_queue = set(queue)
    for item in items:
        if item["qid"] in in_queue:
            item["role"] = "review"
    if not any(item["role"] == "review" for item in items):
        session_id = None
    return items, session_id


def _pack_distance(pack, stamp):
    """Seconds between a pack's saved time and the filename timestamp."""
    try:
        created = datetime.fromisoformat(str(pack.get("created_at") or ""))
    except ValueError:
        return None
    if created.tzinfo is None:
        return None
    return abs((created - stamp).total_seconds())


_RECOVER_MEMO = {}


def recover_printed(store, exports_dir, tolerance=600):
    """Register export PDFs that no pack points at yet as checkable sheets.

    A sheet can be printed before it was recorded (or dropped into
    data/exports by hand).  Packs saved before file names were stored match
    by title and a nearby timestamp and just get the name attached; anything
    left is read from the PDF (cover table / question headers) and becomes a
    selectable open pack.  Returns the newly created packs.
    """
    exports = Path(exports_dir)
    if not exports.is_dir():
        return []
    files = []
    for path in sorted(exports.glob("岩土-*.pdf")):
        try:
            stat = path.stat()
        except OSError:
            continue
        files.append((path, path.name, stat.st_mtime_ns, stat.st_size))
    key = (str(exports.resolve()), str(store.db_path))
    sig = (tuple((name, mtime, size) for _, name, mtime, size in files),
           store.day_pack_fingerprint())
    if _RECOVER_MEMO.get(key) == sig:
        return []
    _RECOVER_MEMO[key] = sig

    known = store.list_day_packs(limit=500, include_superseded=True)
    linked = {pack["filename"] for pack in known if pack.get("filename")}
    unlinked = [pack for pack in known if not pack.get("filename")]
    created = []
    for path, name, _, _ in files:
        if name in linked:
            continue
        match = PRINT_FILE_RE.match(name)
        if not match:
            continue
        title, ymd, hms = match.group(1), match.group(2), match.group(3)
        try:
            stamp = datetime.strptime(ymd + hms, "%Y%m%d%H%M%S").astimezone()
        except ValueError:
            continue
        best, best_gap = None, None
        for pack in unlinked:
            if pack["title"] != title:
                continue
            gap = _pack_distance(pack, stamp)
            if gap is None or gap > tolerance:
                continue
            if best_gap is None or gap < best_gap:
                best, best_gap = pack, gap
        if best is not None:
            store.link_day_pack_file(best["id"], name)
            unlinked.remove(best)
            linked.add(name)
            continue
        try:
            qids = parse_printed_pdf(path)
        except Exception:  # noqa: BLE001 - one bad PDF must not block the list
            qids = []
        if not qids:
            continue
        try:
            pack = store.save_day_pack(
                [{"qid": qid, "role": "new"} for qid in qids],
                day=stamp.strftime("%Y-%m-%d"), title=title,
                scope=_infer_scope(title), filename=name,
                created_at=stamp.isoformat(timespec="seconds"),
            )
        except ValueError:
            continue
        created.append(pack)
        linked.add(name)
    return created


def _index_results(pack, results):
    """Validate the submitted rows and default every other item to correct."""
    catalog = {item["qid"]: item["role"] for item in pack.get("items") or []}
    submitted = {}
    for row in results or ():
        qid = str(row.get("qid") or "").strip().upper()
        if qid not in catalog:
            raise ValueError("题 %s 不在这张卷里" % (qid or "?"))
        result = str(row.get("result") or "").strip().lower()
        if result not in RESULTS:
            raise ValueError("未知结果：%s" % result)
        tags = [str(tag).strip().lower() for tag in row.get("tags") or ()]
        bad = [tag for tag in tags if tag not in VALID_TAGS]
        if bad:
            raise ValueError("未知错因：%s" % bad[0])
        submitted[qid] = {
            "result": result,
            "tags": list(dict.fromkeys(tags)),
        }
    merged = []
    for item in pack.get("items") or []:
        hit = submitted.get(item["qid"], {})
        merged.append({
            "qid": item["qid"],
            "role": item["role"],
            "result": hit.get("result", "correct"),
            "tags": hit.get("tags", []),
        })
    return merged


def apply_results(store, pack, results, photo_sha=None, now=None):
    """Apply a checked sheet once; returns the closed pack and a summary."""
    if not pack:
        raise ValueError("今日卷不存在")
    if pack.get("closed"):
        raise ValueError("这张卷已经归档")
    photo = None
    if photo_sha:
        photo = store.photo(str(photo_sha))
        if not photo:
            raise ValueError("照片不存在")
    merged = _index_results(pack, results)
    # Grade in the frozen session's queue order.  The review cursor finishes
    # a session when it walks off the end, so grading a later card first would
    # end the round before the earlier cards are recorded.
    session_queue = []
    if pack.get("session_id"):
        session_queue = (
            store.session(pack["session_id"]).get("queue") or []
        )
    order = {qid: index for index, qid in enumerate(session_queue)}
    merged = sorted(
        merged,
        key=lambda item: (
            0 if item["role"] == "review" else 1,
            order.get(item["qid"], len(order)),
        ),
    )
    # What was already answered as a new question on an earlier checked
    # sheet; repeats still get graded and filed but must not count again.
    done_before = set(store.done_questions())
    summary = {
        "review": {"total": 0, "correct": 0, "wrong": 0, "skipped": 0},
        "new": {"total": 0, "correct": 0, "wrong": 0, "skipped": 0,
                "overtime": 0},
        "wrongs": [],
        "warnings": [],
        "photo": photo["sha256"] if photo else "",
        "practice_id": None,
    }

    # A sheet can be checked days after printing; anything already graded in
    # the app since then must not be rescheduled a second time.
    review_qids = [
        item["qid"] for item in merged if item["role"] == "review"
    ]
    already = store.reviewed_since(review_qids, pack.get("created_at"))
    graded_qids = []

    for item in merged:
        qid, role, result = item["qid"], item["role"], item["result"]
        if role == "review":
            summary["review"]["total"] += 1
            if result == "skipped":
                summary["review"]["skipped"] += 1
                continue
            if qid in already:
                summary["review"]["skipped"] += 1
                summary["warnings"].append(
                    "%s：打印后已在 App 里评过，这次不改排期" % qid)
                continue
            graded_qids.append(qid)
            grade = "correct" if result in ("correct", "overtime") else "wrong"
            summary["review"]["correct" if grade == "correct" else "wrong"] += 1
            session_id = pack.get("session_id")
            if not session_id:
                summary["warnings"].append(
                    "%s 没有可用的复习会话，未改排期" % qid)
                continue
            try:
                store.grade(
                    session_id, qid, grade,
                    tags=item["tags"] if grade == "wrong" else None,
                    process_photo_sha=(
                        photo["sha256"] if (grade == "wrong" and photo) else None
                    ),
                    now=now,
                )
            except ValueError as exc:
                summary["warnings"].append("%s：%s" % (qid, exc))
            continue

        summary["new"]["total"] += 1
        if result == "skipped":
            summary["new"]["skipped"] += 1
        elif result == "correct":
            summary["new"]["correct"] += 1
        elif result == "overtime":
            summary["new"]["correct"] += 1
            summary["new"]["overtime"] += 1
        else:
            summary["new"]["wrong"] += 1
            summary["wrongs"].append(qid)

    wrong_new = [
        {"qid": item["qid"], "family": item["qid"][0], "source": "paper",
         "tags": item["tags"], "photo_sha": photo["sha256"] if photo else None}
        for item in merged
        if item["role"] == "new" and item["result"] == "wrong"
    ]
    if wrong_new:
        result = store.add_attempts(wrong_new)
        for row in result.get("errors") or ():
            summary["warnings"].append(
                "%s：%s" % (row.get("qid"), row.get("detail")))

    # Repeats (a qid already done on an earlier sheet) are reported but not
    # credited to the weekly new-question target a second time.
    repeat_new = [
        item["qid"] for item in merged
        if item["role"] == "new" and item["qid"] in done_before
    ]
    fresh = [
        item for item in merged
        if item["role"] == "new" and item["qid"] not in done_before
    ]
    fresh_skipped = sum(1 for item in fresh if item["result"] == "skipped")
    fresh_correct = sum(
        1 for item in fresh if item["result"] in ("correct", "overtime")
    )
    fresh_overtime = sum(1 for item in fresh if item["result"] == "overtime")
    attempted = len(fresh) - fresh_skipped
    summary["repeat_new"] = repeat_new
    summary["counted_new"] = attempted

    moment = now if isinstance(now, datetime) else datetime.now().astimezone()
    done_now = [
        item["qid"] for item in merged
        if item["role"] == "new" and item["result"] in ("correct", "overtime")
    ]
    if done_now:
        store.mark_done_questions(done_now, at=moment)

    if attempted > 0:
        # The sitting belongs to the day the results are checked: a weekly
        # sheet printed last week but done today counts toward today's week.
        practice = store.add_practice_session(
            day=moment.strftime("%Y-%m-%d"),
            source="paper",
            category="mixed",
            attempted=attempted,
            correct=fresh_correct,
            abandoned=fresh_skipped,
            overtime=fresh_overtime,
            minutes=0,
            note="%s自动归档" % (pack.get("title") or "今日卷"),
        )
        summary["practice_id"] = practice["id"]

    closed = store.close_day_pack(
        pack["id"], results=merged,
        photo_id=photo["id"] if photo else None,
        summary=summary,
    )
    # Queues built from the pre-check schedule must not ask these questions
    # again; unstarted ones are dropped outright.
    try:
        store.prune_review_sessions(
            graded_qids, keep_session_id=pack.get("session_id"))
    except Exception:  # noqa: BLE001 - the sheet is closed; cleanup is extra
        pass
    return {"pack": closed, "summary": summary}
