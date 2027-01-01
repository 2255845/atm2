"""Проверки doctor: сходятся ли между собой задачи, циклы, журнал, файлы и записи в проект. Только чтение."""

import json
import re
from datetime import datetime

from . import files, snapshot
from .store import AtmError, decision_reason

# Дополнения к полям снимка: сами тексты в нём хранятся отдельными файлами.
_TASK = {**snapshot._TASK, "description": (str,), "result": (str, type(None))}


def _bad_fields(record, fields, name):
    for field, types in fields.items():
        if not isinstance(record[field], types):
            yield f"{name}: поле {field} не заполнено или имеет неверный тип"
        elif field in ("at", "created_at", "updated_at"):
            try:
                datetime.fromisoformat(record[field])
            except ValueError:
                yield f"{name}: в поле {field} нет правильной даты: {record[field]!r}"


def _events(store, where, number):
    """(события с разобранными подробностями, проблемы). Если есть проблемы, сверять с журналом нельзя."""
    events, problems = [], []
    for row in store.db.execute(
        f"SELECT e.* FROM events e JOIN tasks t ON t.id = e.task_id WHERE {where} = ? ORDER BY e.id", (number,)
    ):
        event, name = dict(row), f"событие {row['id']} задачи {row['task_id']}"
        problems += _bad_fields(event, snapshot._EVENT, name)
        try:
            event["details"] = json.loads(event["details"])
        except (ValueError, TypeError, RecursionError):
            event["details"] = None
        if not isinstance(event["details"], dict):
            problems.append(f"{name}: подробности не читаются")
        events.append(event)
    return events, problems


def cycles(store):
    """Расхождения задач, циклов и журнала, по строке на каждое."""
    found = []
    for row in store.db.execute("SELECT * FROM cycles ORDER BY id").fetchall():
        rows = store.tasks(row["id"])
        if any(task["kind"] == "work" for task in rows):  # об остальных сообщает раздел о базе
            found += [f"цикл {row['id']}: {text}" for text in _cycle(store, dict(row), rows)]
    return found


def _cycle(store, cycle, rows):
    tasks = []
    problems = list(_bad_fields(cycle, snapshot._CYCLE, "запись о цикле"))
    for row in rows:
        problems += _bad_fields(row, _TASK, f"задача {row['id']}")
        paths = store.db.execute("SELECT path FROM task_files WHERE task_id = ? ORDER BY path", (row["id"],))
        tasks.append({**dict(row), "result_sha256": row["result"], "files": [dict(path) for path in paths]})
    events, unreadable = _events(store, "t.cycle_id", cycle["id"])
    problems += unreadable
    if problems:  # сверять между собой имеет смысл только целые записи
        return problems
    for task in tasks:
        if task["status"] in ("completed", "failed") and not (task["result"] or "").strip():
            problems.append(f"задача {task['id']}: статус {task['status']}, а ответа агента нет")
        roles = [event["details"].get("role") for event in events if event["task_id"] == task["id"] and (
            event["type"] == "assigned" or event["type"] == "status" and event["from_status"] is None)]
        if roles and roles[-1] != task["role"]:
            problems.append(f"задача {task['id']}: роль {task['role'] or 'не назначена'}, а в журнале "
                            f"{roles[-1] or 'не назначена'}")
    problems += snapshot.problems(cycle, tasks, events)
    return problems + list(_reason(cycle, tasks[-1], events))


def _reason(cycle, last, events):
    """Причина состояния цикла: есть ли она и не осталась ли от прежних данных."""
    reason = cycle["reason"]
    if cycle["state"] == "needs_owner_decision":
        expected = decision_reason(last["id"], last["status"], last["review_verdict"], last["cycle_count"])
        if not reason.strip():
            yield "ждёт решения владельца, но причина не указана"
            return
        if expected is None:
            yield (f"ждёт решения владельца («{reason}»), но последняя задача {last['id']} его не требует: "
                   f"{last['status']}, вердикт {last['review_verdict'] or 'нет'}")
            return
        if reason != expected:
            yield f"причина решения устарела: записано «{reason}», а по данным задач «{expected}»"
            return
    logged = [event["details"] for event in events if event["type"] in ("cycle", "closed")]
    if logged and logged[-1].get("state") == cycle["state"] and _plain(logged[-1].get("reason")) != _plain(reason):
        yield f"причина «{reason}» не совпадает с журналом: «{logged[-1].get('reason')}»"


def _plain(reason):
    """После import в причине новый номер задачи, а в журнале прежний."""
    return re.sub(r"^((?:отменена )?задача )\d+", r"\1N", str(reason))


def files_and_applies(store):
    """Повреждённые файлы результата и записи в проект, которые расходятся с файлами или журналом."""
    found, names = [], {}
    for row in store.db.execute("SELECT * FROM task_files ORDER BY task_id, path"):
        name = f"задача {row['task_id']}, файл результата {row['path']}"
        if not isinstance(row["content"], bytes) or files.sha256(row["content"]) != row["sha256"]:
            found.append(f"{name}: содержимое повреждено, контрольная сумма не совпадает")
        names.setdefault(row["task_id"], []).append(row["path"])
    for task_id, paths in names.items():
        try:
            files.clean_paths(paths)
        except AtmError as error:
            found.append(f"задача {task_id}, файлы результата: {error}")
    for row in store.db.execute(
        "SELECT f.apply_id, f.path, t.path IS NULL AS lost FROM apply_files f JOIN applies a ON a.id = f.apply_id"
        " LEFT JOIN task_files t ON t.task_id = a.task_id AND t.path = f.path"
        " WHERE t.path IS NULL OR t.content <> f.after ORDER BY f.apply_id, f.path"
    ):
        found.append(f"запись {row['apply_id']}, файл {row['path']}: " + (
            "такого файла нет в результате задачи" if row["lost"] else "содержимое отличается от результата задачи"))
    tasks = store.db.execute(
        "SELECT id, status FROM tasks WHERE id IN (SELECT task_id FROM applies) OR id IN"
        " (SELECT task_id FROM events WHERE type IN ('apply_prepared', 'applied', 'rollback_started', 'rolled_back'))"
        " ORDER BY id").fetchall()
    for task in tasks:
        found += _applies(store, task)
    return found


def _applies(store, task):
    events, unreadable = _events(store, "t.id", task["id"])
    # Записи из снимка сделаны в другой базе: их точки отката остались там.
    start = max((index for index, event in enumerate(events) if event["type"] == "imported"), default=-1)
    logged = {}
    for event in events[start + 1:] if not unreadable else ():
        if event["type"] in ("apply_prepared", "applied", "rollback_started", "rolled_back"):
            logged.setdefault(str(event["details"].get("apply_id")), []).append(event)
    for row in store.db.execute("SELECT * FROM applies WHERE task_id = ? ORDER BY id", (task["id"],)).fetchall():
        name = f"запись {row['id']} задачи {task['id']}"
        if task["status"] != "completed":
            yield f"{name}: задача не завершена ({task['status']}), записывать было нечего"
        paths = [item["path"] for item in store.db.execute(
            "SELECT path FROM apply_files WHERE apply_id = ? ORDER BY path", (row["id"],))]
        if not paths:
            yield f"{name}: точка отката пуста, в ней нет ни одного файла"
        try:
            folders = json.loads(row["created_dirs"])
        except (ValueError, TypeError, RecursionError):
            folders = None
        if not isinstance(folders, list) or not all(isinstance(path, str) for path in folders):
            yield f"{name}: список созданных папок не читается, rollback не сможет завершиться"
        history = logged.pop(str(row["id"]), [])
        if unreadable:  # об этих событиях уже сообщил раздел о журнале
            continue
        types = [event["type"] for event in history]
        if not types or types[0] != "apply_prepared":
            yield f"{name}: в журнале нет её начала"
            continue
        written = history[0]["details"].get("files")
        if not isinstance(written, list) or sorted(map(str, written)) != paths:
            yield f"{name}: список файлов не совпадает с журналом"
        state = {"apply_prepared": "prepared", "applied": "applied", "rolled_back": "rolled_back"}.get(
            types[-1], "applied" if "applied" in types else "prepared")
        if state != row["state"]:
            yield f"{name}: состояние {row['state']}, а по журналу {state}"
        if (row["rollback_started_at"] is not None) != ("rollback_started" in types):
            yield f"{name}: отметка о начале отката не совпадает с журналом"
    for number in logged:
        yield f"запись {number} задачи {task['id']}: есть в журнале, но её точка отката потеряна"
