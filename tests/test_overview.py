"""Whole-journey overview: phases timeline, bank coverage, evidence, milestones."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import baseline, overview  # noqa: E402
from app.store import Store  # noqa: E402

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=TZ)
SETTINGS = {
    "exam_date": "2027-10-30",
    "exam_label": "2027 注册岩土 · 专业考试",
    "plan_start": "2026-11-01",
    "baseline_due": "2026-11-04",
    "daily_target": 20,
}

CATEGORIES = ["勘察", "浅基础", "深基础", "地基处理", "特殊土",
              "边坡", "基坑", "地震", "检测"]


def small_lookup():
    """C1 x3, C3 x4, C5 x1, Z1 x1, A2025 x2, A2024 x1, K x1, M x1 = 14."""
    chapter = {}
    for number in range(1, 4):
        chapter["C1-%d" % number] = {}
    for number in range(1, 5):
        chapter["C3-%d" % number] = {}
    chapter["C5-1"] = {}
    chapter["Z1-1"] = {}
    exam = {
        "A2025-A-1": {}, "A2025-P-1": {}, "A2024-A-1": {},
        "K2025-A-1": {},
    }
    mock = {"M1-1": {}}
    return {"chapter": chapter, "exam": exam, "mock": mock}


def make_tags():
    tags = {}
    for half in ("A", "P"):
        for number in range(1, baseline.TOTAL_QUESTIONS + 1):
            tags["A2025-%s-%d" % (half, number)] = {
                "category": CATEGORIES[(number - 1) % len(CATEGORIES)],
                "answer": "C",
                "text": "instruction %d" % number,
            }
    return tags


class OverviewStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="overview-")
        self.store = Store(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- covered_qids ----------------------------------------------------

    def test_closed_sheet_counts_and_open_or_superseded_does_not(self):
        first = self.store.save_day_pack(
            [{"qid": "C1-1", "role": "new"}, {"qid": "C1-2", "role": "review"}],
            day="2026-11-20")
        self.store.close_day_pack(first["id"], [{"qid": "C1-1", "result": "wrong"}])
        # open sheet: printed, never checked
        self.store.save_day_pack([{"qid": "C3-1", "role": "new"}], day="2026-11-21")
        # superseded sheet: replaced by a newer print the same day
        self.store.save_day_pack([{"qid": "C3-2", "role": "new"}], day="2026-11-22")
        self.store.save_day_pack([{"qid": "C3-3", "role": "new"}], day="2026-11-22")

        covered = self.store.covered_qids()
        self.assertIn("C1-1", covered)
        self.assertIn("C1-2", covered)
        self.assertEqual(covered["C1-1"], ["pack"])
        self.assertNotIn("C3-1", covered)
        self.assertNotIn("C3-2", covered)
        self.assertNotIn("C3-3", covered)

    def test_attempts_done_baseline_drill_ext_and_review_union(self):
        self.store.add_attempts([{"qid": "C3-2", "source": "batch"}])
        self.store.mark_done_questions(["C3-3"])
        self.store.save_baseline(
            "A", 2025, "2026-11-02", 180, 1, 1, 0, 0,
            [{"qid": "A2025-A-1", "seq": 1, "category": "勘察",
              "result": "correct"}],
        )
        drill = self.store.start_drill(
            "2026-12-01", "timed", "mixed", None, 8,
            ["C3-4", "C4-1", "C4-2", "C4-3", "C4-4"])
        self.store.record_drill_item(
            drill["id"], {"qid": "C3-4", "result": "correct", "category": "C3"})
        self.store.add_ext_question({
            "qid": "W2026-11-19-1", "day": "2026-11-19",
            "title": "每日作业", "kind": "case", "source": "wechat",
        })
        self.store.add_ext_question({
            "qid": "W2026-11-19-2", "day": "2026-11-19",
            "title": "没做的题", "kind": "case", "source": "wechat",
        })
        self.store.mark_ext_result("W2026-11-19-1", "wrong")
        self.store.add_attempts([{"qid": "C5-1", "source": "batch"}])
        session = self.store.start_session(now=NOW)
        self.store.grade(session["id"], "C5-1", "correct", now=NOW)

        covered = self.store.covered_qids()
        self.assertIn("wrong", covered["C3-2"])
        self.assertEqual(covered["C3-3"], ["done"])
        self.assertEqual(covered["A2025-A-1"], ["baseline"])
        self.assertEqual(covered["C3-4"], ["drill"])
        self.assertEqual(covered["W2026-11-19-1"], ["ext"])
        self.assertNotIn("W2026-11-19-2", covered)
        self.assertIn("wrong", covered["C5-1"])
        self.assertIn("review", covered["C5-1"])

    # -- coverage --------------------------------------------------------

    def test_coverage_by_family_chapter_and_year(self):
        self.store.save_day_pack(
            [{"qid": "C3-1", "role": "new"}, {"qid": "C3-3", "role": "new"}],
            day="2026-11-20")
        pack = self.store.list_day_packs(limit=5)[0]
        self.store.close_day_pack(pack["id"], [])
        self.store.add_attempts([{"qid": "C1-1", "source": "batch"}])
        self.store.save_baseline(
            "A", 2025, "2026-11-02", 180, 1, 1, 0, 0,
            [{"qid": "A2025-A-1", "seq": 1, "category": "勘察",
              "result": "correct"}],
        )
        cov = overview.coverage(self.store, small_lookup())

        self.assertEqual(cov["bank_total"], 14)
        self.assertEqual(cov["covered_total"], 4)
        self.assertAlmostEqual(cov["pct"], round(4 / 14, 4), places=4)
        families = {row["key"]: row for row in cov["families"]}
        self.assertEqual(families["C"]["total"], 8)
        self.assertEqual(families["C"]["covered"], 3)
        self.assertEqual(families["A"]["total"], 3)
        self.assertEqual(families["A"]["covered"], 1)
        self.assertEqual(families["Z"]["covered"], 0)
        self.assertEqual(families["M"]["covered"], 0)

        chapters = {row["key"]: row for row in cov["chapters"]}
        self.assertEqual(len(chapters), 10)
        self.assertEqual(chapters["C1"]["total"], 3)
        self.assertEqual(chapters["C1"]["covered"], 1)
        self.assertEqual(chapters["C3"]["total"], 4)
        self.assertEqual(chapters["C3"]["covered"], 2)
        self.assertTrue(chapters["C3"]["must"])
        self.assertFalse(chapters["C1"]["must"])
        self.assertEqual(chapters["C10"]["total"], 0)

        years = {row["year"]: row for row in cov["exam_years"]}
        self.assertEqual(years["2025"], {"year": "2025", "total": 2, "covered": 1})
        self.assertEqual(years["2024"], {"year": "2024", "total": 1, "covered": 0})
        self.assertEqual(cov["ext"]["total"], 0)

    def test_ext_counts_daily_and_exam_papers(self):
        self.store.add_ext_question({
            "qid": "W2026-11-19-1", "day": "2026-11-19", "title": "每日作业",
            "kind": "case", "source": "wechat"})
        self.store.add_ext_question({
            "qid": "W2026-11-19-2", "day": "2026-11-19", "title": "2026上午 C01",
            "kind": "case", "source": "wechat-exam-2026a"})
        self.store.mark_ext_result("W2026-11-19-1", "fast")
        cov = overview.coverage(self.store, small_lookup())
        self.assertEqual(cov["ext"], {
            "total": 2, "done": 1,
            "daily_total": 1, "daily_done": 1,
            "exam_total": 1, "exam_done": 0,
        })
        # ext questions never inflate the indexed bank
        self.assertEqual(cov["bank_total"], 14)
        self.assertEqual(cov["covered_total"], 0)


class OverviewTimelineTest(unittest.TestCase):
    def test_timeline_marks_done_current_upcoming(self):
        rows = overview._timeline(SETTINGS, NOW.date())
        self.assertEqual([row["state"] for row in rows],
                         ["done", "current", "upcoming", "upcoming", "upcoming"])
        current = rows[1]
        self.assertEqual(current["key"], "foundation")
        self.assertEqual(current["week"], 8)
        self.assertEqual(current["weeks"], 16)
        self.assertEqual(current["days_left"], 59)
        self.assertEqual(current["weekly_questions"], 20)
        self.assertEqual(rows[2]["days_to_start"], 60)
        self.assertEqual(rows[-1]["end"], "2027-10-30")  # exam date from settings

    def test_timeline_scales_weekly_targets_to_hours(self):
        rows = overview._timeline(SETTINGS, NOW.date(), weekly_hours=22)
        self.assertEqual(rows[1]["weekly_questions"], 40)
        self.assertEqual(rows[2]["weekly_questions"], 64)

    def test_timeline_before_the_plan_starts_has_no_current_phase(self):
        rows = overview._timeline(SETTINGS, NOW.date() - timedelta(days=90))
        self.assertTrue(all(row["state"] == "upcoming" for row in rows))

    def test_milestones_baseline_and_retest_states(self):
        base = {"available": True, "complete": True, "score": 38,
                "max_score": 100,
                "halves": [{"half": "A", "day": "2026-11-02"}]}
        retest = {"available": False, "halves": [
            {"half": "A", "recorded": False}, {"half": "P", "recorded": False}],
            "score": 0, "max_score": 0}
        early = overview._milestones(base, retest, NOW.date() - timedelta(days=30))
        self.assertEqual(early[0]["state"], "done")
        self.assertIn("38 / 100", early[0]["detail"])
        self.assertEqual(early[1]["state"], "upcoming")
        self.assertIn("还剩", early[1]["detail"])

        due_day = overview._milestones(base, retest, overview.RETEST_DUE)
        self.assertEqual(due_day[1]["state"], "due")

        late = overview._milestones(base, retest, NOW.date())
        self.assertEqual(late[1]["state"], "overdue")
        self.assertIn("已过", late[1]["detail"])

        done = overview._milestones(base, {
            "available": True, "halves": [
                {"half": "A", "recorded": True},
                {"half": "P", "recorded": True}],
            "score": 64, "max_score": 100}, NOW.date())
        self.assertEqual(done[1]["state"], "done")
        self.assertIn("64", done[1]["detail"])

        partial = overview._milestones(
            {"available": True, "complete": False,
             "halves": [{"half": "A", "recorded": True, "day": "2026-11-02"},
                        {"half": "P", "recorded": False}]},
            retest, NOW.date())
        self.assertEqual(partial[0]["state"], "partial")
        self.assertIn("下午卷", partial[0]["detail"])


class OverviewBuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="overview-")
        self.store = Store(self.tmp)
        self.tags = make_tags()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_build_returns_plan_goal_coverage_evidence_and_milestones(self):
        pack = self.store.save_day_pack(
            [{"qid": "C3-1", "role": "new"}, {"qid": "C3-2", "role": "review"}],
            day="2026-11-20")
        self.store.close_day_pack(
            pack["id"], [{"qid": "C3-1", "result": "wrong"}])
        self.store.add_attempts([{"qid": "C3-1", "source": "batch"}])
        items = [
            {"qid": "A2025-A-%d" % n,
             "result": "correct" if n <= 15 else
                       ("wrong" if n <= 20 else "skipped")}
            for n in range(1, baseline.TOTAL_QUESTIONS + 1)
        ]
        baseline.save(self.store, "A", {
            "day": "2026-11-02", "minutes": 180, "answered": 20,
            "correct": 15, "skipped": 5, "overtime": 0, "note": "",
            "items": items,
        }, self.tags)
        items_p = [
            {"qid": "A2025-P-%d" % n,
             "result": "correct" if n <= 18 else "skipped"}
            for n in range(1, baseline.TOTAL_QUESTIONS + 1)
        ]
        baseline.save(self.store, "P", {
            "day": "2026-11-02", "minutes": 180, "answered": 18,
            "correct": 18, "skipped": 7, "overtime": 0, "note": "",
            "items": items_p,
        }, self.tags)
        base = baseline.summary(self.store, self.tags)
        retest = baseline.summary(self.store, self.tags, year=2024)
        reading = {"stats": {"stops_done": 3, "stops_total": 67,
                             "minutes_done": 40}}

        data = overview.build(
            self.store, self.tmp, SETTINGS, small_lookup(),
            baseline=base, retest=retest, reading=reading, now=NOW)

        self.assertEqual(data["day"], "2026-12-31")
        self.assertEqual(data["phase"]["key"], "foundation")
        self.assertEqual(data["countdown"]["days_left"], 303)
        self.assertEqual(data["goal"]["pass_correct"], 30)
        self.assertEqual(len(data["goal"]["tiers"]), 3)
        # C3-1, C3-2 from the closed sheet + all 50 baseline questions
        self.assertEqual(data["coverage"]["covered_total"], 52)
        self.assertEqual(data["evidence"]["packs"]["closed"], 1)
        self.assertEqual(data["evidence"]["packs"]["items"], 2)
        self.assertEqual(data["evidence"]["packs"]["wrong"], 1)
        self.assertEqual(data["evidence"]["packs"]["correct"], 1)
        self.assertEqual(data["evidence"]["attempts"]["total"], 1)
        self.assertEqual(data["evidence"]["reading"]["stops_done"], 3)
        self.assertEqual(data["milestones"][0]["state"], "done")
        self.assertEqual(data["milestones"][1]["state"], "overdue")
        self.assertTrue(data["advice"])

    def test_build_scales_phases_with_weekly_hours_config(self):
        with open(os.path.join(self.tmp, "plan.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"weekly_hours": 22}, fh)
        data = overview.build(self.store, self.tmp, SETTINGS, small_lookup(),
                              now=NOW)
        self.assertEqual(data["phases"][1]["weekly_questions"], 40)
        self.assertEqual(data["week"]["target"], 40)

    def test_unrecorded_baseline_is_a_todo_milestone(self):
        data = overview.build(self.store, self.tmp, SETTINGS, small_lookup(),
                              now=NOW)
        self.assertEqual(data["milestones"][0]["state"], "todo")
        self.assertNotIn("retest_2024",
                         [row["key"] for row in data["milestones"]])

    def test_evidence_counts_reviews_and_attempts(self):
        self.store.add_attempts([{"qid": "C3-1", "source": "batch"}])
        session = self.store.start_session(now=NOW)
        self.store.grade(session["id"], "C3-1", "correct", now=NOW)
        ev = overview.evidence(self.store)
        self.assertEqual(ev["attempts"]["total"], 1)
        self.assertEqual(ev["reviews"]["total"], 1)
        self.assertEqual(ev["reviews"]["correct"], 1)
        self.assertEqual(ev["reviews"]["accuracy"], 1.0)
        self.assertEqual(ev["attempts"]["active"], 1)

        # a second correct review ≥7 days later masters the row
        later = NOW + timedelta(days=8)
        second = self.store.start_session(now=later)
        self.store.grade(second["id"], "C3-1", "correct", now=later)
        ev = overview.evidence(self.store)
        self.assertEqual(ev["attempts"]["mastered"], 1)
        self.assertEqual(ev["attempts"]["active"], 0)
        self.assertEqual(ev["reviews"]["total"], 2)


if __name__ == "__main__":
    unittest.main()
