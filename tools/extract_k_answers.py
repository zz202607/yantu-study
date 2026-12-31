"""Extract knowledge-paper answer keys from the 知识真题解析 answer pages.

The knowledge volume (华S26专业知识13~25真题解析) prints answers as
`1.【答案】D` (single) and `41.【答案】AD` (multiple) on its answer pages
(`section == "a"` in the existing page index).  That page index only read the
left edge of each line to find the question number, so the letter was never
captured.  This tool OCRs the full line on every answer page, parses the
letters, and writes `index/k_answer_keys.json`:

    papers: {"2019-A": {"year": 2019, "half": "A", "retake": false,
              "n": 70, "max_score": 100,
              "questions": [{"qid": "K2019-A-1", "seq": 1, "type": "single",
                             "answer": "D", "points": 1}, ...]}}

Rules from docs/objective-scoring.md: each half is 40 single (1 point) +
30 multiple (2 points) = 100 points; two halves make 200, pass line 120;
multiple choice is exact-set (少选/多选/错选 = 0).  2022 has a 补考 paper:
its qids carry an `R` (`K2022R-A-1`), like the case volume.

Raw OCR lines are cached per page in .cache/k_answers/ so a re-parse (or the
future knowledge-refs build) needs no OCR again.

Usage:
    py -3 tools/extract_k_answers.py --limit 3     # smoke test
    py -3 tools/extract_k_answers.py               # all answer pages
"""

import argparse
import json
import os
import re
import sys
import time

import numpy as np
import pymupdf

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from bookpath import book_pdf  # noqa: E402
from extract_qids import _engine, _as_list  # noqa: E402

INDEX = os.path.join(ROOT, "index")
BOOK = "华S26专业知识13~25真题解析_扫描版.pdf"
PAGE_ROWS = os.path.join(INDEX, "华S26专业知识13~25真题解析_扫描版.jsonl")
OUT_PATH = os.path.join(INDEX, "k_answer_keys.json")
CACHE_DIR = os.path.join(ROOT, ".cache", "k_answers")
OCR_DPI = 120

SINGLE_COUNT = 40   # seq 1-40 single choice, 1 point
TOTAL = 70          # per half: 40 single + 30 multiple
MULTI_POINTS = 2

ANS_RE = re.compile(
    r"^\s*(\d{1,2})\s*[.．。、,，]?\s*(?:\d{1,2})?\s*"
    r"[【\[（(]?\s*答\s*案\s*[】\]）)]?\s*(.*)$"
)
LETTER_INIT = re.compile(r"^[A-Ea-e](?:[\s、,，/]*[A-Ea-e])*")

# Hand-read exceptions (checked against the rendered answer pages):
#   2014-P 33 / 38: the book prints 「过时不做」 (outdated, skipped) -> exempt.
#   2018-A 31: a single-choice question printed with answer 「AB」 (the
#     solution itself says the old-version items are wrong) -> exempt.
#   2021-P 23: the book prints 「【答案】无选项」 (flawed question) -> exempt.
#   2024-P 2: the book dropped the answer letter; the solution computes
#     b >= 60e = 60 x 0.8 = 48 m -> option (D) 48m.
#   2018-A 67 -> ABC and 2019-A 34 -> B: OCR dropped those two answer lines;
#     read from the page images (pp. 170 / 204 in the book).
MANUAL_ANSWERS = {
    ("2024-P", 2): "D",
    ("2018-A", 67): "ABC",
    ("2019-A", 34): "B",
}
EXEMPT = {("2014-P", 33), ("2014-P", 38), ("2018-A", 31), ("2021-P", 23)}


def paper_key(year, session, retake):
    return "%d%s-%s" % (int(year), "R" if retake else "", session)


def qid_for(year, session, retake, seq):
    return "K%d%s-%s-%d" % (int(year), "R" if retake else "", session, int(seq))


def load_page_rows():
    """Answer-page rows, with a missing year filled forward from the page before."""
    rows = []
    last = None
    with open(PAGE_ROWS, encoding="utf-8") as fh:
        for line in fh:
            row = json.loads(line)
            if row.get("year") is None and last is not None:
                row["year"], row["session"], row["retake"] = last
            if row.get("year") is not None:
                last = (row["year"], row.get("session"), bool(row.get("retake")))
            if row.get("section") == "a":
                rows.append(row)
    return rows


def _cache_path(page):
    return os.path.join(CACHE_DIR, "page_%03d.json" % int(page))


def ocr_page(doc, engine, page):
    """Return the full set of OCR lines on one answer page (cached)."""
    cache = _cache_path(page)
    if os.path.exists(cache):
        try:
            with open(cache, encoding="utf-8") as fh:
                return json.load(fh).get("lines") or []
        except (OSError, ValueError):
            pass
    pix = doc[int(page) - 1].get_pixmap(dpi=OCR_DPI)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
        pix.height, pix.width, pix.n)
    if pix.n == 4:
        arr = arr[:, :, :3]
    rgb = np.ascontiguousarray(arr[:, :, ::-1])
    pre, op = engine.preprocess_img(rgb)
    lines = []
    try:
        crops, _det = engine.detect_and_crop(pre, op)
        if crops:
            rec = engine.recognize_txt(crops)
            lines = [str(text) for text in _as_list(rec.txts)]
    except Exception:  # noqa: BLE001 - a failed page is retried next run
        lines = []
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = cache + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"page": int(page), "lines": lines}, fh, ensure_ascii=False)
    os.replace(tmp, cache)
    return lines


def parse_answer_line(text):
    """`1.【答案】D` -> (1, 'D'); anything else -> None."""
    match = ANS_RE.match(str(text or ""))
    if not match:
        return None
    seq = int(match.group(1))
    rest = match.group(2) or ""
    head = LETTER_INIT.match(rest.strip())
    if not head:
        return None
    letters = re.sub(r"[^A-E]", "", head.group(0).upper())
    if not letters:
        return None
    return seq, letters


def parse_lines(lines):
    """Split one page's lines into {seq: (letters, explanation_lines)}."""
    found = {}
    current = None
    for text in lines:
        hit = parse_answer_line(text)
        if hit and 1 <= hit[0] <= TOTAL:
            current = hit[0]
            found.setdefault(current, {"letters": "", "explain": []})
            found[current]["letters"] = hit[1]
            continue
        if current is not None:
            found[current]["explain"].append(text)
    return found


def _question_type(seq):
    return "single" if seq <= SINGLE_COUNT else "multiple"


def build(pages=None, verbose=True):
    """OCR + parse `pages` (subset) and merge into the key file."""
    doc = pymupdf.open(book_pdf(BOOK))
    engine = _engine()
    rows = load_page_rows()
    if pages is not None:
        rows = rows[:pages]

    payload = load_keys()
    papers = payload["papers"]
    started = time.time()
    for i, row in enumerate(rows):
        key = paper_key(row["year"], row["session"], row["retake"])
        paper = papers.setdefault(key, {
            "year": int(row["year"]),
            "half": row["session"],
            "retake": bool(row["retake"]),
            "answers": {},
        })
        lines = ocr_page(doc, engine, row["page"])
        found = parse_lines(lines)
        paper["answers"].update({str(seq): item["letters"]
                                 for seq, item in found.items()})
        if verbose and (i + 1) % 10 == 0:
            print("  %3d/%d pages | %.0fs"
                  % (i + 1, len(rows), time.time() - started), flush=True)

    for key, paper in papers.items():
        fill_paper(key, paper)
    payload["built_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    save_keys(payload)
    return payload


def fill_paper(key, paper):
    """Turn the raw {seq: letters} map into the final questions list."""
    answers = paper.get("answers") or {}
    questions = []
    for seq in range(1, TOTAL + 1):
        exempt = (key, seq) in EXEMPT
        letters = "" if exempt else (MANUAL_ANSWERS.get((key, seq))
                                     or answers.get(str(seq)) or "")
        questions.append({
            "seq": seq,
            "type": _question_type(seq),
            "answer": letters,
            "points": 1 if seq <= SINGLE_COUNT else MULTI_POINTS,
            "exempt": exempt,
        })
    paper["questions"] = questions
    paper["n"] = TOTAL
    paper["max_score"] = sum(q["points"] for q in questions if not q["exempt"])
    return paper


def load_keys():
    if os.path.exists(OUT_PATH):
        try:
            with open(OUT_PATH, encoding="utf-8") as fh:
                data = json.load(fh)
            if data.get("version") == 1 and isinstance(data.get("papers"), dict):
                return data
        except (OSError, ValueError):
            pass
    return {"version": 1, "built_at": None, "papers": {}}


def save_keys(payload):
    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT_PATH)


def report(payload):
    """Print per-paper completeness so OCR gaps are visible, never silent."""
    for key in sorted(payload["papers"]):
        paper = payload["papers"][key]
        qs = paper.get("questions") or []
        solved = [q for q in qs if not q.get("exempt")]
        missing = [q["seq"] for q in solved if not q["answer"]]
        odd_single = [q["seq"] for q in qs[:SINGLE_COUNT]
                      if len(q["answer"]) != 1 and q["answer"]]
        odd_multi = [q["seq"] for q in qs[SINGLE_COUNT:]
                     if q["answer"] and len(q["answer"]) < 2]
        exempt = [q["seq"] for q in qs if q.get("exempt")]
        print("%-8s missing=%d %s single!=1: %s multi<2: %s exempt: %s"
              % (key, len(missing), missing[:12], odd_single[:8],
                 odd_multi[:8], exempt))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0,
                        help="only the first N answer pages (smoke test)")
    parser.add_argument("--report", action="store_true",
                        help="only print the per-paper completeness report")
    args = parser.parse_args()
    if args.report:
        report(load_keys())
        return
    payload = build(pages=args.limit or None)
    print("papers:", len(payload["papers"]))
    report(payload)


if __name__ == "__main__":
    main()
