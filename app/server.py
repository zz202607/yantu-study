"""Photo -> question number -> crops, wrong book, review and print.

M1 proved the lookup loop.  M2 adds the study data: marked questions, four
error tags, notes, photo attachments, filters and a one-zip backup.  M3 adds
the zero-decision review queue (sessions, grading, undo), the Z-family answer
mask, and one-click A4 question/answer sheets.  M4 reads a solution crop on
demand and proposes error tags with the sentence that triggered them.  The
catalog stays read-only; only `data/` is user data (decision D5).

Run:
    py -3 app/server.py
    py -3 -m uvicorn app.server:app --host 0.0.0.0 --port 8000
"""

import asyncio
import io
import json
import mimetypes
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote

import numpy as np
from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse,
)
from PIL import Image, ImageOps
from starlette.concurrency import run_in_threadpool

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import crop_question as CQ  # noqa: E402
import recognize_qid as RQ  # noqa: E402
from app import analytics, asr as asr_app, baseline as baseline_app, briefing as briefing_app, clauses as clauses_app, daypack as daypack_app, drill as drill_app, extbank as ext_app, knowledge as knowledge_app, mock as mock_app, overview as overview_app, phone as phone_app, plan as study_plan, qa as qa_app, reading as reading_app, report as report_app, standards  # noqa: E402
from app.answer_ocr import analyze_crop  # noqa: E402
from app.net import lan_ip  # noqa: E402
from app.catalog import Catalog  # noqa: E402
from app.curriculum import CASE_BY_KEY, category_key, load_exam_tags  # noqa: E402
from app.photo_import import import_photos, scan_photos  # noqa: E402
from app.pacing import minutes_for  # noqa: E402
from app.print_export import (  # noqa: E402
    MAX_QUESTIONS, MAX_WEEK_QUESTIONS, TODAY_MAX_QUESTIONS, day_pack,
    export_pdf, parse_qid_list, print_filename,
)
from app.settings import Settings  # noqa: E402
from app.store import PRACTICE_SOURCES, PROCESS_LABELS, Store, TAGS  # noqa: E402

INDEX = ROOT / "index"
# v2: crops rendered before 2026-11-20 still carry the erased figure lines.
# A versioned folder invalidates them without touching the user's data.
CACHE = ROOT / ".cache" / "crops" / "v2"
ANSWER_OCR = ROOT / ".cache" / "answer_ocr"
QA_CACHE = ROOT / ".cache" / "qa"
STATIC = Path(__file__).resolve().parent / "static"
# YANTU_DATA lets tests point at a scratch database; production uses data/.
DATA = Path(os.environ.get("YANTU_DATA", str(ROOT / "data")))
EXPORTS = DATA / "exports"
LEGACY_PHOTOS = ROOT / "拍照错题"
BASELINE_REPORT = ROOT / "docs" / "coach" / "baseline-2025.md"

store = Store(DATA)
settings_store = Settings(DATA)
catalog = Catalog(INDEX)

CHAPTER_RE = re.compile(r"^([CZ])(\d{1,2})-(\d{1,3})$")
EXAM_RE = re.compile(r"^[AK]\d{4}-[A-Z]-\d{1,3}$")
MOCK_RE = re.compile(r"^M\d{1,2}-\d{1,3}$")

app = FastAPI(title="岩土学习驾驶舱 M12.1")


def _warm_ocr():
    """Load the OCR models and run one pass so the first photo is not slow."""
    try:
        eng = RQ.engine()
        eng.recognize_txt([np.full((48, 240, 3), 255, dtype=np.uint8)])
        try:
            eng.detect_and_crop(
                *eng.preprocess_img(np.full((640, 480, 3), 255, dtype=np.uint8))
            )
        except Exception:  # noqa: BLE001 - a blank page finds no boxes
            pass
    except Exception:  # noqa: BLE001 - warming up must never block the app
        pass


threading.Thread(target=_warm_ocr, daemon=True).start()

_ocr_lock = threading.Lock()
_crop_locks = {}
_crop_guard = threading.Lock()
_valid_cache = {}
_lookup = None


def lookup():
    global _lookup
    if _lookup is None:
        _lookup = json.load(open(INDEX / "lookup.json", encoding="utf-8"))
    return _lookup


def valid_for(family):
    family = (family or "C").upper()
    if family not in _valid_cache:
        _valid_cache[family] = RQ.load_valid(family)
    return _valid_cache[family]


def book_rows():
    books = json.load(open(INDEX / "books.json", encoding="utf-8"))
    rows = books if isinstance(books, list) else next(iter(books.values()))
    return rows


def short_name(pdf_file):
    for row in book_rows():
        if row["file"] == pdf_file:
            return row["short"]
    return Path(pdf_file).stem


def normalize_qid(text, family):
    """Accept `3-11`, `C3-11`, `A2015-P-19`, `M2-13` and return the key."""
    t = (text or "").strip().upper()
    t = t.replace("－", "-").replace("—", "-").replace("–", "-").replace(" ", "")
    if not t:
        return None
    if CHAPTER_RE.match(t) or EXAM_RE.match(t) or MOCK_RE.match(t):
        return t
    bare = re.match(r"^(\d{1,2})-(\d{1,3})$", t)
    if bare:
        return "%s%s-%s" % ((family or "C").upper(), bare.group(1), bare.group(2))
    return None


def qid_exists(qid):
    lk = lookup()
    if qid.startswith(("C", "Z")):
        return qid in lk["chapter"]
    if qid.startswith(("A", "K")):
        return qid in lk["exam"]
    if qid.startswith("M"):
        return qid in lk["mock"]
    return False


def crop_path(qid, answer, mask=False):
    suffix = ""
    if mask:
        # Masked halves need their own names: `Z1-10_a.png` is the whole
        # page-with-answer crop used by the lookup tab.
        suffix = "_ma" if answer else "_mq"
    elif answer:
        suffix = "_a"
    return CACHE / ("%s%s.png" % (qid, suffix))


def build_crop(qid, answer, mask=False):
    """Render one question (or its solution) into the cache; return the path.

    `mask=True` is the review view of a Z question: the crop is split at its
    【答案】 line so the question image can never spoil the answer.  Other
    families already keep question and solution in separate places.
    """
    if mask and qid[0] == "Z":
        return build_z_mask(qid, answer)

    path = crop_path(qid, answer)
    if path.exists():
        return path

    lock_key = (qid, answer)
    with _crop_guard:
        lock = _crop_locks.setdefault(lock_key, threading.Lock())
    with lock:
        if path.exists():
            return path
        CACHE.mkdir(parents=True, exist_ok=True)

        if answer and qid[0] in "AKM":
            pair = CQ.answer_pages(qid)
            if not pair:
                raise HTTPException(404, "题 %s 没有答案页" % qid)
            book, pages = pair
        else:
            # The case workbooks split question and solution: the stem lives in
            # the blank volume, the solution in the exercise-set volume.
            prefer = "blank" if (not answer and qid[0] == "C") else "solutions"
            book, pages, _, _ = CQ.resolve_qid(qid, prefer=prefer)

        number = int(qid.split("-")[-1])
        segments = CQ.plan_segments(book, pages, number, qid)
        if not segments:
            raise HTTPException(404, "题 %s 找不到题号位置" % qid)
        CQ.render_segments(book, segments, str(path))
        return path


def build_z_mask(qid, answer):
    """Split a Z crop at 【答案】 once, then serve the question or answer half."""
    qpath = crop_path(qid, False, mask=True)
    apath = crop_path(qid, True, mask=True)
    if qpath.exists() and apath.exists():
        return apath if answer else qpath

    with _crop_guard:
        lock = _crop_locks.setdefault(("mask", qid), threading.Lock())
    with lock:
        if qpath.exists() and apath.exists():
            return apath if answer else qpath
        full = build_crop(qid, False)
        # Reuse the warmed recognizer; the crop lock is already free here.
        with _ocr_lock:
            try:
                split = CQ.split_z_answer(
                    str(full), str(qpath), str(apath), engine=RQ.engine()
                )
            except Exception as exc:  # noqa: BLE001 - report, never leak
                raise HTTPException(409, "答案遮罩失败：%s" % exc)
        if not split:
            for path in (qpath, apath):
                try:
                    path.unlink()
                except OSError:
                    pass
            raise HTTPException(409, "题 %s 没找到【答案】行，无法遮罩" % qid)
    return apath if answer else qpath


def answer_image(qid):
    """The crop M4 reads: the answer half for Z, the solution crop otherwise."""
    if qid.startswith("W"):
        path = ext_app.ext_image_path(store, DATA, qid, True)
        if not path or not path.is_file():
            raise HTTPException(404, "公众号题没有答案图")
        return path
    if qid.startswith("Z"):
        try:
            return build_z_mask(qid, True)
        except HTTPException:
            pass  # fall back to the whole crop; suggestions may be noisier
    return build_crop(qid, True)


INDEX_HTML = STATIC / "index.html"


def app_build():
    """A version stamp that changes whenever the page shell changes."""
    try:
        return str(int(INDEX_HTML.stat().st_mtime))
    except OSError:
        return "0"


def request_port(request):
    """The port a phone should dial, even when uvicorn was started without PORT."""
    host = request.headers.get("host", "")
    tail = host.rsplit(":", 1)[-1] if ":" in host else ""
    if tail.isdigit():
        return int(tail)
    return int(os.environ.get("PORT", "8000"))


@app.get("/")
def index():
    """Serve the shell with its build id and no HTTP cache.

    An installed PWA resumes its old DOM instead of navigating, so the page
    polls /api/version and reloads itself when the shell on disk moved on.
    """
    html = INDEX_HTML.read_text(encoding="utf-8").replace(
        "__APP_BUILD__", app_build())
    return HTMLResponse(
        html, headers={"Cache-Control": "no-store, max-age=0"}
    )


@app.get("/api/version")
def app_version():
    return JSONResponse(
        {"build": app_build()},
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.get("/api/phone")
def phone_access(request: Request, refresh: int = 0):
    """URLs for the phone QR card; the QR is rendered in the page, not a window."""
    data = phone_app.payload(
        request_port(request), lan_ip(), app_build(), force=bool(refresh)
    )
    return JSONResponse(data, headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/qr.png")
def phone_qr(request: Request, target: str):
    """A scannable PNG for one target; only known targets, never raw text."""
    data = phone_app.payload(request_port(request), lan_ip(), app_build())
    url = next((item["url"] for item in data["targets"] if item["id"] == target), "")
    if not url:
        raise HTTPException(404, "没有这个手机入口")
    try:
        import segno

        buffer = io.BytesIO()
        segno.make(url, error="m").save(buffer, kind="png", scale=10, border=2)
    except Exception as exc:  # noqa: BLE001 - segno is optional at import time
        raise HTTPException(500, "二维码生成失败：%s" % exc)
    return Response(
        buffer.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.get("/api/books")
def books():
    rows = []
    for row in book_rows():
        if row["family"] in ("C", "Z", "A", "K", "M"):
            rows.append(
                {
                    "short": row["short"],
                    "family": row["family"],
                    "role": row["role"],
                    "chapters": row["chapters"],
                    "pages": row["pages"],
                }
            )
    return {"books": rows, "chapters": catalog.chapter_keys(), "tags": TAGS}


# ---------------------------------------------------------------- cockpit

def _recover_printed_packs():
    """Pick up export PDFs that no pack references yet (best effort)."""
    try:
        return daypack_app.recover_printed(store, EXPORTS)
    except Exception:  # noqa: BLE001 - recovery must never block home
        return []


@app.get("/api/home")
def home():
    """Everything the landing screen needs, in one local round-trip."""
    conf = settings_store.load()
    data = analytics.build_home(
        store.learning_snapshot(),
        settings=conf,
        lookup=lookup(),
        exam_tags=exam_tags(),
        baseline=baseline_view(),
    )
    overview = store.review_overview()
    data["review"] = {
        "count": overview["count"],
        "planned": overview["planned"],
        "est_minutes": overview["est_minutes"],
        "reasons": overview["reasons"],
        "session": _session_view(store.session()),
    }
    plan_view = study_plan.overview(store, DATA, conf, baseline=baseline_view())
    data["plan"] = {
        "phase": plan_view["phase"],
        "week": plan_view["week"],
        "targets": plan_view["targets"],
        "advice": plan_view["advice"][:1],
    }
    # One time-aware answer for "how much is today": review first, then the
    # weekly new-question share inside whatever minutes are left.
    new_quota = briefing_app.daily_new_quota(plan_view, overview["count"])
    data["today"] = {
        "new_questions": new_quota,
        "budget_minutes": briefing_app.daily_budget(plan_view),
        "review_questions": overview["count"],
        "minutes": minutes_for(overview["count"], new_quota),
    }
    _recover_printed_packs()
    data["day_pack"] = {
        "today": time.strftime("%Y-%m-%d"),
        "open": _pack_view(store.latest_open_day_pack()),
        "latest": _pack_view(store.latest_day_pack()),
    }
    data["ext"] = store.ext_summary()
    try:
        read_view = reading_app.overview(store)
        data["reading"] = {
            "stats": read_view["stats"],
            "recommendation": read_view["recommendation"],
        }
    except Exception:  # noqa: BLE001 - reading is a bonus, home must load
        data["reading"] = None
    return data


@app.get("/api/briefing")
def briefing():
    """The "what do I do today" sheet; the phone opens it once per day."""
    conf = settings_store.load()
    try:
        reading_view = reading_app.overview(store)
    except Exception:  # noqa: BLE001 - a missing route must not block the day
        reading_view = None
    try:
        plan_view = study_plan.overview(store, DATA, conf)
    except Exception:  # noqa: BLE001 - the daily sheet still has review
        plan_view = None
    try:
        retest_view = _retest_payload(RETEST_DEFAULT_YEAR)
    except Exception:  # noqa: BLE001 - the retest is a future reminder
        retest_view = None
    return briefing_app.build(
        store, conf, reading=reading_view, baseline=baseline_view(),
        plan=plan_view, retest=retest_view,
    )


@app.get("/api/stats")
def stats(days: int = 30):
    try:
        days = max(7, min(int(days), 180))
    except (TypeError, ValueError):
        days = 30
    conf = settings_store.load()
    return analytics.build_stats(
        store.learning_snapshot(),
        settings=conf,
        lookup=lookup(),
        exam_tags=exam_tags(),
        baseline=baseline_view(),
        chapters=catalog.chapters,
        days=days,
    )


@app.get("/api/overview")
def get_overview():
    """The whole-journey board: phases, pass-line arithmetic, bank coverage."""
    conf = settings_store.load()
    try:
        reading_view = reading_app.overview(store)
    except Exception:  # noqa: BLE001 - reading is a bonus, the board must load
        reading_view = None
    try:
        retest_view = _retest_payload(RETEST_DEFAULT_YEAR)
    except Exception:  # noqa: BLE001 - the retest is one milestone of many
        retest_view = None
    return overview_app.build(
        store, DATA, conf, lookup(),
        baseline=baseline_view(), retest=retest_view, reading=reading_view,
    )


@app.get("/api/report")
def get_report(period: str = "week", anchor: str = ""):
    try:
        return report_app.build(
            store, DATA, settings_store.load(),
            exam_tags=exam_tags(), baseline=baseline_view(),
            period=period, anchor=anchor or None,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/report/save")
def save_report(payload: dict = Body(...)):
    try:
        data = report_app.build(
            store, DATA, settings_store.load(),
            exam_tags=exam_tags(), baseline=baseline_view(),
            period=payload.get("period") or "week",
            anchor=payload.get("anchor") or None,
        )
        saved = report_app.save(DATA, data)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {
        "report": data,
        "saved": saved,
        "reports": report_app.list_saved(DATA),
    }


@app.get("/api/reports")
def list_reports():
    return {"reports": report_app.list_saved(DATA), "dir": "data/reports"}


@app.get("/api/reports/{key}")
def get_saved_report(key: str):
    try:
        return report_app.load_saved(DATA, key)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except KeyError:
        raise HTTPException(404, "报告不存在")


@app.get("/api/reports/{key}/file")
def download_report(key: str):
    try:
        path = report_app.report_file(DATA, key)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except KeyError:
        raise HTTPException(404, "报告不存在")
    return FileResponse(path, media_type="text/markdown; charset=utf-8",
                        filename=path.name)


@app.delete("/api/reports/{key}")
def delete_report(key: str):
    try:
        removed = report_app.delete_saved(DATA, key)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not removed:
        raise HTTPException(404, "报告不存在")
    return {"deleted": True, "reports": report_app.list_saved(DATA)}


@app.get("/api/plan")
def get_plan():
    view = baseline_view()
    return study_plan.overview(store, DATA, settings_store.load(), baseline=view)


@app.patch("/api/plan")
def patch_plan(payload: dict = Body(...)):
    try:
        study_plan.save_config(DATA, payload.get("weekly_hours"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    view = baseline_view()
    return study_plan.overview(store, DATA, settings_store.load(), baseline=view)


@app.get("/api/baseline")
def get_baseline():
    return baseline_payload()


@app.put("/api/baseline/{half}")
def put_baseline(half: str, payload: dict = Body(...)):
    try:
        result = baseline_app.save(store, half, payload, exam_tags())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    view = baseline_payload()
    return {
        "baseline": view,
        "plan": study_plan.overview(store, DATA, settings_store.load(),
                                    baseline=view),
    }


@app.delete("/api/baseline/{half}")
def delete_baseline(half: str):
    key = (half or "").strip().upper()
    if key not in ("A", "P"):
        raise HTTPException(404, "基线只有上午卷 A 或下午卷 P")
    if not store.delete_baseline(key, baseline_app.YEAR):
        raise HTTPException(404, "这一半还没有基线记录")
    view = baseline_payload()
    return {
        "deleted": True,
        "baseline": view,
        "plan": study_plan.overview(store, DATA, settings_store.load(),
                                    baseline=view),
    }


BASELINE_IMPORT_KINDS = {
    "wrong": "2025 基线·错题",
    "skipped": "2025 基线·放弃",
    "overtime": "2025 基线·超时做对",
}

# Full-paper re-sits use a past paper with unseen answers.  2018+ papers have
# 25 questions per half, which is what the baseline scoring contract expects.
RETEST_MIN_YEAR = 2018
RETEST_MAX_YEAR = 2024
RETEST_DEFAULT_YEAR = 2024


def _retest_path(year, half):
    return ROOT / "print_samples" / ("exam_%d_%s.pdf" % (int(year), half))


def _require_retest_year(year):
    try:
        year = int(year)
    except (TypeError, ValueError):
        raise HTTPException(400, "复测年份必须是整数")
    if not RETEST_MIN_YEAR <= year <= RETEST_MAX_YEAR:
        raise HTTPException(
            400, "整卷复测只支持 %d–%d 年；2025 已在基线页"
            % (RETEST_MIN_YEAR, RETEST_MAX_YEAR))
    return year


def _retest_payload(year):
    year = _require_retest_year(year)
    view = baseline_app.summary(store, exam_tags(), year=year)
    view["year"] = year
    view["kind"] = "retest"
    view["papers"] = {
        half: _retest_path(year, half).exists() for half in ("A", "P")
    }
    return view


@app.get("/api/retest")
def get_retest(year: int = RETEST_DEFAULT_YEAR):
    return _retest_payload(year)


@app.put("/api/retest/{year}/{half}")
def put_retest(year: int, half: str, payload: dict = Body(...)):
    year = _require_retest_year(year)
    try:
        baseline_app.save(store, half, payload, exam_tags(), year=year,
                          require_paper=False)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    view = _retest_payload(year)
    return {
        "retest": view,
        "plan": study_plan.overview(store, DATA, settings_store.load(),
                                    baseline=baseline_view()),
    }


@app.delete("/api/retest/{year}/{half}")
def delete_retest(year: int, half: str):
    year = _require_retest_year(year)
    key = (half or "").strip().upper()
    if key not in ("A", "P"):
        raise HTTPException(404, "整卷只有上午卷 A 或下午卷 P")
    if not store.delete_baseline(key, year):
        raise HTTPException(404, "这一半还没有复测记录")
    view = _retest_payload(year)
    return {
        "deleted": True,
        "retest": view,
        "plan": study_plan.overview(store, DATA, settings_store.load(),
                                    baseline=baseline_view()),
    }


@app.get("/api/retest/file/{year}/{half}")
def retest_file(year: int, half: str):
    key = (half or "").upper()
    if key not in ("A", "P"):
        raise HTTPException(404, "整卷只有上午卷 A 或下午卷 P")
    year = _require_retest_year(year)
    path = _retest_path(year, key)
    if not path.exists():
        raise HTTPException(
            404, "%d 年%s卷还没生成：py -3 tools/print_exam.py --year %d"
            % (year, "上午" if key == "A" else "下午", year))
    return FileResponse(path, media_type="application/pdf", filename=path.name)


# --- full-paper mock: clock + per-question A/B/C + skip review ---------------


@app.get("/api/mock")
def get_mock():
    return mock_app.overview(store)


@app.post("/api/mock/start")
def post_mock_start(payload: dict = Body(...)):
    try:
        run = mock_app.start(store, payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"run": run, "mock": mock_app.overview(store)}


@app.get("/api/mock/{run_id}")
def get_mock_run(run_id: int):
    run = store.mock_run(run_id)
    if run is None:
        raise HTTPException(404, "模拟记录不存在")
    return {"run": run, "review": mock_app.review(run)}


@app.post("/api/mock/{run_id}/item")
def post_mock_item(run_id: int, payload: dict = Body(...)):
    try:
        run = mock_app.record(store, run_id, payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"run": run}


@app.put("/api/mock/{run_id}/results")
def put_mock_results(run_id: int, payload: dict = Body(...)):
    try:
        run = mock_app.save_results(store, run_id, payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"run": run, "review": mock_app.review(run)}


@app.post("/api/mock/{run_id}/finish")
def post_mock_finish(run_id: int, payload: dict = Body(default={})):
    try:
        run = store.finish_mock_run(run_id, (payload or {}).get("note"))
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    return {"run": run, "review": mock_app.review(run),
            "mock": mock_app.overview(store)}


@app.get("/api/mock/{run_id}/review")
def get_mock_review(run_id: int):
    run = store.mock_run(run_id)
    if run is None:
        raise HTTPException(404, "模拟记录不存在")
    return {"run": run, "review": mock_app.review(run)}


@app.delete("/api/mock/{run_id}")
def delete_mock_run(run_id: int):
    if not store.delete_mock_run(run_id):
        raise HTTPException(404, "模拟记录不存在")
    return {"deleted": True, "mock": mock_app.overview(store)}


# ------------------------------------------------------- knowledge papers
# Day-1 专业知识: objective paper (70 questions x 100 points) scored against
# the OCR answer keys in index/k_answer_keys.json.  Case papers are never
# scored here (app/objective.py boundary).

@app.get("/api/knowledge")
def get_knowledge():
    return {
        "papers": knowledge_app.papers(),
        "runs": store.list_knowledge_runs(limit=12),
        "pass_score": knowledge_app.PASS_SCORE,
        "pass_per_half": knowledge_app.PASS_PER_HALF,
        "built_at": knowledge_app.load().get("built_at"),
    }


@app.get("/api/knowledge/{paper}")
def get_knowledge_paper(paper: str):
    try:
        return knowledge_app.quiz_paper(paper)
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@app.post("/api/knowledge/score")
def post_knowledge_score(payload: dict = Body(...)):
    paper = str(payload.get("paper") or "")
    answers = payload.get("answers") or {}
    if not isinstance(answers, dict):
        raise HTTPException(400, "作答必须是 qid -> 字母")
    try:
        result = knowledge_app.score_paper(paper, answers)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    run = store.add_knowledge_run(
        paper=result["paper"], score=result["score"],
        max_score=result["max_score"], answered=result["answered"],
        correct=result["correct"],
        single_correct=result["single"]["correct"],
        single_total=result["single"]["n"],
        multi_correct=result["multiple"]["correct"],
        multi_total=result["multiple"]["n"],
        answers=answers,
    )
    return {"result": result, "run": run,
            "runs": store.list_knowledge_runs(limit=12)}


@app.delete("/api/knowledge/runs/{run_id}")
def delete_knowledge_run(run_id: int):
    if not store.delete_knowledge_run(run_id):
        raise HTTPException(404, "知识卷记录不存在")
    return {"deleted": True, "runs": store.list_knowledge_runs(limit=12)}


@app.post("/api/knowledge/wrongs")
def post_knowledge_wrongs(payload: dict = Body(...)):
    """Import a scored paper's wrong questions into the wrong book."""
    qids = payload.get("qids") or []
    if not isinstance(qids, list) or not qids:
        raise HTTPException(400, "至少给一个题号")
    if len(qids) > 70:
        raise HTTPException(400, "一次最多 70 题")
    exam = lookup().get("exam") or {}
    rows, errors = [], []
    for raw in qids:
        qid = str(raw or "").strip().upper()
        if not qid.startswith("K") or qid not in exam:
            errors.append({"qid": qid, "detail": "不是知识真题题号"})
            continue
        rows.append({"qid": qid, "source": "quiz",
                     "note": payload.get("note") or "知识卷错题"})
    if not rows:
        raise HTTPException(400, "没有可入本的知识真题")
    outcome = store.add_attempts(rows)
    return {"added": len(outcome["created"]), "updated": len(outcome["updated"]),
            "errors": errors + outcome["errors"]}


def _import_baseline(half, kind, triage=None):
    """Put one baseline list into the review queue, idempotently."""
    key = (half or "").strip().upper()
    if key not in ("A", "P"):
        raise HTTPException(404, "基线只有上午卷 A 或下午卷 P")
    kind = (kind or "wrong").strip().lower()
    if kind not in BASELINE_IMPORT_KINDS:
        raise HTTPException(400, "导入类型只能是 wrong / skipped / overtime")
    try:
        qids = baseline_app.qids_for_import(store, key, kind, triage)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not qids:
        return {"added": 0, "updated": 0, "skipped": 0, "errors": [],
                "qids": [], "kind": kind}
    rows = [
        {
            "qid": qid,
            "family": qid[0],
            "tags": None,
            "note": BASELINE_IMPORT_KINDS[kind],
            "source": "batch",
        }
        for qid in qids
    ]
    result = store.add_attempts(rows, skip_existing=True)
    for item in result["created"] + result["updated"]:
        item.update(_describe(item))
    return {
        "added": len(result["created"]),
        "updated": len(result["updated"]),
        "skipped": len(result["skipped"]),
        "errors": result["errors"],
        "qids": qids,
        "kind": kind,
    }


@app.post("/api/baseline/{half}/wrongs")
def import_baseline_wrongs(half: str):
    """Backwards-compatible shortcut for the wrong-question import."""
    return _import_baseline(half, "wrong")


@app.post("/api/baseline/{half}/import")
def import_baseline_list(half: str, payload: dict = Body(default=None)):
    payload = payload or {}
    return _import_baseline(
        half, payload.get("kind") or "wrong", payload.get("triage")
    )


@app.post("/api/baseline/{half}/triage")
def triage_baseline_question(half: str, payload: dict = Body(...)):
    """Label an abandoned question: no_time (clock) or no_idea (knowledge)."""
    try:
        row = baseline_app.set_triage(
            store, half, payload.get("qid"), payload.get("triage")
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"triage": row, "baseline": baseline_payload()}


@app.get("/api/drill/overview")
def drill_overview():
    return drill_app.overview(store, baseline_view(), qid_exists)


@app.post("/api/drill")
def drill_start(payload: dict = Body(...)):
    try:
        return drill_app.start(store, payload, baseline_view(), qid_exists)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/drill/{session_id}")
def drill_state(session_id: int):
    try:
        return drill_app.get_state(store, session_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@app.post("/api/drill/{session_id}/item")
def drill_record(session_id: int, payload: dict = Body(...)):
    try:
        return drill_app.record(store, session_id, payload, exam_tags())
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/drill/{session_id}/finish")
def drill_finish(session_id: int):
    try:
        return drill_app.finish(store, session_id, exam_tags())
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/plan/sessions")
def plan_sessions(limit: int = 30):
    return {
        "sessions": store.list_practice_sessions(limit=limit),
        "sources": PRACTICE_SOURCES,
    }


@app.post("/api/plan/sessions")
def create_plan_session(payload: dict = Body(...)):
    try:
        session = store.add_practice_session(
            day=payload.get("day"),
            source=payload.get("source") or "exercise",
            category=payload.get("category") or "mixed",
            attempted=payload.get("attempted"),
            correct=payload.get("correct"),
            abandoned=payload.get("abandoned") or 0,
            overtime=payload.get("overtime") or 0,
            minutes=payload.get("minutes") or 0,
            note=payload.get("note") or "",
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    view = baseline_view()
    return {
        "session": session,
        "plan": study_plan.overview(store, DATA, settings_store.load(),
                                    baseline=view),
    }


@app.delete("/api/plan/sessions/{session_id}")
def delete_plan_session(session_id: int):
    try:
        deleted = store.delete_practice_session(session_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not deleted:
        raise HTTPException(404, "练习记录不存在")
    view = baseline_view()
    return {"deleted": True, "plan": study_plan.overview(store, DATA,
                                                         settings_store.load(),
                                                         baseline=view)}


@app.patch("/api/plan/progress/{key:path}")
def patch_plan_progress(key: str, payload: dict = Body(...)):
    if not study_plan.valid_progress_key(key):
        raise HTTPException(400, "不认识的计划项：%s" % key)
    try:
        row = store.set_plan_progress(
            key,
            status=payload.get("status") or "done",
            accuracy=payload.get("accuracy"),
            note=payload.get("note") or "",
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    view = baseline_view()
    return {"progress": row, "plan": study_plan.overview(store, DATA,
                                                         settings_store.load(),
                                                         baseline=view)}


@app.get("/api/settings")
def get_settings():
    return settings_store.load()


@app.patch("/api/settings")
def patch_settings(payload: dict = Body(...)):
    try:
        return settings_store.update(payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# ---------------------------------------------------------------- sources

@app.get("/api/standards")
def standards_map():
    """Nine categories -> core/companion PDFs, plus the local library list."""
    try:
        return standards.standard_map()
    except Exception as exc:  # noqa: BLE001 - a missing E: drive must not 500
        return {
            "categories": standards.category_rows(),
            "library": {"enabled": False, "dir": str(standards.STANDARDS_DIR),
                        "count": 0, "files": [],
                        "error": "规范库读取失败：%s" % exc},
        }


@app.get("/api/standards/index")
def standards_index():
    index = standards.load_standard_index()
    return {
        "built_at": index.get("built_at"),
        "folder": index.get("folder"),
        "standards": standards.standard_summaries(),
    }


@app.get("/api/standards/toc")
def standards_toc(code: str):
    result = standards.standard_toc(code)
    if not result:
        raise HTTPException(404, "规范索引里没有：%s" % code)
    return result


@app.get("/api/standards/locate")
def standards_locate(code: str, clause: str):
    result = standards.locate_clause(code, clause)
    if not result:
        raise HTTPException(404, "没定位到条文：%s %s" % (code, clause))
    return result


@app.get("/api/standards/search")
def standards_search(code: str, q: str, limit: int = 20):
    return standards.search_standard(code, q, limit=limit)


@app.get("/api/standards/page")
def standards_page(code: str, p: int, dpi: int = 110):
    try:
        path, page_count, standard = standards.standard_page(code, p, dpi)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, "规范页渲染失败：%s" % exc)
    return FileResponse(
        path,
        media_type="image/png",
        headers={
            "Cache-Control": "max-age=86400",
            "X-Page-Count": str(page_count),
            "X-Standard": standards.header_safe(
                standard.get("code_key") or standard.get("code")),
        },
    )


@app.get("/api/standards/file")
def standards_file(name: str):
    path = standards.file_path(name)
    if not path:
        raise HTTPException(404, "规范文件不存在")
    media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(
        path, media_type=media, headers={"Cache-Control": "max-age=3600"}
    )


@app.get("/api/reading")
def reading_overview():
    """Exam-driven standards reading: routes, progress and what to read next."""
    try:
        return reading_app.overview(store)
    except Exception as exc:  # noqa: BLE001 - a missing E: drive must not 500
        raise HTTPException(500, "伴读数据读取失败：%s" % exc)


@app.get("/api/reading/{code_key}")
def reading_detail(code_key: str):
    data = reading_app.detail(code_key, store.reading_progress())
    if not data:
        raise HTTPException(404, "没有这本规范的伴读路线：%s" % code_key)
    return data


@app.post("/api/reading/{code_key}/{stop_id}")
def reading_record(code_key: str, stop_id: str, payload: dict = Body(...)):
    try:
        saved = reading_app.record(
            store, code_key, stop_id,
            payload.get("status") or "done",
            seconds=payload.get("seconds") or 0,
            note=payload.get("note") or "",
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {
        "ok": True,
        "progress": saved,
        "overview": reading_app.overview(store),
        "detail": reading_app.detail(code_key, store.reading_progress()),
    }


@app.get("/api/reading/{code_key}/{stop_id}/page")
def reading_page(code_key: str, stop_id: str, dpi: int = 140, p: int = 0, half: str = ""):
    """Annotated page image; `p` flips within the scanned standard.

    `half=left|right` crops one side of the 2-up annotated scan so the same
    printed page fills the screen instead of being halved by its duplicate.
    """
    try:
        dpi = max(80, min(int(dpi), 300))
    except (TypeError, ValueError):
        dpi = 140
    half = half if half in ("left", "right") else ""
    if p:
        rendered = reading_app.annotated_page_at(code_key, p, dpi=dpi, half=half)
    else:
        rendered = reading_app.annotated_page(code_key, stop_id, dpi=dpi, half=half)
    source = "annotated"
    if rendered is None:
        fallback = reading_app.fallback_for(code_key, stop_id)
        if fallback is None:
            raise HTTPException(404, "这一站没有可用的规范页")
        rendered = reading_app.fallback_page(fallback[0], fallback[1], dpi=dpi)
        source = "clean"
    if rendered is None:
        raise HTTPException(404, "规范页渲染失败（E: 盘可能不在线）")
    path, page, count = rendered
    return FileResponse(
        path,
        media_type="image/png",
        headers={
            "Cache-Control": "max-age=86400",
            "X-Page-Count": str(count),
            "X-Page": str(page),
            "X-Source": source,
        },
    )


@app.get("/api/reading/{code_key}/file")
def reading_file(code_key: str):
    path = reading_app.annotated_file(code_key)
    if not path:
        raise HTTPException(404, "标注版规范不在本机")
    return FileResponse(
        path, media_type="application/pdf",
        headers={"Cache-Control": "max-age=3600"},
    )


@app.get("/api/handbook/meta")
def handbook_meta():
    try:
        return standards.meta()
    except Exception as exc:  # noqa: BLE001
        return {"exists": False, "error": str(exc), "index_ready": False}


@app.get("/api/handbook/search")
def handbook_search(q: str, limit: int = 20):
    try:
        return standards.search(q, limit=limit)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001 - OCR text may be odd, never 500
        raise HTTPException(500, "手册检索失败：%s" % exc)


@app.get("/api/handbook/toc")
def handbook_toc():
    try:
        return standards.toc()
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, "手册目录读取失败：%s" % exc)


@app.get("/api/handbook/page")
def handbook_page(p: int, dpi: int = 110):
    try:
        path, page_count = standards.page_image(p, dpi)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, "手册页渲染失败：%s" % exc)
    return FileResponse(
        path,
        media_type="image/png",
        headers={
            "Cache-Control": "max-age=86400",
            "X-Page-Count": str(page_count),
        },
    )


@app.get("/manifest.webmanifest")
def web_manifest():
    return FileResponse(
        STATIC / "manifest.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/sw.js")
def service_worker():
    return FileResponse(
        STATIC / "sw.js",
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-store, max-age=0",
        },
    )


@app.get("/icons/{name}")
def app_icon(name: str):
    if not re.match(r"^[a-z0-9-]+\.png$", name or ""):
        raise HTTPException(404, "图标不存在")
    path = STATIC / "icons" / name
    if not path.exists():
        raise HTTPException(404, "图标不存在")
    return FileResponse(
        path, media_type="image/png", headers={"Cache-Control": "max-age=604800"}
    )


@app.post("/api/recognize")
async def recognize_image(family: str = Form("C"), file: UploadFile = File(...)):
    """Stream recognition as newline-delimited JSON, one object per stage.

    The line channel is done well before the margin scan, and the page can
    show (or auto-open) those candidates while the rest still runs.  Stages:
    `head`, then `full` unless the head read was confident enough to stop; an
    `error` object ends the stream early.
    """
    data = await file.read()
    if not data:
        raise HTTPException(400, "空文件")
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    except Exception as exc:  # noqa: BLE001 - the phone can send anything
        raise HTTPException(400, "无法读取图片：%s" % exc)

    valid = valid_for(family)
    started = time.time()
    loop = asyncio.get_running_loop()
    queue = asyncio.Queue()

    def push(payload):
        try:
            loop.call_soon_threadsafe(queue.put_nowait, payload)
        except RuntimeError:  # the client hung up and the loop is gone
            pass

    def stage(name, snap):
        push(
            {
                "stage": name,
                "seconds": round(time.time() - started, 1),
                # The one read safe to open without asking; the benchmark and
                # the page use this same field.
                "auto": snap.get("auto"),
                "lines": snap.get("lines"),
                # The packing rule lives beside auto_qid so the benchmark and
                # the page cannot drift from the server.
                "candidates": RQ.pack_candidates(snap["candidates"]),
            }
        )

    def work():
        try:
            with _ocr_lock:
                result = RQ.recognize(
                    img, valid=valid, on_partial=lambda snap: stage("head", snap)
                )
            stage("full", result)
        except Exception as exc:  # noqa: BLE001 - report, do not hang the page
            push({"stage": "error", "detail": str(exc)})
        finally:
            push(None)

    threading.Thread(target=work, daemon=True).start()

    async def stream():
        while True:
            item = await queue.get()
            if item is None:
                break
            yield json.dumps(item, ensure_ascii=False) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson")


def exam_tags():
    return load_exam_tags(INDEX)


def baseline_view():
    """DB baseline first; the legacy markdown report is a read-only fallback."""
    data = baseline_app.summary(store, exam_tags())
    if data.get("available"):
        return data
    legacy = analytics.read_baseline(BASELINE_REPORT)
    if legacy.get("available"):
        legacy["source"] = "file"
        legacy["complete"] = len(legacy.get("halves") or []) >= 2
        legacy["passed"] = bool(legacy.get("complete")
                                and (legacy.get("score") or 0) >= 60)
        return legacy
    return data


def baseline_payload():
    data = baseline_view()
    data["questions"] = baseline_app.paper_questions(exam_tags())
    data.setdefault("year", baseline_app.YEAR)
    data.setdefault("pass_line", baseline_app.PASS_SCORE)
    return data


def _pack_view(pack):
    """A day pack with catalog display fields and role/result counts."""
    if not pack:
        return None
    items = []
    counts = {"review": 0, "new": 0, "wrong": 0}
    for row in pack.get("items") or []:
        info = catalog.describe(row["qid"])
        item = {
            "qid": row["qid"],
            "role": row.get("role", "new"),
            "result": row.get("result", ""),
            "tags": row.get("tags") or [],
            "family": info.get("family", ""),
            "family_name": info.get("family_name", ""),
            "chapter": info.get("chapter", ""),
            "section": info.get("section", ""),
            "book": info.get("book", ""),
        }
        counts[item["role"]] = counts.get(item["role"], 0) + 1
        if item["result"] == "wrong":
            counts["wrong"] += 1
        items.append(item)
    return {
        "id": pack["id"],
        "day": pack["day"],
        "title": pack["title"],
        "scope": pack.get("scope") or "today",
        "created_at": pack["created_at"],
        "closed_at": pack["closed_at"],
        "closed": pack["closed"],
        "session_id": pack.get("session_id"),
        "photo_id": pack.get("photo_id"),
        "summary": pack.get("summary") or {},
        "items": items,
        "counts": counts,
    }


def _describe(item):
    """Attach catalog display fields and Chinese tag labels to one attempt."""
    described = catalog.describe(item["qid"])
    key = category_key(item["qid"], exam_tags())
    described["category_key"] = key
    described["category_name"] = CASE_BY_KEY[key]["name"] if key else ""
    described["tag_labels"] = {
        key: TAGS[key] for key in item.get("tags", []) if key in TAGS
    }
    described["process_status"] = item.get("process_status")
    described["process_status_label"] = PROCESS_LABELS.get(
        item.get("process_status"), ""
    )
    described["process_photo"] = item.get("process_photo")
    described["attempt"] = {
        key: item[key]
        for key in ("id", "times", "tags", "status", "note")
        if key in item
    }
    return described


@app.get("/api/resolve")
def resolve(qid: str, family: str = "C"):
    key = normalize_qid(qid, family)
    if not key:
        raise HTTPException(400, "题号格式看不懂：%s" % qid)
    if not qid_exists(key):
        raise HTTPException(404, "题号 %s 不在当前题库里" % key)
    info = catalog.describe(key)
    category = category_key(key, exam_tags())
    info["category_key"] = category
    info["category_name"] = CASE_BY_KEY[category]["name"] if category else ""
    if key.startswith(("C", "Z")):
        entry = lookup()["chapter"][key]
        info["books"] = list(entry.get("books", {}).keys())
    else:
        entry = lookup()["exam"].get(key) or lookup()["mock"].get(key) or {}
        info["pages"] = entry.get("q", [])
    attempt = store.get_attempt_by_qid(key)
    info["attempt"] = (
        {
            key2: attempt[key2]
            for key2 in ("id", "times", "tags", "status", "note")
        }
        if attempt
        else None
    )
    if attempt:
        info["tag_labels"] = {
            key2: TAGS[key2] for key2 in attempt["tags"] if key2 in TAGS
        }
    return info


@app.post("/api/photos")
async def upload_photo(file: UploadFile = File(...)):
    data = await file.read()
    if not data:
        raise HTTPException(400, "空文件")
    try:
        return store.save_photo(data)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/photos/{sha}")
def get_photo(sha: str, size: str = "thumb"):
    path = store.photo_file(sha, "thumb" if size == "thumb" else "orig")
    if not path:
        raise HTTPException(404, "照片不存在")
    return FileResponse(
        path, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"}
    )


@app.post("/api/attempts")
def create_attempts(payload: dict = Body(...)):
    """Batch-mark questions.  Re-marking bumps `times`, never duplicates."""
    family = (payload.get("family") or "C").upper()
    raw_qids = payload.get("qids") or []
    if not isinstance(raw_qids, list) or not raw_qids:
        raise HTTPException(400, "至少给一个题号")
    if len(raw_qids) > 50:
        raise HTTPException(400, "一次最多记 50 题")
    tags = payload.get("tags")
    if tags is not None and not tags:
        tags = None  # an empty tick set keeps whatever tags were there
    note = payload.get("note")
    note = None if note is None or note == "" else str(note)
    source = payload.get("source") or ("batch" if len(raw_qids) > 1 else "single")
    photo_sha = payload.get("photo_sha")

    rows, errors = [], []
    for raw in raw_qids:
        key = normalize_qid(str(raw), family)
        if not key:
            errors.append({"qid": raw, "detail": "题号格式看不懂"})
            continue
        if not catalog.exists(key):
            errors.append({"qid": key, "detail": "题库里没有这个题号"})
            continue
        rows.append(
            {
                "qid": key,
                "family": key[0],
                "tags": tags,
                "note": note,
                "source": source,
                "photo_sha": photo_sha,
            }
        )
    try:
        result = store.add_attempts(rows)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    for item in result["created"] + result["updated"]:
        item.update(_describe(item))
    result["errors"].extend(errors)
    return result


@app.get("/api/attempts")
def list_attempts(
    family: str = None,
    tag: str = None,
    chapter: str = None,
    status: str = None,
    days: int = 0,
    qid: str = None,
    limit: int = 50,
    offset: int = 0,
):
    key = None
    if qid:
        key = normalize_qid(qid, family or "C")
        if not key:
            raise HTTPException(400, "题号格式看不懂：%s" % qid)
    try:
        result = store.list_attempts(
            family=family,
            tag=tag,
            chapter=chapter,
            status=status,
            days=days or None,
            qid=key,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    for item in result["items"]:
        item.update(_describe(item))
    return result


@app.get("/api/attempts/{attempt_id}")
def get_attempt(attempt_id: int):
    item = store.get_attempt(attempt_id)
    if not item:
        raise HTTPException(404, "错题记录不存在")
    item.update(_describe(item))
    return item


@app.get("/api/attempts/{attempt_id}/suggest")
def suggest_attempt(attempt_id: int):
    """M4: read this question's solution and propose error-cause tags.

    Non-blocking by contract: the page shows the panel while this runs, and a
    failed OCR returns an `error` string instead of breaking the detail view.
    """
    item = store.get_attempt(attempt_id)
    if not item:
        raise HTTPException(404, "错题记录不存在")
    qid = item["qid"]
    started = time.time()
    try:
        path = answer_image(qid)
        with _ocr_lock:
            result = analyze_crop(qid, str(path), ANSWER_OCR, engine=RQ.engine())
    except HTTPException as exc:
        return {
            "qid": qid,
            "error": str(exc.detail),
            "citations": [],
            "candidates": [],
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - a suggestion must never 500
        return {
            "qid": qid,
            "error": "解析读取失败：%s" % exc,
            "citations": [],
            "candidates": [],
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    result.update({
        "qid": qid,
        "elapsed_ms": int((time.time() - started) * 1000),
    })
    # A citation is only useful if it opens the book.  Match the OCR'd code
    # (or, failing that, its title) against the local 2024-outline library.
    try:
        files = standards.load_library()["files"]
        for citation in result.get("citations", []):
            citation["file"] = standards.match_standard(
                citation.get("title"), citation.get("code"), files
            )
            clauses = citation.get("clauses") or []
            citation["locate"] = (
                standards.locate_clause(citation.get("code"), clauses[0])
                if clauses else None
            )
    except Exception:  # noqa: BLE001 - the panel still works without links
        for citation in result.get("citations", []):
            citation.setdefault("file", None)
            citation.setdefault("locate", None)
    return result


@app.get("/api/attempts/{attempt_id}/clauses")
def attempt_clauses(attempt_id: int):
    """M11: clause-level hints for one wrong-book question.

    Never blocks the detail page: missing OCR cache, missing category or an
    unreadable index all degrade to fewer hints or an `error` string.
    """
    item = store.get_attempt(attempt_id)
    if not item:
        raise HTTPException(404, "错题记录不存在")
    try:
        return clauses_app.hints(item["qid"])
    except Exception as exc:  # noqa: BLE001 - hints are advisory
        return {
            "qid": item["qid"],
            "hints": [],
            "unresolved": [],
            "coverage": {},
            "error": "条文推荐读取失败：%s" % exc,
        }


def _all_attempts():
    """Every wrong-book attempt, not just the first list page."""
    items = []
    offset = 0
    while True:
        page = store.list_attempts(limit=200, offset=offset)
        items.extend(page["items"])
        if not page.get("has_more") or not page["items"]:
            break
        offset += len(page["items"])
    return items


@app.get("/api/clause-index")
def clause_index(include_mastered: int = 0):
    """M12: clause -> wrong-book questions, exact evidence first.

    Advisory like M11: any failure returns an `error` instead of a 500 so the
    data page can still render the rest of the cockpit.
    """
    try:
        result = clauses_app.reverse(
            _all_attempts(), include_mastered=bool(include_mastered)
        )
        result["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        return result
    except Exception as exc:  # noqa: BLE001 - the page degrades, not breaks
        return {
            "error": "依据清单生成失败：%s" % exc,
            "summary": {},
            "exact": [],
            "suggested": [],
            "unmatched": [],
            "unresolved": [],
            "errors": [],
        }


@app.patch("/api/attempts/{attempt_id}")
def patch_attempt(attempt_id: int, payload: dict = Body(...)):
    kwargs = {}
    if "tags" in payload:
        kwargs["tags"] = payload.get("tags") or []
    if "note" in payload:
        kwargs["note"] = payload.get("note") or ""
    if "status" in payload:
        kwargs["status"] = payload.get("status")
    if "process_status" in payload:
        kwargs["process_status"] = payload.get("process_status")
    if "process_photo_sha" in payload:
        kwargs["process_photo_sha"] = payload.get("process_photo_sha")
    try:
        item = store.update_attempt(attempt_id, **kwargs)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not item:
        raise HTTPException(404, "错题记录不存在")
    item.update(_describe(item))
    return item


@app.delete("/api/attempts/{attempt_id}")
def delete_attempt(attempt_id: int):
    if not store.delete_attempt(attempt_id):
        raise HTTPException(404, "错题记录不存在")
    store.prune_orphan_photos()
    return {"deleted": True, "stats": store.stats()}


def _review_item(item):
    """One queue/session item with catalog display fields and its schedule."""
    described = _describe(item)
    for key in (
        "id",
        "times",
        "status",
        "interval_days",
        "next_at",
        "streak",
        "reviews",
        "last_review_at",
        "last_result",
        "stuck",
        "tags",
        "process_status",
        "process_photo",
    ):
        described[key] = item.get(key)
    return described


def _session_view(session):
    view = dict(session)
    view["items"] = [_review_item(item) for item in session.get("items", [])]
    view["count"] = len(view.get("queue") or [])
    return view


@app.get("/api/review/today")
def review_today():
    """Queue size, reasons and the resumable session; answers stay out."""
    overview = store.review_overview()
    overview["session"] = _session_view(store.session())
    return overview


@app.get("/api/day-pack")
def get_day_pack():
    """The newest printed sheet still unchecked, from any day."""
    pack = store.latest_open_day_pack()
    return {"day": time.strftime("%Y-%m-%d"), "pack": _pack_view(pack)}


@app.get("/api/day-packs")
def get_day_packs():
    """Every recorded printed sheet, newest first, for picking one to check."""
    _recover_printed_packs()
    packs = store.list_day_packs(limit=30)
    return {
        "day": time.strftime("%Y-%m-%d"),
        "packs": [_pack_view(pack) for pack in packs],
    }


@app.post("/api/day-pack/{pack_id}/result")
def submit_day_pack(pack_id: int, payload: dict = Body(...)):
    """Check a printed day sheet: grade reviews, file wrongs, record practice."""
    pack = store.day_pack(pack_id)
    if not pack:
        raise HTTPException(404, "今日卷不存在")
    try:
        outcome = daypack_app.apply_results(
            store, pack,
            payload.get("items") or [],
            photo_sha=payload.get("photo_sha"),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {
        "pack": _pack_view(outcome["pack"]),
        "summary": outcome["summary"],
    }


def _qa_key(qid):
    key = normalize_qid(qid, "C")
    if not key or not qid_exists(key):
        raise HTTPException(404, "题号不存在")
    return key


@app.get("/api/qa/{qid}")
def qa_state(qid: str):
    """History, quota and clause preview; no OCR and no paid call."""
    key = _qa_key(qid)
    error = ""
    try:
        config = qa_app.load_config(DATA)
    except qa_app.QAError as exc:
        config = {}
        error = str(exc)
    try:
        hints = clauses_app.hints(key).get("hints") or []
    except Exception:  # noqa: BLE001 - preview only, the ask still works
        hints = []
    return {
        "qid": key,
        "config": qa_app.public_config(config),
        "error": error,
        "used_today": store.qa_calls_today(),
        "thread": store.qa_history(key),
        "hints": hints,
    }


@app.post("/api/qa/{qid}/ask")
def qa_ask(qid: str, payload: dict = Body(...)):
    """One grounded question about one question.  Costs one DeepSeek call."""
    key = _qa_key(qid)
    try:
        config = qa_app.load_config(DATA)
    except qa_app.QAError as exc:
        raise HTTPException(500, str(exc))
    question = str(payload.get("question") or "").strip()
    if not question:
        raise HTTPException(400, "先写下你的问题")
    try:
        question_path = build_crop(key, False)
        answer_path = build_crop(key, True)
        context = qa_app.build_context(
            key, question_path, answer_path,
            engine=RQ.engine(), ocr_lock=_ocr_lock, cache_dir=QA_CACHE,
        )
        result = qa_app.ask(store, key, question, context, config)
    except qa_app.QANotConfigured as exc:
        raise HTTPException(400, str(exc))
    except qa_app.QALimit as exc:
        raise HTTPException(429, str(exc))
    except qa_app.QAError as exc:
        raise HTTPException(502, str(exc))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - one bad crop must not 500 the UI
        raise HTTPException(500, "AI 问答失败：%s" % exc)
    result["config"] = qa_app.public_config(config)
    return result


@app.delete("/api/qa/{qid}")
def qa_delete(qid: str):
    """Forget this question's AI thread (the key and quota stay)."""
    key = _qa_key(qid)
    return {"ok": store.qa_clear(key)}


@app.get("/api/stt")
def stt_status():
    """Is the local speech model ready?  Cheap; does not load the model."""
    return asr_app.status()


@app.post("/api/stt")
async def stt(request: Request):
    """Transcribe one WAV clip on this PC; the audio is discarded afterwards."""
    length = request.headers.get("content-length")
    try:
        size = int(length or 0)
    except (TypeError, ValueError):
        size = 0
    if size > asr_app.MAX_BYTES:
        raise HTTPException(413, "录音太长（上限 %d MB）"
                            % (asr_app.MAX_BYTES // 1024 // 1024))
    data = await request.body()
    try:
        return await run_in_threadpool(asr_app.transcribe, data)
    except asr_app.ASRUnavailable as exc:
        raise HTTPException(503, str(exc))
    except asr_app.ASRError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/ext")
def ext_list(scope: str = "all"):
    """The local WeChat daily-homework bank; images stay under data/ext."""
    items = store.ext_questions(
        unprinted=(scope == "unprinted"), limit=300
    )
    return {
        "items": items,
        "unprinted": len(store.ext_questions(unprinted=True, limit=1000)),
        "total": len(store.ext_questions(limit=1000)),
        "summary": store.ext_summary(),
    }


@app.post("/api/ext/{qid}/result")
def ext_result(qid: str, payload: dict = Body(...)):
    """Done + outcome for one daily-homework group.

    Slow / wrong / skipped groups also enter the normal wrong-book schedule;
    the mark itself is idempotent, and an empty result clears it.
    """
    try:
        item = ext_app.apply_result(store, qid, payload.get("result"))
    except ext_app.ExtError as exc:
        raise HTTPException(400, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"item": item, "summary": store.ext_summary()}


@app.post("/api/ext/import")
async def ext_import(
    question: list[UploadFile] | None = File(None),
    answer: list[UploadFile] | None = File(None),
    day: str = Form(""),
    title: str = Form(""),
    kind: str = Form("case"),
    source: str = Form("wechat"),
):
    """One pair, or several days at once.

    The answer page alone is enough (it contains the question); when a paste
    holds several days, pages are grouped by the date in their header and each
    day becomes its own row.
    """
    question = question or []
    answer = answer or []
    if not answer:
        raise HTTPException(400, "至少要有一张答案图；只存答案页也可以")
    if len(question) > ext_app.MAX_IMAGES or len(answer) > ext_app.MAX_IMAGES:
        raise HTTPException(400, "一次最多 %d 张图" % ext_app.MAX_IMAGES)
    tmp = tempfile.TemporaryDirectory(prefix="yantu-ext-")
    q_paths, a_paths = [], []
    try:
        async def save(files, prefix):
            paths = []
            for index, upload in enumerate(files):
                name = "%s%d" % (prefix, index)
                suffix = Path(upload.filename or "").suffix.lower()
                if suffix not in (".png", ".jpg", ".jpeg", ".webp"):
                    suffix = ".png"
                path = Path(tmp.name) / (name + suffix)
                size = 0
                with open(path, "wb") as out:
                    while True:
                        chunk = await upload.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > ext_app.MAX_IMAGE_BYTES:
                            raise HTTPException(413, "单张图片超过 %d MB"
                                                % (ext_app.MAX_IMAGE_BYTES // 1024 // 1024))
                        out.write(chunk)
                paths.append(path)
            return paths

        q_paths = await save(question, "q") if question else []
        a_paths = await save(answer, "a")

        def run_import():
            with _ocr_lock:
                return ext_app.import_pages(
                    store, DATA, q_paths, a_paths,
                    day=day, title=title, kind=kind, source=source,
                    engine=RQ.engine(),
                )

        result = await run_in_threadpool(run_import)
    except ext_app.ExtError as exc:
        raise HTTPException(400, str(exc))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - one bad pair must not 500 the app
        raise HTTPException(500, "导入失败：%s" % exc)
    finally:
        tmp.cleanup()
    return {
        "imported": result["imported"],
        "failed": result["failed"],
        "item": result["imported"][-1],
        "items": store.ext_questions(limit=300),
    }


@app.get("/api/ext/print")
def ext_print(scope: str = "unprinted", source: str = ""):
    try:
        data, filename, qids = ext_app.build_pdf(
            store, DATA, scope=scope, source=source or None
        )
    except ext_app.ExtError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, "生成周卷失败：%s" % exc)
    store.mark_ext_printed(qids)
    return Response(
        data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": "attachment; filename=wechat-weekly.pdf",
            "X-Print-Filename": quote(filename, safe=""),
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/ext/{qid}/image/{role}/{index}")
def ext_image(qid: str, role: str, index: int, thumb: int = 0):
    qid = str(qid or "").strip().upper()
    if not re.match(r"^W\d{4}-\d{2}-\d{2}-\d{1,3}$", qid):
        raise HTTPException(404, "外题不存在")
    item = store.ext_question(qid)
    if not item:
        raise HTTPException(404, "外题不存在")
    paths = item["question_images"] if role == "q" else item["answer_images"] if role == "a" else None
    if not paths or index < 1 or index > len(paths):
        raise HTTPException(404, "图片不存在")
    path = DATA / paths[index - 1]
    if thumb:
        path = path.with_name(path.stem + "t.png")
    if not path.is_file():
        raise HTTPException(404, "图片文件不存在")
    return FileResponse(
        path, media_type="image/png",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/handwriting/targets")
def handwriting_targets():
    """Questions today's paper work can be attached to.

    Review order first (the printed sheet's order), then questions recorded
    today that fell outside the 20-item queue, then the sheet checked today.
    Checking reschedules review items out of the queue, so the last group is
    what keeps "补单题手写" showing the paper just finished.
    """
    items = store.handwriting_targets()
    return {
        "items": [_review_item(item) for item in items],
        "count": len(items),
    }


@app.post("/api/review/session")
def review_start(payload: dict = Body(default={})):
    """One tap enters today's review: resume, or freeze a fresh queue."""
    try:
        limit = int(payload.get("limit") or 0) or None
        session = store.start_session(limit=limit)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc))
    return _session_view(session)


@app.get("/api/review/session")
def review_session(session_id: int = None):
    return _session_view(store.session(session_id=session_id))


@app.post("/api/review/grade")
def review_grade(payload: dict = Body(...)):
    try:
        session_id = int(payload.get("session_id") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "session_id 不对")
    qid = (payload.get("qid") or "").strip().upper()
    if not session_id or not qid:
        raise HTTPException(400, "缺 session_id 或题号")
    try:
        result = store.grade(
            session_id,
            qid,
            payload.get("result"),
            tags=payload.get("tags"),
            process_status=payload.get("process_status"),
            process_photo_sha=payload.get("process_photo_sha"),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    item = result["attempt"]
    item.update(_describe(item))
    result["attempt"] = item
    result["session"] = _session_view(result["session"])
    return result


@app.post("/api/review/skip")
def review_skip(payload: dict = Body(...)):
    try:
        session_id = int(payload.get("session_id") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "session_id 不对")
    qid = (payload.get("qid") or "").strip().upper()
    if not session_id or not qid:
        raise HTTPException(400, "缺 session_id 或题号")
    try:
        return _session_view(store.skip(session_id, qid))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/review/undo")
def review_undo(payload: dict = Body(...)):
    try:
        session_id = int(payload.get("session_id") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "session_id 不对")
    if not session_id:
        raise HTTPException(400, "缺 session_id")
    try:
        result = store.undo(session_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    result["session"] = _session_view(result["session"])
    return result


@app.get("/api/review/summary")
def review_summary(session_id: int):
    try:
        summary = store.session_summary(session_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    summary["mastered_items"] = [
        catalog.describe(qid) for qid in summary["mastered"]
    ]
    summary["recovered_items"] = [
        catalog.describe(qid) for qid in summary["recovered"]
    ]
    return summary


@app.get("/api/import/preview")
def import_preview(family: str = "C"):
    items = scan_photos(store, catalog, LEGACY_PHOTOS, family)
    return {
        "dir": str(LEGACY_PHOTOS),
        "items": items,
        "new": sum(item["new_count"] for item in items),
    }


@app.post("/api/import")
def run_import(payload: dict = Body(default={})):
    family = (payload.get("family") or "C").upper()
    shas = payload.get("shas") or None
    try:
        result = import_photos(store, catalog, LEGACY_PHOTOS, family, shas=shas)
    except Exception as exc:  # noqa: BLE001 - report instead of a dead page
        raise HTTPException(500, "导入失败：%s" % exc)
    result["stats"] = store.stats()
    return result


@app.get("/api/backup")
def backup():
    path = store.backup()
    return FileResponse(
        path, media_type="application/zip", filename=path.name
    )


@app.get("/api/storage")
def storage():
    return store.storage_stats()


@app.post("/api/storage/prune")
def prune_storage(payload: dict = Body(...)):
    if not payload.get("confirm"):
        raise HTTPException(400, "清理旧过程照片需要确认")
    try:
        return store.prune_process_photos(
            keep=payload.get("keep", 2)
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _ext_print_images(qid):
    """Question/answer image paths for one W qid, for the daily sheets."""
    item = store.ext_question(qid)
    if not item:
        return None
    return {
        "q": [str(DATA / rel) for rel in item["question_images"]
              if (DATA / rel).is_file()],
        "a": [str(DATA / rel) for rel in item["answer_images"]
              if (DATA / rel).is_file()],
    }


RECORDED_PRINT_SCOPES = ("today", "plan", "review", "qids", "filter", "recent")


def _open_session():
    """Today's unfinished review session, if there is one."""
    session = store.session()
    if session.get("id") and not session.get("finished"):
        return session
    return None


def _record_printed_sheet(scope, title, qids, sections, stats, session=None,
                          today_session_id=None):
    """Save the printed sheet so it can be selected and checked later."""
    if scope not in RECORDED_PRINT_SCOPES:
        return None
    try:
        if scope in ("review", "qids", "filter", "recent") and session is None:
            session = _open_session()
        failed = [row.get("qid") for row in stats.get("errors") or ()]
        items, session_id = daypack_app.sheet_items(
            scope, qids, sections, failed=failed, session=session,
            today_session_id=today_session_id)
        if not items:
            return None
        return store.save_day_pack(
            items, session_id=session_id, title=title, scope=scope,
            filename=stats.get("filename") or "",
        )
    except Exception as exc:  # noqa: BLE001 - the PDF exists; recording is extra
        stats["day_pack_error"] = str(exc)
        return None


@app.get("/api/print")
def print_questions(
    scope: str = "filter",
    qids: str = None,
    title: str = None,
    session_id: int = None,
    family: str = None,
    tag: str = None,
    chapter: str = None,
    status: str = "active",
    days: int = 0,
    writing_scale: float = 1.0,
    result_boxes: int = 0,
    cover: int = 0,
    per_prototype: int = 5,
    minutes: int = 0,
    extra: int = 0,
    jpeg_dpi: int = 300,
    jpeg_quality: int = 90,
):
    """One-click A4 sheet: question pages first, answers on their own pages."""
    scope = (scope or "filter").lower()
    cover_data = None
    bonus = 0
    review_session = None
    pack_session_id = None
    sections = None
    if scope == "qids":
        # A hand-picked set from the viewer, a wrong-book detail or a drill
        # session.  Only full keys ("C3-11", "A2025-A-13") are accepted: a bare
        # "3-11" is ambiguous between families and must be resolved upstream.
        qids = [qid for qid in parse_qid_list(qids) if qid_exists(qid)]
        if not qids:
            raise HTTPException(400, "没有可打印的题（题号无效或不在题库）")
        title = re.sub(r"\s+", " ", (title or "").strip())[:60] or "自选题目卷"
        if cover:
            cover_data = {
                "title": title,
                "subtitle": "自选 %d 题" % len(qids),
                "qids": qids,
            }
    elif scope == "plan":
        selection = study_plan.week_drill(
            store, DATA, settings_store.load(),
            per_prototype=per_prototype, limit=MAX_QUESTIONS,
        )
        qids = selection["qids"]
        phase = selection.get("phase") or {}
        week = selection.get("week") or {}
        title = "第 %s 周任务卷" % phase.get("week", "?")
        if phase.get("key") == "baseline":
            subtitle = "基线准备 · 先交 2025 上午/下午基线，不按周题量"
        else:
            subtitle = "%s · 第 %s/%s 周 · 目标 %s 题" % (
                phase.get("name", ""), phase.get("week", "?"),
                phase.get("weeks", "?"), week.get("target", "?"))
        cover_data = {
            "title": "本周任务卷",
            "subtitle": subtitle,
            "tasks": selection.get("tasks") or [],
            "qids": qids,
        }
    elif scope == "review":
        session = store.session(session_id=session_id) if session_id else store.session()
        qids = list(session.get("queue") or [])
        if not qids:
            qids = [item["qid"] for item in store.review_queue()]
        title = "错题复习卷"
        if session.get("id") and not session.get("finished"):
            review_session = session
    elif scope == "today":
        # One sheet for the day: the frozen review order first, then today's
        # share of the weekly new-question target.  A finished session means
        # review is done, so a late print only carries new questions.
        session = store.session()
        if session.get("id") and not session.get("finished"):
            graded = session.get("graded") or {}
            review_qids = [
                qid for qid in session.get("queue") or [] if qid not in graded
            ]
        elif session.get("id"):
            review_qids = []
        else:
            review_qids = [item["qid"] for item in store.review_queue()]
        try:
            minutes = max(0, min(int(minutes or 0), 180))
        except (TypeError, ValueError):
            minutes = 0
        # Extra questions for a day with more time: adds to the daily share
        # instead of replacing it, so the weekly target still holds.
        try:
            extra = max(0, min(int(extra or 0), TODAY_MAX_QUESTIONS))
        except (TypeError, ValueError):
            extra = 0
        # Freeze the review queue when the sheet is printed: the pack stores
        # that session so checking the paper can grade it without re-entering
        # the review flow.
        pack_session_id = None
        if review_qids:
            if session.get("id") and not session.get("finished"):
                pack_session_id = session["id"]
            else:
                started = store.start_session()
                if started.get("id") and not started.get("finished"):
                    pack_session_id = started["id"]
        new_qids, daily = [], 0
        try:
            plan_view = study_plan.overview(
                store, DATA, settings_store.load(), baseline=baseline_view())
            daily = briefing_app.daily_new_quota(plan_view, len(review_qids))
            want = briefing_app.day_sheet_new_count(
                plan_view, len(review_qids), extra)
            if want:
                selection = study_plan.week_drill(
                    store, DATA, settings_store.load(),
                    per_prototype=per_prototype,
                    limit=min(TODAY_MAX_QUESTIONS, max(want, MAX_QUESTIONS)),
                )
                seen = set(review_qids)
                new_qids = [
                    qid for qid in selection["qids"] if qid not in seen
                ][:want]
        except Exception:  # noqa: BLE001 - the review part still prints
            new_qids, daily = [], 0
        sections, cover_data = day_pack(
            review_qids, new_qids, day_label=time.strftime("%m-%d"),
            minutes=minutes)
        if not sections:
            raise HTTPException(404, "今天没有要打印的题")
        printed_new = 0
        for section in sections:
            if section.get("short") == "新":
                printed_new = len(section["qids"])
        bonus = max(0, printed_new - daily)
        if bonus:
            cover_data["tasks"].append(
                {"label": "加量 %d 题（今天时间多）" % bonus})
        title = "今日卷"
    elif scope == "recent":
        qids = [
            item["qid"]
            for item in store.list_attempts(
                status="active", days=7, limit=MAX_QUESTIONS
            )["items"]
        ]
        title = "最近 7 天错题卷"
    elif scope == "week":
        # Travel pack: the next N days projected from the current schedule.
        # Results typed into the app later move the real dates; the cover says
        # so instead of pretending the forecast is a promise.
        try:
            days = max(1, min(int(days or 7), 10))
        except (TypeError, ValueError):
            days = 7
        forecast = store.review_forecast(days=days)
        sections = []
        for index, bucket in enumerate(forecast, 1):
            day_qids = bucket["qids"]
            if not day_qids:
                continue
            sections.append({
                "title": "第 %d 天 · %s %s" % (
                    index, bucket["day"][5:], bucket["weekday"]),
                "subtitle": "复习 %d 题 · 预计 %d 分钟" % (
                    len(day_qids), max(1, len(day_qids) * 2)),
                "short": "D%d" % index,
                "qids": day_qids,
            })
        # The week's new-question drill rides along: a travel pack that only
        # held a thin review queue would not be "a week's worth".
        week_qids = []
        try:
            selection = study_plan.week_drill(
                store, DATA, settings_store.load(),
                per_prototype=per_prototype, limit=MAX_QUESTIONS,
            )
            seen = {qid for section in sections for qid in section["qids"]}
            week_qids = [qid for qid in selection["qids"] if qid not in seen]
        except Exception:  # noqa: BLE001 - review pages are still worth printing
            week_qids = []
        review_total = sum(len(section["qids"]) for section in sections)
        room, dropped = MAX_WEEK_QUESTIONS - len(week_qids), 0
        kept = []
        for section in sections:
            if room <= 0:
                dropped += len(section["qids"])
                continue
            if len(section["qids"]) > room:
                dropped += len(section["qids"]) - room
                section["qids"] = section["qids"][:room]
            room -= len(section["qids"])
            kept.append(section)
        sections = kept
        if week_qids:
            sections.append({
                "title": "本周任务 · 未完成原型",
                "subtitle": "新题 %d 题 · 做完在计划页记四个数" % len(week_qids),
                "short": "W",
                "qids": week_qids,
            })
        if not sections:
            raise HTTPException(404, "未来 %d 天没有要复习的题" % days)
        title = "未来 %d 天复习包" % days
        subtitle = "%s 起 · 按当前排期 复习 %d 题" % (
            forecast[0]["day"], review_total - dropped)
        if week_qids:
            subtitle += " + 新题 %d 题" % len(week_qids)
        if dropped:
            subtitle += "（只排前 %d 题）" % MAX_WEEK_QUESTIONS
        subtitle += "；今天做对/做错会改变后面几天"
        cover_data = {
            "title": title,
            "subtitle": subtitle,
            "tasks": [
                {"label": "%s · %d 题" % (section["title"],
                                          len(section["qids"]))}
                for section in sections
            ],
            "qids": [],
        }
    else:
        qids = [
            item["qid"]
            for item in store.list_attempts(
                family=family or None,
                tag=tag or None,
                chapter=chapter or None,
                status=status or None,
                days=days or None,
                limit=MAX_QUESTIONS,
            )["items"]
        ]
        label = []
        if family:
            label.append({"C": "案例", "Z": "知识"}.get(family.upper(), family))
        if tag:
            label.append(TAGS.get(tag, tag))
        if chapter:
            label.append(chapter)
        if days:
            label.append("近%d天" % days)
        if (status or "") == "active":
            label.append("未掌握")
        title = "错题卷" + ("-" + "-".join(label) if label else "")
    if scope not in ("week", "today"):
        qids = list(dict.fromkeys(qids))[:MAX_QUESTIONS]
        if not qids:
            raise HTTPException(404, "没有可打印的题")
    try:
        EXPORTS.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - 7 * 86400
        # Old naming plus the current 岩土-<title>-<stamp> names both expire.
        for pattern in ("yantu-print-*.pdf", "岩土-*.pdf"):
            for old in EXPORTS.glob(pattern):
                try:
                    if old.stat().st_mtime < cutoff:
                        old.unlink()
                except OSError:
                    pass
        filename = print_filename(title)
        out = EXPORTS / filename
        header = "%s · %s" % (title, time.strftime("%Y-%m-%d %H:%M"))
        scratch_root = CACHE.parent
        scratch_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=str(scratch_root)) as tmp:
            jpeg = None
            if jpeg_dpi and jpeg_dpi > 0:
                jpeg = (max(120, min(int(jpeg_dpi), 300)),
                        max(60, min(int(jpeg_quality), 95)))
            stats = export_pdf(
                None if scope in ("week", "today") else qids, out, header, tmp,
                engine=RQ.engine(), ocr_lock=_ocr_lock,
                jpeg=jpeg,
                writing_scale=writing_scale,
                result_boxes=bool(result_boxes),
                cover=cover_data if cover else None,
                sections=sections if scope in ("week", "today") else None,
                ext_images=_ext_print_images,
                max_questions=(MAX_WEEK_QUESTIONS if scope == "week"
                               else TODAY_MAX_QUESTIONS if scope == "today"
                               else MAX_QUESTIONS),
            )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001 - one bad crop must not 500 the page
        raise HTTPException(500, "生成打印卷失败：%s" % exc)
    stats["filename"] = out.name
    stats["scope"] = scope
    # Every checkable sheet is recorded with its qids so it can be selected
    # and checked later, even days after printing (the today sheet keeps its
    # review/new split and frozen review session).
    recorded = _record_printed_sheet(
        scope, title, qids, sections, stats,
        session=review_session,
        today_session_id=pack_session_id if scope == "today" else None,
    )
    if recorded:
        stats["day_pack"] = recorded["id"]
    if scope == "week":
        stats["days"] = days
        stats["truncated"] = dropped
    if scope == "today" and minutes:
        stats["minutes"] = minutes
    if scope == "today" and bonus:
        stats["extra"] = bonus
    response = FileResponse(out, media_type="application/pdf", filename=out.name)
    response.headers["X-Print-Stats"] = json.dumps(stats, ensure_ascii=True)
    response.headers["X-Print-Filename"] = quote(out.name, safe="")
    return response


@app.get("/api/baseline/file/{half}")
def baseline_file(half: str):
    """Serve one half's print-ready baseline paper from print_samples/."""
    key = (half or "").upper()
    if key not in ("A", "P"):
        raise HTTPException(404, "基线卷只有 A（上午）或 P（下午）")
    path = ROOT / "print_samples" / ("baseline_2025_%s.pdf" % key)
    if not path.exists():
        raise HTTPException(404, "基线卷还没生成：%s" % path.name)
    return FileResponse(path, media_type="application/pdf", filename=path.name)


@app.get("/api/crop")
def crop(qid: str, family: str = "C", answer: int = 0, mask: int = 0):
    if (qid or "").upper().startswith("W"):
        # External homework already stores separate question/answer images;
        # the Z-family answer mask does not apply.
        path = ext_app.ext_image_path(store, DATA, qid, bool(answer))
        if not path or not path.is_file():
            raise HTTPException(404, "公众号题图片不存在")
        return FileResponse(path, media_type="image/png")
    key = normalize_qid(qid, family)
    if not key or not qid_exists(key):
        raise HTTPException(404, "题号不存在")
    try:
        path = build_crop(key, bool(answer), mask=bool(mask))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, "裁图失败：%s" % exc)
    return FileResponse(path, media_type="image/png")


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    print("岩土学习驾驶舱 M12.1  ->  http://%s:%d" % (lan_ip(), port), flush=True)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
