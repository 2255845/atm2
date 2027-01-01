"""Один SQLite-файл: задачи, циклы, квоты, журнал событий, файлы и точки отката."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import backup


class AtmError(Exception):
    """Отказ с понятным пользователю объяснением."""


class UsageError(AtmError):
    """В команде не хватает параметра."""


APPLICATION_ID = 0x41544D4C  # "ATML"
SCHEMA_VERSION = 2
MAX_ROUNDS = 3

ROLES = ("claude", "codex")
PAUSE_REASONS = ("OWNER", "CONFIRMED_EXHAUSTED", "SUSPECTED_EXHAUSTED", "WAITING_FOR_QUOTA_POLICY")
VERDICTS = ("APPROVED", "APPROVED WITH NOTES", "CHANGES REQUIRED", "REJECTED")
TRANSITIONS = {
    "queued": ("running", "paused", "cancelled"),
    "running": ("paused", "completed", "failed", "cancelled"),
    "paused": ("queued", "cancelled"),
    "completed": (),
    "failed": (),
    "cancelled": (),
}
# Состояние квоты -> причина паузы; None означает, что запуск разрешён.
QUOTA_STATES = {
    "available": None,
    "confirmed_exhausted": "CONFIRMED_EXHAUSTED",
    "suspected_exhausted": "SUSPECTED_EXHAUSTED",
    "unknown": "WAITING_FOR_QUOTA_POLICY",
}


def _sql_list(values):
    return "(" + ", ".join(f"'{value}'" for value in values) + ")"


_ALLOWED = " OR ".join(
    f"(OLD.status = '{old}' AND NEW.status IN {_sql_list(new)})" for old, new in TRANSITIONS.items() if new
)

SCHEMA = f"""
CREATE TABLE cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    state TEXT NOT NULL CHECK (state IN
        ('active', 'approved', 'finished', 'cancelled', 'needs_owner_decision')),
    reason TEXT NOT NULL DEFAULT '',
    project TEXT
);
CREATE TABLE tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL REFERENCES cycles (id),
    kind TEXT NOT NULL CHECK (kind IN ('work', 'review')),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    role TEXT CHECK (role IN {_sql_list(ROLES)}),
    status TEXT NOT NULL CHECK (status IN {_sql_list(TRANSITIONS)}),
    pause_reason TEXT CHECK (pause_reason IN {_sql_list(PAUSE_REASONS)}),
    result TEXT,
    review_verdict TEXT CHECK (review_verdict IN {_sql_list(VERDICTS)}),
    cycle_count INTEGER NOT NULL CHECK (cycle_count BETWEEN 1 AND {MAX_ROUNDS}),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    UNIQUE (cycle_id, kind, cycle_count),
    CHECK ((status = 'paused') = (pause_reason IS NOT NULL)),
    CHECK (status <> 'completed' OR result IS NOT NULL),
    CHECK (kind = 'work' OR role = 'codex')
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks (id),
    at TEXT NOT NULL,
    type TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT,
    details TEXT NOT NULL
);
CREATE TABLE quotas (
    role TEXT PRIMARY KEY CHECK (role IN {_sql_list(ROLES)}),
    state TEXT NOT NULL CHECK (state IN {_sql_list(QUOTA_STATES)}),
    note TEXT NOT NULL,
    observed_at TEXT NOT NULL
);
CREATE TABLE task_files (
    task_id INTEGER NOT NULL REFERENCES tasks (id),
    path TEXT NOT NULL,
    content BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    PRIMARY KEY (task_id, path)
);
CREATE TABLE applies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks (id),
    project TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('prepared', 'applied', 'rolled_back')),
    owner_decision TEXT,
    created_dirs TEXT NOT NULL,
    created_at TEXT NOT NULL,
    rollback_started_at TEXT
);
CREATE TABLE apply_files (
    apply_id INTEGER NOT NULL REFERENCES applies (id),
    path TEXT NOT NULL,
    before BLOB,
    after BLOB NOT NULL,
    PRIMARY KEY (apply_id, path)
);
CREATE TRIGGER tasks_transition BEFORE UPDATE OF status ON tasks
WHEN NOT ({_ALLOWED})
BEGIN SELECT RAISE(ABORT, 'forbidden status transition'); END;
CREATE TRIGGER events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'event log is append-only'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'event log is append-only'); END;
"""

# Базы первой версии: номер попытки восстанавливается по числу запусков в журнале.
MIGRATION_1_TO_2 = (
    "ALTER TABLE tasks ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0",
    "UPDATE tasks SET attempt ="
    " (SELECT count(*) FROM events WHERE task_id = tasks.id AND type = 'status' AND to_status = 'running')",
    "ALTER TABLE applies ADD COLUMN rollback_started_at TEXT",
    "PRAGMA user_version = 2",
)


CLOSED_BY_OWNER = "закрыт владельцем: "


def closed_by_owner(cycle):
    """Такой цикл хранится как finished с причиной; у обычного finished причины нет."""
    return cycle["state"] == "finished" and cycle["reason"].startswith(CLOSED_BY_OWNER)


def decision_reason(number, status, verdict, cycle_count):
    """Почему после такой последней задачи цикл ждёт решения владельца; None, если решать нечего."""
    if status == "failed":
        return f"задача {number} не выполнена"
    if verdict == "REJECTED":
        return "работа отклонена ревью"
    if verdict == "CHANGES REQUIRED" and cycle_count >= MAX_ROUNDS:
        return f"исчерпан лимит: {MAX_ROUNDS} задания Claude и {MAX_ROUNDS} ревью"
    return None


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path, create=False):
        self.path = Path(path).resolve()
        if not create and not self.path.exists():
            raise AtmError(f"База {self.path} не найдена. Она создаётся командой create или quota."
                           + backup.hint(self.path))
        if not self.path.parent.is_dir():
            raise AtmError(f"Папка {self.path.parent} не существует.")
        self.db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys = ON")
            self._open_schema()
        except sqlite3.DatabaseError as error:
            self.db.close()
            locked = isinstance(error, sqlite3.OperationalError) and "locked" in str(error)
            raise AtmError(f"Не удалось открыть базу {self.path}: {error}"
                           + ("" if locked else "." + backup.hint(self.path))) from error
        except BaseException:
            self.db.close()
            raise

    def _open_schema(self):
        with self.transaction():
            app_id = self.db.execute("PRAGMA application_id").fetchone()[0]
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if (app_id, version) == (APPLICATION_ID, SCHEMA_VERSION):
                return
            if (app_id, version) == (APPLICATION_ID, 1):
                for statement in MIGRATION_1_TO_2:
                    self.db.execute(statement)
                return
            if app_id or version or self.db.execute("SELECT 1 FROM sqlite_master").fetchone():
                raise AtmError(f"{self.path} не является базой ATM-Lite версии {SCHEMA_VERSION}.")
            # executescript сам закрыл бы транзакцию, поэтому выполняем по одной команде.
            statement = ""
            for line in SCHEMA.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    self.db.execute(statement)
                    statement = ""
            self.db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    # --- чтение ---

    def task(self, task_id):
        row = self.db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise AtmError(f"Задачи {task_id} нет.")
        return row

    def tasks(self, cycle_id=None):
        if cycle_id is None:
            return self.db.execute("SELECT * FROM tasks ORDER BY id").fetchall()
        return self.db.execute("SELECT * FROM tasks WHERE cycle_id = ? ORDER BY id", (cycle_id,)).fetchall()

    def cycle(self, cycle_id):
        return self.db.execute("SELECT * FROM cycles WHERE id = ?", (cycle_id,)).fetchone()

    def events(self, task_id):
        return self.db.execute("SELECT * FROM events WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()

    def files(self, task_id):
        return self.db.execute("SELECT * FROM task_files WHERE task_id = ? ORDER BY path", (task_id,)).fetchall()

    def quota(self, role):
        return self.db.execute("SELECT * FROM quotas WHERE role = ?", (role,)).fetchone()

    # --- запись, только внутри transaction() ---

    def backup(self):
        """Резервная копия базы перед необратимым шагом.

        Вызывается внутри transaction() после всех проверок и до первого изменения: отказ не плодит копий,
        а между копией и изменением не вклинится другая команда.
        """
        try:
            backup.create(self.path)
        except (OSError, sqlite3.Error) as error:
            raise AtmError(f"Не удалось сделать резервную копию базы: {error}. Команда не выполнена. Проверьте место "
                           f"на диске и базу (doctor) или отключите копии: {backup.SWITCH}=1.") from error

    def add_event(self, task_id, event, before=None, after=None, **details):
        self.db.execute(
            "INSERT INTO events (task_id, at, type, from_status, to_status, details) VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, now(), event, before, after, json.dumps(details, ensure_ascii=False)),
        )

    def add_task(self, cycle_id, kind, title, description, role, cycle_count):
        at = now()
        task_id = self.db.execute(
            "INSERT INTO tasks (cycle_id, kind, title, description, role, status, cycle_count, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
            (cycle_id, kind, title, description, role, cycle_count, at, at),
        ).lastrowid
        self.add_event(task_id, "status", None, "queued", role=role, kind=kind, cycle_count=cycle_count)
        return task_id

    @staticmethod
    def check_transition(task, status):
        if status not in TRANSITIONS[task["status"]]:
            allowed = ", ".join(TRANSITIONS[task["status"]]) or "нет, это конечный статус"
            raise AtmError(
                f"Задача {task['id']}: переход {task['status']} -> {status} запрещён. Допустимо: {allowed}."
            )

    def change_status(self, task, status, pause_reason=None, result=None, **details):
        self.check_transition(task, status)
        self.db.execute(
            "UPDATE tasks SET status = ?, pause_reason = ?, result = COALESCE(?, result), updated_at = ? WHERE id = ?",
            (status, pause_reason, result, now(), task["id"]),
        )
        if pause_reason:
            details["pause_reason"] = pause_reason
        self.add_event(task["id"], "status", task["status"], status, **details)

    def set_cycle(self, task, state, reason="", event="cycle", **details):
        self.db.execute("UPDATE cycles SET state = ?, reason = ? WHERE id = ?", (state, reason, task["cycle_id"]))
        self.add_event(task["id"], event, state=state, reason=reason, **details)
