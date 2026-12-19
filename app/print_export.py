"""Build one A4 question sheet plus one answer sheet from wrong-book rows.

The packing rules are the M0 print samples' rules: native physical size (max
125%), a writing area under every question, answers on their own pages.  The
only addition is per-item writing space, so a mixed C/Z sheet gives case
questions room and lets short knowledge questions share a page.

Z-family questions print answer and solution on the same page, so their crop
is split at 【答案】 and the two halves go to opposite sheets.
"""

import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import pymupdf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import crop_question as CQ  # noqa: E402
import make_print_sample as MPS  # noqa: E402
from app.pacing import fit_counts, minutes_for  # noqa: E402

MAX_QUESTIONS = 30
# A travel pack prints several days at once; the per-request cap is higher but
# still bounded so one request cannot occupy the printer loop for minutes.
MAX_WEEK_QUESTIONS = 100
# The one-tap day sheet: today's review (the queue is capped at 20 anyway)
# plus today's new questions, kept to one printable sitting.
TODAY_MAX_QUESTIONS = 40
TODAY_REVIEW_CAP = 20
DEFAULT_PRINT_NAME = "打印卷"
BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]+')
CROP_DPI = 300
CASE_FAMILIES = set("CAM")
CASE_WRITE = MPS.WRITE["question_case"]
KNOW_WRITE = MPS.WRITE["question_know"]
QID_RE = re.compile(
    r"^(?:[CZ]\d{1,2}-\d{1,3}|[AK]\d{4}-[A-Z]-\d{1,3}|M\d{1,2}-\d{1,3})$"
)


def safe_title(text, fallback=DEFAULT_PRINT_NAME, limit=40):
    """A Windows-safe label for a downloaded file; Chinese is kept."""
    name = BAD_NAME_CHARS.sub("-", str(text or "").strip())
    name = re.sub(r"\s+", " ", name).strip(" .-")
    if not name:
        name = fallback
    return name[:limit].strip(" .-") or fallback


def print_filename(title, fallback=DEFAULT_PRINT_NAME, now=None):
    """Distinct download name: 岩土-<title>-YYYYMMDD-HHMMSS.pdf.

    A bare timestamp is hard to tell apart in a download folder; the title is
    what the user printed.  Seconds keep two prints of the same scope apart.
    """
    moment = now.timestamp() if isinstance(now, datetime) else now
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(moment))
    name = safe_title(title, fallback)
    if not name.startswith("岩土-"):
        name = "岩土-" + name
    return "%s-%s.pdf" % (name, stamp)


def parse_qid_list(text):
    """Split a hand-picked qid list into full keys, keeping first-seen order.

    Only full keys are accepted: a bare "3-11" exists in both the case and the
    knowledge book, so the caller has to resolve the family before printing.
    """
    out = []
    for part in re.split(r"[,;，；、\s]+", text or ""):
        candidate = part.strip().upper()
        if QID_RE.match(candidate):
            out.append(candidate)
    return list(dict.fromkeys(out))


def _short(book):
    """A readable book name: drop 【…】 tags, a leading year and scan suffixes."""
    name = re.sub(r"【[^】]*】", "", Path(book).stem)
    name = name.replace("_扫描版", "").replace("高清版", "")
    name = re.sub(r"^\d{4}", "", name)
    return name.strip()


def _render(qid, prefer, tmp_dir, suffix):
    book, pages, _, _ = CQ.resolve_qid(qid, prefer=prefer)
    number = int(qid.split("-")[-1])
    segments = CQ.plan_segments(book, pages, number, qid)
    if not segments:
        raise ValueError("找不到题号位置（第 %s 页）" % pages[0])
    path = Path(tmp_dir) / ("%s_%s.png" % (qid.replace("-", "_"), suffix))
    CQ.render_segments(book, segments, str(path), dpi=CROP_DPI)
    MPS.clean_and_trim(str(path))
    short = _short(book)
    source = "来源：%s 第 %s 页" % (short, pages[0])
    return path, source, short


def _split_z(full_path, tmp_dir, qid, engine, ocr_lock):
    qpath = Path(tmp_dir) / ("%s_zq.png" % qid.replace("-", "_"))
    apath = Path(tmp_dir) / ("%s_za.png" % qid.replace("-", "_"))
    if ocr_lock is not None:
        with ocr_lock:
            split = CQ.split_z_answer(
                str(full_path), str(qpath), str(apath), engine=engine
            )
    else:
        split = CQ.split_z_answer(
            str(full_path), str(qpath), str(apath), engine=engine
        )
    if not split:
        return None, None
    MPS.clean_and_trim(str(qpath))
    MPS.clean_and_trim(str(apath))
    return qpath, apath


def _stamp(doc, title, answer_from, cover_pages=0, skip_pages=None):
    """Stamp the header and footer, numbering questions and answers separately.

    The answer block restarts at 1, so a sealed answer sheet can be handled on
    its own ("答案 第 3/8 页") without borrowing the question sheet's numbering.
    Covers are left blank and are not counted in either sequence.
    """
    skip = set(range(cover_pages)) | set(skip_pages or ())
    parts = (
        ("题面", [i for i in range(doc.page_count)
                 if i < answer_from and i not in skip]),
        ("答案", [i for i in range(doc.page_count)
                 if i >= answer_from and i not in skip]),
    )
    for part, indices in parts:
        total = len(indices)
        for number, i in enumerate(indices, 1):
            page = doc[i]
            MPS.text_line(
                page, "%s · %s" % (title, part), 40, 9,
                color=(0.25, 0.25, 0.25),
            )
            MPS.text_line(
                page, "%s 第 %d/%d 页" % (part, number, total), 40, 9,
                right=True, color=(0.25, 0.25, 0.25),
            )
            page.draw_line(
                pymupdf.Point(MPS.MARGIN, 48),
                pymupdf.Point(MPS.A4[0] - MPS.MARGIN, 48),
                color=(0.6, 0.6, 0.6),
                width=0.5,
            )


def _cover_page(doc, cover, title):
    """A one-page task sheet: what to do, qids, and a result tick table."""
    page = doc.new_page(width=MPS.A4[0], height=MPS.A4[1])
    MPS.text_line(page, cover.get("title") or title, 72, 18)
    if cover.get("subtitle"):
        MPS.text_line(page, cover["subtitle"], 96, 10, color=(0.35, 0.35, 0.35))
    y = 128
    for task in (cover.get("tasks") or [])[:10]:
        MPS.text_line(page, "□ " + task.get("label", ""), y, 10)
        if task.get("qids"):
            MPS.text_line(
                page, "   " + "、".join(task["qids"]), y + 14, 8,
                color=(0.4, 0.4, 0.4),
            )
        y += 34
    qids = cover.get("qids") or []
    if qids:
        y = max(y + 6, 260)
        MPS.text_line(page, "结果回填（做完直接照此录 App）", y, 11)
        y += 22
        half = (len(qids) + 1) // 2
        for index, qid in enumerate(qids):
            column = 0 if index < half else 1
            row = index if column == 0 else index - half
            x = MPS.MARGIN if column == 0 else MPS.A4[0] / 2 + 8
            text = "%s   对□ 错□ 放弃□ 超时□" % qid
            box = pymupdf.Rect(x, y + row * 15, x + 250, y + row * 15 + 14)
            page.insert_textbox(
                box, text, fontname="msyh", fontfile=MPS.FONT, fontsize=8,
                color=(0.3, 0.3, 0.3),
            )
    return page


def day_pack(review_qids, new_qids, day_label="", max_total=TODAY_MAX_QUESTIONS,
             minutes=0):
    """Sections and one cover page for the one-tap "today" sheet.

    Review comes first and keeps the frozen queue order; today's new-question
    share fills the remaining room.  Section titles are omitted on purpose:
    a day sheet gets one cover, not one cover per part.

    `minutes` is the short-session box (30 / 60 minutes): review questions are
    kept first because their dates are what compound when left undone.
    """
    review = list(dict.fromkeys(
        str(qid).strip().upper() for qid in review_qids or () if qid
    ))[:TODAY_REVIEW_CAP]
    taken, room = set(review), max(0, max_total - len(review))
    new = []
    for qid in new_qids or ():
        key = str(qid).strip().upper()
        if not key or key in taken or len(new) >= room:
            continue
        taken.add(key)
        new.append(key)
    if minutes and minutes > 0:
        keep_review, keep_new = fit_counts(
            minutes, len(review), len(new),
            review_cap=TODAY_REVIEW_CAP, total_cap=max_total,
        )
        review, new = review[:keep_review], new[:keep_new]
    sections = []
    if review:
        sections.append({"short": "复", "qids": review})
    if new:
        sections.append({"short": "新", "qids": new})
    tasks = []
    if review:
        tasks.append({"label": "错题复习 %d 题" % len(review)})
    if new:
        tasks.append({"label": "今日新题 %d 题" % len(new)})
    tasks.append({"label": "做完回 App：复习评分 → 上传手写 → 记四个数"})
    cover = {
        "title": "今日卷",
        "subtitle": ("%s · " % day_label if day_label else "")
        + "复习 %d 题 + 新题 %d 题 · 约 %d 分钟" % (
            len(review), len(new), minutes_for(len(review), len(new))),
        "tasks": tasks,
        "qids": review + new,
    }
    return sections, cover


def _normalize_sections(qids, sections, max_questions):
    """One internal shape for a plain sheet and a multi-day pack.

    Returns `(sections, kept)` where every section keeps its title/subtitle
    and only qids inside the global cap; first-seen order wins.
    """
    if sections:
        seen, normalized = set(), []
        for raw in sections:
            keep = []
            for qid in raw.get("qids") or []:
                qid = str(qid).strip().upper()
                if qid and qid not in seen:
                    seen.add(qid)
                    keep.append(qid)
            if keep:
                normalized.append({**raw, "qids": keep})
        sections = normalized
    else:
        seen, keep = set(), []
        for qid in qids or []:
            qid = str(qid).strip().upper()
            if qid and qid not in seen:
                seen.add(qid)
                keep.append(qid)
        sections = [{"qids": keep}]
    kept = [qid for section in sections for qid in section["qids"]]
    allowed = kept[:max_questions]
    allowed_set = set(allowed)
    for section in sections:
        section["qids"] = [qid for qid in section["qids"] if qid in allowed_set]
    return [section for section in sections if section["qids"]], allowed


def export_pdf(qids=None, out_path=None, title="", tmp_dir=None, engine=None,
               ocr_lock=None, jpeg=None, writing_scale=1.0, result_boxes=False,
               cover=None, sections=None, max_questions=MAX_QUESTIONS,
               ext_images=None):
    """Write one PDF; returns page counts and per-question problems.

    `jpeg=(dpi, quality)` embeds page images as compressed JPEG.  Default is
    the lossless PNG path used by the print samples.  `writing_scale` gives
    more/less writing space; `result_boxes` prints a tick line under each
    question; `cover` prepends a task/result sheet.

    `sections` turns the sheet into a multi-day pack: each `{title, subtitle,
    qids}` gets a small cover page, its question pages follow in order, and
    every answer waits on the sealed answer pages at the end.
    """
    sections, qids = _normalize_sections(qids, sections, max_questions)
    if not qids:
        raise ValueError("没有可打印的题")
    try:
        writing_scale = max(0.6, min(float(writing_scale or 1.0), 1.8))
    except (TypeError, ValueError):
        writing_scale = 1.0

    doc = pymupdf.open()
    cover_pages = set()
    if cover:
        # An explicit empty list is meaningful (a week pack: day covers carry
        # their own tables, and 100 qids would overflow one page).
        cover_qids = cover["qids"] if "qids" in cover else qids
        _cover_page(doc, {**cover, "qids": cover_qids}, title)
        cover_pages.add(0)
    errors = []
    answered = 0
    question_pages = 0
    question_count = 0
    answer_items = []
    printed_sections = []

    for section in sections:
        section_cover = None
        if section.get("title"):
            _cover_page(
                doc,
                {
                    "title": section["title"],
                    "subtitle": section.get("subtitle"),
                    "qids": section["qids"],
                },
                title,
            )
            section_cover = doc.page_count - 1
            cover_pages.add(section_cover)
        sheet = MPS.Sheet(doc, "question_case", CASE_WRITE * writing_scale)
        sheet.jpeg = jpeg
        sheet.result_boxes = bool(result_boxes)
        section_answers = []
        for qid in section["qids"]:
            family = qid[0]
            if family == "W":
                # External homework already holds full-page PNGs; no catalog
                # crop or answer split is involved.
                images = ext_images(qid) if ext_images else None
                qpaths = (images or {}).get("q") or []
                apaths = (images or {}).get("a") or []
                if not qpaths:
                    errors.append({"qid": qid, "detail": "公众号题图片缺失"})
                    continue
                for path in qpaths:
                    sheet.add(qid, "公众号题", path,
                              min_write=CASE_WRITE * writing_scale)
                if apaths:
                    for path in apaths:
                        section_answers.append(
                            ("%s 答案" % qid, "公众号题", path)
                        )
                        answered += 1
                else:
                    errors.append({"qid": qid, "detail": "没有答案图"})
                continue
            try:
                prefer = "blank" if family == "C" else "solutions"
                full, source, _ = _render(qid, prefer, tmp_dir, "q")
            except (Exception, SystemExit) as exc:  # noqa: BLE001 - one bad qid
                errors.append({"qid": qid, "detail": "题面失败：%s" % exc})
                continue
            label = qid  # the source line already names the book and page
            write = (CASE_WRITE if family in CASE_FAMILIES
                     else KNOW_WRITE) * writing_scale

            answer_path = None
            if family == "Z":
                qpath, apath = _split_z(full, tmp_dir, qid, engine, ocr_lock)
                if qpath:
                    full = qpath
                    answer_path = apath
                else:
                    errors.append(
                        {"qid": qid, "detail": "没找到【答案】行，题面可能带答案"}
                    )
            sheet.add(label, source, str(full), min_write=write)

            if family == "Z":
                if answer_path:
                    section_answers.append(
                        ("%s 答案" % qid, source, str(answer_path))
                    )
                    answered += 1
                continue
            try:
                if family == "C":
                    apath, asource, _ = _render(qid, "solutions", tmp_dir, "a")
                else:
                    pair = CQ.answer_pages(qid)
                    if not pair:
                        errors.append({"qid": qid, "detail": "没有答案页"})
                        continue
                    book, pages = pair
                    number = int(qid.split("-")[-1])
                    segments = CQ.plan_segments(book, pages, number, qid)
                    if not segments:
                        errors.append({"qid": qid, "detail": "找不到答案位置"})
                        continue
                    apath = Path(tmp_dir) / ("%s_a.png" % qid.replace("-", "_"))
                    CQ.render_segments(book, segments, str(apath), dpi=CROP_DPI)
                    MPS.clean_and_trim(str(apath))
                    asource = "来源：%s 第 %s 页" % (_short(book), pages[0])
                section_answers.append(
                    ("%s 答案" % qid, asource, str(apath))
                )
                answered += 1
            except (Exception, SystemExit) as exc:  # noqa: BLE001
                errors.append({"qid": qid, "detail": "答案失败：%s" % exc})
        if sheet.items:
            sheet.render()
            question_pages += len(sheet.pages)
            question_count += len(sheet.items)
            printed_sections.append({
                "title": section.get("title"),
                "count": len(sheet.items),
            })
        elif section_cover is not None:
            # Every crop failed: an empty day cover would claim work that
            # cannot be printed.  The index is the last page, nothing follows.
            doc.delete_page(section_cover)
            cover_pages.discard(section_cover)
        answer_items.append(section_answers)

    try:
        if not question_count:
            raise ValueError("所有题面都没生成出来")
        answer_from = doc.page_count
        answer_page_count = 0
        for section, entries in zip(sections, answer_items):
            sheet = MPS.Sheet(doc, "answer", MPS.WRITE["answer"])
            sheet.jpeg = jpeg
            prefix = section.get("short") or ""
            for label, source, path in entries:
                sheet.add(("%s %s" % (prefix, label)).strip(), source, path)
            if sheet.items:
                sheet.render()
                answer_page_count += len(sheet.pages)
        _stamp(doc, title, answer_from, skip_pages=cover_pages)
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        # The header font is a full 20 MB CJK collection; subsetting keeps a
        # 30-question sheet small enough to spool quickly at 300 dpi.
        try:
            doc.subset_fonts()
        except Exception:  # noqa: BLE001 - a subset failure must not kill the print
            pass
        doc.save(str(out_path), garbage=4)
        return {
            "questions": question_count,
            "answers": answered,
            "question_pages": question_pages,
            "answer_pages": answer_page_count,
            "cover_pages": len(cover_pages),
            "pages": doc.page_count,
            "sections": printed_sections,
            "errors": errors,
        }
    finally:
        doc.close()
