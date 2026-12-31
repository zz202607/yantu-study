"""Knowledge-paper keys and objective scoring (第一天 专业知识)."""

import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import knowledge  # noqa: E402
from app.store import Store  # noqa: E402


def make_paper(year=2025, half="A", retake=False, missing=()):
    """One 70-question paper: 1-40 single (ABCD cycle), 41-70 multiple."""
    edge = "%d%s-%s" % (year, "R" if retake else "", half)
    questions = []
    for seq in range(1, 71):
        if seq <= 40:
            answer = "ABCD"[(seq - 1) % 4]
            qtype, points = "single", 1
        else:
            answer = "AB" if seq % 2 else "CD"
            qtype, points = "multiple", 2
        if seq in missing:
            answer = ""
        questions.append({"seq": seq, "type": qtype, "answer": answer,
                          "points": points})
    row = {"year": year, "half": half, "retake": retake, "n": 70,
           "max_score": 100, "questions": questions}
    return edge, row


def write_key(path, *papers):
    payload = {"version": 1, "built_at": "2026-12-31T00:00:00", "papers": {}}
    for edge, row in papers:
        payload["papers"][edge] = row
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    return path


class KnowledgeKeyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="knowledge-")
        self.key_path = os.path.join(self.tmp, "keys.json")
        write_key(self.key_path, make_paper(2025, "A"), make_paper(2022, "A"),
                  make_paper(2022, "A", retake=True), make_paper(2024, "P"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_papers_are_sorted_and_labelled(self):
        rows = knowledge.papers(self.key_path)
        self.assertEqual([row["key"] for row in rows],
                         ["2025-A", "2024-P", "2022-A", "2022R-A"])
        self.assertEqual(rows[0]["label"], "2025 年上午卷")
        self.assertEqual(rows[-1]["label"], "2022 年补考上午卷")
        self.assertEqual(rows[0]["max_score"], 100)
        self.assertTrue(rows[0]["complete"])

    def test_quiz_paper_hides_answers_and_names_options(self):
        data = knowledge.quiz_paper("2025-A", self.key_path)
        self.assertEqual(data["n"], 70)
        self.assertEqual(data["options"], ["A", "B", "C", "D"])
        self.assertTrue(data["complete"])
        self.assertEqual(data["questions"][0]["qid"], "K2025-A-1")
        self.assertEqual(data["questions"][40]["type"], "multiple")
        self.assertNotIn("answer", data["questions"][0])

    def test_retake_qid(self):
        self.assertEqual(knowledge.qid_for("2022R-A", 1), "K2022R-A-1")
        data = knowledge.quiz_paper("2022R-A", self.key_path)
        self.assertEqual(data["questions"][0]["qid"], "K2022R-A-1")

    def test_score_single_and_multiple_exact(self):
        paper = knowledge.get_paper("2025-A", self.key_path)
        answers = {}
        for row in paper["questions"]:
            answers[row["qid"]] = row["answer"]   # all correct first
        # break 20 multiple answers: partial ("A") or superset
        for row in paper["questions"][50:60]:
            answers[row["qid"]] = "A"
        for row in paper["questions"][60:70]:
            answers[row["qid"]] = "ABC"
        result = knowledge.score_paper("2025-A", answers, self.key_path)
        self.assertEqual(result["single"], {"n": 40, "correct": 40,
                                            "points": 40, "max_points": 40})
        self.assertEqual(result["multiple"], {"n": 30, "correct": 10,
                                              "points": 20, "max_points": 60})
        self.assertEqual(result["score"], 60)
        self.assertEqual(result["correct"], 50)
        self.assertEqual(len(result["wrong"]), 20)
        self.assertEqual(result["wrong"][0]["seq"], 51)
        self.assertTrue(result["passed"])

    def test_blank_paper_scores_zero(self):
        result = knowledge.score_paper("2025-A", {}, self.key_path)
        self.assertEqual(result["score"], 0)
        self.assertEqual(result["answered"], 0)
        self.assertEqual(len(result["wrong"]), 70)
        self.assertFalse(result["passed"])

    def test_incomplete_key_refuses_to_score(self):
        path = os.path.join(self.tmp, "partial.json")
        write_key(path, make_paper(2023, "A", missing=(7,)))
        with self.assertRaises(ValueError) as ctx:
            knowledge.score_paper("2023-A", {}, path)
        self.assertIn("答案键", str(ctx.exception))
        rows = knowledge.papers(path)
        self.assertFalse(rows[0]["complete"])
        self.assertEqual(rows[0]["missing"], 1)

    def test_unknown_paper_raises(self):
        with self.assertRaises(ValueError):
            knowledge.get_paper("2099-A", self.key_path)

    def test_exempt_questions_stay_out_of_the_score(self):
        edge, row = make_paper(2023, "P")
        row["questions"][0]["exempt"] = True
        row["questions"][0]["answer"] = ""
        row["max_score"] = 99
        path = os.path.join(self.tmp, "exempt.json")
        write_key(path, (edge, row))
        result = knowledge.score_paper("2023-P", {}, path)
        self.assertEqual(result["n"], 69)
        self.assertEqual(result["max_score"], 99)
        self.assertEqual(len(result["wrong"]), 69)
        quiz = knowledge.quiz_paper("2023-P", path)
        self.assertTrue(quiz["questions"][0]["exempt"])
        self.assertTrue(quiz["complete"])
        rows = knowledge.papers(path)
        self.assertTrue(rows[0]["complete"])
        self.assertEqual(rows[0]["exempt"], 1)


class KnowledgeRunStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="knowledge-store-")
        self.store = Store(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_add_list_and_delete_a_run(self):
        run = self.store.add_knowledge_run(
            "2025-A", score=61, max_score=100, answered=60, correct=50,
            single_correct=39, single_total=40, multi_correct=11,
            multi_total=30, answers={"K2025-A-1": "A"},
            day="2026-12-31")
        self.assertEqual(run["paper"], "2025-A")
        self.assertEqual(run["score"], 61)
        self.assertEqual(run["answers"], {"K2025-A-1": "A"})
        runs = self.store.list_knowledge_runs()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["multi_correct"], 11)
        self.assertTrue(self.store.delete_knowledge_run(run["id"]))
        self.assertEqual(self.store.list_knowledge_runs(), [])
        self.assertFalse(self.store.delete_knowledge_run(run["id"]))


if __name__ == "__main__":
    unittest.main()
