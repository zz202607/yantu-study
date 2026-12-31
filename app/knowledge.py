"""Knowledge-paper (第一天 · 专业知识) keys and objective scoring.

`index/k_answer_keys.json` is built offline by `tools/extract_k_answers.py`
from the OCR of the 知识真题解析 answer pages.  This module only reads it
and delegates scoring to `app/objective.py`:

    single:   exactly one letter (1 point)
    multiple: exact set match (2 points); 少选 / 多选 / 错选 = 0

Each half has 70 questions (1-40 single, 41-70 multiple) = 100 points; the
two halves of a year make 200 and the pass line is 120, i.e. 60 per half.
Case questions (A/C/M) are subjective and never scored here.
"""

import json
import threading
from pathlib import Path

from app import objective

ROOT = Path(__file__).resolve().parent.parent
INDEX_PATH = ROOT / "index" / "k_answer_keys.json"
PASS_SCORE = 120       # 两半合计 200 分
PASS_PER_HALF = 60     # 每半 100 分的等值线
HALF_NAMES = {"A": "上午卷", "P": "下午卷"}
SINGLE_COUNT = 40
TOTAL = 70

_CACHE = {"path": None, "mtime": None, "data": None}
_LOCK = threading.Lock()


def _mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def load(path=None):
    """Read the answer-key file; a missing file is an empty key, not an error."""
    path = Path(path or INDEX_PATH)
    stamp = _mtime(path)
    with _LOCK:
        if (_CACHE["data"] is not None and _CACHE["mtime"] == stamp
                and _CACHE["path"] == str(path)):
            return _CACHE["data"]
        data = {"version": 1, "built_at": None, "papers": {}}
        if path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(payload, dict) and isinstance(
                        payload.get("papers"), dict):
                    data = payload
            except (OSError, ValueError):
                pass
        data.setdefault("papers", {})
        _CACHE.update(path=str(path), mtime=stamp, data=data)
        return data


def paper_label(paper):
    half = HALF_NAMES.get(paper.get("half"), paper.get("half") or "")
    return "%s 年%s%s" % (paper.get("year"),
                          "补考" if paper.get("retake") else "", half)


def qid_for(paper_key, seq):
    """`2019-A` + 1 -> `K2019-A-1`; `2022R-A` -> `K2022R-A-1`."""
    return "K%s-%d" % (paper_key, int(seq))


def papers(path=None):
    """The 26 knowledge papers, newest first (2022 补考 right after 2022)."""
    data = load(path)
    rows = []
    for key, paper in (data.get("papers") or {}).items():
        questions = paper.get("questions") or []
        missing = sum(1 for q in questions
                      if not q.get("answer") and not q.get("exempt"))
        rows.append({
            "key": key,
            "year": int(paper.get("year") or 0),
            "half": paper.get("half") or "",
            "retake": bool(paper.get("retake")),
            "label": paper_label(paper),
            "n": len(questions),
            "max_score": int(paper.get("max_score") or 0),
            "complete": missing == 0 and len(questions) == TOTAL,
            "missing": missing,
            "exempt": sum(1 for q in questions if q.get("exempt")),
        })
    rows.sort(key=lambda row: (-row["year"], row["retake"], row["half"]))
    return rows


def get_paper(key, path=None):
    """One paper with qids and answer letters; raises when the key is unknown."""
    key = str(key or "").strip().upper()
    paper = (load(path).get("papers") or {}).get(key)
    if not paper:
        raise ValueError("没有这张知识卷：%s" % key)
    questions = []
    for row in paper.get("questions") or []:
        seq = int(row["seq"])
        questions.append({
            "qid": qid_for(key, seq),
            "seq": seq,
            "type": row.get("type") or (
                "single" if seq <= SINGLE_COUNT else "multiple"),
            "points": int(row.get("points")
                          or (1 if seq <= SINGLE_COUNT else 2)),
            "answer": str(row.get("answer") or "").upper(),
            "exempt": bool(row.get("exempt")),
        })
    return {
        "key": key,
        "label": paper_label(paper),
        "year": int(paper.get("year") or 0),
        "half": paper.get("half") or "",
        "retake": bool(paper.get("retake")),
        "n": len(questions),
        "max_score": int(paper.get("max_score") or 0),
        "questions": questions,
    }


def quiz_paper(key, path=None):
    """The quiz payload: qids, types and option letters -- never the answers."""
    paper = get_paper(key, path)
    letters = sorted({ch for row in paper["questions"]
                      for ch in (row["answer"] or "")})
    options = letters or ["A", "B", "C", "D"]
    return {
        "key": paper["key"],
        "label": paper["label"],
        "n": paper["n"],
        "max_score": paper["max_score"],
        "options": options,
        "complete": all(row["answer"] or row["exempt"]
                        for row in paper["questions"]),
        "questions": [
            {"qid": row["qid"], "seq": row["seq"],
             "type": row["type"], "points": row["points"],
             "exempt": row["exempt"]}
            for row in paper["questions"]
        ],
    }


def _bucket():
    return {"n": 0, "correct": 0, "points": 0, "max_points": 0}


def score_paper(key, answers, path=None):
    """Score one knowledge paper; returns totals, by-type and wrong rows.

    Questions marked `exempt` in the key (book says 过时不做 / 无选项 / the
    print-out is flawed) are left out of the key entirely: they count in
    neither the total nor the wrong list, and max_score drops by their points.
    """
    paper = get_paper(key, path)
    solved = [row for row in paper["questions"] if not row["exempt"]]
    missing = [row["seq"] for row in solved if not row["answer"]]
    if missing:
        raise ValueError("这张知识卷的答案键还不完整（缺 %d 题：%s）"
                         % (len(missing), "、".join(str(s) for s in missing[:10])))
    spec = {"paper": paper["key"], "questions": [
        {"qid": row["qid"], "type": row["type"], "answer": row["answer"],
         "points": row["points"]}
        for row in solved
    ]}
    result = objective.score_objective(spec, answers or {})
    single, multiple = _bucket(), _bucket()
    seq_by_qid = {row["qid"]: row["seq"] for row in paper["questions"]}
    wrong = []
    for row in result["questions"]:
        bucket = single if row["type"] == "single" else multiple
        bucket["n"] += 1
        bucket["max_points"] += row["points"]
        if row["correct"]:
            bucket["correct"] += 1
            bucket["points"] += row["points"]
        else:
            wrong.append({
                "qid": row["qid"],
                "seq": seq_by_qid.get(row["qid"]),
                "type": row["type"],
                "gave": row["gave"],
                "expected": row["expected"],
                "points": row["points"],
            })
    return {
        "paper": paper["key"],
        "label": paper["label"],
        "score": result["score"],
        "max_score": result["max_score"],
        "n": result["n"],
        "answered": result["answered"],
        "correct": result["correct"],
        "single": single,
        "multiple": multiple,
        "pass_per_half": PASS_PER_HALF,
        "passed": result["score"] >= PASS_PER_HALF,
        "wrong": wrong,
        "rows": result["questions"],
    }
