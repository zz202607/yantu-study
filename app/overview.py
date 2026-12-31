"""Whole-journey overview: the plan, the position, and bank coverage.

The "全景" screen answers two questions at a glance: what the whole plan is
(five phases + the pass-line arithmetic) and how far the user has actually
got (how many of the indexed questions carry a real practice record, by
chapter and family).  Everything here is read-only and derived from records
the app already writes, so the numbers cannot drift from what happened.
"""

import re
from collections import Counter
from datetime import date, datetime

from app import analytics
from app import plan as study_plan
from app.curriculum import CASE_CATEGORIES, MUST_HAVE_KEYS

FAMILY_ROWS = [
    ("C", "案例习题"),
    ("Z", "知识习题"),
    ("A", "案例真题"),
    ("K", "知识真题"),
    ("M", "模拟题"),
]

# docs/study-plan.md §1–2: 50 questions × 2 points, pass at 60, 180 minutes.
# The three tiers are the blueprint's question counts (docs/exam-blueprint.md).
GOAL = {
    "questions": 50,
    "minutes": 180,
    "points": 100,
    "per_question": 2,
    "pass_line": 60,
    "pass_correct": 30,
    "minutes_per_question": 7.2,
    "tiers": [
        {"key": "must", "name": "必拿", "count": 25, "rate": 0.95,
         "expected": 23.8, "parts": "特殊土 7 · 地震 4 · 地基处理 6 · 浅基础 8"},
        {"key": "grab", "name": "争取", "count": 18, "rate": 0.70,
         "expected": 12.6, "parts": "勘察 8 · 深基础 5 · 检测 2 · 边坡常规 3"},
        {"key": "skip", "name": "视情况", "count": 7, "rate": None,
         "expected": None, "parts": "边坡偏难 3 · 基坑 4"},
    ],
    "expected_correct": 36,
    "expected_score": 73,
}

# The 2024 full-paper retest is the six-week checkpoint after the baseline
# (docs/study-plan.md §8: "12 月中整卷复测").
RETEST_DUE = date(2026, 12, 15)


def _family(qid):
    return (qid or "")[:1].upper()


def _bank_counts(lookup):
    """How many indexed questions each family holds (C/Z/A/K/M)."""
    counts = Counter()
    for qid in (lookup.get("chapter") or {}):
        counts[_family(qid)] += 1
    for qid in (lookup.get("exam") or {}):
        counts[_family(qid)] += 1
    counts["M"] = len(lookup.get("mock") or {})
    return counts


def _ext_rows(store):
    """Imported WeChat-bank rows split into daily homework and exam papers."""
    rows = store.ext_questions(limit=1000)
    daily = [row for row in rows if (row.get("source") or "wechat") == "wechat"]
    exam = [row for row in rows
            if (row.get("source") or "").startswith("wechat-exam")]
    return rows, daily, exam


def coverage(store, lookup):
    """How much of the bank has a real practice record, by family/chapter."""
    covered = store.covered_qids()
    bank = _bank_counts(lookup)

    families = []
    for key, name in FAMILY_ROWS:
        families.append({
            "key": key,
            "name": name,
            "total": int(bank.get(key, 0)),
            "covered": sum(1 for qid in covered if _family(qid) == key),
        })
    indexed_total = sum(row["total"] for row in families)
    indexed_covered = sum(row["covered"] for row in families)

    chapter_totals = Counter()
    for qid in (lookup.get("chapter") or {}):
        match = re.match(r"^C(\d+)-", qid)
        if match:
            chapter_totals["C%d" % int(match.group(1))] += 1
    chapter_covered = Counter()
    for qid in covered:
        match = re.match(r"^C(\d+)-", qid)
        if match:
            chapter_covered["C%d" % int(match.group(1))] += 1
    chapters = []
    for row in CASE_CATEGORIES:
        key = row["key"]
        chapters.append({
            "key": key,
            "short": row["short"],
            "name": row["name"],
            "weight": row["weight"],
            "must": key in MUST_HAVE_KEYS,
            "total": chapter_totals.get(key, 0),
            "covered": chapter_covered.get(key, 0),
        })

    year_totals, year_covered = Counter(), Counter()
    for qid in (lookup.get("exam") or {}):
        if qid.startswith("A") and qid[1:5].isdigit():
            year_totals[qid[1:5]] += 1
    for qid in covered:
        if qid.startswith("A") and qid[1:5].isdigit():
            year_covered[qid[1:5]] += 1
    exam_years = [
        {"year": year, "total": year_totals[year],
         "covered": year_covered.get(year, 0)}
        for year in sorted(year_totals)
    ]

    ext_rows, ext_daily, ext_exam = _ext_rows(store)
    ext = {
        "total": len(ext_rows),
        "done": sum(1 for row in ext_rows if row.get("done_at")),
        "daily_total": len(ext_daily),
        "daily_done": sum(1 for row in ext_daily if row.get("done_at")),
        "exam_total": len(ext_exam),
        "exam_done": sum(1 for row in ext_exam if row.get("done_at")),
    }
    return {
        "bank_total": int(indexed_total),
        "covered_total": int(indexed_covered),
        "pct": round(indexed_covered / indexed_total, 4) if indexed_total else 0,
        "families": families,
        "chapters": chapters,
        "exam_years": exam_years,
        "ext": ext,
    }


def evidence(store, reading=None):
    """What the user has actually done, from the logs the app already writes."""
    packs = store.list_day_packs(limit=500)
    closed = [pack for pack in packs if pack["closed"]]
    results = Counter()
    for pack in closed:
        for item in pack["items"]:
            results[item.get("result") or ""] += 1
    items_total = sum(results.values())

    stats = store.stats()
    logs = store.learning_snapshot()["logs"]
    reviews = len(logs)
    review_correct = sum(1 for row in logs if row["result"] == "correct")

    practices = store.list_practice_sessions(limit=200)
    reading_stats = (reading or {}).get("stats") or {}
    return {
        "packs": {
            "closed": len(closed),
            "items": items_total,
            "correct": results.get("correct", 0),
            "wrong": results.get("wrong", 0),
            "skipped": results.get("skipped", 0),
            "overtime": results.get("overtime", 0),
        },
        "attempts": {
            "total": stats["total"],
            "mastered": stats["mastered"],
            "active": stats["active"],
            "stuck": stats["stuck"],
        },
        "reviews": {
            "total": reviews,
            "correct": review_correct,
            "accuracy": round(review_correct / reviews, 4) if reviews else None,
        },
        "practice": {
            "sessions": len(practices),
            "attempted": sum(row["attempted"] for row in practices),
            "correct": sum(row["correct"] for row in practices),
            "minutes": sum(row["minutes"] for row in practices),
        },
        "reading": {
            "stops_done": int(reading_stats.get("stops_done") or 0),
            "stops_total": int(reading_stats.get("stops_total") or 0),
            "minutes_done": int(reading_stats.get("minutes_done") or 0),
        },
    }


def _timeline(settings, today, weekly_hours=None):
    """All five phases with a done/current/upcoming state.

    The current phase carries the same week window `phase_for` computes so
    the screen and the plan view never disagree; weekly targets are scaled to
    the configured weekly hours exactly like `plan.overview`.
    """
    phases = study_plan._phase_list(settings)
    current = study_plan.phase_for(phases, today)
    hourly = weekly_hours or study_plan.DEFAULT_WEEKLY_HOURS
    rows = []
    for row in phases:
        start = date.fromisoformat(row["start"])
        end = date.fromisoformat(row["end"])
        days_total = (end - start).days + 1
        item = {
            "key": row["key"],
            "name": row["name"],
            "start": row["start"],
            "end": row["end"],
            "weekly_questions": study_plan.weekly_target(row, hourly),
            "focus": row.get("focus", ""),
            "days_total": days_total,
        }
        if today > end:
            item.update({"state": "done", "days_elapsed": days_total,
                         "days_left": 0, "days_to_start": 0})
        elif today < start:
            item.update({"state": "upcoming", "days_elapsed": 0,
                         "days_left": (end - today).days,
                         "days_to_start": (start - today).days})
        else:
            item.update({
                "state": "current",
                "days_elapsed": (today - start).days + 1,
                "days_left": (end - today).days,
                "days_to_start": 0,
                "week": current["week"],
                "weeks": current["weeks"],
                "week_start": current["week_start"],
                "week_end": current["week_end"],
            })
        rows.append(item)
    return rows


def _milestones(baseline, retest, today):
    """The fixed checkpoints the whole plan is built around."""
    out = []
    baseline = baseline or {}
    if baseline.get("available") and baseline.get("complete"):
        halves = baseline.get("halves") or []
        day = next((row.get("day") for row in halves if row.get("day")), "")
        out.append({
            "key": "baseline_2025",
            "title": "2025 案例基线",
            "state": "done",
            "detail": "%s / %s · %s" % (baseline.get("score"),
                                        baseline.get("max_score"), day or "已录入"),
        })
    elif baseline.get("available"):
        recorded = [row for row in baseline.get("halves") or []
                    if row.get("recorded")]
        missing = "下午卷" if any(row.get("half") == "A" for row in recorded) \
            else "上午卷"
        out.append({
            "key": "baseline_2025",
            "title": "2025 案例基线",
            "state": "partial",
            "detail": "已交 %d 半，还差%s" % (len(recorded), missing),
        })
    else:
        out.append({
            "key": "baseline_2025",
            "title": "2025 案例基线",
            "state": "todo",
            "detail": "两半各 180 分钟，四个数在计划页记",
        })

    if retest is not None:
        halves = {row.get("half"): row for row in retest.get("halves") or []}
        pending = [half for half in ("A", "P")
                   if not (halves.get(half) or {}).get("recorded")]
        if not pending:
            out.append({
                "key": "retest_2024",
                "title": "2024 整卷复测",
                "state": "done",
                "detail": "%s / %s · 目标 60" % (
                    retest.get("score"), retest.get("max_score")),
            })
        else:
            days = (RETEST_DUE - today).days
            if days < 0:
                state = "overdue"
                detail = "计划 %s · 已过 %d 天；两半各 180 分钟" % (
                    RETEST_DUE.isoformat(), abs(days))
            elif days == 0:
                state = "due"
                detail = "就是今天：两半各 180 分钟，做完记四个数"
            else:
                state = "upcoming"
                detail = "计划 %s · 还剩 %d 天" % (RETEST_DUE.isoformat(), days)
            out.append({
                "key": "retest_2024",
                "title": "2024 整卷复测",
                "state": state,
                "detail": detail,
            })
    return out


def build(store, data_dir, settings, lookup, *, baseline=None, retest=None,
          reading=None, now=None):
    """One read-only payload for the "全景" screen."""
    moment = now or datetime.now().astimezone()
    today = date.fromisoformat(str(moment)[:10])
    plan_view = study_plan.overview(store, data_dir, settings,
                                    now=moment, baseline=baseline)
    hours = (plan_view.get("config") or {}).get("weekly_hours")
    return {
        "day": today.isoformat(),
        "countdown": analytics.countdown(settings, moment),
        "phase": plan_view["phase"],
        "phases": _timeline(settings, today, hours),
        "week": plan_view["week"],
        "phase_summary": plan_view["phase_summary"],
        "targets": plan_view["targets"],
        "advice": plan_view["advice"],
        "goal": GOAL,
        "coverage": coverage(store, lookup),
        "evidence": evidence(store, reading),
        "milestones": _milestones(baseline, retest, today),
    }
