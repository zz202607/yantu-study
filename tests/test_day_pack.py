"""Checking a printed day sheet derives everything else.

The print knows the review/new split; the user only flags exceptions.  These
tests pin the derivation: review scheduling, wrong-book rows, one practice
row, photo attachment, and one-shot closing.
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.daypack import (  # noqa: E402
    _lines_to_qids, apply_results, recover_printed, sheet_items,
)
from app.store import Store, now_iso  # noqa: E402


def jpeg(color=(180, 40, 40), size=(320, 240)):
    import io

    from PIL import Image

    image = Image.new("RGB", size, color)
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=90)
    return buffer.getvalue()


class DayPackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="daypack-")
        self.store = Store(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def seed(self):
        self.store.add_attempts([
            {"qid": "C3-11", "family": "C", "source": "batch"},
            {"qid": "C3-12", "family": "C", "source": "batch"},
        ])
        session = self.store.start_session()
        pack = self.store.save_day_pack(
            [
                {"qid": "C3-11", "role": "review"},
                {"qid": "C3-12", "role": "review"},
                {"qid": "Z1-2", "role": "new"},
                {"qid": "Z1-3", "role": "new"},
                {"qid": "Z1-4", "role": "new"},
            ],
            session_id=session["id"],
        )
        return session, pack

    def test_review_results_reschedule_and_new_wrongs_are_filed(self):
        _, pack = self.seed()
        outcome = apply_results(
            self.store, pack,
            [
                {"qid": "C3-11", "result": "correct"},
                {"qid": "C3-12", "result": "wrong", "tags": ["calc"]},
                {"qid": "Z1-2", "result": "wrong", "tags": ["concept"]},
                {"qid": "Z1-3", "result": "skipped"},
                {"qid": "Z1-4", "result": "correct"},
            ],
        )
        summary = outcome["summary"]
        self.assertTrue(outcome["pack"]["closed"])
        self.assertEqual(summary["review"],
                         {"total": 2, "correct": 1, "wrong": 1, "skipped": 0})
        self.assertEqual(summary["new"],
                         {"total": 3, "correct": 1, "wrong": 1,
                          "skipped": 1, "overtime": 0})
        self.assertEqual(summary["wrongs"], ["Z1-2"])

        right = self.store.get_attempt_by_qid("C3-11")
        self.assertEqual(right["interval_days"], 7)
        self.assertEqual(right["streak"], 1)
        wrong = self.store.get_attempt_by_qid("C3-12")
        self.assertEqual(wrong["times"], 2)
        self.assertEqual(wrong["interval_days"], 1)
        self.assertEqual(wrong["tags"], ["calc"])

        new_wrong = self.store.get_attempt_by_qid("Z1-2")
        self.assertIsNotNone(new_wrong)
        self.assertEqual(new_wrong["source"], "paper")
        self.assertEqual(new_wrong["tags"], ["concept"])
        self.assertIsNone(self.store.get_attempt_by_qid("Z1-3"))
        self.assertIsNone(self.store.get_attempt_by_qid("Z1-4"))

        practice = self.store.list_practice_sessions()[0]
        self.assertEqual(practice["source"], "paper")
        self.assertEqual(practice["attempted"], 2)
        self.assertEqual(practice["correct"], 1)
        self.assertEqual(practice["abandoned"], 1)
        self.assertEqual(practice["overtime"], 0)

    def test_unflagged_items_default_to_correct(self):
        _, pack = self.seed()
        apply_results(
            self.store, pack,
            [
                {"qid": "C3-12", "result": "wrong", "tags": ["calc"]},
                {"qid": "Z1-2", "result": "overtime"},
            ],
        )
        closed = self.store.day_pack(pack["id"])
        self.assertEqual(
            {row["qid"]: row["result"] for row in closed["items"]},
            {"C3-11": "correct", "C3-12": "wrong", "Z1-2": "overtime",
             "Z1-3": "correct", "Z1-4": "correct"},
        )

    def test_correct_new_answers_are_remembered_as_done(self):
        _, pack = self.seed()
        apply_results(
            self.store, pack,
            [
                {"qid": "Z1-2", "result": "wrong", "tags": ["concept"]},
                {"qid": "Z1-3", "result": "skipped"},
                {"qid": "Z1-4", "result": "overtime"},
            ],
        )
        done = self.store.done_questions()
        self.assertIn("Z1-4", done)          # overtime still counts as done
        self.assertNotIn("Z1-2", done)       # wrong goes to the wrong book
        self.assertNotIn("Z1-3", done)       # skipped was not done
        self.assertNotIn("C3-11", done)      # review answers are not "new"
        self.assertNotIn("C3-12", done)

    def test_repeated_new_questions_are_not_counted_twice(self):
        _, first = self.seed()
        apply_results(self.store, first, [])
        self.assertEqual(
            self.store.list_practice_sessions()[0]["attempted"], 3)

        again = self.store.save_day_pack([
            {"qid": "Z1-2", "role": "new"},
            {"qid": "Z1-3", "role": "new"},
            {"qid": "Z1-5", "role": "new"},
        ])
        outcome = apply_results(self.store, again, [])
        summary = outcome["summary"]
        self.assertEqual(summary["repeat_new"], ["Z1-2", "Z1-3"])
        self.assertEqual(summary["counted_new"], 1)
        rows = self.store.list_practice_sessions()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["attempted"], 1)   # only Z1-5 is new credit
        self.assertEqual(rows[0]["correct"], 1)
        self.assertEqual(self.store.done_questions()["Z1-2"]["times"], 2)

    def test_an_all_repeat_sheet_adds_no_practice_row(self):
        _, first = self.seed()
        apply_results(self.store, first, [])
        again = self.store.save_day_pack(
            [{"qid": "Z1-2", "role": "new"}])
        outcome = apply_results(self.store, again, [])
        self.assertEqual(outcome["summary"]["counted_new"], 0)
        self.assertIsNone(outcome["summary"]["practice_id"])
        self.assertEqual(len(self.store.list_practice_sessions()), 1)

    def test_photo_lands_on_the_pack_and_the_new_wrong(self):
        _, pack = self.seed()
        photo = self.store.save_photo(jpeg())
        outcome = apply_results(
            self.store, pack,
            [{"qid": "Z1-2", "result": "wrong", "tags": ["misread"]}],
            photo_sha=photo["sha256"],
        )
        self.assertEqual(outcome["pack"]["photo_id"], photo["id"])
        attempt = self.store.get_attempt_by_qid("Z1-2")
        self.assertIsNotNone(attempt["photo"])

    def test_a_pack_closes_only_once(self):
        _, pack = self.seed()
        apply_results(self.store, pack, [])
        with self.assertRaises(ValueError):
            apply_results(self.store, pack, [])

    def test_unknown_qid_is_rejected(self):
        _, pack = self.seed()
        with self.assertRaises(ValueError):
            apply_results(self.store, pack,
                          [{"qid": "C9-99", "result": "wrong"}])

    def test_new_print_supersedes_an_untouched_one(self):
        _, first = self.seed()
        self.store.save_day_pack(
            [{"qid": "C3-11", "role": "review"}], session_id=first["session_id"])
        old = self.store.day_pack(first["id"])
        self.assertTrue(old["closed"])
        self.assertEqual(old["summary"], {"superseded": True})

    def old_session(self, qids, days=3):
        """An attempt due, and a frozen queue, `days` in the past."""
        now = datetime.now().astimezone()
        old = now - timedelta(days=days)
        self.store.add_attempts([
            {"qid": qid, "family": qid[0], "source": "batch",
             "at": (old - timedelta(days=1)).isoformat(timespec="seconds")}
            for qid in qids
        ])
        session = self.store.start_session(now=old)
        self.assertEqual(sorted(session["queue"]), sorted(qids))
        return old, session

    def test_a_sheet_printed_earlier_stays_checkable(self):
        old, session = self.old_session(["C3-11"])
        pack = self.store.save_day_pack(
            [{"qid": "C3-11", "role": "review"}],
            day=old.strftime("%Y-%m-%d"), session_id=session["id"])
        self.assertIsNone(self.store.open_day_pack())   # today has no sheet
        self.assertIsNone(self.store.latest_day_pack())
        found = self.store.latest_open_day_pack()
        self.assertEqual(found["id"], pack["id"])
        self.assertEqual(found["day"], old.strftime("%Y-%m-%d"))

    def test_checking_an_old_sheet_drops_the_queue_started_since(self):
        old, session = self.old_session(["C3-11"])
        pack = self.store.save_day_pack(
            [{"qid": "C3-11", "role": "review"}],
            day=old.strftime("%Y-%m-%d"), session_id=session["id"])
        fresh = self.store.start_session()              # today's auto queue
        self.assertIsNotNone(fresh["id"])
        self.assertNotEqual(fresh["id"], session["id"])

        apply_results(self.store, pack,
                      [{"qid": "C3-11", "result": "correct"}])

        self.assertIsNone(self.store.session()["id"])
        self.assertEqual(self.store.get_attempt_by_qid("C3-11")["streak"], 1)
        self.assertTrue(self.store.session(session["id"])["finished"])

    def test_started_queue_keeps_verdicts_but_loses_checked_questions(self):
        old, old_session = self.old_session(["C3-11", "C3-12"])
        fresh = self.store.start_session()              # today: [C3-11, C3-12]
        self.store.grade(fresh["id"], "C3-11", "correct")
        pack = self.store.save_day_pack(
            [{"qid": "C3-12", "role": "review"}],
            day=old.strftime("%Y-%m-%d"), session_id=old_session["id"])

        apply_results(self.store, pack,
                      [{"qid": "C3-12", "result": "correct"}])

        today = self.store.session()
        self.assertEqual(today["id"], fresh["id"])
        self.assertEqual(today["queue"], ["C3-11"])
        self.assertEqual(today["graded"], {"C3-11": "correct"})
        self.assertEqual(self.store.get_attempt_by_qid("C3-12")["streak"], 1)

    def test_question_graded_since_the_print_is_not_graded_twice(self):
        self.store.add_attempts([
            {"qid": "C3-11", "family": "C", "source": "batch"}])
        session = self.store.start_session()
        pack = self.store.save_day_pack(
            [{"qid": "C3-11", "role": "review"}], session_id=session["id"])
        later = datetime.now().astimezone() + timedelta(seconds=5)
        self.store.grade(session["id"], "C3-11", "correct", now=later)
        before = self.store.get_attempt_by_qid("C3-11")

        outcome = apply_results(
            self.store, pack,
            [{"qid": "C3-11", "result": "wrong", "tags": ["calc"]}],
            now=later)

        self.assertEqual(outcome["summary"]["review"]["skipped"], 1)
        self.assertTrue(outcome["summary"]["warnings"])
        after = self.store.get_attempt_by_qid("C3-11")
        self.assertEqual(after["interval_days"], before["interval_days"])
        self.assertEqual(after["reviews"], before["reviews"])


class PrintedSheetTest(unittest.TestCase):
    """Printed sheets beyond today: weekly task sheets and older exports."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="printed-")
        self.store = Store(os.path.join(self.tmp, "data"))
        self.exports = Path(self.tmp) / "exports"
        self.exports.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_pdf(self, name, lines):
        import pymupdf

        doc = pymupdf.open()
        page = doc.new_page()
        for index, line in enumerate(lines):
            page.insert_text((40, 60 + 20 * index), line,
                             fontname="china-s", fontsize=10)
        path = self.exports / name
        doc.save(str(path))
        doc.close()
        return path

    def test_pack_records_scope_file_and_print_time(self):
        pack = self.store.save_day_pack(
            [{"qid": "C3-12", "role": "new"}],
            title="第 5 周任务卷", scope="plan", filename="x.pdf",
            created_at="2026-12-13T13:09:54+08:00")
        self.assertEqual(pack["scope"], "plan")
        self.assertEqual(pack["filename"], "x.pdf")
        self.assertEqual(pack["day"], "2026-12-13")
        self.assertEqual(pack["created_at"], "2026-12-13T13:09:54+08:00")

    def test_plan_print_does_not_supersede_the_day_sheet(self):
        day = "2026-12-13"
        today = self.store.save_day_pack(
            [{"qid": "C3-11", "role": "review"}], day=day)
        plan = self.store.save_day_pack(
            [{"qid": "C3-12", "role": "new"}], title="第 5 周任务卷",
            scope="plan", day=day)
        again = self.store.save_day_pack(
            [{"qid": "C3-12", "role": "new"}], title="第 5 周任务卷",
            scope="plan", day=day)
        self.assertFalse(self.store.day_pack(today["id"])["closed"])
        first_plan = self.store.day_pack(plan["id"])
        self.assertTrue(first_plan["closed"])
        self.assertEqual(first_plan["summary"], {"superseded": True})
        self.assertFalse(self.store.day_pack(again["id"])["closed"])

    def test_latest_open_lists_day_and_plan_sheets_only(self):
        self.store.save_day_pack(
            [{"qid": "C3-15", "role": "new"}], title="单题卷",
            scope="qids", day="2026-12-19")
        pack = self.store.save_day_pack(
            [{"qid": "C3-12", "role": "new"}], title="第 5 周任务卷",
            scope="plan", day="2026-12-13")
        found = self.store.latest_open_day_pack()
        self.assertEqual(found["id"], pack["id"])
        self.assertIsNone(self.store.latest_day_pack("2026-12-13"))

    def test_list_day_packs_orders_newest_and_hides_superseded(self):
        first = self.store.save_day_pack(
            [{"qid": "C3-12", "role": "new"}], title="第 5 周任务卷",
            scope="plan", day="2026-12-13")
        second = self.store.save_day_pack(
            [{"qid": "C3-12", "role": "new"}], title="第 5 周任务卷",
            scope="plan", day="2026-12-13")
        qids = self.store.save_day_pack(
            [{"qid": "C3-15", "role": "new"}], title="单题卷",
            scope="qids", day="2026-12-19")
        listed = self.store.list_day_packs()
        self.assertEqual(
            [pack["id"] for pack in listed], [qids["id"], second["id"]])
        every = self.store.list_day_packs(include_superseded=True)
        self.assertIn(first["id"], {pack["id"] for pack in every})

    def test_qid_lines_skip_answers_and_task_lists(self):
        lines = [
            "C3-12   对□ 错□ 放弃□ 超时□",
            "C3-12  ∙  来源：26华山空白习题第二册 第 13 页",
            "C3-12 答案  ∙  来源：华S案例习题集中 第 189 页",
            "   C3-12、C3-18",
            "A2025-A-7  ∙  来源：华S案例真题12-25套题 第 430 页",
            "M2-13   对□ 错□ 放弃□ 超时□",
            "第 5 周任务卷 ∙ 2026-12-13 13:09 ∙ 题面",
        ]
        self.assertEqual(
            _lines_to_qids(lines), ["C3-12", "A2025-A-7", "M2-13"])

    def test_recovery_reads_untracked_weekly_pdf_and_links_old_sheets(self):
        stamp = datetime.strptime(
            "20261213110651", "%Y%m%d%H%M%S").astimezone()
        today_pack = self.store.save_day_pack(
            [{"qid": "C3-11", "role": "new"}], title="今日卷",
            day="2026-12-13",
            created_at=(stamp + timedelta(seconds=12)).isoformat(
                timespec="seconds"))
        self.store.close_day_pack(today_pack["id"], [])
        self.write_pdf("岩土-今日卷-20261213-110651.pdf",
                       ["C3-11   对□ 错□ 放弃□ 超时□"])
        self.write_pdf(
            "岩土-第 5 周任务卷-20261213-130954.pdf",
            [
                "C3-12   对□ 错□ 放弃□ 超时□",
                "C3-18   对□ 错□ 放弃□ 超时□",
                "C3-12  ∙  来源：26华山空白习题第二册 第 13 页",
                "C3-12 答案  ∙  来源：华S案例习题集中 第 189 页",
            ])
        created = recover_printed(self.store, self.exports)
        self.assertEqual(len(created), 1)
        pack = created[0]
        self.assertEqual(pack["title"], "第 5 周任务卷")
        self.assertEqual(pack["scope"], "plan")
        self.assertEqual(pack["day"], "2026-12-13")
        weekly = datetime.strptime(
            "20261213130954", "%Y%m%d%H%M%S").astimezone()
        self.assertEqual(
            pack["created_at"], weekly.isoformat(timespec="seconds"))
        self.assertFalse(pack["closed"])
        self.assertEqual(
            [item["qid"] for item in pack["items"]], ["C3-12", "C3-18"])
        self.assertTrue(all(
            item["role"] == "new" for item in pack["items"]))
        linked = self.store.day_pack(today_pack["id"])
        self.assertEqual(linked["filename"], "岩土-今日卷-20261213-110651.pdf")
        self.assertEqual(self.store.latest_open_day_pack()["id"], pack["id"])
        self.assertEqual(recover_printed(self.store, self.exports), [])

    def test_practice_lands_on_the_check_day_and_names_the_sheet(self):
        pack = self.store.save_day_pack(
            [{"qid": "C3-12", "role": "new"},
             {"qid": "C3-18", "role": "new"}],
            title="第 5 周任务卷", scope="plan", day="2026-12-13")
        moment = datetime(2026, 12, 19, 20, 30).astimezone()
        outcome = apply_results(
            self.store, pack,
            [{"qid": "C3-12", "result": "wrong", "tags": ["calc"]}],
            now=moment)
        practice = self.store.list_practice_sessions()[0]
        self.assertEqual(practice["day"], "2026-12-19")
        self.assertEqual(practice["note"], "第 5 周任务卷自动归档")
        self.assertEqual(practice["attempted"], 2)
        self.assertEqual(practice["correct"], 1)
        self.assertEqual(practice["abandoned"], 0)
        self.assertEqual(outcome["summary"]["wrongs"], ["C3-12"])

    def test_schema_15_backfills_done_questions_from_closed_sheets(self):
        data_dir = os.path.join(self.tmp, "data")
        # An untouched plan sheet replaced by a newer print: superseded, no
        # per-item results, so its questions must not become "done".
        stale = self.store.save_day_pack(
            [{"qid": "C3-15", "role": "new"}],
            title="第 5 周任务卷", scope="plan", day="2026-12-13")
        pack = self.store.save_day_pack(
            [{"qid": "C3-12", "role": "new"},
             {"qid": "C3-18", "role": "new"},
             {"qid": "C3-19", "role": "new"}],
            title="第 5 周任务卷", scope="plan", day="2026-12-13")
        self.assertTrue(self.store.day_pack(stale["id"])["closed"])
        apply_results(self.store, pack, [
            {"qid": "C3-18", "result": "wrong", "tags": ["calc"]},
            {"qid": "C3-19", "result": "skipped"},
        ])
        conn = sqlite3.connect(self.store.db_path)
        conn.execute("DELETE FROM done_questions")
        conn.execute(
            "UPDATE meta SET value = '14' WHERE key = 'schema_version'")
        conn.commit()
        conn.close()

        reopened = Store(data_dir)
        self.assertEqual(set(reopened.done_questions()), {"C3-12"})
        with sqlite3.connect(self.store.db_path) as check:
            version = check.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()[0]
        self.assertEqual(version, "15")

    def test_sheet_items_classify_review_and_new(self):
        session = {"id": 7, "finished": False,
                   "queue": ["C3-11", "C3-12"],
                   "graded": {"C3-11": "correct"}}
        items, sid = sheet_items(
            "qids", ["C3-11", "C3-12", "C3-15"], [], session=session)
        self.assertEqual(sid, 7)
        self.assertEqual(
            {item["qid"]: item["role"] for item in items},
            {"C3-11": "new", "C3-12": "review", "C3-15": "new"})
        items, sid = sheet_items(
            "plan", ["C3-12", "C3-18"], [], session=session)
        self.assertIsNone(sid)
        self.assertTrue(all(item["role"] == "new" for item in items))
        items, sid = sheet_items("review", ["C9-91"], [], session=None)
        self.assertIsNone(sid)
        items, sid = sheet_items(
            "today", None,
            [{"short": "复", "qids": ["C3-11"]},
             {"short": "新", "qids": ["C3-12"]}],
            failed=["C3-12"], today_session_id=5)
        self.assertEqual(items, [{"qid": "C3-11", "role": "review"}])
        self.assertEqual(sid, 5)


if __name__ == "__main__":
    unittest.main()
