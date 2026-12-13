"""SQLite persistence for chats, tasks and their event transcripts.

Modelled on KISS Sorcar's ``sorcar.db`` (``task_history`` + ``events``), with
one difference: streaming token deltas are never stored. Only transcript-level
events (tool calls, results, usage, continuations, the final result) are
written, so a single locked connection is plenty and no background writer
thread is needed.
"""

import json
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from familiar.attachments import EXTRACTED
from familiar.config import home_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    id TEXT PRIMARY KEY,
    created REAL NOT NULL,
    work_dir TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL REFERENCES chats(id),
    created REAL NOT NULL,
    finished REAL,
    task TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '',
    success INTEGER,
    reason TEXT NOT NULL DEFAULT 'running',
    model TEXT NOT NULL DEFAULT '',
    work_dir TEXT NOT NULL,
    steps INTEGER NOT NULL DEFAULT 0,
    sessions INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    elapsed REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    seq INTEGER NOT NULL,
    ts REAL NOT NULL,
    type TEXT NOT NULL,
    data TEXT NOT NULL,
    UNIQUE (task_id, seq)
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS folders (
    path TEXT PRIMARY KEY,
    opened REAL NOT NULL DEFAULT 0,
    forgotten REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tasks_chat ON tasks (chat_id, created);
CREATE INDEX IF NOT EXISTS idx_chats_work_dir ON chats (work_dir, created);
CREATE INDEX IF NOT EXISTS idx_events_type ON events (type, ts);
"""

# Columns added after the first release, created on older databases by ``_migrate``.
ADDED_COLUMNS = {
    "chats": (("branch", "TEXT NOT NULL DEFAULT ''"), ("base", "TEXT NOT NULL DEFAULT ''")),
    "tasks": (("attachments", "TEXT NOT NULL DEFAULT '[]'"), ("cost", "REAL NOT NULL DEFAULT 0"),
              ("parent_id", "TEXT NOT NULL DEFAULT ''"), ("plan", "TEXT NOT NULL DEFAULT ''"),
              # "<pid>:<start time>" of the Familiar process running it: a task left unfinished by a crash is
              # told from one a terminal's `fam run` is working on now (processes.owner_alive).
              ("owner", "TEXT NOT NULL DEFAULT ''"),
              ("mode", "TEXT NOT NULL DEFAULT ''"), ("effort", "TEXT NOT NULL DEFAULT ''"),
              # What the program could vouch for when the task ended (agent/checks.py): verified, unverified,
              # failing or n/a. ``success`` stays the model's own word; "" on tasks from before this column.
              ("verdict", "TEXT NOT NULL DEFAULT ''"),
              # What an unfinished task leaves for the one that continues it, as JSON: ``notes`` (complete, where
              # ``result`` is clipped in the chat history) and ``steers`` (what the user said meanwhile). One
              # column for all such state: later keys are listed in docs/harness-plan.md section 10.
              ("state", "TEXT NOT NULL DEFAULT ''"),
              ("continues", "TEXT NOT NULL DEFAULT ''")),  # the unfinished task this one picks up
}

STREAMING_EVENTS = frozenset({"reasoning_delta", "content_delta", "tool_output"})
HISTORY_LIMIT = 5
# Runs of CJK characters and runs of other word characters: "没用dateutil" is two terms, not one.
SEARCH_TERM = re.compile(r"[㐀-鿿豈-﫿]+|[^\W㐀-鿿豈-﫿]+")


def search_terms(query: str) -> list[str]:
    return SEARCH_TERM.findall(query)


_OWNER = ""


def _owner() -> str:
    """This process as a task's owner (``processes.process_owner``), worked out once."""
    global _OWNER
    if not _OWNER:
        from familiar.processes import process_owner

        _OWNER = process_owner()
    return _OWNER


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _normalize_dir(work_dir: str | Path) -> str:
    return str(Path(work_dir).resolve())


@dataclass
class TaskRecord:
    """One row of ``tasks``."""

    id: str
    chat_id: str
    created: float
    finished: float | None
    task: str
    result: str
    success: bool | None
    reason: str
    model: str
    work_dir: str
    steps: int
    sessions: int
    total_tokens: int
    elapsed: float
    attachments: list[dict[str, Any]] = field(default_factory=list)  # ``Attachment.to_dict()`` entries
    cost: float = 0.0  # USD, 0 for local models
    parent_id: str = ""  # set on a sub-agent's task: its caller
    plan: str = ""  # the last plan the model recorded, as a checklist
    mode: str = ""  # the actual project/Chat mode, including Auto's choice; "" for tasks before modes were kept
    effort: str = ""  # the effort selected when this task started; switches are recorded as events
    verdict: str = ""  # the program's own judgement of the result, beside the model's ``success``
    state: dict[str, Any] = field(default_factory=dict)  # what an unfinished task left to continue from
    continues: str = ""  # the id of the unfinished task this one continues


@dataclass
class ChatRecord:
    """One row of ``chats`` plus a summary of its tasks."""

    id: str
    created: float
    work_dir: str
    title: str
    task_count: int
    last_task: str
    last_reason: str
    branch: str = ""
    base: str = ""
    updated: float = 0.0  # when its last task started (or the chat was created): the order of a project's chats
    subtask_count: int = 0  # sub-agent runs (Task, readers) under its tasks
    last_verdict: str = ""  # the program's verdict on its last task


def _state(text: str) -> dict[str, Any]:
    try:
        found = json.loads(text) if text else {}
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _task_record(r: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        r["id"], r["chat_id"], r["created"], r["finished"], r["task"], r["result"],
        None if r["success"] is None else bool(r["success"]), r["reason"], r["model"],
        r["work_dir"], r["steps"], r["sessions"], r["total_tokens"], r["elapsed"],
        json.loads(r["attachments"] or "[]"), r["cost"], r["parent_id"], r["plan"], r["mode"], r["effort"],
        r["verdict"], _state(r["state"]), r["continues"],
    )


def _database_path() -> Path:
    """``familiar.db``; the ``localagent.db`` of versions before the rename is moved over once, WAL included.

    While an older process still has it open, Windows refuses the move and the old file keeps being used.
    """
    path = home_dir() / "familiar.db"
    old = path.with_name("localagent.db")
    if path.exists() or not old.exists():
        return path
    try:
        old.rename(path)
    except OSError:
        return old
    for suffix in ("-wal", "-shm"):  # the write-ahead log holds committed pages the file may not have yet
        side = old.with_name(old.name + suffix)
        if side.exists():
            side.rename(path.with_name(path.name + suffix))
    return path


class Store:
    """Thread-safe access to the Familiar database."""

    def __init__(self, path: Path | None = None):
        self.path = path or _database_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=30000")
        self._db.executescript(SCHEMA)
        self._migrate()
        self._seq: dict[str, int] = {}
        self._folder_clock = 0.0

    def _migrate(self) -> None:
        for table, columns in ADDED_COLUMNS.items():
            existing = {row["name"] for row in self._db.execute(f"PRAGMA table_info({table})")}
            for name, definition in columns:
                if name not in existing:
                    try:
                        self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                    except sqlite3.OperationalError:  # another process added it first
                        pass
        # Build old rows once, atomically with the triggers, including when another process opens the store.
        self._db.execute("BEGIN IMMEDIATE")
        if self._db.execute("SELECT 1 FROM sqlite_master WHERE name = 'tasks_fts'").fetchone() is None:
            self._db.execute("CREATE VIRTUAL TABLE tasks_fts USING fts5("
                             "task, result, content='tasks', content_rowid='rowid', tokenize='trigram')")
            self._db.execute("""CREATE TRIGGER tasks_fts_insert AFTER INSERT ON tasks BEGIN
                INSERT INTO tasks_fts(rowid, task, result) VALUES (new.rowid, new.task, new.result);
            END""")
            self._db.execute("""CREATE TRIGGER tasks_fts_delete AFTER DELETE ON tasks BEGIN
                INSERT INTO tasks_fts(tasks_fts, rowid, task, result)
                    VALUES ('delete', old.rowid, old.task, old.result);
            END""")
            self._db.execute("""CREATE TRIGGER tasks_fts_update AFTER UPDATE OF task, result ON tasks BEGIN
                INSERT INTO tasks_fts(tasks_fts, rowid, task, result)
                    VALUES ('delete', old.rowid, old.task, old.result);
                INSERT INTO tasks_fts(rowid, task, result) VALUES (new.rowid, new.task, new.result);
            END""")
            self._db.execute("INSERT INTO tasks_fts(tasks_fts) VALUES ('rebuild')")
        self._db.execute("COMMIT")

    def set_chat_branch(self, chat_id: str, branch: str, base: str) -> None:
        """Record the git branch a chat works on and the branch it came from."""
        with self._lock:
            self._db.execute("UPDATE chats SET branch = ?, base = ? WHERE id = ?", (branch, base, chat_id))

    def set_title(self, chat_id: str, title: str) -> None:
        with self._lock:
            self._db.execute("UPDATE chats SET title = ? WHERE id = ?", (title[:200], chat_id))

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def new_chat(self, work_dir: str | Path, title: str = "") -> str:
        """Create a chat for *work_dir* and return its id."""
        chat_id = _new_id()
        with self._lock:
            self._db.execute(
                "INSERT INTO chats (id, created, work_dir, title) VALUES (?, ?, ?, ?)",
                (chat_id, time.time(), _normalize_dir(work_dir), title[:200]),
            )
        return chat_id

    def chat_exists(self, chat_id: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM chats WHERE id = ?", (chat_id,)).fetchone() is not None

    def chat(self, chat_id: str) -> ChatRecord | None:
        """One chat with its task summary, or ``None``."""
        for record in self.list_chats(limit=1, chat_id=chat_id):
            return record
        return None

    def recent_folders(self, limit: int = 20) -> list[str]:
        """Folders opened in the UI or worked on by a chat, most recent first.

        A folder the user removed from the list stays out of it until it is opened or used again.
        """
        return [path for path, _ in self.folder_activity(limit)]

    def opened_folders(self) -> list[str]:
        """Every explicitly opened project, including those hidden from the recent list."""
        with self._lock:
            return [r["path"] for r in self._db.execute("SELECT path FROM folders WHERE opened > 0").fetchall()]

    def folder_activity(self, limit: int = 20) -> list[tuple[str, float]]:
        """``recent_folders`` with when each was last opened or used."""
        with self._lock:
            rows = self._db.execute(
                """
                SELECT used.path, MAX(used.at) AS last FROM (
                    SELECT path, opened AS at FROM folders
                    UNION ALL SELECT work_dir, created FROM chats
                ) used LEFT JOIN folders f ON f.path = used.path
                GROUP BY used.path HAVING last > COALESCE(MAX(f.forgotten), 0)
                ORDER BY last DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [(r["path"], r["last"]) for r in rows]

    def delete_chat(self, chat_id: str) -> int:
        """Delete a chat with its tasks (sub-agent runs included) and their events; return the task count.

        Attachments are left alone: they are content-addressed and shared between chats.
        """
        with self._lock:
            tasks = [r["id"] for r in self._db.execute("SELECT id FROM tasks WHERE chat_id = ?", (chat_id,))]
            self._db.execute("BEGIN")
            try:
                for task_id in tasks:
                    self._db.execute("DELETE FROM events WHERE task_id = ?", (task_id,))
                self._db.execute("DELETE FROM tasks WHERE chat_id = ?", (chat_id,))
                self._db.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
                self._db.execute("DELETE FROM settings WHERE key = ?", (f"effort:{chat_id}",))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            for task_id in tasks:
                self._seq.pop(task_id, None)
        return len(tasks)

    def orphaned_chats(self) -> list[ChatRecord]:
        """Chats whose folder no longer exists, newest first: the project was deleted or moved.

        A folder that is only unreachable for now (an unplugged disk, a network home whose login
        expired) looks the same, which is why these are offered for deletion and never deleted on sight.
        """
        return [c for c in self.list_chats(limit=-1) if not Path(c.work_dir).is_dir()]

    def attachments_in_use(self) -> set[str]:
        """Ids of the attachments that some task still refers to."""
        with self._lock:
            rows = self._db.execute("SELECT attachments FROM tasks").fetchall()
        return {a["id"] for r in rows for a in json.loads(r["attachments"] or "[]") if a.get("id")}

    def placed_attachments(self, chat_id: str) -> set[str]:
        """Where this chat's tasks copied attachments, relative to their workspace (``.la-attachments/...``).

        Read back from the ``task_start`` and ``steer`` events, which record each copy's path; a PDF's
        extracted text sits beside it as ``<path>.txt``, and so does a Word, Excel or PowerPoint file's.
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT e.data FROM events e JOIN tasks t ON t.id = e.task_id "
                "WHERE t.chat_id = ? AND e.type IN ('task_start', 'steer')", (chat_id,)).fetchall()
        paths: set[str] = set()
        for row in rows:
            for attachment in json.loads(row["data"]).get("attachments") or []:
                if attachment.get("path"):
                    paths.add(attachment["path"])
                    if attachment.get("kind") in EXTRACTED:
                        paths.add(attachment["path"] + ".txt")
        return paths

    def known_folders(self) -> set[str]:
        """Every folder Familiar has a record of: opened in the UI (removed from the list or not), or a chat's."""
        with self._lock:
            rows = self._db.execute("SELECT path FROM folders UNION SELECT work_dir FROM chats").fetchall()
        return {r[0] for r in rows}

    def delete_folder_record(self, path: str | Path) -> None:
        """Drop a folder from the table of opened and removed folders (``forget_folder`` only hides it)."""
        with self._lock:
            self._db.execute("DELETE FROM folders WHERE path = ?", (_normalize_dir(path),))

    def settings(self) -> dict[str, Any]:
        """The page's own settings (model per folder, thinking, cloud, review…), as they were stored.

        They live here and not in the page's storage because the desktop window opens on a new port every
        start, and browser storage is per origin: whatever the page saved last time would be unreachable.
        """
        with self._lock:
            rows = self._db.execute("SELECT key, value FROM settings").fetchall()
        found = {}
        for row in rows:
            try:
                found[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                continue  # hand-edited into something that is not JSON: ignore that one
        return found

    def save_settings(self, values: dict[str, Any]) -> None:
        """Store settings by key; a value of ``None`` removes the key."""
        with self._lock:
            for key, value in values.items():
                if value is None:
                    self._db.execute("DELETE FROM settings WHERE key = ?", (key,))
                else:
                    self._db.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, json.dumps(value)),
                    )

    def open_folder(self, path: str | Path) -> None:
        """Record that the UI opened *path*, which puts it first in ``recent_folders``."""
        self._mark_folder(path, "opened")

    def forget_folder(self, path: str | Path) -> None:
        """Take *path* off the recent list (its chats are kept)."""
        self._mark_folder(path, "forgotten")

    def _mark_folder(self, path: str | Path, column: str) -> None:
        with self._lock:
            # Strictly increasing, so opening a folder right after removing it (same clock tick) still shows it.
            self._folder_clock = max(time.time(), self._folder_clock + 1e-6)
            self._db.execute(
                f"INSERT INTO folders (path, {column}) VALUES (?, ?) "
                f"ON CONFLICT(path) DO UPDATE SET {column} = excluded.{column}",
                (_normalize_dir(path), self._folder_clock),
            )

    def latest_chat(self, work_dir: str | Path) -> str | None:
        """The most recently created chat for *work_dir*, if any."""
        with self._lock:
            row = self._db.execute(
                "SELECT id FROM chats WHERE work_dir = ? ORDER BY created DESC, rowid DESC LIMIT 1",
                (_normalize_dir(work_dir),),
            ).fetchone()
        return row["id"] if row else None

    def list_chats(self, work_dir: str | Path | None = None, limit: int = 20,
                   chat_id: str | None = None) -> list[ChatRecord]:
        """Recent chats, newest first, optionally only those for *work_dir* (or the one with *chat_id*)."""
        if chat_id is not None:
            where, params = "WHERE c.id = ?", [chat_id]
        elif work_dir:
            where, params = "WHERE c.work_dir = ?", [_normalize_dir(work_dir)]
        else:
            where, params = "", []
        with self._lock:
            rows = self._db.execute(
                f"""
                SELECT c.id, c.created, c.work_dir, c.title, c.branch, c.base,
                       (SELECT COUNT(*) FROM tasks t WHERE t.chat_id = c.id AND t.parent_id = '') AS task_count,
                       (SELECT t.task FROM tasks t WHERE t.chat_id = c.id AND t.parent_id = ''
                         ORDER BY t.created DESC, t.rowid DESC LIMIT 1) AS last_task,
                       (SELECT t.reason FROM tasks t WHERE t.chat_id = c.id AND t.parent_id = ''
                         ORDER BY t.created DESC, t.rowid DESC LIMIT 1) AS last_reason,
                       (SELECT t.verdict FROM tasks t WHERE t.chat_id = c.id AND t.parent_id = ''
                         ORDER BY t.created DESC, t.rowid DESC LIMIT 1) AS last_verdict,
                       COALESCE((SELECT MAX(t.created) FROM tasks t WHERE t.chat_id = c.id AND t.parent_id = ''),
                                c.created) AS updated,
                       (SELECT COUNT(*) FROM tasks t WHERE t.chat_id = c.id AND t.parent_id != '') AS subtask_count
                FROM chats c {where}
                ORDER BY c.created DESC, c.rowid DESC LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
        return [ChatRecord(r["id"], r["created"], r["work_dir"], r["title"], r["task_count"],
                           r["last_task"] or "", r["last_reason"] or "", r["branch"], r["base"], r["updated"],
                           r["subtask_count"], r["last_verdict"] or "")
                for r in rows]

    def search_history(self, query: str, work_dir: str | Path, task_id: str) -> list[tuple[TaskRecord, str]]:
        """Relevant main tasks across the folder's chats, excluding the caller; titles accompany the records."""
        # The model's query is the boundary: FTS operators become quoted words, never query syntax.
        terms = list(dict.fromkeys(search_terms(query)))
        if not terms:
            return []
        long = [term for term in terms if len(term) >= 3]
        short = [term for term in terms if len(term) < 3]
        params: list[Any] = []
        match = "SELECT rowid, 0.0 AS score FROM tasks WHERE 0"
        if long:
            match = "SELECT rowid, bm25(tasks_fts) AS score FROM tasks_fts WHERE tasks_fts MATCH ?"
            params.append(" OR ".join('"' + term + '"' for term in long))
        hits = "SELECT rowid, score FROM matches"
        if short:
            like = " OR ".join("(task LIKE ? ESCAPE '\\' OR result LIKE ? ESCAPE '\\')" for _ in short)
            for term in short:
                pattern = "%" + term.replace("_", "\\_") + "%"
                params.extend((pattern, pattern))
            hits += (f" UNION ALL SELECT rowid, 0.0 FROM tasks WHERE ({like}) "
                     "AND rowid NOT IN (SELECT rowid FROM matches)")
        with self._lock:
            rows = self._db.execute(
                f"""WITH matches AS MATERIALIZED ({match}), hits AS ({hits})
                SELECT t.*, c.title FROM hits JOIN tasks t ON t.rowid = hits.rowid
                JOIN chats c ON c.id = t.chat_id
                WHERE c.work_dir = ? AND t.parent_id = '' AND t.id != ?
                ORDER BY hits.score, t.created DESC, t.rowid DESC LIMIT ?""",
                (*params, _normalize_dir(work_dir), task_id, HISTORY_LIMIT),
            ).fetchall()
        return [(_task_record(row), row["title"]) for row in rows]

    def add_task(self, chat_id: str, task: str, model: str, work_dir: str | Path,
                 attachments: list[dict[str, Any]] | None = None, parent_id: str = "", mode: str = "",
                 effort: str = "", continues: str = "") -> str:
        """Record a task that is starting; return its id. A sub-agent's task names its caller."""
        task_id = _new_id()
        with self._lock:
            self._db.execute(
                "INSERT INTO tasks (id, chat_id, created, task, model, work_dir, attachments, parent_id, owner, mode,"
                " effort, continues) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (task_id, chat_id, time.time(), task, model, _normalize_dir(work_dir),
                 json.dumps(attachments or [], ensure_ascii=False), parent_id, _owner(), mode, effort, continues),
            )
        return task_id

    def unfinished(self, top_level: bool = True) -> list[tuple[str, str, str]]:
        """``(task id, chat id, owner)`` of every task without an end: running somewhere, or crashed.

        Only top-level tasks unless *top_level* is false (sub-agent runs too).
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT id, chat_id, owner FROM tasks WHERE finished IS NULL"
                + (" AND parent_id = ''" if top_level else "")).fetchall()
        return [(r["id"], r["chat_id"], r["owner"]) for r in rows]

    def mark_interrupted(self, task_id: str, result: str, steps: int) -> None:
        """End a task whose process died without ending it: ``interrupted``, at its last event's time.

        Its plan and state stay as the crash left them (a Continue reads them). Only a task with no end yet
        is touched.
        """
        with self._lock:
            last = self._db.execute("SELECT MAX(ts) FROM events WHERE task_id = ?", (task_id,)).fetchone()[0]
            self._db.execute(
                "UPDATE tasks SET finished = COALESCE(?, created), elapsed = COALESCE(? - created, 0), success = 0,"
                " result = ?, reason = 'interrupted', steps = ? WHERE id = ? AND finished IS NULL",
                (last, last, result, steps, task_id))

    def task_owner(self, task_id: str) -> str:
        """The process ("<pid>:<start time>") that started a task, or ``""``."""
        with self._lock:
            row = self._db.execute("SELECT owner FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return row["owner"] if row else ""

    def add_task_attachments(self, task_id: str, attachments: list[dict[str, Any]]) -> None:
        """Add attachments sent to a running task (with a steering message)."""
        with self._lock:
            row = self._db.execute("SELECT attachments FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return
            known = json.loads(row["attachments"] or "[]")
            ids = {a.get("id") for a in known}
            known += [a for a in attachments if a.get("id") not in ids]
            self._db.execute("UPDATE tasks SET attachments = ? WHERE id = ?",
                             (json.dumps(known, ensure_ascii=False), task_id))

    def save_task_state(self, task_id: str, plan: str, state: dict[str, Any]) -> None:
        """Save a step boundary without marking the task finished."""
        with self._lock:
            self._db.execute("UPDATE tasks SET plan = ?, state = ? WHERE id = ?",
                             (plan, json.dumps(state, ensure_ascii=False), task_id))

    def finish_task(self, task_id: str, *, success: bool, result: str, reason: str, steps: int = 0,
                    sessions: int = 0, total_tokens: int = 0, elapsed: float = 0.0, cost: float = 0.0,
                    plan: str = "", verdict: str = "", state: dict[str, Any] | None = None) -> None:
        """Store how a task ended: what the model said (``success``) and what the program found (``verdict``).

        *state* is what an unfinished task leaves for the task that continues it.
        """
        with self._lock:
            self._db.execute(
                """UPDATE tasks SET finished = ?, success = ?, result = ?, reason = ?, steps = ?, sessions = ?,
                   total_tokens = ?, elapsed = ?, cost = ?, plan = ?, verdict = ?, state = ? WHERE id = ?""",
                (time.time(), int(success), result, reason, steps, sessions, total_tokens, elapsed, cost, plan,
                 verdict, json.dumps(state, ensure_ascii=False) if state else "", task_id),
            )

    def record_event(self, task_id: str, event: dict[str, Any]) -> None:
        """Append one transcript event; streaming deltas are ignored."""
        if event.get("type") in STREAMING_EVENTS:
            return
        with self._lock:
            seq = self._seq.get(task_id)
            if seq is None:
                row = self._db.execute("SELECT MAX(seq) AS s FROM events WHERE task_id = ?", (task_id,)).fetchone()
                seq = row["s"] or 0
            seq += 1
            self._seq[task_id] = seq
            self._db.execute(
                "INSERT INTO events (task_id, seq, ts, type, data) VALUES (?, ?, ?, ?, ?)",
                (task_id, seq, time.time(), event["type"], json.dumps(event, ensure_ascii=False, default=str)),
            )

    def tasks(self, chat_id: str, parent_id: str | None = "") -> list[TaskRecord]:
        """Tasks of a chat, oldest first.

        By default only the chat's own tasks; pass a task id for that task's
        sub-agent runs, or ``None`` for everything.
        """
        where = "chat_id = ?"
        params: list[Any] = [chat_id]
        if parent_id is not None:
            where += " AND parent_id = ?"
            params.append(parent_id)
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM tasks WHERE {where} ORDER BY created ASC, rowid ASC", params
            ).fetchall()
        return [_task_record(r) for r in rows]

    def finished_tasks(self, since: float = 0.0, work_dir: str | Path | None = None) -> list[TaskRecord]:
        """Every finished task (sub-agent runs included) since *since*, of every chat or of *work_dir*'s, oldest first."""
        where, params = "t.finished IS NOT NULL AND t.created >= ?", [since]
        if work_dir:
            where += " AND c.work_dir = ?"
            params.append(_normalize_dir(work_dir))
        with self._lock:
            rows = self._db.execute(
                f"SELECT t.* FROM tasks t JOIN chats c ON c.id = t.chat_id WHERE {where} "
                "ORDER BY t.created ASC, t.rowid ASC", params).fetchall()
        return [_task_record(r) for r in rows]

    def events(self, task_id: str) -> list[dict[str, Any]]:
        """A task's stored events in order."""
        with self._lock:
            rows = self._db.execute(
                "SELECT data FROM events WHERE task_id = ? ORDER BY seq ASC", (task_id,)
            ).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def usage_events(self, since: float = 0.0) -> list[tuple[float, str, dict[str, Any]]]:
        """Every stored ``usage`` event since *since*, sub-agents' included: ``(time, chat folder, event)``."""
        with self._lock:
            rows = self._db.execute(
                "SELECT e.ts, c.work_dir, e.data FROM events e JOIN tasks t ON t.id = e.task_id "
                "JOIN chats c ON c.id = t.chat_id WHERE e.type = 'usage' AND e.ts >= ? ORDER BY e.ts",
                (since,),
            ).fetchall()
        return [(r["ts"], r["work_dir"], json.loads(r["data"])) for r in rows]

    def find_chat(self, prefix: str) -> str | None:
        """Resolve a unique chat id from a prefix of at least 4 characters."""
        if len(prefix) < 4:
            return None
        with self._lock:
            rows = self._db.execute("SELECT id FROM chats WHERE id LIKE ? LIMIT 2", (prefix + "%",)).fetchall()
        return rows[0]["id"] if len(rows) == 1 else None
