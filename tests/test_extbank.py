"""WeChat daily-homework pairs: metadata, crop, storage, weekly PDF."""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from PIL import Image

from app import extbank
from app.store import Store

TZ = timezone(timedelta(hours=8))

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_Q = ROOT / "data" / "wechat_samples" / "640.png"
SAMPLE_A = ROOT / "data" / "wechat_samples" / "6400.png"
HAS_SAMPLE = SAMPLE_Q.exists() and SAMPLE_A.exists()
# The print header stamps text with the Windows YaHei font file; Linux CI
# skips the rendering test rather than installing a font it does not use.
HAS_PRINT_FONT = os.path.exists(r"C:\Windows\Fonts\msyh.ttc")


def rows(*values):
    """OCR rows with just enough geometry for the crop tests."""
    out = []
    y = 20
    for text in values:
        out.append({"x0": 60, "x1": 1000, "y0": y, "y1": y + 28, "text": text})
        y += 40
    return out


def rows_at(top, *values):
    """Rows that survive the 5% header cut; used by the grouping tests."""
    out = []
    y = top
    for text in values:
        out.append({"x0": 60, "x1": 1000, "y0": y, "y1": y + 28, "text": text})
        y += 40
    return out


def blank(path):
    Image.new("RGB", (1080, 1526), "white").save(path)


def test_meta_reads_the_wechat_date_and_title():
    day, title = extbank._meta(
        rows("2027华山论剑注册岩土", "2026年11月19日作业（27年专业培训第一轮土力学）",
             "11-19（华山论剑岩土每日作业）已知某均质黏性土场地"),
        "2026-11-21",
    )
    assert day == "2026-11-19"
    assert title.startswith("2026年11月19日作业")


def test_meta_falls_back_when_the_date_is_missing():
    day, title = extbank._meta(rows("今天做题了吗"), "2026-11-21")
    assert day == "2026-11-21"
    assert title == "公众号题 · 2026-11-21"


def test_answer_crop_starts_at_the_solution():
    image = Image.new("RGB", (1080, 1526), "white")
    fake = [
        {"x0": 60, "x1": 1000, "y0": 30, "y1": 70, "text": "2027华山论剑"},
        {"x0": 60, "x1": 1000, "y0": 120, "y1": 150, "text": "题干"},
        {"x0": 60, "x1": 1000, "y0": 220, "y1": 250, "text": "(A）选项"},
        {"x0": 60, "x1": 1000, "y0": 300, "y1": 330, "text": "解:(1)e=0.826"},
        {"x0": 60, "x1": 1000, "y0": 360, "y1": 390, "text": "综上，可塑"},
        {"x0": 60, "x1": 1000, "y0": 1500, "y1": 1520, "text": "第3页"},
    ]
    cropped, box = extbank._crop(image, fake, "answer")
    assert box[1] >= 290  # header, question and options are above the solution
    assert cropped.width < image.width
    assert cropped.height < image.height

    question, qbox = extbank._crop(image, fake, "question", stop_at_solution=True)
    assert qbox[3] <= 300  # question half ends before 「解」
    assert qbox[1] >= 110  # account header is still dropped
    assert question.height > 0


def test_store_ext_rows_round_trip(tmp_path):
    store = Store(tmp_path)
    qid = store.next_ext_qid("2026-11-19")
    assert qid == "W2026-11-19-1"
    item = store.add_ext_question({
        "qid": qid,
        "day": "2026-11-19",
        "title": "11-19 作业",
        "kind": "case",
        "question_images": ["ext/%s/q1.png" % qid],
        "answer_images": ["ext/%s/a1.png" % qid],
    })
    assert item["question_images"] == ["ext/%s/q1.png" % qid]
    assert store.next_ext_qid("2026-11-19") == "W2026-11-19-2"
    assert store.ext_questions()[0]["qid"] == qid
    assert store.ext_questions(unprinted=True)
    assert store.mark_ext_printed([qid]) == 1
    assert not store.ext_questions(unprinted=True)
    assert store.ext_question(qid)["printed_at"]


def test_group_by_day_uses_the_header_and_inherits_missing_dates():
    pages = [
        {"path": Path("a.png"), "rows": rows_at(100, "2026年11月20日作业", "题干"),
         "has_solution": True},
        {"path": Path("b.png"), "rows": rows_at(100, "2026年11月21日作业", "题干"),
         "has_solution": False},
        {"path": Path("c.png"), "rows": rows_at(100, "解：答案"),
         "has_solution": True},
        {"path": Path("d.png"), "rows": rows_at(100, "2026年11月23日作业", "解：答案"),
         "has_solution": True},
    ]
    groups = extbank._group_by_day(pages, "2026-11-25")
    assert [group["day"] for group in groups] == [
        "2026-11-20", "2026-11-21", "2026-11-23",
    ]
    # The undated page c is the solution continuation of 11-21.
    assert [len(group["pages"]) for group in groups] == [1, 2, 1]


def test_import_pages_splits_a_multi_day_paste(tmp_path):
    source = tmp_path / "paste"
    source.mkdir()
    paths = []
    for index in range(1, 4):
        path = source / ("p%d.png" % index)
        blank(path)
        paths.append(path)
    cache = {
        str(paths[0]): rows_at(
            100, "2026年11月20日作业（27年专业培训）", "题干一", "(A) 选项一",
            "解：答案一", "点评一",
        ),
        str(paths[1]): rows_at(
            100, "2026年11月21日作业（27年专业培训）", "题干二", "(A) 选项二",
        ),
        str(paths[2]): rows_at(
            100, "2026年11月21日作业（27年专业培训）", "解：答案二", "点评二",
        ),
    }
    data_dir = tmp_path / "data"
    store = Store(data_dir)
    result = extbank.import_pages(
        store, data_dir, [], paths, engine=object(), rows_by_path=cache,
    )
    assert result["failed"] == []
    assert [item["day"] for item in result["imported"]] == [
        "2026-11-20", "2026-11-21",
    ]
    first, second = result["imported"]
    assert first["qid"] == "W2026-11-20-1"
    assert second["qid"] == "W2026-11-21-1"
    # 11-20 is one page holding both halves; 11-21 is a question page plus an
    # answer page, so each half comes from its own image.
    assert first["question_images"] == ["ext/%s/q1.png" % first["qid"]]
    assert first["answer_images"] == ["ext/%s/a1.png" % first["qid"]]
    assert second["question_images"] == ["ext/%s/q1.png" % second["qid"]]
    assert second["answer_images"] == ["ext/%s/a1.png" % second["qid"]]
    assert "选项一" in first["question_text"]
    assert "答案一" in first["answer_text"]
    assert "题干二" in second["question_text"]
    assert "答案二" in second["answer_text"]
    for rel in (first["question_images"] + first["answer_images"]
                + second["question_images"] + second["answer_images"]):
        assert (data_dir / rel).is_file()


def test_import_pages_keeps_good_days_when_one_has_no_answer(tmp_path):
    source = tmp_path / "paste"
    source.mkdir()
    paths = []
    for index in range(1, 3):
        path = source / ("p%d.png" % index)
        blank(path)
        paths.append(path)
    cache = {
        str(paths[0]): rows_at(100, "2026年11月20日作业", "题干一", "(A) 选项一"),
        str(paths[1]): rows_at(
            100, "2026年11月21日作业", "题干二", "解：答案二",
        ),
    }
    data_dir = tmp_path / "data"
    store = Store(data_dir)
    result = extbank.import_pages(
        store, data_dir, [], paths, engine=object(), rows_by_path=cache,
    )
    assert [item["day"] for item in result["imported"]] == ["2026-11-21"]
    assert [row["day"] for row in result["failed"]] == ["2026-11-20"]
    assert "解" in result["failed"][0]["reason"]
    assert [item["qid"] for item in store.ext_questions()] == ["W2026-11-21-1"]


@pytest.mark.skipif(not HAS_SAMPLE, reason="local WeChat sample is not present")
def test_import_answer_page_alone_and_build_weekly_pdf(tmp_path):
    """The answer page contains the question; one image is the new default."""
    store = Store(tmp_path)
    item = extbank.import_pair(
        store, tmp_path, [], [SAMPLE_A], kind="case",
    )
    assert item["qid"] == "W2026-11-19-1"
    assert item["day"] == "2026-11-19"
    assert item["kind"] == "case"
    for rel in item["question_images"] + item["answer_images"]:
        assert (tmp_path / rel).is_file()
    assert "可塑" in item["question_text"] or "选项" in item["question_text"]
    assert "解" in item["answer_text"]

    pdf, filename, qids = extbank.build_pdf(store, tmp_path)
    assert qids == [item["qid"]]
    assert filename.startswith("岩土-公众号题-")
    assert len(pdf) > 10_000
    import pymupdf

    doc = pymupdf.open(stream=pdf)
    try:
        assert doc.page_count == 3  # cover + question + answer
        assert "公众号题" in doc[0].get_text()
        assert "题面" in doc[1].get_text()
        assert "答案" in doc[2].get_text()
    finally:
        doc.close()


def add_homework(store, day, source="wechat"):
    qid = store.next_ext_qid(day)
    store.add_ext_question({
        "qid": qid,
        "day": day,
        "title": "%s 作业" % day,
        "source": source,
        "question_images": ["ext/%s/q1.png" % qid],
        "answer_images": ["ext/%s/a1.png" % qid],
    })
    return qid


def test_ext_result_marks_and_files_review_once(tmp_path):
    store = Store(tmp_path)
    qid = add_homework(store, "2026-11-24")
    item = extbank.apply_result(store, qid, "wrong")
    assert item["result"] == "wrong"
    assert item["done_at"]
    attempt = store.get_attempt_by_qid(qid)
    assert attempt is not None
    assert attempt["source"] == "ext"
    assert attempt["family"] == "W"
    assert attempt["times"] == 1
    assert "公众号题" in attempt["note"]
    # A second outcome updates the mark but never duplicates the attempt.
    extbank.apply_result(store, qid, "slow")
    assert store.get_attempt_by_qid(qid)["times"] == 1
    # Fast clears the mark; the wrong-book history stays.
    item = extbank.apply_result(store, qid, "fast")
    assert item["result"] == "fast"
    assert store.get_attempt_by_qid(qid) is not None


def test_ext_result_fast_does_not_enter_the_wrong_book(tmp_path):
    store = Store(tmp_path)
    qid = add_homework(store, "2026-11-24")
    extbank.apply_result(store, qid, "fast")
    assert store.get_attempt_by_qid(qid) is None
    with pytest.raises(extbank.ExtError):
        extbank.apply_result(store, qid, "nonsense")


def test_ext_result_rejects_exam_papers(tmp_path):
    store = Store(tmp_path)
    qid = add_homework(store, "2026-11-19", source="wechat-exam-2026a")
    with pytest.raises(extbank.ExtError):
        extbank.apply_result(store, qid, "wrong")
    assert store.ext_question(qid)["result"] == ""


def test_ext_summary_scopes_results_to_the_report_range(tmp_path):
    store = Store(tmp_path)
    first = add_homework(store, "2026-11-24")
    second = add_homework(store, "2026-11-25")
    store.mark_ext_result(first, "wrong",
                          now=datetime(2026, 11, 24, 10, 0, tzinfo=TZ))
    store.mark_ext_result(second, "fast",
                          now=datetime(2026, 12, 1, 10, 0, tzinfo=TZ))
    overall = store.ext_summary()
    assert (overall["total"], overall["done"], overall["pending"]) == (2, 2, 0)
    week = store.ext_summary(start="2026-11-24", end="2026-11-30")
    assert week["done"] == 1
    assert week["wrong"] == 1
    assert week["fast"] == 0


def test_ext_image_path_points_at_the_stored_images(tmp_path):
    store = Store(tmp_path)
    qid = add_homework(store, "2026-11-24")
    assert extbank.ext_image_path(store, tmp_path, qid, False) == (
        tmp_path / "ext" / qid / "q1.png"
    )
    assert extbank.ext_image_path(store, tmp_path, qid, True) == (
        tmp_path / "ext" / qid / "a1.png"
    )
    assert extbank.ext_image_path(store, tmp_path, "W2099-01-01-1", True) is None


def test_review_grade_accepts_a_w_case(tmp_path):
    store = Store(tmp_path)
    qid = add_homework(store, "2026-11-24")
    store.add_attempts([{"qid": qid, "source": "ext", "note": "公众号题"}])
    session = store.start_session()
    assert qid in session["queue"]
    store.grade(
        session["id"], qid, "correct",
        process_status="process_right_result_right",
    )
    attempt = store.get_attempt_by_qid(qid)
    assert attempt["reviews"] == 1
    assert attempt["process_status"] == "process_right_result_right"


@pytest.mark.skipif(not HAS_PRINT_FONT, reason="needs the Windows print font")
def test_print_export_places_ext_pages(tmp_path):
    import pymupdf

    from app import print_export

    qpath = tmp_path / "q.png"
    apath = tmp_path / "a.png"
    Image.new("RGB", (900, 1200), "white").save(qpath)
    Image.new("RGB", (900, 1200), "white").save(apath)
    out = tmp_path / "ext.pdf"
    stats = print_export.export_pdf(
        qids=["W2026-11-24-1"], out_path=str(out), title="公众号题",
        tmp_dir=str(tmp_path),
        ext_images=lambda qid: {"q": [str(qpath)], "a": [str(apath)]},
    )
    assert stats["questions"] == 1
    assert stats["answers"] == 1
    doc = pymupdf.open(str(out))
    try:
        assert doc.page_count == 2  # one question page + one answer page
    finally:
        doc.close()
