"""Снимок цикла: выгрузка в папку и загрузка в другую базу.

snapshot.json                 метаданные, контрольные суммы, журнал
tasks/<номер>/description.md  постановка
tasks/<номер>/result.md       ответ агента, если он есть
tasks/<номер>/files/...       файлы результата
"""

import json
import os
import re
import sqlite3
from pathlib import Path

from . import files as project_files
from .store import PAUSE_REASONS, ROLES, TRANSITIONS, VERDICTS, AtmError, closed_by_owner, now

FORMAT = "atm-lite-snapshot"
VERSION = 1
INDEX = "snapshot.json"

_TEXT, _OPTIONAL, _NUMBER = (str,), (str, type(None)), (int,)
_CYCLE = {"state": _TEXT, "reason": _TEXT, "project": _OPTIONAL}
_TASK = {
    "id": _NUMBER, "kind": _TEXT, "title": _TEXT, "role": _OPTIONAL, "status": _TEXT, "pause_reason": _OPTIONAL,
    "review_verdict": _OPTIONAL, "cycle_count": _NUMBER, "attempt": _NUMBER, "created_at": _TEXT, "updated_at": _TEXT,
}
_SUMS = {"description_sha256": _TEXT, "result_sha256": _OPTIONAL, "files": (list,)}
_FILE = {"path": _TEXT, "sha256": _TEXT}
_EVENT = {"at": _TEXT, "type": _TEXT, "from_status": _OPTIONAL, "to_status": _OPTIONAL}
_CHOICES = {"kind": ("work", "review"), "role": (None, *ROLES), "status": tuple(TRANSITIONS),
            "pause_reason": (None, *PAUSE_REASONS), "review_verdict": (None, *VERDICTS)}


def problems(cycle, tasks, events):
    """Всё, чем цикл отличается от того, что создают команды ATM-Lite. Нужен и снимку, и doctor."""
    yield from _task_problems(tasks)
    yield from _cycle_problems(cycle, tasks)
    for task in tasks:
        yield from _history_problems(task, events)
    yield from _state_problems(cycle, events)


def _problem(cycle, tasks, events):
    """Первое расхождение или None."""
    return next(problems(cycle, tasks, events), None)


def _task_problems(tasks):
    """Те же ограничения, что и в самой базе: негодное значение должно быть отклонено до её открытия."""
    for task in tasks:
        name = f"задача {task['id']}"
        for field, allowed in _CHOICES.items():
            if task[field] not in allowed:
                yield f"{name}: недопустимое значение {field}: {task[field]!r}"
        if not task["title"].strip():
            yield f"{name}: пустое название"
        if (task["status"] == "paused") != (task["pause_reason"] is not None):
            yield f"{name}: причина паузы не соответствует статусу"
        if task["status"] == "completed" and task["result_sha256"] is None:
            yield f"{name}: нет ответа у завершённой задачи"
        if task["role"] != ("codex" if task["kind"] == "review" else "claude") and (
                task["kind"] == "review" or len(tasks) > 1):
            yield f"{name}: роль не соответствует виду задачи"


def _history_problems(task, events):
    """Журнал задачи обязан объяснять её статус, попытки, файлы и вердикт."""
    name = f"задача {task['id']}"
    events = [event for event in events if event["task_id"] == task["id"]]
    steps = [event for event in events if event["type"] == "status"]
    if not steps:
        yield f"{name}: в журнале нет её истории"
        return
    status = None
    for step in steps:
        allowed = TRANSITIONS[status] if status else ("queued",)
        if step["from_status"] != status or step["to_status"] not in allowed:
            yield (f"{name}: в журнале пропущен или нарушен переход "
                   f"({step['from_status'] or '-'} -> {step['to_status'] or '-'} после {status or 'создания'})")
            return
        status = step["to_status"]
    if status != task["status"]:
        yield f"{name}: последний статус в журнале {status}, а у задачи {task['status']}"
    details = steps[-1]["details"]
    if details.get("pause_reason") != task["pause_reason"]:
        yield f"{name}: причина паузы не совпадает с журналом"
    if sum(step["to_status"] == "running" for step in steps) != task["attempt"]:
        yield f"{name}: число попыток не совпадает с журналом"

    logged = details.get("files", [])
    if not isinstance(logged, list) or not all(isinstance(path, str) for path in logged):
        yield f"{name}: в журнале неверный список файлов"
        return
    listed = [item["path"] for item in task["files"]]
    for paths, others, text in ((logged, listed, "есть в журнале завершения, но нет в списке файлов результата"),
                                (listed, logged, "есть в списке файлов результата, но нет в журнале завершения")):
        extra = sorted(set(paths) - set(others))
        if extra:
            yield f"{name}: {', '.join(extra)} — {text}"

    received = [event["details"].get("verdict") for event in events if event["type"] == "verdict_received"]
    if task["kind"] == "review":
        received.append(details.get("verdict"))
    if received != ([] if task["kind"] == "work" and task["review_verdict"] is None else [task["review_verdict"]]):
        yield f"{name}: вердикт не совпадает с журналом"


def _state_problems(cycle, events):
    states = [event["details"].get("state") for event in events if event["type"] in ("cycle", "closed")]
    if (states[-1] if states else "active") != cycle["state"]:
        yield "состояние цикла не совпадает с журналом"


def _cycle_problems(cycle, tasks):
    order = [("review" if index % 2 else "work", index // 2 + 1) for index in range(len(tasks))]
    if not tasks or [(task["kind"], task["cycle_count"]) for task in tasks] != order:
        yield "нарушен порядок кругов"
        return
    if any(task["status"] != "completed" for task in tasks[:-1]):
        yield "есть незавершённая задача перед последней"
    if any(review["review_verdict"] != "CHANGES REQUIRED" for review in tasks[1:-1:2]):
        yield "после ревью, которое не требовало правок, есть ещё задачи"
    for index in range(0, len(tasks), 2):
        work, review = tasks[index], tasks[index + 1] if index + 1 < len(tasks) else None
        if work["review_verdict"] != (review["review_verdict"] if review else None):
            yield "вердикт работы не совпадает с вердиктом её ревью"
        if review and (review["status"] == "completed") != (review["review_verdict"] is not None):
            yield "вердикт не соответствует статусу ревью"
    last, state = tasks[-1], cycle["state"]
    if last["status"] in ("queued", "running", "paused"):
        fits = state == "active"
    elif last["status"] == "cancelled":
        fits = state == "cancelled"
    elif last["status"] == "completed" and last["kind"] == "work":
        fits = state == "finished" and last["role"] == "codex"
    elif project_files.approved(last):
        fits = state == "approved"
    else:
        fits = state == "needs_owner_decision" or closed_by_owner(cycle)
    if not fits:
        yield "состояние цикла не соответствует его последней задаче"


def export(store, task_id, out):
    """Выгружает весь цикл задачи в новую или пустую папку. Базу не меняет. Возвращает (папка, номера задач)."""
    contents = {}
    with store.transaction():  # всё читается одним согласованным состоянием
        cycle = store.cycle(store.task(task_id)["cycle_id"])
        if cycle is None:
            raise AtmError(f"Цикл задачи {task_id} повреждён: нет записи о цикле. Выполните doctor.")
        tasks = store.tasks(cycle["id"])
        numbers = [task["id"] for task in tasks]
        for row in project_files.unfinished(store):
            if row["task_id"] in numbers:
                raise AtmError("В этом цикле не завершена запись или откат, а точки отката в снимок не попадают. "
                               f"Сначала выполните: rollback {row['task_id']}.")
        records = []
        for task in tasks:
            base = f"tasks/{task['id']}"
            record = {name: task[name] for name in _TASK}
            for name in ("description", "result"):
                data = None if task[name] is None else task[name].encode("utf-8")
                record[f"{name}_sha256"] = None if data is None else project_files.sha256(data)
                if data is not None:
                    contents[f"{base}/{name}.md"] = data
            record["files"] = []
            for row in store.files(task["id"]):
                if project_files.sha256(row["content"]) != row["sha256"]:
                    raise AtmError(f"Файл {row['path']} задачи {task['id']} в базе повреждён. Снимок не создан.")
                record["files"].append({"path": row["path"], "sha256": row["sha256"]})
                contents[f"{base}/files/{row['path']}"] = row["content"]
            records.append(record)
        events = store.db.execute(
            "SELECT e.* FROM events e JOIN tasks t ON t.id = e.task_id WHERE t.cycle_id = ? ORDER BY e.id", (cycle["id"],)
        ).fetchall()
        index = {
            "format": FORMAT,
            "version": VERSION,
            "exported_at": now(),
            "cycle": {name: cycle[name] for name in _CYCLE},
            "tasks": records,
            "events": [{"task_id": row["task_id"], **{name: row[name] for name in _EVENT},
                        "details": json.loads(row["details"])} for row in events],
        }
    problem = _problem(index["cycle"], index["tasks"], index["events"])
    if problem:
        raise AtmError(f"Цикл задачи {task_id} повреждён: {problem}. Снимок не создан.")
    contents[INDEX] = json.dumps(index, ensure_ascii=False, indent=2).encode("utf-8")  # последним: см. ниже
    for path, data in contents.items():
        if len(data) > project_files.MAX_FILE_BYTES:  # import читает файлы с тем же пределом
            raise AtmError(f"{path} займёт {len(data)} байт, а в снимке допустимо не больше "
                           f"{project_files.MAX_FILE_BYTES} на файл. Снимок не создан.")
    root = project_files.new_folder(out)
    # Оглавление пишется последним: недописанную папку import не примет.
    for path, data in contents.items():
        project_files.write(root, path, data)
    try:
        load(root)  # успех означает, что снимок действительно можно загрузить
    except (AtmError, OSError) as error:
        (root / INDEX).unlink(missing_ok=True)
        raise AtmError(f"Выгруженный снимок не прошёл проверку: {error} Папка {root} непригодна.") from error
    return root, numbers


def _check(record, fields, what):
    if not isinstance(record, dict):
        raise AtmError(f"Снимок повреждён: {what} — не объект.")
    for name, types in fields.items():
        if name not in record or not isinstance(record[name], types) or isinstance(record[name], bool):
            raise AtmError(f"Снимок повреждён: {what}, поле {name} отсутствует или имеет неверный тип.")


def _check_folder(root, expected):
    """Состав папки tasks обязан совпадать с оглавлением: лишний файл — признак того, что запись о нём потеряна."""
    def failed(error):
        raise error
    for folder, _, names in os.walk(root / "tasks", onerror=failed):
        for name in names:
            path = Path(folder, name).relative_to(root).as_posix()
            # Регистр не важен: Windows объединяет папки Src и src.
            if path.casefold() not in expected:
                raise AtmError(f"Снимок повреждён: файл {path} лежит в папке, но в {INDEX} его нет.")


def _content(root, path, checksum):
    data = project_files.read(root, path)
    if data is None:
        raise AtmError(f"Снимок неполный: нет файла {path}.")
    if project_files.sha256(data) != checksum:
        raise AtmError(f"Файл снимка {path} изменён после выгрузки: контрольная сумма не совпадает. Ничего не загружено.")
    return data


def load(source):
    """Читает и полностью проверяет папку снимка. С базой не работает."""
    root = project_files.folder(source)
    data = project_files.read(root, INDEX)
    if data is None:
        raise AtmError(f"В папке {root} нет {INDEX}: это не снимок ATM-Lite или выгрузка была прервана.")
    try:
        index = json.loads(data.decode("utf-8-sig"))
        json.dumps(index, ensure_ascii=False).encode("utf-8")  # отсекает строки, которые нельзя записать в базу
    except (ValueError, RecursionError) as error:
        raise AtmError(f"Снимок повреждён: {INDEX} не читается ({error}).") from error
    if not isinstance(index, dict) or index.get("format") != FORMAT:
        raise AtmError(f"{root / INDEX} — не снимок ATM-Lite.")
    if index.get("version") != VERSION:
        raise AtmError(f"Версия снимка {index.get('version')!r} не поддерживается, нужна {VERSION}.")
    _check(index, {"exported_at": _TEXT, "cycle": (dict,), "tasks": (list,), "events": (list,)}, INDEX)
    _check(index["cycle"], _CYCLE, "цикл")
    for task in index["tasks"]:
        _check(task, {**_TASK, **_SUMS}, "задача")
        for item in task["files"]:
            _check(item, _FILE, f"файл задачи {task['id']}")
    numbers = {task["id"] for task in index["tasks"]}
    if len(numbers) != len(index["tasks"]):
        raise AtmError("Снимок повреждён: номера задач повторяются.")
    for event in index["events"]:
        _check(event, {"task_id": _NUMBER, **_EVENT, "details": (dict,)}, "событие журнала")
        if event["task_id"] not in numbers:
            raise AtmError(f"Снимок повреждён: событие журнала относится к неизвестной задаче {event['task_id']}.")
    problem = _problem(index["cycle"], index["tasks"], index["events"])
    if problem:
        raise AtmError(f"Снимок повреждён: {problem}. Ничего не загружено.")
    expected = set()
    for task in index["tasks"]:
        base = f"tasks/{task['id']}"
        task["description"] = _content(root, f"{base}/description.md", task["description_sha256"]).decode("utf-8")
        task["result"] = None if task["result_sha256"] is None else _content(
            root, f"{base}/result.md", task["result_sha256"]).decode("utf-8")
        paths = project_files.clean_paths(item["path"] for item in task["files"])
        task["contents"] = [(path, _content(root, f"{base}/files/{path}", item["sha256"]), item["sha256"])
                            for path, item in zip(paths, task["files"])]
        texts = ["description.md"] + ([] if task["result"] is None else ["result.md"])
        expected |= {f"{base}/{name}".casefold() for name in texts + [f"files/{path}" for path in paths]}
    _check_folder(root, expected)
    return index


def restore(store, index, project=None):
    """Создаёт цикл из прочитанного снимка. Возвращает {прежний номер задачи: новый}."""
    root = str(project_files.folder(project)) if project else None
    cycle, ids = index["cycle"], {}
    try:
        with store.transaction():
            store.backup()
            cycle_id = store.db.execute(
                "INSERT INTO cycles (state, reason, project) VALUES (?, ?, ?)", (cycle["state"], cycle["reason"], root)
            ).lastrowid
            columns = [name for name in _TASK if name != "id"] + ["description", "result"]
            for task in index["tasks"]:
                ids[task["id"]] = task_id = store.db.execute(
                    f"INSERT INTO tasks (cycle_id, {', '.join(columns)}) VALUES (?{', ?' * len(columns)})",
                    (cycle_id, *(task[name] for name in columns)),
                ).lastrowid
                store.db.executemany("INSERT INTO task_files (task_id, path, content, sha256) VALUES (?, ?, ?, ?)",
                                     [(task_id, *row) for row in task["contents"]])
            store.db.execute("UPDATE cycles SET reason = ? WHERE id = ?", (_renumber(cycle["reason"], ids), cycle_id))
            for event in index["events"]:  # журнал переносится дословно, номера в нём прежние
                store.db.execute(
                    "INSERT INTO events (task_id, at, type, from_status, to_status, details) VALUES (?, ?, ?, ?, ?, ?)",
                    (ids[event["task_id"]], *(event[name] for name in _EVENT),
                     json.dumps(event["details"], ensure_ascii=False)),
                )
            for old, new in ids.items():
                store.add_event(new, "imported", source_task=old, source_project=cycle["project"],
                                exported_at=index["exported_at"])
                task = store.task(new)
                if task["status"] == "running":
                    # Ответ на прежний запуск ждёт исходная база: здесь нужен новый запуск.
                    store.change_status(task, "paused", pause_reason="OWNER", note="запуск остался в исходной базе")
    except sqlite3.IntegrityError as error:
        raise AtmError(f"Снимок повреждён: недопустимое значение ({error}). Ничего не загружено.") from error
    return ids


def _renumber(reason, ids):
    """Причина, которую составила программа, называет номер задачи; слова владельца не меняются."""
    match = re.fullmatch(r"(задача |отменена задача )([0-9]+)( не выполнена)?", reason)
    if not match or int(match[2]) not in ids:
        return reason
    return f"{match[1]}{ids[int(match[2])]}{match[3] or ''}"
