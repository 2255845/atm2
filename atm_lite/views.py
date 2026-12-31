"""Сводки для владельца: list, status, history, doctor."""

import json

from . import files
from .briefs import attempt_id
from .store import MAX_ROUNDS, QUOTA_STATES, ROLES

EVENTS = {
    "status": "статус",
    "assigned": "назначена роль",
    "cycle": "цикл",
    "verdict_received": "получен вердикт",
    "apply_prepared": "запись в проект начата",
    "applied": "запись в проект завершена",
    "rollback_started": "откат начат",
    "rolled_back": "откат завершён",
}
PAUSES = {
    "OWNER": "остановил владелец",
    "CONFIRMED_EXHAUSTED": "квота закончилась",
    "SUSPECTED_EXHAUSTED": "похоже, квота закончилась",
    "WAITING_FOR_QUOTA_POLICY": "состояние квоты неизвестно",
}


def quota_text(store, role):
    row = store.quota(role)
    if row is None:
        return f"{role}: unknown, наблюдений нет"
    return f"{role}: {row['state']}, наблюдение {row['observed_at']} {row['note']}".rstrip()


def _kind(task):
    if task["kind"] == "review":
        return "ревью"
    return "работа" if task["cycle_count"] == 1 else "исправление"


def _status(task):
    return task["status"] + (f" ({task['pause_reason']})" if task["pause_reason"] else "")


def _unwritten(store, tasks):
    """Номер последней рабочей задачи и её файлы, всего и ещё не записанные в проект."""
    number = [task for task in tasks if task["kind"] == "work"][-1]["id"]
    paths = {row["path"] for row in store.db.execute("SELECT path FROM task_files WHERE task_id = ?", (number,))}
    written = store.db.execute(
        "SELECT f.path FROM applies a JOIN apply_files f ON f.apply_id = a.id"
        " WHERE a.task_id = ? AND a.state = 'applied' AND a.rollback_started_at IS NULL", (number,)
    ).fetchall()
    return number, paths, sorted(paths - {row["path"] for row in written})


def waiting(store, cycle_id):
    """Кого ждёт цикл и что делать дальше."""
    cycle, tasks = store.cycle(cycle_id), store.tasks(cycle_id)
    task = tasks[-1]
    number, role = task["id"], task["role"]
    work, paths, left = _unwritten(store, tasks)
    if cycle["state"] == "needs_owner_decision":
        done = " Файлы последнего результата уже записаны в проект." if paths and not left else ""
        return f"владельца — нужно решение: {cycle['reason']}.{done}"
    if cycle["state"] == "approved":
        if left:
            rest = "файлы" if len(left) == len(paths) else f"оставшиеся файлы ({', '.join(left)})"
            return f"владельца — работа одобрена, можно записать {rest}: apply {work} --all или --file ПУТЬ"
        return "никого — работа одобрена" + (", файлы записаны в проект" if paths else "")
    if cycle["state"] == "finished":
        return "никого — работа завершена"
    if cycle["state"] == "cancelled":
        return f"никого — {cycle['reason']}"
    if task["status"] == "running":
        command = (f"review {number} --attempt {attempt_id(task)} --verdict ВЕРДИКТ" if task["kind"] == "review"
                   else f"result {number}") + " --text-file ОТВЕТ"
        return f"{role} — ответ на попытку {attempt_id(task)}, затем: {command}"
    if role is None:
        return f"владельца — не назначена роль: assign {number} claude"
    quota = store.quota(role)
    ready = quota is not None and QUOTA_STATES[quota["state"]] is None
    steps = [] if ready else [f"quota {role} available (когда квота есть)"]
    if task["status"] == "paused":
        steps.append(f"resume {number}")
    steps.append(f"dispatch {number}")
    what = f"пауза, {PAUSES[task['pause_reason']]}" if task["status"] == "paused" else "ждёт запуска"
    return f"{role} — {what}: {', затем '.join(steps)}"


def summary(store, cycle_id):
    """Сводка цикла: круг, состояние, последний вердикт, кого ждём."""
    cycle, tasks = store.cycle(cycle_id), store.tasks(cycle_id)
    lines = [f"Цикл {cycle_id}: круг {tasks[-1]['cycle_count']} из {MAX_ROUNDS}, {cycle['state']}"
             + (f" — {cycle['reason']}" if cycle["reason"] else "")]
    verdicts = [task for task in tasks if task["kind"] == "review" and task["review_verdict"]]
    if verdicts:
        lines.append(f"  Вердикт Codex: {verdicts[-1]['review_verdict']} (круг {verdicts[-1]['cycle_count']})")
    lines.append(f"  Ждём: {waiting(store, cycle_id)}")
    return lines


def _task_line(task):
    parts = [f"{task['id']:>4}", f"{task['role'] or '-':6}", f"{_kind(task)} {task['cycle_count']}/{MAX_ROUNDS}",
             f"попытка {attempt_id(task) or '-'}", _status(task)]
    if task["review_verdict"]:
        parts.append(task["review_verdict"])
    return " | ".join(parts)


def _unfinished(store):
    return [f"Не завершена запись или откат в {row['project']}: выполните rollback {row['task_id']}"
            for row in files.unfinished(store)]


def overview(store):
    lines = ["Квоты:"] + [f"  {quota_text(store, role)}" for role in ROLES]
    cycles = store.db.execute("SELECT DISTINCT cycle_id FROM tasks ORDER BY cycle_id").fetchall()
    if not cycles:
        lines += ["", "Задач нет."]
    for row in cycles:
        tasks = store.tasks(row["cycle_id"])
        lines += ["", f"«{tasks[0]['title']}»", *summary(store, row["cycle_id"]), *map(_task_line, tasks)]
    unfinished = _unfinished(store)
    return lines + ([""] + unfinished if unfinished else [])


def details(store, task_id):
    task = store.task(task_id)
    cycle = store.cycle(task["cycle_id"])
    lines = [f"Задача {task_id} «{task['title']}»: {_kind(task)}, круг {task['cycle_count']} из {MAX_ROUNDS}, "
             f"попытка {attempt_id(task) or '-'}, {_status(task)}"]
    if task["pause_reason"]:
        lines.append(f"Причина паузы: {PAUSES[task['pause_reason']]}")
    lines += summary(store, task["cycle_id"])
    lines += ["Квоты:"] + [f"  {quota_text(store, role)}" for role in ROLES]
    lines += [line for line, row in zip(_unfinished(store), files.unfinished(store)) if row["task_id"] == task_id]
    lines += ["", "Подробности:"]
    for name in ("id", "title", "description", "role", "status", "pause_reason", "result", "review_verdict",
                 "cycle_count", "created_at", "updated_at"):
        lines.append(f"{name}: {task[name] if task[name] is not None else '-'}")
    lines.append(f"проект: {cycle['project'] or '-'}")
    lines.append("задачи цикла:")
    lines += [_task_line(row) for row in store.tasks(cycle["id"])]
    lines += [f"файл: {row['path']} ({len(row['content'])} байт)" for row in store.files(task_id)]
    return lines + ["журнал:"] + _events(store, task_id)


def _value(value):
    if value is None or value == "" or value == []:
        return "-"
    return ", ".join(map(str, value)) if isinstance(value, list) else str(value)


def _events(store, task_id):
    lines = []
    for row in store.events(task_id):
        change = f" {row['from_status'] or '-'} -> {row['to_status']}" if row["to_status"] else ""
        data = "; ".join(f"{name}: {_value(value)}" for name, value in json.loads(row["details"]).items())
        lines.append(f"  {row['at']} {EVENTS.get(row['type'], row['type'])}{change}" + (f" | {data}" if data else ""))
    return lines


def history(store, task_id):
    task = store.task(task_id)
    lines = [f"Журнал задачи {task_id} «{task['title']}» (от старых событий к новым, время UTC):"]
    lines += _events(store, task_id)
    others = [str(row["id"]) for row in store.tasks(task["cycle_id"]) if row["id"] != task_id]
    return lines + ([f"Другие задачи этого цикла: {', '.join(others)}."] if others else [])


def doctor(store):
    """Возвращает (строки, есть ли неисправность). Ничего не исправляет."""
    version = store.db.execute("PRAGMA user_version").fetchone()[0]
    broken = [row[0] for row in store.db.execute("PRAGMA integrity_check").fetchall() if row[0] != "ok"]
    broken += [f"строка {row['rowid']} таблицы {row['table']} ссылается на отсутствующую запись в {row['parent']}"
               for row in store.db.execute("PRAGMA foreign_key_check").fetchall()]
    lines = [f"База: {store.path}, версия {version}"]
    if broken:
        lines += ["  ПОВРЕЖДЕНА. Остановите работу, сохраните копию файла и не удаляйте его: в нём точки отката."]
        lines += [f"  {text}" for text in broken]
    else:
        lines.append("  исправна")
    unfinished = _unfinished(store)
    lines += ["Незавершённые apply и rollback:"] + ([f"  {line}" for line in unfinished] or ["  нет"])
    lines += ["Квоты:"] + [f"  {quota_text(store, role)}" for role in ROLES]
    lines.append("Ждут решения владельца (needs_owner_decision):")
    stopped = store.db.execute("SELECT id, reason FROM cycles WHERE state = 'needs_owner_decision' ORDER BY id").fetchall()
    for row in stopped:
        tasks = store.tasks(row["id"])
        _, paths, left = _unwritten(store, tasks)
        done = " (файлы уже записаны в проект)" if paths and not left else ""
        lines.append(f"  задача {tasks[-1]['id']} «{tasks[0]['title']}» — {row['reason']}{done}")
    if not stopped:
        lines.append("  нет")
    failed = bool(broken or unfinished)
    return lines + ["Итог: " + ("нужно вмешательство, см. выше." if failed else "неисправностей нет.")], failed
