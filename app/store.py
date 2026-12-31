"""Wrong-book store: one SQLite file plus an attachment directory.

User data never mixes with the generated index (decision D5).  Everything the
app owns lives under one data root, small enough to zip and restore:

    wrongbook.db                        attempts, tags, photo index
    attachments/orig/<ab>/<sha>.jpg     EXIF-normalised copies (max 3200 px)
    attachments/thumb/<ab>/<sha>.jpg    thumbnails (640 px)
    backups/wrongbook-*.zip             one-click backups

A question appears at most once (UNIQUE qid); marking it wrong again bumps
`times` and refreshes `last_at` instead of cloning a row.  Legacy photo import
skips qids that are already known, which keeps re-imports idempotent.
"""

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageOps

TAGS = {
    "concept": "不会",
    "calc": "算错",
    "standard": "规范错",
    "misread": "审题错",
}
TAG_KEYS = tuple(TAGS)
STATUSES = ("active", "mastered")
SOURCES = ("batch", "single", "import", "paper", "ext", "quiz")
# Results a WeChat daily-homework group can be marked with.  An empty value
# means "not done yet"; every other value is a finished attempt.
EXT_RESULTS = ("fast", "slow", "wrong", "skip")

# Case questions (C/A/M) are subjective and scored on the written process.
# These statuses are chosen by the user, never inferred from an option letter.
# Knowledge questions (Z/K) remain objective and use plain correct/wrong.
PROCESS_LABELS = {
    "process_right_result_right": "过程对 · 结果对",
    "process_right_result_wrong": "过程对 · 结果错",
    "process_wrong": "过程错",
    "no_idea": "没思路",
}
PROCESS_RESULT = {
    "process_right_result_right": "correct",
    "process_right_result_wrong": "wrong",
    "process_wrong": "wrong",
    "no_idea": "wrong",
}
PROCESS_STATUSES = tuple(PROCESS_RESULT)

PRACTICE_SOURCES = {
    "real_exam": "真题",
    "exercise": "习题",
    "mock": "模拟",
    "drill": "限时拆解",
    "paper": "今日卷",
    "other": "其他",
}
PLAN_CATEGORIES = tuple("C%d" % i for i in range(1, 11)) + ("mixed", "knowledge")
PLAN_STATUSES = ("todo", "doing", "done")

# M3 scheduling.  A wrong answer comes back in a day (three when it was a
# relapse after a long gap); correct answers climb a short ladder.  Mastery
# needs two correct reviews at least seven days apart, so a single lucky pass
# can never retire a question.
REVIEW_DAY_LIMIT = 20
NEW_ERROR_WINDOW_DAYS = 3
STUCK_TIMES = 3
STUCK_IN_QUEUE = 3
CORRECT_LADDER = (7, 15, 30)

# A phone photo of a question/process page is legible well below camera
# resolution.  2400 px q85 is the storage/legibility compromise; thumbnails
# are only for list rows.
PHOTO_MAX_SIDE = 2400
PHOTO_JPEG_QUALITY = 85
THUMB_MAX_SIDE = 480
THUMB_JPEG_QUALITY = 78
NOTE_MAX = 2000
SHA_RE = re.compile(r"^[0-9a-f]{64}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL UNIQUE,
    orig TEXT NOT NULL,
    thumb TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    taken_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    qid TEXT NOT NULL UNIQUE,
    family TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'single',
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    times INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_at TEXT NOT NULL,
    photo_id INTEGER REFERENCES photos(id) ON DELETE SET NULL,
    interval_days INTEGER NOT NULL DEFAULT 1,
    next_at TEXT,
    streak INTEGER NOT NULL DEFAULT 0,
    reviews INTEGER NOT NULL DEFAULT 0,
    last_review_at TEXT,
    last_result TEXT,
    process_photo_id INTEGER REFERENCES photos(id) ON DELETE SET NULL,
    last_process_status TEXT
);
CREATE INDEX IF NOT EXISTS idx_attempts_last ON attempts(last_at DESC);
CREATE INDEX IF NOT EXISTS idx_attempts_family ON attempts(family);
CREATE TABLE IF NOT EXISTS attempt_tags (
    attempt_id INTEGER NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY (attempt_id, tag)
);
CREATE TABLE IF NOT EXISTS review_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    queue TEXT NOT NULL,
    cursor INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_day ON review_sessions(day, id DESC);
CREATE TABLE IF NOT EXISTS practice_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'exercise',
    category TEXT NOT NULL DEFAULT 'mixed',
    attempted INTEGER NOT NULL,
    correct INTEGER NOT NULL,
    abandoned INTEGER NOT NULL DEFAULT 0,
    overtime INTEGER NOT NULL DEFAULT 0,
    minutes INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    baseline_half TEXT,
    drill_session_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_practice_day ON practice_sessions(day, id DESC);
CREATE TABLE IF NOT EXISTS drill_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    mode TEXT NOT NULL,
    source TEXT NOT NULL,
    source_key TEXT,
    minutes_per_question INTEGER NOT NULL DEFAULT 8,
    queue TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    ledger_session_id INTEGER,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_drill_day ON drill_sessions(day DESC, id DESC);
CREATE TABLE IF NOT EXISTS drill_items (
    session_id INTEGER NOT NULL REFERENCES drill_sessions(id) ON DELETE CASCADE,
    qid TEXT NOT NULL,
    seq INTEGER NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    prototype TEXT,
    result TEXT,
    first_step TEXT NOT NULL DEFAULT '',
    seconds REAL,
    guess_prototype TEXT,
    guess_standard TEXT,
    correct_prototype TEXT,
    correct_standard TEXT,
    prototype_ok INTEGER,
    standard_ok INTEGER,
    identify_ok INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, qid)
);
CREATE TABLE IF NOT EXISTS plan_progress (
    key TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'todo',
    accuracy REAL,
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS baseline_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    year INTEGER NOT NULL,
    half TEXT NOT NULL,
    day TEXT NOT NULL,
    minutes INTEGER NOT NULL DEFAULT 180,
    answered INTEGER NOT NULL,
    correct INTEGER NOT NULL,
    skipped INTEGER NOT NULL DEFAULT 0,
    overtime INTEGER NOT NULL DEFAULT 0,
    items_done INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    photo_id INTEGER REFERENCES photos(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (year, half)
);
CREATE TABLE IF NOT EXISTS baseline_items (
    run_id INTEGER NOT NULL REFERENCES baseline_runs(id) ON DELETE CASCADE,
    qid TEXT NOT NULL,
    seq INTEGER NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL,
    overtime INTEGER NOT NULL DEFAULT 0,
    process_status TEXT,
    PRIMARY KEY (run_id, qid)
);
-- Why a baseline question was left blank: "no_time" (knew it, ran out of
-- clock) or "no_idea" (did not know it).  Kept separate from baseline_items
-- so re-saving a half never wipes the triage.
CREATE TABLE IF NOT EXISTS baseline_triage (
    year INTEGER NOT NULL,
    half TEXT NOT NULL,
    qid TEXT NOT NULL,
    triage TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (year, half, qid)
);
CREATE TABLE IF NOT EXISTS reading_progress (
    standard_code TEXT NOT NULL,
    stop_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'done',
    seconds INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    first_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (standard_code, stop_id)
);
CREATE TABLE IF NOT EXISTS reading_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    standard_code TEXT NOT NULL,
    stop_id TEXT NOT NULL,
    at TEXT NOT NULL,
    seconds INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL
);
-- One printed sheet.  Items start as [{qid, role}] and gain a result + tags
-- when the user checks the sheet; the print knows which qids were review and
-- which were new, so the user never types totals.  `scope` is the print scope
-- (today / plan / review / qids / filter / recent) and `filename` the export
-- PDF, so an older print can be selected and checked later.
CREATE TABLE IF NOT EXISTS day_packs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    created_at TEXT NOT NULL,
    closed_at TEXT,
    session_id INTEGER,
    title TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'today',
    filename TEXT NOT NULL DEFAULT '',
    items TEXT NOT NULL,
    photo_id INTEGER REFERENCES photos(id) ON DELETE SET NULL,
    summary TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_day_packs_day ON day_packs(day DESC, id DESC);
-- New questions answered on a checked sheet.  A wrong answer enters
-- `attempts` (the wrong book) and is scheduled; a right answer used to leave
-- no trace at all, so the prototype drill kept handing out the same first
-- questions.  This remembers the right ones so the new-question pool never
-- repeats them.  `times` counts how often the same qid was checked as done.
CREATE TABLE IF NOT EXISTS done_questions (
    qid TEXT PRIMARY KEY,
    first_at TEXT NOT NULL,
    last_at TEXT NOT NULL,
    times INTEGER NOT NULL DEFAULT 1
);
-- External questions: the WeChat daily homework pairs (question page + answer
-- page).  Images live under data/ext/<qid>/; this table only indexes them.
CREATE TABLE IF NOT EXISTS ext_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    qid TEXT NOT NULL UNIQUE,
    day TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'case',
    source TEXT NOT NULL DEFAULT 'wechat',
    question_images TEXT NOT NULL,
    answer_images TEXT NOT NULL,
    question_text TEXT NOT NULL DEFAULT '',
    answer_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    printed_at TEXT,
    result TEXT NOT NULL DEFAULT '',
    done_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ext_day ON ext_questions(day DESC, id DESC);
CREATE TABLE IF NOT EXISTS review_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES review_sessions(id) ON DELETE CASCADE,
    attempt_id INTEGER NOT NULL,
    qid TEXT NOT NULL,
    at TEXT NOT NULL,
    result TEXT NOT NULL,
    interval_before INTEGER,
    interval_after INTEGER,
    streak_before INTEGER,
    streak_after INTEGER,
    status_before TEXT,
    status_after TEXT,
    times_before INTEGER,
    times_after INTEGER,
    next_before TEXT,
    next_after TEXT,
    last_at_before TEXT,
    last_at_after TEXT,
    last_review_before TEXT,
    last_review_after TEXT,
    last_result_before TEXT,
    last_result_after TEXT,
    tags_before TEXT,
    tags_after TEXT,
    process_status_before TEXT,
    process_status_after TEXT,
    process_photo_before INTEGER,
    process_photo_after INTEGER,
    UNIQUE (session_id, qid)
);
-- AI Q&A: one thread per question.  Only excerpts the user chose to send are
-- stored, never the API key (that lives in data/llm.json, outside backups).
CREATE TABLE IF NOT EXISTS qa_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    qid TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qa_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL REFERENCES qa_threads(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    sources TEXT NOT NULL DEFAULT '',
    cache_key TEXT NOT NULL DEFAULT '',
    cached INTEGER NOT NULL DEFAULT 0,
    model TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qa_messages_thread ON qa_messages(thread_id, id);
CREATE INDEX IF NOT EXISTS idx_qa_messages_cache ON qa_messages(cache_key);
CREATE INDEX IF NOT EXISTS idx_qa_messages_day ON qa_messages(created_at);
-- Full-paper mock: 25 questions on a 180-minute clock.  The per-question
-- mark (A/B/C) and seconds are the whole point -- the review compares the
-- 7.2-minute budget with the actual clock and shows which "偏" question
-- should have been cut before it ate three normal questions' time.
CREATE TABLE IF NOT EXISTS mock_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    year INTEGER NOT NULL,
    half TEXT NOT NULL,
    day TEXT NOT NULL,
    minutes INTEGER NOT NULL DEFAULT 180,
    status TEXT NOT NULL DEFAULT 'running',
    note TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mock_day ON mock_runs(day DESC, id DESC);
CREATE TABLE IF NOT EXISTS mock_items (
    run_id INTEGER NOT NULL REFERENCES mock_runs(id) ON DELETE CASCADE,
    qid TEXT NOT NULL,
    seq INTEGER NOT NULL,
    mark TEXT,
    result TEXT,
    seconds REAL,
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, qid)
);
-- Day-1 knowledge papers (专业知识): objective scoring against the OCR key.
-- One row per submitted paper; the answers map is kept so a result can be
-- re-opened without re-typing, and the counts make the history list cheap.
CREATE TABLE IF NOT EXISTS knowledge_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper TEXT NOT NULL,
    day TEXT NOT NULL,
    created_at TEXT NOT NULL,
    score INTEGER NOT NULL DEFAULT 0,
    max_score INTEGER NOT NULL DEFAULT 100,
    answered INTEGER NOT NULL DEFAULT 0,
    correct INTEGER NOT NULL DEFAULT 0,
    single_correct INTEGER NOT NULL DEFAULT 0,
    single_total INTEGER NOT NULL DEFAULT 40,
    multi_correct INTEGER NOT NULL DEFAULT 0,
    multi_total INTEGER NOT NULL DEFAULT 30,
    answers TEXT NOT NULL DEFAULT '{}',
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_knowledge_day ON knowledge_runs(day DESC, id DESC);
INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '4');
"""


def now_iso(moment=None):
    return (moment or datetime.now().astimezone()).isoformat(timespec="seconds")


def _parse_iso(value):
    """Best-effort parse; malformed stamps never break a scheduling decision."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _add_days(value, days):
    parsed = _parse_iso(value) or datetime.now().astimezone()
    return (parsed + timedelta(days=days)).isoformat(timespec="seconds")


def _chapter_key(qid):
    """Group key for chapter interleaving: C3, Z10, A2015-P, M12."""
    parts = (qid or "").split("-")
    if len(parts) >= 2 and parts[0][0] in "AK":
        return parts[0] + "-" + parts[1]
    return parts[0]


def _next_correct_interval(current):
    for step in CORRECT_LADDER:
        if current < step:
            return step
    return CORRECT_LADDER[-1]


def _next_wrong_interval(current):
    # A first failure is retried tomorrow; a relapse after a long interval
    # gets a little more room so it is not a nightly grind.
    return 1 if (current or 0) <= 3 else 3


def _local_day(moment=None):
    return (moment or datetime.now().astimezone()).strftime("%Y-%m-%d")


def _clean_note(note):
    text = (note or "").strip()
    if len(text) > NOTE_MAX:
        raise ValueError("备注太长（上限 %d 字）" % NOTE_MAX)
    return text


def _normalize_tags(tags):
    if tags is None:
        return None
    if not isinstance(tags, (list, tuple, set)):
        raise ValueError("标签格式不对")
    seen = []
    for tag in tags:
        key = str(tag).strip().lower()
        if key not in TAGS:
            raise ValueError("未知错因标签：%s" % tag)
        if key not in seen:
            seen.append(key)
    return seen


def _exif_taken_at(img):
    try:
        raw = img.getexif().get(36867)  # DateTimeOriginal
        if not raw:
            return None
        return now_iso(datetime.strptime(raw, "%Y:%m:%d %H:%M:%S").astimezone())
    except Exception:  # noqa: BLE001 - a bad EXIF stamp must not block a photo
        return None


def _backfill_done_questions(conn):
    """Seed done_questions from sheets that were already checked (schema 15).

    Superseded packs carry no per-item result, so they contribute nothing here.
    Idempotent: INSERT OR IGNORE keeps an existing row.
    """
    done = {}
    for row in conn.execute(
        "SELECT items, closed_at FROM day_packs WHERE closed_at IS NOT NULL"
    ):
        try:
            items = json.loads(row["items"] or "[]")
        except (TypeError, ValueError):
            continue
        if not isinstance(items, list):
            continue
        stamp = row["closed_at"] or ""
        for item in items:
            if not isinstance(item, dict) or item.get("role") != "new":
                continue
            if item.get("result") not in ("correct", "overtime"):
                continue
            qid = str(item.get("qid") or "").strip().upper()
            if not qid:
                continue
            seen = done.get(qid)
            if seen is None:
                done[qid] = [stamp, stamp, 1]
            else:
                seen[0] = min(seen[0], stamp)
                seen[1] = max(seen[1], stamp)
                seen[2] += 1
    for qid, (first, last, times) in done.items():
        conn.execute(
            "INSERT OR IGNORE INTO done_questions"
            " (qid, first_at, last_at, times) VALUES (?, ?, ?, ?)",
            (qid, first, last, times),
        )


class Store:
    def __init__(self, data_dir):
        self.root = Path(data_dir)
        self.db_path = self.root / "wrongbook.db"
        self.orig_dir = self.root / "attachments" / "orig"
        self.thumb_dir = self.root / "attachments" / "thumb"
        self.ext_dir = self.root / "ext"
        self.backup_dir = self.root / "backups"
        self._lock = threading.RLock()
        self._init()

    # -- plumbing ---------------------------------------------------------

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init(self):
        self.root.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            self._migrate(conn)
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _migrate(conn):
        """Bring older databases up to the schedule + case-process columns."""
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(attempts)")}
        additions = {
            "interval_days": "INTEGER NOT NULL DEFAULT 1",
            "next_at": "TEXT",
            "streak": "INTEGER NOT NULL DEFAULT 0",
            "reviews": "INTEGER NOT NULL DEFAULT 0",
            "last_review_at": "TEXT",
            "last_result": "TEXT",
            "process_photo_id": "INTEGER REFERENCES photos(id) ON DELETE SET NULL",
            "last_process_status": "TEXT",
        }
        added_next = False
        for name, decl in additions.items():
            if name not in columns:
                conn.execute("ALTER TABLE attempts ADD COLUMN %s %s" % (name, decl))
                added_next = added_next or name == "next_at"
        if added_next:
            # M2 rows carry no schedule: treat the record time as the due date,
            # so yesterday's errors are waiting today.
            conn.execute("UPDATE attempts SET next_at = last_at WHERE next_at IS NULL")
        log_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(review_log)")
        }
        log_additions = {
            "process_status_before": "TEXT",
            "process_status_after": "TEXT",
            "process_photo_before": "INTEGER",
            "process_photo_after": "INTEGER",
        }
        for name, decl in log_additions.items():
            if name not in log_columns:
                conn.execute(
                    "ALTER TABLE review_log ADD COLUMN %s %s" % (name, decl)
                )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_attempts_next ON attempts(next_at)"
        )
        practice_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(practice_sessions)")
        }
        if "baseline_half" not in practice_columns:
            conn.execute(
                "ALTER TABLE practice_sessions ADD COLUMN baseline_half TEXT"
            )
        if "drill_session_id" not in practice_columns:
            conn.execute(
                "ALTER TABLE practice_sessions ADD COLUMN drill_session_id INTEGER"
            )
        # One baseline half owns at most one ledger row, so editing a score
        # updates the same week entry instead of inflating the plan.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_practice_baseline"
            " ON practice_sessions(baseline_half)"
            " WHERE baseline_half IS NOT NULL"
        )
        # A finished drill writes at most one ledger row, even if finish is
        # clicked twice or retried after a dropped response.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_practice_drill"
            " ON practice_sessions(drill_session_id)"
            " WHERE drill_session_id IS NOT NULL"
        )
        # A full paper now has more than one year.  The ledger key used to be
        # just "A"/"P"; qualify the existing 2025 baseline rows so a 2024
        # retest cannot overwrite them.  Idempotent: the second run finds no
        # bare A/P values.
        conn.execute(
            "UPDATE practice_sessions SET baseline_half = '2025-' || baseline_half"
            " WHERE baseline_half IN ('A', 'P')"
        )
        ext_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(ext_questions)")
        }
        if "result" not in ext_columns:
            conn.execute(
                "ALTER TABLE ext_questions"
                " ADD COLUMN result TEXT NOT NULL DEFAULT ''"
            )
        if "done_at" not in ext_columns:
            conn.execute("ALTER TABLE ext_questions ADD COLUMN done_at TEXT")
        pack_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(day_packs)")
        }
        if "scope" not in pack_columns:
            conn.execute(
                "ALTER TABLE day_packs"
                " ADD COLUMN scope TEXT NOT NULL DEFAULT 'today'"
            )
        if "filename" not in pack_columns:
            conn.execute(
                "ALTER TABLE day_packs"
                " ADD COLUMN filename TEXT NOT NULL DEFAULT ''"
            )
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        try:
            version = int(row["value"]) if row else 0
        except (TypeError, ValueError):
            version = 0
        if version < 15:
            # Correct new questions left no trace before schema 15, so the
            # drill kept offering the same ones.  Seed the memory from the
            # sheets that were already checked; runs once per database.
            _backfill_done_questions(conn)
        conn.execute(
            "UPDATE meta SET value = '16' WHERE key = 'schema_version'"
        )

    # -- photos -----------------------------------------------------------

    def photo(self, sha):
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM photos WHERE sha256 = ?", (sha,)).fetchone()
        finally:
            conn.close()
        return self._photo_dict(row) if row else None

    def _photo_dict(self, row):
        return {
            "id": row["id"],
            "sha256": row["sha256"],
            "thumb": "/api/photos/%s?size=thumb" % row["sha256"],
            "orig": "/api/photos/%s?size=orig" % row["sha256"],
            "width": row["width"],
            "height": row["height"],
            "taken_at": row["taken_at"],
            "created_at": row["created_at"],
        }

    def photo_file(self, sha, size="orig"):
        if not SHA_RE.match(sha or ""):
            return None
        row = self.photo(sha)
        if not row:
            return None
        rel = self._photo_rel(sha, size)
        path = self.root / rel
        return path if path.exists() else None

    def _photo_rel(self, sha, size="orig"):
        folder = "thumb" if size == "thumb" else "orig"
        return "attachments/%s/%s/%s.jpg" % (folder, sha[:2], sha)

    def save_photo(self, data, taken_at=None):
        """Normalise, thumbnail and store one image; identical bytes reuse a row."""
        if not data:
            raise ValueError("空文件")
        sha = hashlib.sha256(data).hexdigest()
        existing = self.photo(sha)
        if existing:
            return existing

        try:
            img = Image.open(io.BytesIO(data))
        except Exception as exc:  # noqa: BLE001 - whatever the phone sends
            raise ValueError("无法读取图片：%s" % exc)

        # The camera's own stamp outranks the file mtime; both outrank "now".
        stamped = _exif_taken_at(img) or taken_at
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        if max(img.size) > PHOTO_MAX_SIDE:
            img = img.copy()
            img.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE), Image.LANCZOS)

        orig_path = self.root / self._photo_rel(sha, "orig")
        thumb_path = self.root / self._photo_rel(sha, "thumb")
        for path in (orig_path, thumb_path):
            path.parent.mkdir(parents=True, exist_ok=True)

        self._write_jpeg(img, orig_path, quality=PHOTO_JPEG_QUALITY)
        thumb = img.copy()
        thumb.thumbnail((THUMB_MAX_SIDE, THUMB_MAX_SIDE), Image.LANCZOS)
        self._write_jpeg(thumb, thumb_path, quality=THUMB_JPEG_QUALITY)

        moment = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO photos"
                    " (sha256, orig, thumb, width, height, taken_at, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        sha,
                        self._photo_rel(sha, "orig"),
                        self._photo_rel(sha, "thumb"),
                        img.width,
                        img.height,
                        stamped or moment,
                        moment,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return self.photo(sha)

    @staticmethod
    def _write_jpeg(img, path, quality):
        tmp = path.with_suffix(".tmp")
        img.save(tmp, "JPEG", quality=quality, optimize=True)
        os.replace(tmp, path)

    def save_photo_file(self, path, taken_at=None):
        data = Path(path).read_bytes()
        if not taken_at:
            try:
                taken_at = now_iso(datetime.fromtimestamp(Path(path).stat().st_mtime).astimezone())
            except OSError:
                taken_at = None
        return self.save_photo(data, taken_at=taken_at)

    _PHOTO_REFS = (
        "SELECT photo_id FROM attempts WHERE photo_id IS NOT NULL"
        " UNION SELECT process_photo_id FROM attempts"
        "       WHERE process_photo_id IS NOT NULL"
        " UNION SELECT process_photo_before FROM review_log"
        "       WHERE process_photo_before IS NOT NULL"
        " UNION SELECT process_photo_after FROM review_log"
        "       WHERE process_photo_after IS NOT NULL"
        " UNION SELECT photo_id FROM baseline_runs WHERE photo_id IS NOT NULL"
    )

    @staticmethod
    def _dir_bytes(path):
        total = 0
        root = Path(path)
        if not root.exists():
            return 0
        for item in root.rglob("*"):
            if item.is_file():
                try:
                    total += item.stat().st_size
                except OSError:
                    pass
        return total

    def storage_stats(self):
        """Disk usage for the one data root, including the DB and backups."""
        conn = self._connect()
        try:
            photo_count = conn.execute("SELECT COUNT(*) AS n FROM photos").fetchone()["n"]
            orphan = conn.execute(
                "SELECT COUNT(*) AS n FROM photos WHERE id NOT IN (%s)"
                % self._PHOTO_REFS
            ).fetchone()["n"]
        finally:
            conn.close()
        attachments = self.root / "attachments"
        backups = self.root / "backups"
        exports = self.root / "exports"
        db_bytes = 0
        for name in ("wrongbook.db", "wrongbook.db-wal", "wrongbook.db-shm"):
            path = self.root / name
            if path.exists():
                try:
                    db_bytes += path.stat().st_size
                except OSError:
                    pass
        attachments_bytes = self._dir_bytes(attachments)
        backups_bytes = self._dir_bytes(backups)
        exports_bytes = self._dir_bytes(exports)
        return {
            "photos": photo_count,
            "orphan_photos": orphan,
            "attachments_bytes": attachments_bytes,
            "backups_bytes": backups_bytes,
            "exports_bytes": exports_bytes,
            "database_bytes": db_bytes,
            "total_bytes": (attachments_bytes + backups_bytes + exports_bytes
                            + db_bytes),
        }

    def prune_process_photos(self, keep=2):
        """Keep only the latest N process photos per attempt; backup first.

        Marking photos (`attempts.photo_id`) are never removed.  Old process
        references in review_log are cleared, then orphan files are deleted.
        This is destructive by design; the caller must confirm.
        """
        try:
            keep = int(keep)
        except (TypeError, ValueError):
            raise ValueError("保留张数必须是整数")
        if not 0 <= keep <= 5:
            raise ValueError("每题保留张数应在 0–5 之间")
        before = self.storage_stats()
        backup_path = self.backup() if before["photos"] else None
        removed = 0
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    attempts = conn.execute(
                        "SELECT id, process_photo_id FROM attempts"
                    ).fetchall()
                    for attempt in attempts:
                        logs = conn.execute(
                            "SELECT id, process_photo_before, process_photo_after"
                            " FROM review_log WHERE attempt_id = ? ORDER BY id DESC",
                            (attempt["id"],),
                        ).fetchall()
                        keep_ids = []
                        for log in logs:
                            if log["process_photo_after"] and log["process_photo_after"] not in keep_ids:
                                keep_ids.append(log["process_photo_after"])
                        if attempt["process_photo_id"] and attempt["process_photo_id"] not in keep_ids:
                            keep_ids.insert(0, attempt["process_photo_id"])
                        kept = set(keep_ids[:keep])
                        all_ids = set()
                        for log in logs:
                            for key in ("process_photo_before", "process_photo_after"):
                                if log[key]:
                                    all_ids.add(log[key])
                        if attempt["process_photo_id"]:
                            all_ids.add(attempt["process_photo_id"])
                        drop = all_ids - kept
                        if drop:
                            marks = ",".join("?" for _ in drop)
                            conn.execute(
                                "UPDATE review_log SET"
                                " process_photo_before = CASE"
                                "   WHEN process_photo_before IN (%s) THEN NULL"
                                "   ELSE process_photo_before END,"
                                " process_photo_after = CASE"
                                "   WHEN process_photo_after IN (%s) THEN NULL"
                                "   ELSE process_photo_after END"
                                " WHERE attempt_id = ?" % (marks, marks),
                                tuple(drop) + tuple(drop) + (attempt["id"],),
                            )
                        conn.execute(
                            "UPDATE attempts SET process_photo_id = ? WHERE id = ?",
                            (keep_ids[0] if keep_ids and keep > 0 else None,
                             attempt["id"]),
                        )
            finally:
                conn.close()
        removed = self.prune_orphan_photos()
        after = self.storage_stats()
        return {
            "removed_photos": removed,
            "keep_per_attempt": keep,
            "backup": str(backup_path) if backup_path else None,
            "freed_bytes": max(0, before["attachments_bytes"] - after["attachments_bytes"]),
            "before": before,
            "after": after,
        }

    def prune_orphan_photos(self):
        """Drop preview-only photos that never landed in an attempt or review."""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM photos WHERE id NOT IN (%s)" % self._PHOTO_REFS
                ).fetchall()
                if not rows:
                    return 0
                conn.execute(
                    "DELETE FROM photos WHERE id NOT IN (%s)" % self._PHOTO_REFS
                )
                conn.commit()
            finally:
                conn.close()
        for row in rows:
            for rel in (row["orig"], row["thumb"]):
                try:
                    (self.root / rel).unlink()
                except OSError:
                    pass
        return len(rows)

    # -- attempts ---------------------------------------------------------

    def add_attempts(self, rows, skip_existing=False):
        """Insert or refresh attempts.  Tags replace, notes only when provided."""
        created, updated, skipped, errors = [], [], [], []
        moment = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:  # one transaction for the whole batch
                    for row in rows:
                        qid = (row.get("qid") or "").strip().upper()
                        if not qid:
                            errors.append({"qid": qid, "detail": "空题号"})
                            continue
                        try:
                            tags = _normalize_tags(row.get("tags"))
                        except ValueError as exc:
                            errors.append({"qid": qid, "detail": str(exc)})
                            continue
                        source = row.get("source") or "single"
                        if source not in SOURCES:
                            errors.append({"qid": qid, "detail": "未知来源 %s" % source})
                            continue
                        try:
                            note = row.get("note")
                            note = None if note is None else _clean_note(note)
                        except ValueError as exc:
                            errors.append({"qid": qid, "detail": str(exc)})
                            continue
                        photo_id = None
                        sha = row.get("photo_sha")
                        if sha:
                            found = conn.execute(
                                "SELECT id FROM photos WHERE sha256 = ?", (sha,)
                            ).fetchone()
                            if found:
                                photo_id = found["id"]
                            else:
                                errors.append({"qid": qid, "detail": "照片不存在：%s" % sha})
                                continue
                        at = row.get("at") or moment

                        existing = conn.execute(
                            "SELECT * FROM attempts WHERE qid = ?", (qid,)
                        ).fetchone()
                        if existing:
                            if skip_existing:
                                skipped.append(qid)
                                continue
                            # Marking a question wrong again is another failure:
                            # it resets the streak, re-activates a mastered row
                            # and re-enters the schedule at the short interval.
                            interval = _next_wrong_interval(
                                existing["interval_days"] or 1
                            )
                            conn.execute(
                                "UPDATE attempts SET times = times + 1, last_at = ?,"
                                " source = ?, note = CASE WHEN ? IS NULL THEN note ELSE ? END,"
                                " photo_id = COALESCE(?, photo_id),"
                                " status = 'active', interval_days = ?, next_at = ?,"
                                " streak = 0, last_result = 'wrong'"
                                " WHERE id = ?",
                                (
                                    at,
                                    source,
                                    note,
                                    note,
                                    photo_id,
                                    interval,
                                    _add_days(at, interval),
                                    existing["id"],
                                ),
                            )
                            if tags is not None:
                                self._set_tags(conn, existing["id"], tags)
                            updated.append(qid)
                        else:
                            cur = conn.execute(
                                "INSERT INTO attempts"
                                " (qid, family, source, note, status, times,"
                                "  created_at, last_at, photo_id, interval_days,"
                                "  next_at, streak, reviews, last_result)"
                                " VALUES (?, ?, ?, ?, 'active', 1, ?, ?, ?, 1, ?, 0, 0, 'wrong')",
                                (
                                    qid,
                                    qid[0],
                                    source,
                                    note or "",
                                    at,
                                    at,
                                    photo_id,
                                    _add_days(at, 1),
                                ),
                            )
                            if tags:
                                self._set_tags(conn, cur.lastrowid, tags)
                            created.append(qid)
                ids = []
                for qid in created + updated:
                    row = conn.execute(
                        "SELECT id FROM attempts WHERE qid = ?", (qid,)
                    ).fetchone()
                    if row:
                        ids.append(row["id"])
                items = self._items(conn, ids)
            finally:
                conn.close()
        by_qid = {item["qid"]: item for item in items}
        return {
            "created": [by_qid.get(q) for q in created if by_qid.get(q)],
            "updated": [by_qid.get(q) for q in updated if by_qid.get(q)],
            "skipped": skipped,
            "errors": errors,
        }

    def _set_tags(self, conn, attempt_id, tags):
        conn.execute("DELETE FROM attempt_tags WHERE attempt_id = ?", (attempt_id,))
        conn.executemany(
            "INSERT OR IGNORE INTO attempt_tags(attempt_id, tag) VALUES (?, ?)",
            [(attempt_id, tag) for tag in tags],
        )

    def _items(self, conn, ids):
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(
            "SELECT * FROM attempts WHERE id IN (%s)" % marks, ids
        ).fetchall()
        order = {attempt_id: i for i, attempt_id in enumerate(ids)}
        tags = {}
        photos = {}
        for row in conn.execute(
            "SELECT attempt_id, tag FROM attempt_tags WHERE attempt_id IN (%s)" % marks,
            ids,
        ):
            tags.setdefault(row["attempt_id"], []).append(row["tag"])
        photo_ids = [r["photo_id"] for r in rows if r["photo_id"]]
        photo_ids += [r["process_photo_id"] for r in rows if r["process_photo_id"]]
        photo_ids = list(dict.fromkeys(photo_ids))
        if photo_ids:
            pmarks = ",".join("?" for _ in photo_ids)
            for row in conn.execute(
                "SELECT * FROM photos WHERE id IN (%s)" % pmarks, photo_ids
            ):
                photos[row["id"]] = self._photo_dict(row)
        items = []
        for row in rows:
            items.append(
                {
                    "id": row["id"],
                    "qid": row["qid"],
                    "family": row["family"],
                    "source": row["source"],
                    "note": row["note"],
                    "status": row["status"],
                    "times": row["times"],
                    "created_at": row["created_at"],
                    "last_at": row["last_at"],
                    "interval_days": row["interval_days"],
                    "next_at": row["next_at"] or row["last_at"],
                    "streak": row["streak"],
                    "reviews": row["reviews"],
                    "last_review_at": row["last_review_at"],
                    "last_result": row["last_result"],
                    "stuck": row["times"] >= STUCK_TIMES and row["status"] != "mastered",
                    "tags": sorted(tags.get(row["id"], []), key=TAG_KEYS.index),
                    "photo": photos.get(row["photo_id"]),
                    "process_status": row["last_process_status"],
                    "process_photo": photos.get(row["process_photo_id"]),
                }
            )
        return sorted(items, key=lambda item: order.get(item["id"], 0))

    def _where(self, family=None, tag=None, chapter=None, status=None,
               days=None, qid=None):
        clauses, args = [], []
        if family:
            clauses.append("a.family = ?")
            args.append(family.upper())
        if tag:
            clauses.append(
                "EXISTS (SELECT 1 FROM attempt_tags t"
                " WHERE t.attempt_id = a.id AND t.tag = ?)"
            )
            args.append(tag)
        if status:
            clauses.append("a.status = ?")
            args.append(status)
        if qid:
            clauses.append("a.qid = ?")
            args.append(qid.upper())
        if chapter and re.match(r"^[CZ]\d{1,2}$", chapter.upper()):
            clauses.append("a.qid GLOB ?")
            args.append(chapter.upper() + "-*")
        if days:
            cutoff = now_iso(
                datetime.now().astimezone() - timedelta(days=int(days))
            )
            clauses.append("a.last_at >= ?")
            args.append(cutoff)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, args

    def list_attempts(self, family=None, tag=None, chapter=None, status=None,
                      days=None, qid=None, limit=50, offset=0):
        if tag:
            tag = str(tag).strip().lower()
            if tag not in TAGS:
                raise ValueError("未知错因标签：%s" % tag)
        if status and status not in STATUSES:
            raise ValueError("未知状态：%s" % status)
        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))
        where, args = self._where(family, tag, chapter, status, days, qid)
        conn = self._connect()
        try:
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM attempts a " + where, args
            ).fetchone()["n"]
            ids = [
                row["id"]
                for row in conn.execute(
                    "SELECT a.id FROM attempts a " + where
                    + " ORDER BY a.last_at DESC, a.id DESC LIMIT ? OFFSET ?",
                    args + [limit, offset],
                )
            ]
            items = self._items(conn, ids)
            stats = self._stats(conn)
        finally:
            conn.close()
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(items) < total,
            "stats": stats,
        }

    def _stats(self, conn, now=None):
        by_tag = {key: 0 for key in TAG_KEYS}
        for row in conn.execute(
            "SELECT tag, COUNT(*) AS n FROM attempt_tags GROUP BY tag"
        ):
            if row["tag"] in by_tag:
                by_tag[row["tag"]] = row["n"]
        by_family = {}
        for row in conn.execute(
            "SELECT family, COUNT(*) AS n FROM attempts GROUP BY family"
        ):
            by_family[row["family"]] = row["n"]
        total = conn.execute("SELECT COUNT(*) AS n FROM attempts").fetchone()["n"]
        mastered = conn.execute(
            "SELECT COUNT(*) AS n FROM attempts WHERE status = 'mastered'"
        ).fetchone()["n"]
        stamp = now_iso(now)
        due = conn.execute(
            "SELECT COUNT(*) AS n FROM attempts WHERE status = 'active'"
            " AND (next_at IS NULL OR next_at <= ?)",
            (stamp,),
        ).fetchone()["n"]
        stuck = conn.execute(
            "SELECT COUNT(*) AS n FROM attempts WHERE status = 'active'"
            " AND times >= ?",
            (STUCK_TIMES,),
        ).fetchone()["n"]
        return {
            "total": total,
            "mastered": mastered,
            "active": total - mastered,
            "due": due,
            "stuck": stuck,
            "by_tag": by_tag,
            "by_family": by_family,
            "tags": TAGS,
        }

    def stats(self, now=None):
        conn = self._connect()
        try:
            return self._stats(conn, now)
        finally:
            conn.close()

    def day_activity(self, day=None):
        """Counters for one local day, used by the daily briefing.

        Every number comes from the logs the app already writes, so a task can
        never be marked done by the checklist itself.  Read-only.
        """
        day = day or _local_day()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT"
                " (SELECT COUNT(*) FROM review_log"
                "   WHERE substr(at, 1, 10) = ?) AS reviews,"
                " (SELECT COUNT(*) FROM review_log"
                "   WHERE substr(at, 1, 10) = ? AND result = 'correct') AS correct,"
                " (SELECT COUNT(*) FROM review_log"
                "   WHERE substr(at, 1, 10) = ? AND status_after = 'mastered'"
                "   AND COALESCE(status_before, '') != 'mastered') AS mastered,"
                " (SELECT COUNT(*) FROM attempts"
                "   WHERE substr(created_at, 1, 10) = ?) AS new_attempts,"
                " (SELECT COUNT(*) FROM practice_sessions"
                "   WHERE day = ?) AS practices,"
                " (SELECT COUNT(*) FROM drill_sessions"
                "   WHERE day = ?) AS drills,"
                " (SELECT COUNT(*) FROM reading_log"
                "   WHERE substr(at, 1, 10) = ?) AS readings",
                (day, day, day, day, day, day, day),
            ).fetchone()
        finally:
            conn.close()
        data = {key: row[key] for key in row.keys()}
        data["day"] = day
        return data

    def learning_snapshot(self):
        """Read-only rows for the dashboard.

        The analytics layer needs attempts, tags and the review log together;
        handing it a snapshot keeps SQL in one place and leaves the write API
        untouched.  Nothing here mutates the database.
        """
        conn = self._connect()
        try:
            attempts = [dict(row) for row in conn.execute(
                "SELECT * FROM attempts ORDER BY id"
            )]
            tags = {}
            for row in conn.execute(
                "SELECT attempt_id, tag FROM attempt_tags ORDER BY attempt_id, tag"
            ):
                tags.setdefault(row["attempt_id"], []).append(row["tag"])
            logs = [dict(row) for row in conn.execute(
                "SELECT qid, at, result, status_before, status_after,"
                "       last_result_before"
                "       FROM review_log ORDER BY id"
            )]
            sessions = [dict(row) for row in conn.execute(
                "SELECT id, day, cursor, queue, started_at, finished_at"
                " FROM review_sessions ORDER BY id"
            )]
            return {"attempts": attempts, "tags": tags, "logs": logs,
                    "sessions": sessions}
        finally:
            conn.close()

    # -- review schedule ---------------------------------------------------

    @staticmethod
    def _interleave(rows):
        """Round-robin rows by chapter so one chapter cannot monopolize a day."""
        groups, order = {}, []
        for row in rows:
            key = _chapter_key(row["qid"])
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(row)
        out, pending = [], list(order)
        while pending:
            following = []
            for key in pending:
                bucket = groups[key]
                if bucket:
                    out.append(bucket.pop(0))
                if bucket:
                    following.append(key)
            pending = following
        return out

    def review_queue(self, now=None, limit=REVIEW_DAY_LIMIT):
        """Today's zero-decision queue: due, then fresh errors, then a few stuck.

        Mastered questions stay out until a v2 revival rule exists.  The order
        is chapter-interleaved inside each bucket, and the hard cap is 20 so a
        backlog never turns into a guilt pile.
        """
        stamp = now_iso(now)
        now_dt = _parse_iso(stamp)
        recent_cut = (now_dt - timedelta(days=NEW_ERROR_WINDOW_DAYS)).isoformat(
            timespec="seconds"
        )
        limit = max(1, min(int(limit or REVIEW_DAY_LIMIT), REVIEW_DAY_LIMIT))
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM attempts WHERE status = 'active'"
            ).fetchall()
            due, fresh, stuck = [], [], []
            for row in rows:
                next_at = row["next_at"] or row["last_at"]
                if next_at <= stamp:
                    due.append(row)
                elif not row["reviews"] and row["last_at"] >= recent_cut:
                    fresh.append(row)
                elif row["times"] >= STUCK_TIMES:
                    stuck.append(row)
            due.sort(key=lambda r: (r["next_at"] or r["last_at"], -r["times"], r["id"]))
            fresh.sort(key=lambda r: (r["last_at"], r["id"]), reverse=True)
            stuck.sort(key=lambda r: (-r["times"], r["last_at"], r["id"]))

            chosen, reasons = [], {}

            def take(bucket, reason, cap=None):
                for row in self._interleave(bucket):
                    if len(chosen) >= limit:
                        return
                    if cap is not None and cap <= 0:
                        return
                    chosen.append(row)
                    reasons[row["id"]] = reason
                    if cap is not None:
                        cap -= 1

            take(due, "due")
            take(fresh, "new")
            if len(chosen) < limit:
                seen = {row["id"] for row in chosen}
                spare = [row for row in stuck if row["id"] not in seen]
                take(spare, "stuck", cap=STUCK_IN_QUEUE)

            items = self._items(conn, [row["id"] for row in chosen])
            for item in items:
                item["review_reason"] = reasons.get(item["id"], "due")
            return items
        finally:
            conn.close()

    def review_overview(self, now=None):
        items = self.review_queue(now)
        reasons = {"due": 0, "new": 0, "stuck": 0}
        for item in items:
            reasons[item["review_reason"]] = reasons.get(item["review_reason"], 0) + 1
        stats = self.stats(now)
        # A frozen session keeps the day's original plan size; without one the
        # current queue is the plan.  The briefing uses this instead of the
        # shrinking queue so grading three of five does not look "done".
        session = self.session(now=now)
        planned = (len(session.get("queue") or [])
                   if session.get("id") else len(items))
        return {
            "day": _local_day(now),
            "count": len(items),
            "planned": planned,
            "est_minutes": max(1, round(len(items) * 2)) if items else 0,
            "reasons": reasons,
            "stats": stats,
        }

    def today_attempts(self, day=None, limit=40):
        """Attempts created today, newest first.

        These are the questions a paper session just got wrong; they need a
        place for the handwriting photo even when the 20-item review queue is
        full or they were marked after review was done.
        """
        day = day or _local_day()
        limit = max(1, min(int(limit or 40), 200))
        conn = self._connect()
        try:
            ids = [
                row["id"] for row in conn.execute(
                    "SELECT id FROM attempts WHERE substr(created_at, 1, 10) = ?"
                    " ORDER BY id DESC LIMIT ?",
                    (day, limit),
                )
            ]
            return self._items(conn, ids)
        finally:
            conn.close()

    def handwriting_targets(self, day=None):
        """Questions a paper sheet can attach work to: today's queue, then new.

        The sheet checked today is added last.  Checking reschedules every
        review item out of today's queue, so without this group the paper just
        finished would vanish from the handwriting panel; new correct answers
        have no wrong-book row and cannot carry a photo.
        """
        queue = self.review_queue()
        seen = {item["id"] for item in queue}
        out = list(queue)
        for item in self.today_attempts(day):
            if item["id"] not in seen:
                seen.add(item["id"])
                out.append(item)
        pack = self.latest_closed_day_pack(day)
        if pack:
            for item in pack.get("items") or []:
                attempt = self.get_attempt_by_qid(item["qid"])
                if attempt and attempt["id"] not in seen:
                    seen.add(attempt["id"])
                    out.append(attempt)
        return out

    # -- day packs --------------------------------------------------------

    @staticmethod
    def _day_pack_dict(row):
        if not row:
            return None

        def load(value, fallback):
            try:
                return json.loads(value) if value else fallback
            except (TypeError, ValueError):
                return fallback

        return {
            "id": row["id"],
            "day": row["day"],
            "created_at": row["created_at"],
            "closed_at": row["closed_at"],
            "session_id": row["session_id"],
            "title": row["title"],
            "scope": row["scope"] or "today",
            "filename": row["filename"] or "",
            "items": load(row["items"], []),
            "photo_id": row["photo_id"],
            "summary": load(row["summary"], {}),
            "closed": bool(row["closed_at"]),
        }

    def save_day_pack(self, items, day=None, session_id=None, title="今日卷",
                      scope="today", filename="", created_at=None):
        """Record what one printed sheet contains before it is done.

        A newer print supersedes an untouched earlier sheet for the same day
        of the same kind (today / plan), so the home screen never has to guess
        which open pack is current.  Other prints (single questions, review
        sheets) are never superseded: each one is its own sheet.
        """
        scope = str(scope or "today").strip().lower()
        stamp = created_at or now_iso()
        day = day or stamp[:10]
        clean, seen = [], set()
        for item in items or []:
            qid = str(item.get("qid") or "").strip().upper()
            role = str(item.get("role") or "").strip().lower()
            if not qid or role not in ("review", "new") or qid in seen:
                continue
            seen.add(qid)
            clean.append({"qid": qid, "role": role})
        if not clean:
            raise ValueError("打印卷没有题目")
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    if scope in ("today", "plan"):
                        conn.execute(
                            "UPDATE day_packs SET closed_at = ?, summary = ?"
                            " WHERE day = ? AND scope = ? AND title = ?"
                            " AND closed_at IS NULL",
                            (now_iso(), json.dumps({"superseded": True},
                                                   ensure_ascii=False), day,
                             scope, title),
                        )
                    cur = conn.execute(
                        "INSERT INTO day_packs (day, created_at, session_id,"
                        " title, scope, filename, items)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (day, stamp, session_id, title, scope, filename or "",
                         json.dumps(clean, ensure_ascii=False)),
                    )
                    row = conn.execute(
                        "SELECT * FROM day_packs WHERE id = ?",
                        (cur.lastrowid,),
                    ).fetchone()
                return self._day_pack_dict(row)
            finally:
                conn.close()

    def link_day_pack_file(self, pack_id, filename):
        """Attach an export file name to an older pack that had none."""
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        "UPDATE day_packs SET filename = ? WHERE id = ?",
                        (filename, int(pack_id)),
                    )
            finally:
                conn.close()

    def list_day_packs(self, limit=30, include_superseded=False):
        """Recent printed sheets, newest first, across all scopes."""
        limit = max(1, min(int(limit or 30), 500))
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM day_packs ORDER BY day DESC, id DESC LIMIT ?",
                (limit * 3 if not include_superseded else limit,),
            ).fetchall()
        finally:
            conn.close()
        packs = []
        for row in rows:
            pack = self._day_pack_dict(row)
            if not include_superseded and (pack["summary"] or {}).get(
                    "superseded"):
                continue
            packs.append(pack)
            if len(packs) >= limit:
                break
        return packs

    def day_pack_fingerprint(self):
        """Cheap count/max marker so the PDF scan knows when packs changed."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS top FROM day_packs"
            ).fetchone()
        finally:
            conn.close()
        return (row["n"], row["top"])

    def day_pack(self, pack_id):
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM day_packs WHERE id = ?", (int(pack_id),)
            ).fetchone()
        finally:
            conn.close()
        return self._day_pack_dict(row)

    def open_day_pack(self, day=None):
        day = day or _local_day()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM day_packs WHERE day = ? AND closed_at IS NULL"
                " ORDER BY id DESC LIMIT 1",
                (day,),
            ).fetchone()
        finally:
            conn.close()
        return self._day_pack_dict(row)

    def latest_day_pack(self, day=None):
        day = day or _local_day()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM day_packs WHERE day = ? AND scope = 'today'"
                " ORDER BY id DESC LIMIT 1",
                (day,),
            ).fetchone()
        finally:
            conn.close()
        return self._day_pack_dict(row)

    def latest_open_day_pack(self):
        """Newest printed sheet still waiting to be checked, from any day.

        A paper does not expire at midnight: the 11-17 sheet stays checkable
        on 11-20.  Looking across all days keeps a finished paper from
        disappearing when the home card rolls over to a new day.  Only the
        day sheet and the weekly task sheet lead the home card; other prints
        (single questions, review sheets) live in the printed-paper list.
        """
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM day_packs WHERE closed_at IS NULL"
                " AND scope IN ('today', 'plan')"
                " ORDER BY day DESC, id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        return self._day_pack_dict(row)

    def latest_closed_day_pack(self, day=None):
        """The sheet actually checked on `day`, if any.

        Superseded sheets (an unprinted older pack replaced by a newer print)
        are skipped: they carry closure timestamps but were never done.
        """
        day = day or _local_day()
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM day_packs WHERE closed_at IS NOT NULL"
                " AND substr(closed_at, 1, 10) = ?"
                " ORDER BY closed_at DESC, id DESC",
                (day,),
            ).fetchall()
        finally:
            conn.close()
        for row in rows:
            pack = self._day_pack_dict(row)
            if not (pack.get("summary") or {}).get("superseded"):
                return pack
        return None

    def close_day_pack(self, pack_id, results, photo_id=None, summary=None):
        """Merge per-question results into a pack and close it once."""
        pack = self.day_pack(pack_id)
        if not pack:
            raise ValueError("今日卷不存在")
        if pack["closed"]:
            raise ValueError("这张卷已经归档")
        by_qid = {}
        for row in results or []:
            qid = str(row.get("qid") or "").strip().upper()
            result = str(row.get("result") or "").strip().lower()
            if result not in ("correct", "wrong", "skipped", "overtime"):
                raise ValueError("未知结果：%s" % result)
            tags = _normalize_tags(row.get("tags")) if row.get("tags") else []
            by_qid[qid] = {"result": result, "tags": tags}
        merged = []
        for item in pack["items"]:
            row = dict(item)
            hit = by_qid.get(row["qid"])
            # Anything not flagged is the sheet's default: done correctly.
            row["result"] = hit["result"] if hit else "correct"
            row["tags"] = hit["tags"] if hit else []
            merged.append(row)
        stamp = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        "UPDATE day_packs SET closed_at = ?, items = ?,"
                        " photo_id = ?, summary = ? WHERE id = ?",
                        (stamp, json.dumps(merged, ensure_ascii=False),
                         photo_id,
                         json.dumps(summary or {}, ensure_ascii=False),
                         int(pack_id)),
                    )
                    row = conn.execute(
                        "SELECT * FROM day_packs WHERE id = ?", (int(pack_id),)
                    ).fetchone()
                return self._day_pack_dict(row)
            finally:
                conn.close()

    def done_questions(self):
        """qids already answered as new questions on a checked sheet."""
        conn = self._connect()
        try:
            return {
                row["qid"]: {
                    "first_at": row["first_at"],
                    "last_at": row["last_at"],
                    "times": row["times"],
                }
                for row in conn.execute(
                    "SELECT qid, first_at, last_at, times FROM done_questions"
                )
            }
        finally:
            conn.close()

    def mark_done_questions(self, qids, at=None):
        """Remember new questions answered correctly so the drill skips them.

        Returns the qids this call recorded for the first time.
        """
        clean = []
        for qid in qids or ():
            key = str(qid).strip().upper()
            if key and key not in clean:
                clean.append(key)
        if not clean:
            return []
        stamp = now_iso(at)
        fresh = []
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    existing = {
                        row["qid"] for row in conn.execute(
                            "SELECT qid FROM done_questions WHERE qid IN (%s)"
                            % ",".join("?" for _ in clean),
                            clean,
                        )
                    }
                    for qid in clean:
                        if qid in existing:
                            conn.execute(
                                "UPDATE done_questions SET last_at = ?,"
                                " times = times + 1 WHERE qid = ?",
                                (stamp, qid),
                            )
                        else:
                            fresh.append(qid)
                            conn.execute(
                                "INSERT INTO done_questions (qid, first_at,"
                                " last_at, times) VALUES (?, ?, ?, 1)",
                                (qid, stamp, stamp),
                            )
            finally:
                conn.close()
        return fresh

    def covered_qids(self):
        """Every qid with a real practice record -> sorted source kinds.

        Only evidence that something was actually done counts: a closed
        (never superseded) printed sheet, a wrong-book row, the done-new
        memory, a baseline item, a timed-drill item, a review log row, or a
        WeChat homework marked done.  Imported-but-untouched questions (e.g.
        the 2026 exam papers in the ext bank) are not covered.
        """
        found = {}
        for pack in self.list_day_packs(limit=500):
            if not pack["closed"]:
                continue
            for item in pack["items"]:
                found.setdefault(item["qid"], set()).add("pack")
        conn = self._connect()
        try:
            queries = (
                ("wrong", "SELECT qid FROM attempts"),
                ("done", "SELECT qid FROM done_questions"),
                ("baseline", "SELECT qid FROM baseline_items"),
                ("drill", "SELECT qid FROM drill_items"),
                ("review", "SELECT DISTINCT qid FROM review_log"),
                ("ext", "SELECT qid FROM ext_questions"
                        " WHERE done_at IS NOT NULL"),
            )
            for kind, sql in queries:
                for row in conn.execute(sql):
                    found.setdefault(row["qid"], set()).add(kind)
        finally:
            conn.close()
        return {qid: sorted(kinds) for qid, kinds in found.items()}

    def reviewed_since(self, qids, since):
        """Which of these questions already got a verdict at or after `since`."""
        qids = [str(q).strip().upper() for q in qids or () if str(q).strip()]
        if not qids or not since:
            return set()
        marks = ",".join("?" for _ in qids)
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT qid FROM review_log WHERE at >= ?"
                " AND qid IN (%s)" % marks,
                [str(since)] + qids,
            ).fetchall()
        finally:
            conn.close()
        return {row["qid"] for row in rows}

    def prune_review_sessions(self, graded_qids, keep_session_id=None):
        """Reconcile other review queues after a paper reschedules questions.

        Empty queues without a verdict hold no user input and are deleted.
        Sessions with real verdicts are kept, but the questions this paper
        just scheduled are removed so they cannot be graded twice.
        """
        qids = {str(q).strip().upper() for q in graded_qids or ()
                if str(q).strip()}
        keep = int(keep_session_id) if keep_session_id else None
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    sql = ("DELETE FROM review_sessions WHERE finished_at IS NULL"
                           " AND NOT EXISTS (SELECT 1 FROM review_log"
                           " WHERE review_log.session_id = review_sessions.id)")
                    args = []
                    if keep:
                        sql += " AND id != ?"
                        args.append(keep)
                    removed = conn.execute(sql, args).rowcount
                    if not qids:
                        return removed
                    rows = conn.execute(
                        "SELECT id, queue, cursor FROM review_sessions"
                        " WHERE finished_at IS NULL"
                        + (" AND id != ?" if keep else ""),
                        ([keep] if keep else []),
                    ).fetchall()
                    stamp = now_iso()
                    for row in rows:
                        queue = json.loads(row["queue"])
                        left = [qid for qid in queue if qid not in qids]
                        if len(left) == len(queue):
                            continue
                        removed += 1
                        if not left:
                            conn.execute(
                                "UPDATE review_sessions SET queue = ?, cursor = 0,"
                                " finished_at = COALESCE(finished_at, ?)"
                                " WHERE id = ?",
                                (json.dumps(left, ensure_ascii=False), stamp,
                                 row["id"]),
                            )
                            continue
                        cut = sum(
                            1 for index, qid in enumerate(queue)
                            if index < row["cursor"] and qid in qids
                        )
                        conn.execute(
                            "UPDATE review_sessions SET queue = ?, cursor = ?"
                            " WHERE id = ?",
                            (json.dumps(left, ensure_ascii=False),
                             max(0, row["cursor"] - cut), row["id"]),
                        )
                return removed
            finally:
                conn.close()

    def review_forecast(self, days=7, now=None, limit=REVIEW_DAY_LIMIT):
        """Project the next N days from the current schedule.

        This is a snapshot, not a promise: today's answers move later days.
        Questions already due today are spread over the following days by the
        same 20-a-day cap the app uses, and the chapter-interleave order is
        kept so one chapter cannot fill a whole day.
        """
        try:
            days = max(1, min(int(days or 7), 14))
            limit = max(1, min(int(limit or REVIEW_DAY_LIMIT), REVIEW_DAY_LIMIT))
        except (TypeError, ValueError):
            days, limit = 7, REVIEW_DAY_LIMIT
        now_dt = _parse_iso(now_iso(now)) or datetime.now().astimezone()
        today = now_dt.date()
        conn = self._connect()
        try:
            ids = [
                row["id"] for row in conn.execute(
                    "SELECT id FROM attempts WHERE status = 'active'"
                )
            ]
            pending = self._items(conn, ids)
        finally:
            conn.close()

        # The row fields the planner needs; items carry display fields too.
        pending = [
            {
                "id": item["id"],
                "qid": item["qid"],
                "times": item["times"],
                "last_at": item["last_at"],
                "next_at": item.get("next_at"),
            }
            for item in pending
        ]
        today_start = today.isoformat() + "T00:00:00"
        out = []
        for offset in range(days):
            day = today + timedelta(days=offset)
            cutoff = day.isoformat() + "T23:59:59"
            due = [
                row for row in pending
                if (row["next_at"] or row["last_at"]) <= cutoff
            ]
            due.sort(key=lambda r: (r["next_at"] or r["last_at"],
                                    -r["times"], r["id"]))
            chosen = self._interleave(due)[:limit]
            taken = {row["id"] for row in chosen}
            pending = [row for row in pending if row["id"] not in taken]
            out.append({
                "day": day.isoformat(),
                "weekday": "周" + "一二三四五六日"[day.weekday()],
                "qids": [row["qid"] for row in chosen],
                "count": len(chosen),
                "overdue": bool(
                    offset == 0 and any(
                        (row["next_at"] or row["last_at"]) < today_start
                        for row in chosen
                    )
                ),
            })
        return out

    # -- guided standards reading -----------------------------------------

    def reading_progress(self):
        """Per-stop reading state, keyed by (standard_code, stop_id)."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM reading_progress ORDER BY updated_at DESC"
            ).fetchall()
        finally:
            conn.close()
        return {
            (row["standard_code"], row["stop_id"]): {
                "status": row["status"],
                "seconds": row["seconds"],
                "note": row["note"],
                "first_at": row["first_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        }

    def set_reading_progress(self, standard_code, stop_id, status,
                             seconds=0, note=""):
        """Upsert one stop and append a visit to the reading log.

        `seconds` is the time spent in this visit and is added to the stop's
        total.  A repeat click records another visit but never inflates the
        stop count.
        """
        standard_code = str(standard_code or "").strip()
        stop_id = str(stop_id or "").strip()
        if not standard_code or not stop_id:
            raise ValueError("规范或站点为空")
        if status not in ("done", "review"):
            raise ValueError("状态只能是 done / review")
        try:
            seconds = int(seconds or 0)
        except (TypeError, ValueError):
            raise ValueError("用时必须是整数秒")
        seconds = max(0, min(seconds, 7200))
        note = str(note or "").strip()[:500]
        stamp = now_iso()
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO reading_progress"
                " (standard_code, stop_id, status, seconds, note, first_at,"
                "  updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(standard_code, stop_id) DO UPDATE SET"
                " status = excluded.status,"
                " seconds = reading_progress.seconds + excluded.seconds,"
                " note = excluded.note,"
                " updated_at = excluded.updated_at",
                (standard_code, stop_id, status, seconds, note, stamp, stamp),
            )
            conn.execute(
                "INSERT INTO reading_log"
                " (standard_code, stop_id, at, seconds, status)"
                " VALUES (?, ?, ?, ?, ?)",
                (standard_code, stop_id, stamp, seconds, status),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM reading_progress"
                " WHERE standard_code = ? AND stop_id = ?",
                (standard_code, stop_id),
            ).fetchone()
        finally:
            conn.close()
        return {
            "standard_code": row["standard_code"],
            "stop_id": row["stop_id"],
            "status": row["status"],
            "seconds": row["seconds"],
            "note": row["note"],
            "first_at": row["first_at"],
            "updated_at": row["updated_at"],
        }

    def reading_log(self, since=None, limit=500):
        conn = self._connect()
        try:
            if since:
                rows = conn.execute(
                    "SELECT * FROM reading_log WHERE at >= ?"
                    " ORDER BY at DESC LIMIT ?",
                    (since, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM reading_log ORDER BY at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        finally:
            conn.close()
        return [
            {
                "standard_code": row["standard_code"],
                "stop_id": row["stop_id"],
                "at": row["at"],
                "seconds": row["seconds"],
                "status": row["status"],
            }
            for row in rows
        ]

    def _session_row(self, conn, session_id=None, day=None):
        if session_id is not None:
            return conn.execute(
                "SELECT * FROM review_sessions WHERE id = ?", (session_id,)
            ).fetchone()
        day = day or _local_day()
        row = conn.execute(
            "SELECT * FROM review_sessions WHERE day = ? AND finished_at IS NULL"
            " ORDER BY id DESC LIMIT 1",
            (day,),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM review_sessions WHERE day = ? ORDER BY id DESC LIMIT 1",
                (day,),
            ).fetchone()
        return row

    def _session_payload(self, conn, row, now=None):
        if row is None:
            day = _local_day(now)
            return {
                "id": None,
                "day": day,
                "queue": [],
                "cursor": 0,
                "current_qid": None,
                "graded": {},
                "graded_count": 0,
                "finished": False,
                "started_at": None,
                "finished_at": None,
                "items": [],
            }
        queue = json.loads(row["queue"])
        logs = conn.execute(
            "SELECT qid, result FROM review_log WHERE session_id = ?",
            (row["id"],),
        ).fetchall()
        graded = {log["qid"]: log["result"] for log in logs}
        cursor = row["cursor"]
        while cursor < len(queue) and queue[cursor] in graded:
            cursor += 1
        current = queue[cursor] if cursor < len(queue) else None
        attempts = []
        for qid in queue:
            found = conn.execute(
                "SELECT id FROM attempts WHERE qid = ?", (qid,)
            ).fetchone()
            if found:
                attempts.append(found["id"])
        items = {item["qid"]: item for item in self._items(conn, attempts)}
        return {
            "id": row["id"],
            "day": row["day"],
            "queue": queue,
            "cursor": cursor,
            "current_qid": current,
            "graded": graded,
            "graded_count": len(graded),
            "finished": bool(row["finished_at"]),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "items": [items[qid] for qid in queue if qid in items],
        }

    def session(self, session_id=None, now=None):
        conn = self._connect()
        try:
            row = self._session_row(conn, session_id=session_id, day=_local_day(now))
            return self._session_payload(conn, row, now)
        finally:
            conn.close()

    def start_session(self, now=None, limit=REVIEW_DAY_LIMIT):
        """Resume today's unfinished round, or freeze a new queue for today."""
        day = _local_day(now)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM review_sessions WHERE day = ? AND finished_at IS NULL"
                " ORDER BY id DESC LIMIT 1",
                (day,),
            ).fetchone()
            if row:
                return self._session_payload(conn, row, now)
        finally:
            conn.close()

        queue = [item["qid"] for item in self.review_queue(now, limit)]
        if not queue:
            return self.session(now=now)
        stamp = now_iso(now)
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO review_sessions (day, queue, cursor, started_at)"
                        " VALUES (?, ?, 0, ?)",
                        (day, json.dumps(queue, ensure_ascii=False), stamp),
                    )
                    row = conn.execute(
                        "SELECT * FROM review_sessions WHERE id = ?", (cur.lastrowid,)
                    ).fetchone()
                return self._session_payload(conn, row, now)
            finally:
                conn.close()

    def _queue_for_session(self, conn, session_id):
        row = self._session_row(conn, session_id=session_id)
        if not row:
            raise ValueError("复习会话不存在")
        if row["finished_at"]:
            raise ValueError("这轮复习已经结束")
        return row, json.loads(row["queue"])

    def grade(self, session_id, qid, result, tags=None, now=None,
              process_status=None, process_photo_sha=None):
        """Apply one review verdict and advance the session cursor.

        Case questions can carry a manual process status and a handwritten
        process photo.  The status is chosen by the user; the option letter in
        the printed source book is never used to judge a case answer.
        """
        qid = (qid or "").strip().upper()
        if process_status:
            process_status = str(process_status).strip()
            if process_status not in PROCESS_RESULT:
                raise ValueError("未知过程状态：%s" % process_status)
            if qid[0] not in "CAMW":
                raise ValueError("过程状态只用于案例题")
            expected = PROCESS_RESULT[process_status]
            if result and str(result).strip().lower() != expected:
                raise ValueError("过程状态与判分不一致")
            result = expected
        result = (result or "").strip().lower()
        if result not in ("correct", "wrong"):
            raise ValueError("评分只能是 correct / wrong")
        clean_tags = _normalize_tags(tags) if tags else None
        stamp = now_iso(now)
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    session, queue = self._queue_for_session(conn, session_id)
                    if qid not in queue:
                        raise ValueError("题 %s 不在本轮复习里" % qid)
                    index = queue.index(qid)
                    attempt = conn.execute(
                        "SELECT * FROM attempts WHERE qid = ?", (qid,)
                    ).fetchone()
                    if not attempt:
                        raise ValueError("题 %s 已经被删除" % qid)
                    process_status_before = attempt["last_process_status"]
                    process_photo_before = attempt["process_photo_id"]
                    process_photo_after = process_photo_before
                    if process_photo_sha:
                        photo = conn.execute(
                            "SELECT id FROM photos WHERE sha256 = ?",
                            (str(process_photo_sha),),
                        ).fetchone()
                        if not photo:
                            raise ValueError("过程照片不存在")
                        process_photo_after = photo["id"]
                    process_status_after = (
                        process_status if process_status is not None
                        else process_status_before
                    )
                    duplicate = conn.execute(
                        "SELECT id FROM review_log WHERE session_id = ? AND qid = ?",
                        (session_id, qid),
                    ).fetchone()
                    if duplicate:
                        cursor = max(session["cursor"], index + 1)
                        conn.execute(
                            "UPDATE review_sessions SET cursor = ? WHERE id = ?",
                            (cursor, session_id),
                        )
                        row = conn.execute(
                            "SELECT * FROM review_sessions WHERE id = ?", (session_id,)
                        ).fetchone()
                        payload = self._session_payload(conn, row, now)
                        item = self._items(conn, [attempt["id"]])[0]
                        return {"duplicate": True, "session": payload, "attempt": item}

                    tags_before = [
                        row["tag"]
                        for row in conn.execute(
                            "SELECT tag FROM attempt_tags WHERE attempt_id = ?",
                            (attempt["id"],),
                        )
                    ]
                    interval_before = attempt["interval_days"] or 1
                    streak_before = attempt["streak"] or 0
                    reviews_before = attempt["reviews"] or 0
                    if result == "correct":
                        previous = _parse_iso(attempt["last_review_at"])
                        gap_ok = bool(
                            previous
                            and (_parse_iso(stamp) - previous) >= timedelta(days=7)
                        )
                        streak_after = streak_before + 1
                        interval_after = _next_correct_interval(interval_before)
                        status_after = attempt["status"]
                        if status_after != "mastered" and streak_after >= 2 and gap_ok:
                            status_after = "mastered"
                        times_after = attempt["times"]
                        last_at_after = attempt["last_at"]
                    else:
                        streak_after = 0
                        interval_after = _next_wrong_interval(interval_before)
                        status_after = "active"
                        times_after = attempt["times"] + 1
                        last_at_after = stamp
                    next_at = _add_days(stamp, interval_after)
                    conn.execute(
                        "UPDATE attempts SET status = ?, times = ?,"
                        " interval_days = ?, next_at = ?, streak = ?, reviews = ?,"
                        " last_review_at = ?, last_result = ?, last_at = ?,"
                        " last_process_status = ?, process_photo_id = ?"
                        " WHERE id = ?",
                        (
                            status_after,
                            times_after,
                            interval_after,
                            next_at,
                            streak_after,
                            reviews_before + 1,
                            stamp,
                            result,
                            last_at_after,
                            process_status_after,
                            process_photo_after,
                            attempt["id"],
                        ),
                    )
                    tags_after = tags_before
                    if result == "wrong" and clean_tags is not None:
                        self._set_tags(conn, attempt["id"], clean_tags)
                        tags_after = list(clean_tags)
                    conn.execute(
                        "INSERT INTO review_log"
                        " (session_id, attempt_id, qid, at, result,"
                        "  interval_before, interval_after, streak_before, streak_after,"
                        "  status_before, status_after, times_before, times_after,"
                        "  next_before, next_after, last_at_before, last_at_after,"
                        "  last_review_before, last_review_after,"
                        "  last_result_before, last_result_after, tags_before, tags_after,"
                        "  process_status_before, process_status_after,"
                        "  process_photo_before, process_photo_after)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                        "         ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            session_id,
                            attempt["id"],
                            qid,
                            stamp,
                            result,
                            interval_before,
                            interval_after,
                            streak_before,
                            streak_after,
                            attempt["status"],
                            status_after,
                            attempt["times"],
                            times_after,
                            attempt["next_at"] or attempt["last_at"],
                            next_at,
                            attempt["last_at"],
                            last_at_after,
                            attempt["last_review_at"],
                            stamp,
                            attempt["last_result"],
                            result,
                            json.dumps(tags_before, ensure_ascii=False),
                            json.dumps(tags_after, ensure_ascii=False),
                            process_status_before,
                            process_status_after,
                            process_photo_before,
                            process_photo_after,
                        ),
                    )
                    cursor = max(session["cursor"], index + 1)
                    finished = stamp if cursor >= len(queue) else None
                    conn.execute(
                        "UPDATE review_sessions SET cursor = ?,"
                        " finished_at = COALESCE(finished_at, ?) WHERE id = ?",
                        (cursor, finished, session_id),
                    )
                    row = conn.execute(
                        "SELECT * FROM review_sessions WHERE id = ?", (session_id,)
                    ).fetchone()
                    payload = self._session_payload(conn, row, now)
                    item = self._items(conn, [attempt["id"]])[0]
                return {"duplicate": False, "session": payload, "attempt": item}
            finally:
                conn.close()

    def skip(self, session_id, qid, now=None):
        qid = (qid or "").strip().upper()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    session, queue = self._queue_for_session(conn, session_id)
                    if qid not in queue:
                        raise ValueError("题 %s 不在本轮复习里" % qid)
                    cursor = max(session["cursor"], queue.index(qid) + 1)
                    finished = now_iso(now) if cursor >= len(queue) else None
                    conn.execute(
                        "UPDATE review_sessions SET cursor = ?,"
                        " finished_at = COALESCE(finished_at, ?) WHERE id = ?",
                        (cursor, finished, session_id),
                    )
                    row = conn.execute(
                        "SELECT * FROM review_sessions WHERE id = ?", (session_id,)
                    ).fetchone()
                    return self._session_payload(conn, row, now)
            finally:
                conn.close()

    def undo(self, session_id, now=None):
        """Revert the last verdict in this session, schedule included."""
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    session = self._session_row(conn, session_id=session_id)
                    if not session:
                        raise ValueError("复习会话不存在")
                    log = conn.execute(
                        "SELECT * FROM review_log WHERE session_id = ?"
                        " ORDER BY id DESC LIMIT 1",
                        (session_id,),
                    ).fetchone()
                    if not log:
                        raise ValueError("这轮还没有可撤销的评分")
                    queue = json.loads(session["queue"])
                    exists = conn.execute(
                        "SELECT id FROM attempts WHERE id = ?", (log["attempt_id"],)
                    ).fetchone()
                    if exists:
                        conn.execute(
                            "UPDATE attempts SET status = ?, times = ?,"
                            " interval_days = ?, next_at = ?, streak = ?,"
                            " last_review_at = ?, last_result = ?, last_at = ?,"
                            " last_process_status = ?, process_photo_id = ?"
                            " WHERE id = ?",
                            (
                                log["status_before"],
                                log["times_before"],
                                log["interval_before"],
                                log["next_before"],
                                log["streak_before"],
                                log["last_review_before"],
                                log["last_result_before"],
                                log["last_at_before"],
                                log["process_status_before"],
                                log["process_photo_before"],
                                log["attempt_id"],
                            ),
                        )
                        # `reviews` only counts up; one log means one increment.
                        conn.execute(
                            "UPDATE attempts SET reviews = MAX(0, reviews - 1)"
                            " WHERE id = ?",
                            (log["attempt_id"],),
                        )
                        try:
                            before = json.loads(log["tags_before"] or "[]")
                        except ValueError:
                            before = []
                        self._set_tags(conn, log["attempt_id"], before)
                    # A deleted question only needs its log and cursor rewound.
                    conn.execute("DELETE FROM review_log WHERE id = ?", (log["id"],))
                    cursor = queue.index(log["qid"]) if log["qid"] in queue else 0
                    conn.execute(
                        "UPDATE review_sessions SET cursor = ?, finished_at = NULL"
                        " WHERE id = ?",
                        (cursor, session_id),
                    )
                    row = conn.execute(
                        "SELECT * FROM review_sessions WHERE id = ?", (session_id,)
                    ).fetchone()
                    payload = self._session_payload(conn, row, now)
                    return {"undone": log["qid"], "session": payload}
            finally:
                conn.close()

    def session_summary(self, session_id, now=None):
        stamp = now_iso(now)
        conn = self._connect()
        try:
            session = self._session_row(conn, session_id=session_id)
            if not session:
                raise ValueError("复习会话不存在")
            queue = json.loads(session["queue"])
            logs = conn.execute(
                "SELECT * FROM review_log WHERE session_id = ? ORDER BY id",
                (session_id,),
            ).fetchall()
            graded = [log["qid"] for log in logs]
            correct = [log["qid"] for log in logs if log["result"] == "correct"]
            wrong = [log["qid"] for log in logs if log["result"] == "wrong"]
            mastered = [
                log["qid"]
                for log in logs
                if log["status_before"] != "mastered" and log["status_after"] == "mastered"
            ]
            recovered = [
                log["qid"]
                for log in logs
                if log["result"] == "correct" and not (log["streak_before"] or 0)
            ]
            attempts = []
            for qid in queue:
                found = conn.execute(
                    "SELECT id FROM attempts WHERE qid = ?", (qid,)
                ).fetchone()
                if found:
                    attempts.append(found["id"])
            items = self._items(conn, attempts)
            stubborn = sorted(
                [item for item in items if item["stuck"]],
                key=lambda item: (-item["times"], item["qid"]),
            )[:3]
            started = _parse_iso(session["started_at"])
            ended = _parse_iso(session["finished_at"]) or _parse_iso(stamp)
            duration = int((ended - started).total_seconds()) if started and ended else 0

            next_row = conn.execute(
                "SELECT MIN(next_at) AS nxt FROM attempts WHERE status = 'active'"
            ).fetchone()
            next_at = next_row["nxt"] if next_row else None
            next_count = 0
            next_day = ""
            if next_at:
                day = str(next_at)[:10]
                next_day = day
                next_count = conn.execute(
                    "SELECT COUNT(*) AS n FROM attempts WHERE status = 'active'"
                    " AND substr(next_at, 1, 10) = ?",
                    (day,),
                ).fetchone()["n"]
            chapters = sorted({_chapter_key(qid) for qid in graded})
            queue_now = conn.execute(
                "SELECT COUNT(*) AS n FROM attempts WHERE status = 'active'"
                " AND (next_at IS NULL OR next_at <= ?)",
                (stamp,),
            ).fetchone()["n"]
            return {
                "session_id": session["id"],
                "day": session["day"],
                "queue": len(queue),
                "graded": len(graded),
                "skipped": len(queue) - len(graded),
                "correct": len(correct),
                "wrong": len(wrong),
                "accuracy": round(len(correct) / len(graded), 3) if graded else 0,
                "duration": duration,
                "mastered": mastered,
                "recovered": recovered,
                "recovered_count": len(recovered),
                "stubborn": [
                    {
                        "qid": item["qid"],
                        "times": item["times"],
                        "chapter": _chapter_key(item["qid"]),
                    }
                    for item in stubborn
                ],
                "chapters": chapters,
                "next_due": next_day or None,
                "next_due_count": next_count,
                "queue_now": queue_now,
                "finished": bool(session["finished_at"]),
                "results": [
                    {"qid": log["qid"], "result": log["result"]} for log in logs
                ],
            }
        finally:
            conn.close()

    def get_attempt(self, attempt_id):
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id FROM attempts WHERE id = ?", (attempt_id,)
            ).fetchone()
            items = self._items(conn, [row["id"]]) if row else []
        finally:
            conn.close()
        return items[0] if items else None

    def get_attempt_by_qid(self, qid):
        if not qid:
            return None
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id FROM attempts WHERE qid = ?", (qid.upper(),)
            ).fetchone()
            items = self._items(conn, [row["id"]]) if row else []
        finally:
            conn.close()
        return items[0] if items else None

    def update_attempt(self, attempt_id, tags=None, note=None, status=None,
                       process_status=None, process_photo_sha=None):
        if status is not None and status not in STATUSES:
            raise ValueError("未知状态：%s" % status)
        if process_status is not None and process_status not in PROCESS_STATUSES:
            raise ValueError("未知过程状态：%s" % process_status)
        clean_tags = _normalize_tags(tags) if tags is not None else None
        clean_note = _clean_note(note) if note is not None else None
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    exists = conn.execute(
                        "SELECT id FROM attempts WHERE id = ?", (attempt_id,)
                    ).fetchone()
                    if not exists:
                        return None
                    if clean_note is not None:
                        conn.execute(
                            "UPDATE attempts SET note = ? WHERE id = ?",
                            (clean_note, attempt_id),
                        )
                    if status is not None:
                        if status == "active":
                            # Manually un-mastering puts the question back in
                            # today's queue with a clean streak.
                            conn.execute(
                                "UPDATE attempts SET status = 'active',"
                                " interval_days = 1, streak = 0, next_at = ?"
                                " WHERE id = ?",
                                (now_iso(), attempt_id),
                            )
                        else:
                            conn.execute(
                                "UPDATE attempts SET status = ? WHERE id = ?",
                                (status, attempt_id),
                            )
                    if clean_tags is not None:
                        self._set_tags(conn, attempt_id, clean_tags)
                    if process_status is not None:
                        conn.execute(
                            "UPDATE attempts SET last_process_status = ? WHERE id = ?",
                            (process_status, attempt_id),
                        )
                    if process_photo_sha:
                        photo = conn.execute(
                            "SELECT id FROM photos WHERE sha256 = ?",
                            (str(process_photo_sha),),
                        ).fetchone()
                        if not photo:
                            raise ValueError("过程照片不存在")
                        conn.execute(
                            "UPDATE attempts SET process_photo_id = ? WHERE id = ?",
                            (photo["id"], attempt_id),
                        )
            finally:
                conn.close()
        return self.get_attempt(attempt_id)

    def delete_attempt(self, attempt_id):
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        "DELETE FROM attempts WHERE id = ?", (attempt_id,)
                    )
                return cur.rowcount > 0
            finally:
                conn.close()

    # -- practice sessions and plan progress --------------------------------

    @staticmethod
    def _practice_dict(row):
        return {
            "id": row["id"],
            "day": row["day"],
            "source": row["source"],
            "source_label": PRACTICE_SOURCES.get(row["source"], row["source"]),
            "category": row["category"],
            "attempted": row["attempted"],
            "correct": row["correct"],
            "abandoned": row["abandoned"],
            "overtime": row["overtime"],
            "minutes": row["minutes"],
            "note": row["note"],
            "baseline_half": row["baseline_half"],
            "drill_session_id": row["drill_session_id"],
            "created_at": row["created_at"],
        }

    def add_practice_session(self, day=None, source="exercise", category="mixed",
                             attempted=0, correct=0, abandoned=0, overtime=0,
                             minutes=0, note=""):
        """Record one paper/category sitting as aggregate counts.

        The app cannot infer how many questions were practised from the wrong
        book (it only stores errors), so the plan's throughput comes from these
        explicit four-number records.
        """
        try:
            attempted = int(attempted)
            correct = int(correct)
            abandoned = int(abandoned or 0)
            overtime = int(overtime or 0)
            minutes = int(minutes or 0)
        except (TypeError, ValueError):
            raise ValueError("题数和用时必须是整数")
        if not 1 <= attempted <= 200:
            raise ValueError("作答题数应在 1–200 之间")
        if not 0 <= correct <= attempted:
            raise ValueError("做对数应在 0–作答题数之间")
        if not 0 <= abandoned <= 200:
            raise ValueError("放弃题数应在 0–200 之间")
        if not 0 <= overtime <= attempted:
            raise ValueError("超时题数应在 0–作答题数之间")
        if not 0 <= minutes <= 600:
            raise ValueError("用时应在 0–600 分钟之间")
        source = str(source or "exercise").strip().lower()
        if source not in PRACTICE_SOURCES:
            raise ValueError("未知来源：%s" % source)
        category = str(category or "mixed").strip().upper()
        if category == "MIXED":
            category = "mixed"
        if category == "KNOWLEDGE":
            category = "knowledge"
        if category not in PLAN_CATEGORIES:
            raise ValueError("未知类别：%s" % category)
        day = str(day or datetime.now().date().isoformat())[:10]
        try:
            datetime.fromisoformat(day)
        except ValueError:
            raise ValueError("日期应为 YYYY-MM-DD")
        clean_note = _clean_note(note)
        stamp = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO practice_sessions"
                        " (day, source, category, attempted, correct, abandoned,"
                        "  overtime, minutes, note, created_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (day, source, category, attempted, correct, abandoned,
                         overtime, minutes, clean_note or "", stamp),
                    )
                    row = conn.execute(
                        "SELECT * FROM practice_sessions WHERE id = ?",
                        (cur.lastrowid,),
                    ).fetchone()
                return self._practice_dict(row)
            finally:
                conn.close()

    def list_practice_sessions(self, limit=30, since=None):
        limit = max(1, min(int(limit or 30), 200))
        conn = self._connect()
        try:
            if since:
                rows = conn.execute(
                    "SELECT * FROM practice_sessions WHERE day >= ?"
                    " ORDER BY day DESC, id DESC LIMIT ?",
                    (str(since)[:10], limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM practice_sessions"
                    " ORDER BY day DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._practice_dict(row) for row in rows]
        finally:
            conn.close()

    def delete_practice_session(self, session_id):
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT baseline_half, drill_session_id FROM practice_sessions"
                    " WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if row and row["baseline_half"]:
                    raise ValueError("基线记录请在基线页修改或删除")
                if row and row["drill_session_id"]:
                    raise ValueError("限时拆解记录请在训练页重做，不在这里删")
                with conn:
                    cur = conn.execute(
                        "DELETE FROM practice_sessions WHERE id = ?", (session_id,)
                    )
                return cur.rowcount > 0
            finally:
                conn.close()

    # -- timed drills / recognition cards ---------------------------------

    @staticmethod
    def _drill_items(conn, session_id):
        return [
            {
                "qid": row["qid"],
                "seq": row["seq"],
                "category": row["category"],
                "prototype": row["prototype"],
                "result": row["result"],
                "first_step": row["first_step"],
                "seconds": row["seconds"],
                "guess_prototype": row["guess_prototype"],
                "guess_standard": row["guess_standard"],
                "correct_prototype": row["correct_prototype"],
                "correct_standard": row["correct_standard"],
                "prototype_ok": (
                    None if row["prototype_ok"] is None
                    else bool(row["prototype_ok"])
                ),
                "standard_ok": (
                    None if row["standard_ok"] is None
                    else bool(row["standard_ok"])
                ),
                "identify_ok": (
                    None if row["identify_ok"] is None
                    else bool(row["identify_ok"])
                ),
            }
            for row in conn.execute(
                "SELECT * FROM drill_items WHERE session_id = ? ORDER BY seq, qid",
                (session_id,),
            )
        ]

    def _drill_dict(self, conn, row):
        return {
            "id": row["id"],
            "day": row["day"],
            "mode": row["mode"],
            "source": row["source"],
            "source_key": row["source_key"],
            "minutes_per_question": row["minutes_per_question"],
            "queue": json.loads(row["queue"]),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "ledger_session_id": row["ledger_session_id"],
            "note": row["note"],
            "items": self._drill_items(conn, row["id"]),
        }

    def start_drill(self, day, mode, source, source_key, minutes_per_question,
                    queue, note=""):
        """Create a frozen queue; items are recorded against it one by one."""
        mode = str(mode or "").strip().lower()
        if mode not in ("timed", "recognize"):
            raise ValueError("训练模式只能是 timed 或 recognize")
        source = str(source or "").strip().lower()
        if not source or len(source) > 32:
            raise ValueError("训练来源不合法")
        source_key = (str(source_key).strip().upper()
                      if source_key else None)
        if source_key and len(source_key) > 32:
            raise ValueError("训练来源 key 不合法")
        try:
            minutes = int(minutes_per_question or 0)
        except (TypeError, ValueError):
            raise ValueError("每题限时必须是整数")
        if minutes not in (0,) and not 1 <= minutes <= 30:
            raise ValueError("每题限时应在 1–30 分钟之间")
        qids = []
        for qid in queue or []:
            key = str(qid or "").strip().upper()
            if not key:
                raise ValueError("训练队列里有空题号")
            if key not in qids:
                qids.append(key)
        if not 5 <= len(qids) <= 10:
            raise ValueError("一次训练需要 5–10 道题")
        day = str(day or datetime.now().date().isoformat())[:10]
        try:
            datetime.fromisoformat(day)
        except ValueError:
            raise ValueError("日期应为 YYYY-MM-DD")
        clean_note = _clean_note(note) or ""
        stamp = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO drill_sessions"
                        " (day, mode, source, source_key, minutes_per_question,"
                        "  queue, started_at, note)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (day, mode, source, source_key, minutes, json.dumps(qids),
                         stamp, clean_note),
                    )
                row = conn.execute(
                    "SELECT * FROM drill_sessions WHERE id = ?",
                    (cur.lastrowid,),
                ).fetchone()
                return self._drill_dict(conn, row)
            finally:
                conn.close()

    def get_drill(self, session_id):
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM drill_sessions WHERE id = ?", (int(session_id),)
            ).fetchone()
            return self._drill_dict(conn, row) if row else None
        finally:
            conn.close()

    def active_drill(self, mode=None):
        conn = self._connect()
        try:
            sql = "SELECT * FROM drill_sessions WHERE finished_at IS NULL"
            params = ()
            if mode:
                sql += " AND mode = ?"
                params = (str(mode).lower(),)
            sql += " ORDER BY id DESC LIMIT 1"
            row = conn.execute(sql, params).fetchone()
            return self._drill_dict(conn, row) if row else None
        finally:
            conn.close()

    def list_drills(self, limit=10, mode=None, finished=True):
        limit = max(1, min(int(limit or 10), 100))
        conn = self._connect()
        try:
            sql = "SELECT * FROM drill_sessions WHERE 1 = 1"
            params = []
            if mode:
                sql += " AND mode = ?"
                params.append(str(mode).lower())
            if finished is True:
                sql += " AND finished_at IS NOT NULL"
            elif finished is False:
                sql += " AND finished_at IS NULL"
            sql += " ORDER BY id DESC LIMIT ?"
            params.append(limit)
            rows = conn.execute(sql, params).fetchall()
            return [self._drill_dict(conn, row) for row in rows]
        finally:
            conn.close()

    def drill_history_qids(self, mode, source, source_key=None):
        """Qids already used by the same drill source, to rotate the picks."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT i.qid FROM drill_items i"
                " JOIN drill_sessions s ON s.id = i.session_id"
                " WHERE s.mode = ? AND s.source = ? AND s.source_key IS ?",
                (str(mode).lower(), str(source).lower(), source_key or None),
            ).fetchall()
            return {row["qid"] for row in rows}
        finally:
            conn.close()

    def record_drill_item(self, session_id, item):
        """Insert or update one item; finished sessions are immutable."""
        required = ("qid", "result")
        for key in required:
            if key not in item:
                raise ValueError("缺少字段：%s" % key)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM drill_sessions WHERE id = ?", (int(session_id),)
            ).fetchone()
            if not row:
                raise ValueError("训练不存在")
            if row["finished_at"]:
                raise ValueError("本次训练已结束，不能再改")
            queue = json.loads(row["queue"])
            qid = str(item.get("qid") or "").strip().upper()
            if qid not in queue:
                raise ValueError("题号不在本次训练队列里：%s" % qid)
            seq = queue.index(qid) + 1
            result = item.get("result")
            if result is not None:
                result = str(result).strip().lower()
                if result not in ("correct", "wrong", "overtime", "abandoned"):
                    raise ValueError("训练结果不合法：%s" % result)
            first_step = _clean_note(item.get("first_step") or "")
            if len(first_step) > 1000:
                raise ValueError("首步最长 1000 字")
            seconds = item.get("seconds")
            if seconds is not None:
                try:
                    seconds = float(seconds)
                except (TypeError, ValueError):
                    raise ValueError("用时必须是数字")
                if not 0 <= seconds <= 7200:
                    raise ValueError("用时应在 0–7200 秒之间")
            def flag(name):
                value = item.get(name)
                return None if value is None else (1 if value else 0)
            stamp = now_iso()
            with conn:
                conn.execute(
                    "INSERT INTO drill_items"
                    " (session_id, qid, seq, category, prototype, result,"
                    "  first_step, seconds, guess_prototype, guess_standard,"
                    "  correct_prototype, correct_standard, prototype_ok,"
                    "  standard_ok, identify_ok, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(session_id, qid) DO UPDATE SET"
                    " seq = excluded.seq, category = excluded.category,"
                    " prototype = excluded.prototype, result = excluded.result,"
                    " first_step = excluded.first_step, seconds = excluded.seconds,"
                    " guess_prototype = excluded.guess_prototype,"
                    " guess_standard = excluded.guess_standard,"
                    " correct_prototype = excluded.correct_prototype,"
                    " correct_standard = excluded.correct_standard,"
                    " prototype_ok = excluded.prototype_ok,"
                    " standard_ok = excluded.standard_ok,"
                    " identify_ok = excluded.identify_ok,"
                    " created_at = excluded.created_at",
                    (
                        int(session_id), qid, seq,
                        str(item.get("category") or ""),
                        item.get("prototype") or None,
                        result, first_step, seconds,
                        item.get("guess_prototype") or None,
                        item.get("guess_standard") or None,
                        item.get("correct_prototype") or None,
                        item.get("correct_standard") or None,
                        flag("prototype_ok"), flag("standard_ok"),
                        flag("identify_ok"), stamp,
                    ),
                )
            updated = conn.execute(
                "SELECT * FROM drill_sessions WHERE id = ?", (int(session_id),)
            ).fetchone()
            return self._drill_dict(conn, updated)
        finally:
            conn.close()

    def finish_drill(self, session_id, attempted, correct, abandoned, overtime,
                     minutes, category, note="", ledger=True):
        """Freeze the session and add at most one practice-ledger row.

        Recognition cards pass ``ledger=False``: naming a prototype in 30
        seconds is a different skill and must not inflate the weekly question
        count.
        """
        session_id = int(session_id)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM drill_sessions WHERE id = ?", (session_id,)
                ).fetchone()
                if not row:
                    raise ValueError("训练不存在")
                if row["finished_at"]:
                    return self._drill_dict(conn, row)
                items = self._drill_items(conn, session_id)
                if not items:
                    raise ValueError("还没有记录任何题，不能结束")
                try:
                    attempted = int(attempted)
                    correct = int(correct)
                    abandoned = int(abandoned)
                    overtime = int(overtime)
                    minutes = int(minutes)
                except (TypeError, ValueError):
                    raise ValueError("训练统计必须是整数")
                if not 0 <= correct <= attempted:
                    raise ValueError("做对数应在 0–作答数之间")
                if not 0 <= abandoned <= 10 or not 0 <= overtime <= attempted:
                    raise ValueError("放弃/超时数不合法")
                if not 0 <= minutes <= 600:
                    raise ValueError("训练用时应在 0–600 分钟")
                category = str(category or "mixed").upper()
                if category == "MIXED":
                    category = "mixed"
                if category not in PLAN_CATEGORIES:
                    raise ValueError("未知类别：%s" % category)
                stamp = now_iso()
                day = row["day"]
                clean_note = _clean_note(note) or ""
                with conn:
                    ledger_id = None
                    if ledger:
                        ledger_row = conn.execute(
                            "INSERT INTO practice_sessions"
                            " (day, source, category, attempted, correct,"
                            "  abandoned, overtime, minutes, note,"
                            "  drill_session_id, created_at)"
                            " VALUES (?, 'drill', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (day, category, attempted, correct, abandoned,
                             overtime, minutes, clean_note, session_id, stamp),
                        )
                        ledger_id = ledger_row.lastrowid
                    conn.execute(
                        "UPDATE drill_sessions SET finished_at = ?,"
                        " ledger_session_id = ? WHERE id = ?",
                        (stamp, ledger_id, session_id),
                    )
                updated = conn.execute(
                    "SELECT * FROM drill_sessions WHERE id = ?", (session_id,)
                ).fetchone()
                return self._drill_dict(conn, updated)
            finally:
                conn.close()

    def plan_progress(self):
        conn = self._connect()
        try:
            return {
                row["key"]: {
                    "key": row["key"],
                    "status": row["status"],
                    "accuracy": row["accuracy"],
                    "note": row["note"],
                    "updated_at": row["updated_at"],
                }
                for row in conn.execute("SELECT * FROM plan_progress")
            }
        finally:
            conn.close()

    def set_plan_progress(self, key, status="done", accuracy=None, note=""):
        key = str(key or "").strip()
        if not key or len(key) > 120:
            raise ValueError("进度 key 不合法")
        status = str(status or "done").strip().lower()
        if status not in PLAN_STATUSES:
            raise ValueError("未知进度状态：%s" % status)
        if accuracy is not None:
            try:
                accuracy = float(accuracy)
            except (TypeError, ValueError):
                raise ValueError("正确率必须是数字")
            if not 0 <= accuracy <= 1:
                raise ValueError("正确率应在 0–1 之间")
        clean_note = _clean_note(note)
        stamp = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        "INSERT INTO plan_progress(key, status, accuracy, note, updated_at)"
                        " VALUES (?, ?, ?, ?, ?)"
                        " ON CONFLICT(key) DO UPDATE SET"
                        " status = excluded.status, accuracy = excluded.accuracy,"
                        " note = excluded.note, updated_at = excluded.updated_at",
                        (key, status, accuracy, clean_note or "", stamp),
                    )
                    row = conn.execute(
                        "SELECT * FROM plan_progress WHERE key = ?", (key,)
                    ).fetchone()
                return {
                    "key": row["key"],
                    "status": row["status"],
                    "accuracy": row["accuracy"],
                    "note": row["note"],
                    "updated_at": row["updated_at"],
                }
            finally:
                conn.close()

    # -- 2025 case baseline ------------------------------------------------

    @staticmethod
    def _photo_urls(sha):
        if not sha:
            return None
        return {
            "sha": sha,
            "thumb": "/api/photos/%s?size=thumb" % sha,
            "orig": "/api/photos/%s?size=orig" % sha,
        }

    def baseline_runs(self, year=None):
        """Recorded baseline halves with their answer-sheet photo, if any."""
        conn = self._connect()
        try:
            sql = (
                "SELECT r.*, p.sha256 AS photo_sha FROM baseline_runs r"
                " LEFT JOIN photos p ON p.id = r.photo_id"
            )
            params = ()
            if year is not None:
                sql += " WHERE r.year = ?"
                params = (int(year),)
            sql += " ORDER BY r.half"
            rows = conn.execute(sql, params).fetchall()
            return [
                {
                    "id": row["id"],
                    "year": row["year"],
                    "half": row["half"],
                    "day": row["day"],
                    "minutes": row["minutes"],
                    "answered": row["answered"],
                    "correct": row["correct"],
                    "skipped": row["skipped"],
                    "overtime": row["overtime"],
                    "items_done": row["items_done"],
                    "note": row["note"],
                    "photo": self._photo_urls(row["photo_sha"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in rows
            ]
        finally:
            conn.close()

    def baseline_items(self, run_id):
        conn = self._connect()
        try:
            return [
                {
                    "qid": row["qid"],
                    "seq": row["seq"],
                    "category": row["category"],
                    "result": row["result"],
                    "overtime": row["overtime"],
                    "process_status": row["process_status"],
                }
                for row in conn.execute(
                    "SELECT * FROM baseline_items WHERE run_id = ?"
                    " ORDER BY seq, qid",
                    (run_id,),
                )
            ]
        finally:
            conn.close()

    def baseline_triage(self, year):
        """`{"A": {qid: triage}, "P": {...}}` for one baseline year."""
        conn = self._connect()
        try:
            out = {"A": {}, "P": {}}
            for row in conn.execute(
                "SELECT half, qid, triage FROM baseline_triage WHERE year = ?",
                (int(year),),
            ):
                out.setdefault(row["half"], {})[row["qid"]] = row["triage"]
            return out
        finally:
            conn.close()

    def set_baseline_triage(self, year, half, qid, triage):
        """Store or clear the reason a baseline question was skipped."""
        half = str(half or "").upper()
        if half not in ("A", "P"):
            raise ValueError("基线只有上午卷 A 或下午卷 P")
        qid = str(qid or "").strip().upper()
        if not qid:
            raise ValueError("空题号")
        conn = self._connect()
        try:
            with conn:
                if triage in (None, ""):
                    conn.execute(
                        "DELETE FROM baseline_triage"
                        " WHERE year = ? AND half = ? AND qid = ?",
                        (int(year), half, qid),
                    )
                else:
                    conn.execute(
                        "INSERT INTO baseline_triage"
                        " (year, half, qid, triage, updated_at)"
                        " VALUES (?, ?, ?, ?, ?)"
                        " ON CONFLICT(year, half, qid) DO UPDATE SET"
                        " triage = excluded.triage,"
                        " updated_at = excluded.updated_at",
                        (int(year), half, qid, str(triage), now_iso()),
                    )
        finally:
            conn.close()

    def save_baseline(self, half, year, day, minutes, answered, correct,
                      skipped, overtime, items, note="", photo_sha=None):
        """Upsert one half and its ledger row in one transaction.

        The four numbers are the scored record; items are optional detail.
        Re-saving a half updates the same `practice_sessions` row so the
        weekly plan never double-counts a corrected entry.
        """
        half = str(half or "").upper()
        if half not in ("A", "P"):
            raise ValueError("基线只有上午卷 A 或下午卷 P")
        try:
            year = int(year)
            minutes = int(minutes)
            answered = int(answered)
            correct = int(correct)
            skipped = int(skipped)
            overtime = int(overtime)
        except (TypeError, ValueError):
            raise ValueError("年份、题数和用时必须是整数")
        normalized = []
        for item in items or []:
            result = str(item.get("result") or "").lower()
            if result not in ("correct", "wrong", "skipped"):
                raise ValueError("逐题状态不合法：%s" % result)
            normalized.append({
                "qid": str(item.get("qid") or "").strip().upper(),
                "seq": int(item.get("seq") or 0),
                "category": str(item.get("category") or ""),
                "result": result,
                "overtime": 1 if item.get("overtime") else 0,
                "process_status": item.get("process_status") or None,
            })
        note = _clean_note(note) or ""
        stamp = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    photo_id = None
                    if photo_sha:
                        found = conn.execute(
                            "SELECT id FROM photos WHERE sha256 = ?",
                            (str(photo_sha),),
                        ).fetchone()
                        if not found:
                            raise ValueError("照片不存在：%s" % photo_sha)
                        photo_id = found["id"]
                    existing = conn.execute(
                        "SELECT id FROM baseline_runs WHERE year = ? AND half = ?",
                        (year, half),
                    ).fetchone()
                    if existing:
                        run_id = existing["id"]
                        conn.execute(
                            "UPDATE baseline_runs SET day = ?, minutes = ?,"
                            " answered = ?, correct = ?, skipped = ?, overtime = ?,"
                            " items_done = ?, note = ?, photo_id = ?, updated_at = ?"
                            " WHERE id = ?",
                            (day, minutes, answered, correct, skipped, overtime,
                             len(normalized), note, photo_id, stamp, run_id),
                        )
                    else:
                        cur = conn.execute(
                            "INSERT INTO baseline_runs"
                            " (year, half, day, minutes, answered, correct,"
                            "  skipped, overtime, items_done, note, photo_id,"
                            "  created_at, updated_at)"
                            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (year, half, day, minutes, answered, correct,
                             skipped, overtime, len(normalized), note, photo_id,
                             stamp, stamp),
                        )
                        run_id = cur.lastrowid
                    conn.execute(
                        "DELETE FROM baseline_items WHERE run_id = ?", (run_id,)
                    )
                    for item in normalized:
                        conn.execute(
                            "INSERT INTO baseline_items"
                            " (run_id, qid, seq, category, result, overtime,"
                            "  process_status)"
                            " VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (run_id, item["qid"], item["seq"], item["category"],
                             item["result"], item["overtime"],
                             item["process_status"]),
                        )
                    ledger_key = "%d-%s" % (year, half)
                    ledger_note = note or ("%d 案例整卷·%s"
                                           % (year, "上午卷" if half == "A" else "下午卷"))
                    ledger = conn.execute(
                        "SELECT id FROM practice_sessions WHERE baseline_half = ?",
                        (ledger_key,),
                    ).fetchone()
                    if ledger:
                        conn.execute(
                            "UPDATE practice_sessions SET day = ?,"
                            " source = 'real_exam', category = 'mixed',"
                            " attempted = ?, correct = ?, abandoned = ?,"
                            " overtime = ?, minutes = ?, note = ? WHERE id = ?",
                            (day, answered, correct, skipped, overtime, minutes,
                             ledger_note, ledger["id"]),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO practice_sessions"
                            " (day, source, category, attempted, correct,"
                            "  abandoned, overtime, minutes, note, baseline_half,"
                            "  created_at)"
                            " VALUES (?, 'real_exam', 'mixed', ?, ?, ?, ?, ?, ?, ?, ?)",
                            (day, answered, correct, skipped, overtime, minutes,
                             ledger_note, ledger_key, stamp),
                        )
                row = conn.execute(
                    "SELECT r.*, p.sha256 AS photo_sha FROM baseline_runs r"
                    " LEFT JOIN photos p ON p.id = r.photo_id WHERE r.id = ?",
                    (run_id,),
                ).fetchone()
                return {
                    "id": row["id"],
                    "year": row["year"],
                    "half": row["half"],
                    "day": row["day"],
                    "minutes": row["minutes"],
                    "answered": row["answered"],
                    "correct": row["correct"],
                    "skipped": row["skipped"],
                    "overtime": row["overtime"],
                    "items_done": row["items_done"],
                    "note": row["note"],
                    "photo": self._photo_urls(row["photo_sha"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
            finally:
                conn.close()

    def delete_baseline(self, half, year):
        """Remove one half and its ledger row; returns whether it existed."""
        half = str(half or "").upper()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        "DELETE FROM baseline_runs WHERE year = ? AND half = ?",
                        (int(year), half),
                    )
                    conn.execute(
                        "DELETE FROM practice_sessions WHERE baseline_half = ?",
                        ("%d-%s" % (int(year), half),),
                    )
                    # A deleted half is going to be re-recorded; stale
                    # no_time/no_idea labels must not survive into the redo.
                    conn.execute(
                        "DELETE FROM baseline_triage WHERE year = ? AND half = ?",
                        (int(year), half),
                    )
                return cur.rowcount > 0
            finally:
                conn.close()

    # -- mock papers ------------------------------------------------------

    @staticmethod
    def _mock_run_dict(row):
        return {
            "id": row["id"],
            "year": row["year"],
            "half": row["half"],
            "day": row["day"],
            "minutes": row["minutes"],
            "status": row["status"],
            "note": row["note"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _mock_item_dict(row):
        return {
            "qid": row["qid"],
            "seq": row["seq"],
            "mark": row["mark"],
            "result": row["result"],
            "seconds": row["seconds"],
            "note": row["note"],
        }

    def start_mock_run(self, year, half, day, qids, minutes=180):
        """Create one mock paper and its empty per-question rows."""
        stamp = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO mock_runs"
                        " (year, half, day, minutes, status, started_at,"
                        "  created_at, updated_at)"
                        " VALUES (?, ?, ?, ?, 'running', ?, ?, ?)",
                        (int(year), half, str(day), int(minutes),
                         stamp, stamp, stamp),
                    )
                    run_id = cur.lastrowid
                    conn.executemany(
                        "INSERT INTO mock_items (run_id, qid, seq, updated_at)"
                        " VALUES (?, ?, ?, ?)",
                        [(run_id, qid, seq + 1, stamp)
                         for seq, qid in enumerate(qids)],
                    )
            finally:
                conn.close()
        return self.mock_run(run_id)

    def mock_run(self, run_id):
        """One paper with its 25 rows, or None when the id is unknown."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM mock_runs WHERE id = ?", (int(run_id),)
            ).fetchone()
            if row is None:
                return None
            items = [
                self._mock_item_dict(item)
                for item in conn.execute(
                    "SELECT * FROM mock_items WHERE run_id = ? ORDER BY seq",
                    (int(run_id),),
                )
            ]
        finally:
            conn.close()
        run = self._mock_run_dict(row)
        run["items"] = items
        return run

    def recent_mock_runs(self, limit=10):
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM mock_runs ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        finally:
            conn.close()
        return [self._mock_run_dict(row) for row in rows]

    def update_mock_item(self, run_id, seq, fields):
        """Patch one row.  Only the keys present in ``fields`` are written."""
        allowed = {"mark", "result", "seconds", "note"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError("未知字段：%s" % ", ".join(sorted(unknown)))
        values = {}
        if "mark" in fields:
            mark = fields["mark"]
            if mark not in (None, "", "A", "B", "C"):
                raise ValueError("标记只能是 A / B / C")
            values["mark"] = mark or None
        if "result" in fields:
            result = fields["result"]
            if result not in (None, "", "correct", "wrong", "skipped"):
                raise ValueError("结果只能是 对 / 错 / 弃")
            values["result"] = result or None
        if "seconds" in fields:
            seconds = fields["seconds"]
            if seconds in (None, ""):
                values["seconds"] = None
            else:
                try:
                    seconds = float(seconds)
                except (TypeError, ValueError):
                    raise ValueError("用时必须是秒数")
                values["seconds"] = max(0.0, min(seconds, 7200.0))
        if "note" in fields:
            values["note"] = str(fields["note"] or "").strip()[:NOTE_MAX]
        stamp = now_iso()
        values["updated_at"] = stamp
        assignments = ", ".join("%s = ?" % key for key in values)
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        "UPDATE mock_items SET " + assignments
                        + " WHERE run_id = ? AND seq = ?",
                        (*values.values(), int(run_id), int(seq)),
                    )
                    if cur.rowcount == 0:
                        raise ValueError("这道题不在本次模拟里")
                    conn.execute(
                        "UPDATE mock_runs SET updated_at = ? WHERE id = ?",
                        (stamp, int(run_id)),
                    )
            finally:
                conn.close()
        return self.mock_run(run_id)

    def finish_mock_run(self, run_id, note=None):
        stamp = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    if note is None:
                        cur = conn.execute(
                            "UPDATE mock_runs SET status = 'done',"
                            " finished_at = ?, updated_at = ? WHERE id = ?",
                            (stamp, stamp, int(run_id)),
                        )
                    else:
                        cur = conn.execute(
                            "UPDATE mock_runs SET status = 'done',"
                            " finished_at = ?, updated_at = ?, note = ?"
                            " WHERE id = ?",
                            (stamp, stamp, str(note)[:NOTE_MAX], int(run_id)),
                        )
                    if cur.rowcount == 0:
                        raise ValueError("模拟记录不存在")
            finally:
                conn.close()
        return self.mock_run(run_id)

    def delete_mock_run(self, run_id):
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        "DELETE FROM mock_runs WHERE id = ?", (int(run_id),)
                    )
                return cur.rowcount > 0
            finally:
                conn.close()

    # -- AI Q&A -----------------------------------------------------------

    @staticmethod
    def _qa_message_dict(row):
        try:
            sources = json.loads(row["sources"]) if row["sources"] else {}
        except (TypeError, ValueError):
            sources = {}
        return {
            "id": row["id"],
            "role": row["role"],
            "content": row["content"],
            "sources": sources if isinstance(sources, dict) else {},
            "cached": bool(row["cached"]),
            "model": row["model"],
            "prompt_tokens": row["prompt_tokens"],
            "completion_tokens": row["completion_tokens"],
            "at": row["created_at"],
        }

    def qa_history(self, qid):
        qid = (qid or "").strip().upper()
        if not qid:
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT m.* FROM qa_messages m"
                " JOIN qa_threads t ON t.id = m.thread_id"
                " WHERE t.qid = ? ORDER BY m.id",
                (qid,),
            ).fetchall()
        finally:
            conn.close()
        return [self._qa_message_dict(row) for row in rows]

    def qa_add_exchange(self, qid, question, answer, sources=None,
                        cache_key="", cached=False, model="",
                        prompt_tokens=0, completion_tokens=0, now=None):
        """Append one question/answer pair; returns the whole thread."""
        qid = (qid or "").strip().upper()
        if not qid:
            raise ValueError("缺题号")
        stamp = now_iso(now)
        payload = json.dumps(sources or {}, ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    row = conn.execute(
                        "SELECT id FROM qa_threads WHERE qid = ?", (qid,)
                    ).fetchone()
                    if row:
                        thread_id = row["id"]
                        conn.execute(
                            "UPDATE qa_threads SET updated_at = ? WHERE id = ?",
                            (stamp, thread_id),
                        )
                    else:
                        cur = conn.execute(
                            "INSERT INTO qa_threads (qid, created_at, updated_at)"
                            " VALUES (?, ?, ?)",
                            (qid, stamp, stamp),
                        )
                        thread_id = cur.lastrowid
                    conn.execute(
                        "INSERT INTO qa_messages (thread_id, role, content,"
                        " sources, cache_key, cached, model, created_at)"
                        " VALUES (?, 'user', ?, '', '', 0, '', ?)",
                        (thread_id, question, stamp),
                    )
                    conn.execute(
                        "INSERT INTO qa_messages (thread_id, role, content,"
                        " sources, cache_key, cached, model, prompt_tokens,"
                        " completion_tokens, created_at)"
                        " VALUES (?, 'assistant', ?, ?, ?, ?, ?, ?, ?, ?)",
                        (thread_id, answer, payload, cache_key,
                         int(bool(cached)), model, int(prompt_tokens or 0),
                         int(completion_tokens or 0), stamp),
                    )
            finally:
                conn.close()
        return self.qa_history(qid)

    def qa_cached(self, cache_key, days=30, now=None):
        """Latest stored answer for the same question + context, if fresh."""
        if not cache_key:
            return None
        moment = now or datetime.now().astimezone()
        cutoff = (moment - timedelta(days=max(1, int(days or 30)))
                  ).isoformat(timespec="seconds")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM qa_messages WHERE role = 'assistant'"
                " AND cache_key = ? AND created_at >= ?"
                " ORDER BY id DESC LIMIT 1",
                (str(cache_key), cutoff),
            ).fetchone()
        finally:
            conn.close()
        return self._qa_message_dict(row) if row else None

    def qa_calls_today(self, now=None):
        """Successful paid calls today; cached answers do not count."""
        day = _local_day(now)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM qa_messages"
                " WHERE role = 'assistant' AND cached = 0"
                " AND created_at LIKE ?",
                (day + "%",),
            ).fetchone()
        finally:
            conn.close()
        return int(row["n"] if row else 0)

    def qa_clear(self, qid):
        qid = (qid or "").strip().upper()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        "DELETE FROM qa_threads WHERE qid = ?", (qid,)
                    )
                return cur.rowcount > 0
            finally:
                conn.close()

    # -- day-1 knowledge papers (objective scoring) -----------------------

    @staticmethod
    def _knowledge_dict(row):
        if not row:
            return None

        def load(value):
            try:
                return json.loads(value) if value else {}
            except (TypeError, ValueError):
                return {}

        return {
            "id": row["id"],
            "paper": row["paper"],
            "day": row["day"],
            "created_at": row["created_at"],
            "score": row["score"],
            "max_score": row["max_score"],
            "answered": row["answered"],
            "correct": row["correct"],
            "single_correct": row["single_correct"],
            "single_total": row["single_total"],
            "multi_correct": row["multi_correct"],
            "multi_total": row["multi_total"],
            "answers": load(row["answers"]),
            "note": row["note"],
        }

    def add_knowledge_run(self, paper, score, max_score, answered, correct,
                          single_correct, single_total, multi_correct,
                          multi_total, answers=None, note="", day=None,
                          now=None):
        """Store one submitted knowledge paper (objective score)."""
        paper = str(paper or "").strip().upper()
        if not paper:
            raise ValueError("缺少试卷编号")
        day = str(day or _local_day(now))[:10]
        try:
            datetime.fromisoformat(day)
        except ValueError:
            raise ValueError("日期应为 YYYY-MM-DD")
        stamp = now_iso(now)
        clean_answers = {}
        for qid, value in (answers or {}).items():
            key = str(qid).strip().upper()
            text = str(value or "").strip().upper()
            if key and text:
                clean_answers[key] = text
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO knowledge_runs"
                        " (paper, day, created_at, score, max_score, answered,"
                        "  correct, single_correct, single_total,"
                        "  multi_correct, multi_total, answers, note)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (paper, day, stamp, int(score), int(max_score),
                         int(answered), int(correct), int(single_correct),
                         int(single_total), int(multi_correct),
                         int(multi_total),
                         json.dumps(clean_answers, ensure_ascii=False),
                         _clean_note(note) or ""),
                    )
                    row = conn.execute(
                        "SELECT * FROM knowledge_runs WHERE id = ?",
                        (cur.lastrowid,),
                    ).fetchone()
                return self._knowledge_dict(row)
            finally:
                conn.close()

    def list_knowledge_runs(self, limit=20):
        limit = max(1, min(int(limit or 20), 200))
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM knowledge_runs ORDER BY day DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        finally:
            conn.close()
        return [self._knowledge_dict(row) for row in rows]

    def knowledge_run(self, run_id):
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM knowledge_runs WHERE id = ?", (int(run_id),)
            ).fetchone()
        finally:
            conn.close()
        return self._knowledge_dict(row)

    def delete_knowledge_run(self, run_id):
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        "DELETE FROM knowledge_runs WHERE id = ?", (int(run_id),)
                    )
                return cur.rowcount > 0
            finally:
                conn.close()

    # -- backup / restore -------------------------------------------------

    def _snapshot_db(self, dest):
        conn = self._connect()
        target = sqlite3.connect(dest)
        try:
            conn.backup(target)
        finally:
            target.close()
            conn.close()

    # -- external WeChat daily homework ------------------------------------

    @staticmethod
    def _ext_dict(row):
        if not row:
            return None
        item = dict(row)
        for key in ("question_images", "answer_images"):
            try:
                item[key] = json.loads(item.get(key) or "[]")
            except (TypeError, ValueError):
                item[key] = []
        return item

    def next_ext_qid(self, day):
        """`W2026-11-19-1`, `-2`, ... never reusing a deleted sequence."""
        conn = self._connect()
        try:
            for seq in range(1, 1000):
                qid = "W%s-%d" % (str(day), seq)
                found = conn.execute(
                    "SELECT 1 FROM ext_questions WHERE qid = ?", (qid,)
                ).fetchone()
                if not found:
                    return qid
        finally:
            conn.close()
        raise ValueError("这一天的外题编号用完了")

    def add_ext_question(self, row):
        qid = str(row.get("qid") or "").strip().upper()
        if not qid:
            raise ValueError("外题缺少题号")
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO ext_questions"
                    " (qid, day, title, kind, source, question_images,"
                    "  answer_images, question_text, answer_text, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        qid,
                        str(row.get("day") or ""),
                        str(row.get("title") or ""),
                        str(row.get("kind") or "case"),
                        str(row.get("source") or "wechat"),
                        json.dumps(row.get("question_images") or [], ensure_ascii=False),
                        json.dumps(row.get("answer_images") or [], ensure_ascii=False),
                        str(row.get("question_text") or ""),
                        str(row.get("answer_text") or ""),
                        now_iso(),
                    ),
                )
                found = conn.execute(
                    "SELECT * FROM ext_questions WHERE qid = ?", (qid,)
                ).fetchone()
        finally:
            conn.close()
        return self._ext_dict(found)

    def ext_question(self, qid):
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM ext_questions WHERE qid = ?",
                (str(qid or "").strip().upper(),),
            ).fetchone()
        finally:
            conn.close()
        return self._ext_dict(row)

    def mark_ext_result(self, qid, result, now=None):
        """Record one homework group's outcome; empty result clears the mark."""
        qid = str(qid or "").strip().upper()
        result = str(result or "").strip().lower()
        if result and result not in EXT_RESULTS:
            raise ValueError("未知结果：%s" % result)
        item = self.ext_question(qid)
        if not item:
            return None
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "UPDATE ext_questions SET result = ?, done_at = ?"
                    " WHERE qid = ?",
                    (result, now_iso(now) if result else None, qid),
                )
                row = conn.execute(
                    "SELECT * FROM ext_questions WHERE qid = ?", (qid,)
                ).fetchone()
        finally:
            conn.close()
        return self._ext_dict(row)

    def ext_summary(self, start=None, end=None):
        """Daily-homework result counts for the home screen and reports.

        `total` / `pending` / `latest_day` always describe the whole bank;
        the four result buckets only count completions inside [start, end]
        when a range is given, so a saved report cannot count a later day.
        """
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT day, result, done_at FROM ext_questions"
                " WHERE source = 'wechat' ORDER BY day"
            ).fetchall()
        finally:
            conn.close()
        counts = {key: 0 for key in EXT_RESULTS}
        for row in rows:
            result = row["result"] or ""
            if not result:
                continue
            if start and end:
                done_day = (row["done_at"] or "")[:10]
                if not done_day or not (start <= done_day <= end):
                    continue
            if result in counts:
                counts[result] += 1
        return {
            "total": len(rows),
            "done": sum(counts.values()),
            "pending": sum(1 for row in rows if not row["result"]),
            "latest_day": rows[-1]["day"] if rows else "",
            **counts,
        }

    def ext_questions(self, days=None, limit=200, unprinted=False, source=None):
        sql = "SELECT * FROM ext_questions WHERE 1 = 1"
        args = []
        if days:
            sql += " AND day >= ?"
            args.append(str(days))
        if unprinted:
            sql += " AND printed_at IS NULL"
        if source:
            sql += " AND source = ?"
            args.append(str(source))
        # Newest day first, but keep the import order inside one day so a
        # 25-question paper prints C01 -> C25.
        sql += " ORDER BY day DESC, id ASC LIMIT ?"
        args.append(max(1, min(int(limit or 200), 1000)))
        conn = self._connect()
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
        return [self._ext_dict(row) for row in rows]

    def mark_ext_printed(self, qids):
        qids = [str(qid).strip().upper() for qid in qids or [] if qid]
        if not qids:
            return 0
        marks = ",".join("?" for _ in qids)
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE ext_questions SET printed_at = ?"
                    " WHERE qid IN (%s)" % marks,
                    [now_iso()] + qids,
                )
                return cur.rowcount
        finally:
            conn.close()

    def delete_ext_question(self, qid):
        qid = str(qid or "").strip().upper()
        item = self.ext_question(qid)
        if not item:
            return None
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM ext_questions WHERE qid = ?", (qid,))
        finally:
            conn.close()
        return item

    def backup(self, dest=None):
        """Consistent SQLite snapshot plus attachments, in one zip."""
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = Path(dest) if dest else self.backup_dir / ("wrongbook-%s.zip" % stamp)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "wrongbook.db"
            self._snapshot_db(snap)
            counts = self.stats()
            originals = list((self.root / "attachments" / "orig").rglob("*.jpg"))
            reports = self.root / "reports"
            report_files = (
                sorted(reports.glob("*.md")) + sorted(reports.glob("*.json"))
                if reports.exists() else []
            )
            with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(snap, "wrongbook.db")
                for extra in ("settings.json", "plan.json"):
                    path = self.root / extra
                    if path.exists():
                        zf.write(path, extra)
                for path in report_files:
                    zf.write(path, path.relative_to(self.root).as_posix())
                for kind in ("orig", "thumb"):
                    folder = self.root / "attachments" / kind
                    if not folder.exists():
                        continue
                    for path in sorted(folder.rglob("*.jpg")):
                        zf.write(path, path.relative_to(self.root).as_posix())
                ext = self.root / "ext"
                ext_files = (
                    [path for path in sorted(ext.rglob("*")) if path.is_file()]
                    if ext.exists() else []
                )
                for path in ext_files:
                    zf.write(path, path.relative_to(self.root).as_posix())
                zf.writestr(
                    "manifest.json",
                    json.dumps(
                        {
                            "app": "岩土错题本",
                            "version": 1,
                            "created_at": now_iso(),
                            "attempts": counts["total"],
                            "photos": len(originals),
                            "reports": len(report_files),
                            "ext_images": len(ext_files),
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                )
        return dest

    @staticmethod
    def restore_from_zip(zip_path, data_dir):
        """Replace the store under `data_dir` with the archive's contents.

        The current data is backed up first; a corrupt archive never touches it.
        """
        zip_path = Path(zip_path)
        data_dir = Path(data_dir)
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
            if "wrongbook.db" not in names:
                raise ValueError("压缩包里没有 wrongbook.db")
            bad = [n for n in names if n.startswith("/") or ".." in Path(n).parts]
            if bad:
                raise ValueError("压缩包含非法路径：%s" % bad[0])

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            with zipfile.ZipFile(zip_path) as zf:
                for name in zf.namelist():
                    if name.endswith("/"):
                        continue
                    target = tmp / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(name) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)

            db = tmp / "wrongbook.db"
            conn = sqlite3.connect(db)
            try:
                check = conn.execute("PRAGMA integrity_check").fetchone()[0]
                if check != "ok":
                    raise ValueError("备份数据库损坏：%s" % check)
                attempts = conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
                photos = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
            finally:
                conn.close()

            safety = None
            if (data_dir / "wrongbook.db").exists():
                safety = Store(data_dir).backup()

            data_dir.mkdir(parents=True, exist_ok=True)
            # A stale WAL must never replay onto the restored file: clear it
            # before the snapshot lands.
            for extra in ("wrongbook.db-wal", "wrongbook.db-shm"):
                try:
                    (data_dir / extra).unlink()
                except OSError:
                    pass
            shutil.copy2(db, data_dir / "wrongbook.db")
            for extra in ("settings.json", "plan.json"):
                if (tmp / extra).exists():
                    shutil.copy2(tmp / extra, data_dir / extra)
            reports = data_dir / "reports"
            if (tmp / "reports").exists():
                if reports.exists():
                    shutil.rmtree(reports)
                shutil.copytree(tmp / "reports", reports)
            attach = data_dir / "attachments"
            if attach.exists():
                shutil.rmtree(attach)
            if (tmp / "attachments").exists():
                shutil.copytree(tmp / "attachments", attach)
            ext = data_dir / "ext"
            if ext.exists():
                shutil.rmtree(ext)
            if (tmp / "ext").exists():
                shutil.copytree(tmp / "ext", ext)
        return {
            "attempts": attempts,
            "photos": photos,
            "safety_backup": str(safety) if safety else None,
        }
