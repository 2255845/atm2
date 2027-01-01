"""Сводки для владельца: list, status, history, doctor."""

import json
import os
import re
import shlex
import sqlite3

from . import backup, checks, files
from .briefs import attempt_id
from .store import MAX_ROUNDS, QUOTA_STATES, ROLES, closed_by_owner

EVENTS = {
    "status": "статус",
    "assigned": "назначена роль",
    "cycle": "цикл",
    "closed": "цикл закрыт владельцем",
    "verdict_received": "получен вердикт",
    "apply_prepared": "запись в проект начата",
    "applied": "запись в проект завершена",
    "rollback_started": "откат начат",
    "rolled_back": "откат завершён",
    "imported": "загружена из снимка",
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


def quote(text, windows=os.name == "nt"):
    """Аргумент, который можно скопировать в командную строку как есть: с кавычками, если они нужны.

    Для Windows двойные кавычки годятся и PowerShell, и cmd. Знаки, которые PowerShell раскрывает
    внутри двойных кавычек, требуют одинарных: такую подсказку поймёт только PowerShell.
    """
    if not windows:
        return shlex.quote(text)
    if re.fullmatch(r"(?!-)[\w./\\:+-]+", text):
        return text
    # Обратная черта перед закрывающей кавычкой отменила бы её.
    text += "\\" * (len(text) - len(text.rstrip("\\")))
    if re.search("[$`\u201c\u201d\u201e]", text):
        return "'" + re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", text) + "'"
    return f'"{text}"'


def _option(name, value):
    # Значение с «-» в начале иначе было бы принято за параметр.
    return quote(f"{name}={value}") if value.startswith("-") else f"{name} {quote(value)}"


def _last_work(tasks):
    works = [task for task in tasks if task["kind"] == "work"]
    return works[-1] if works else None


def _damage(cycle, tasks):
    """Чего не хватает циклу; None, если он цел. Штатные команды таких циклов не создают."""
    if cycle is None:
        return "нет записи о цикле"
    if not tasks:
        return "в цикле нет ни одной задачи"
    return None if _last_work(tasks) else "в цикле нет рабочей задачи"


def _written(store, work_id):
    """Файлы результата и записи по проектам: [(проект, записанные, оставшиеся)]."""
    paths = [row["path"] for row in store.db.execute(
        "SELECT path FROM task_files WHERE task_id = ? ORDER BY path", (work_id,))]
    projects = []
    for row in store.db.execute(
        "SELECT a.project, f.path FROM applies a JOIN apply_files f ON f.apply_id = a.id"
        " WHERE a.task_id = ? AND a.state = 'applied' AND a.rollback_started_at IS NULL ORDER BY a.id, f.path",
        (work_id,),
    ).fetchall():
        for project, done in projects:
            if files.same_path(project, row["project"]):
                break
        else:
            project, done = row["project"], set()
            projects.append((project, done))
        done.add(row["path"])
    return paths, [(project, sorted(done), [path for path in paths if path not in done]) for project, done in projects]


def _written_text(store, work_id):
    """По строке на каждый проект, куда записаны файлы результата."""
    return [f"записано в {project}: {', '.join(done)}" + (f"; осталось: {', '.join(left)}" if left else " (все файлы)")
            for project, done, left in _written(store, work_id)[1]]


def _after_approval(store, cycle, work_id):
    if any(row["task_id"] == work_id for row in files.unfinished(store)):
        return "owner", f"не завершена запись или откат: rollback {work_id}"
    paths, projects = _written(store, work_id)
    if not paths:
        return None, "работа одобрена"
    if not projects:
        where = "" if cycle["project"] else " --project ПАПКА"
        return "owner", f"работа одобрена, можно записать файлы: apply {work_id}{where} --all"
    # --all записал бы заново и те файлы, которые уже в проекте и могли быть изменены.
    commands = []
    for project, _, left in projects:
        if left:
            where = "" if cycle["project"] else " " + _option("--project", project)
            commands.append(f"apply {work_id}{where} " + " ".join(_option("--file", path) for path in left))
    if commands:
        return "owner", f"работа одобрена, можно записать оставшиеся файлы: {'; '.join(commands)}"
    return None, "работа одобрена, файлы записаны в проект"


def _close_hint(task_id):
    # Готового текста причины здесь нет намеренно: скопированная без неё команда ничего не закроет.
    return f"закрыть цикл: close {task_id} --reason — после --reason допишите свою причину в кавычках"


def _next_step(store, cycle_id):
    """(кого ждёт цикл: owner, claude, codex или None; что делать дальше)."""
    cycle, tasks = store.cycle(cycle_id), store.tasks(cycle_id)
    if _damage(cycle, tasks):
        return "owner", "цикл повреждён: doctor"
    task = tasks[-1]
    number, role = task["id"], task["role"]
    if cycle["state"] == "needs_owner_decision":
        return "owner", f"нужно решение: {cycle['reason']}; {_close_hint(number)}"
    if closed_by_owner(cycle):
        return None, "цикл закрыт владельцем"
    if cycle["state"] == "approved":
        return _after_approval(store, cycle, _last_work(tasks)["id"])
    if cycle["state"] == "finished":
        return None, "работа завершена"
    if cycle["state"] == "cancelled":
        return None, cycle["reason"]
    if task["status"] == "running":
        # Номер попытки берут из самого ответа: подставленный сюда выдал бы старый ответ за новый.
        command = (f"review {number} --attempt N.M --verdict ВЕРДИКТ --text-file ОТВЕТ"
                   " (N.M — из первой строки ответа)" if task["kind"] == "review"
                   else f"result {number} --text-file ОТВЕТ")
        return role, f"ответ на попытку {attempt_id(task)}, затем: {command}"
    if role is None:
        return "owner", f"не назначена роль: assign {number} claude"
    quota = store.quota(role)
    ready = quota is not None and QUOTA_STATES[quota["state"]] is None
    steps = [] if ready else [f"quota {role} available (когда квота есть)"]
    if task["status"] == "paused":
        steps.append(f"resume {number}")
    steps.append(f"dispatch {number}")
    what = f"пауза, {PAUSES[task['pause_reason']]}" if task["status"] == "paused" else "ждёт запуска"
    return role, f"{what}: {', затем '.join(steps)}"


def waiting(store, cycle_id):
    """Кого ждёт цикл и что делать дальше, одной строкой."""
    who, what = _next_step(store, cycle_id)
    names = {"owner": "владельца", None: "никого"}
    return f"{names.get(who, who)} — {what}"


def summary(store, cycle_id):
    """Сводка цикла: круг, состояние, последний вердикт, кого ждём."""
    cycle, tasks = store.cycle(cycle_id), store.tasks(cycle_id)
    damage = _damage(cycle, tasks)
    if damage:
        return [f"Цикл {cycle_id}: ПОВРЕЖДЁН, {damage}. Выполните doctor."]
    lines = [f"Цикл {cycle_id}: круг {tasks[-1]['cycle_count']} из {MAX_ROUNDS}, {cycle['state']}"
             + (f" — {cycle['reason']}" if cycle["reason"] else "")]
    lines.append(f"  Проект: {cycle['project'] or 'не закреплён, для apply нужен --project ПАПКА'}")
    verdicts = [task for task in tasks if task["kind"] == "review" and task["review_verdict"]]
    if verdicts:
        lines.append(f"  Вердикт Codex: {verdicts[-1]['review_verdict']} (круг {verdicts[-1]['cycle_count']})")
    lines += [f"  {text[0].upper()}{text[1:]}" for text in _written_text(store, _last_work(tasks)["id"])]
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


def _hidden(store, cycle_id):
    """Закрытый владельцем цикл не показывается, если он цел."""
    cycle = store.cycle(cycle_id)
    return not _damage(cycle, store.tasks(cycle_id)) and closed_by_owner(cycle)


def _shown_cycles(store, show_all):
    """(номера циклов для сводки, сколько скрыто)."""
    cycles = [row["cycle_id"] for row in store.db.execute("SELECT DISTINCT cycle_id FROM tasks ORDER BY cycle_id")]
    shown = [cycle_id for cycle_id in cycles if show_all or not _hidden(store, cycle_id)]
    return shown, len(cycles) - len(shown)


def overview(store, show_all=False):
    lines = ["Квоты:"] + [f"  {quota_text(store, role)}" for role in ROLES]
    cycles, hidden = _shown_cycles(store, show_all)
    if not cycles and not hidden:
        lines += ["", "Задач нет."]
    for cycle_id in cycles:
        tasks = store.tasks(cycle_id)
        lines += ["", f"«{tasks[0]['title']}»", *summary(store, cycle_id), *map(_task_line, tasks)]
    if hidden:
        lines += ["", f"Скрыто закрытых владельцем циклов: {hidden}. Показать все: list --all"]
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
    lines.append(f"проект: {cycle and cycle['project'] or '-'}")
    lines.append("задачи цикла:")
    lines += [_task_line(row) for row in store.tasks(task["cycle_id"])]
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


# --- машиночитаемый вывод: ключи описаны в HOW_TO_USE.md и не меняются без повышения JSON_VERSION ---

JSON_VERSION = 1


def _quotas_data(store):
    quotas = {role: store.quota(role) for role in ROLES}
    return {role: {"state": row["state"] if row else "unknown", "note": row["note"] if row else "",
                   "observed_at": row["observed_at"] if row else None} for role, row in quotas.items()}


def _task_data(task):
    data = {name: task[name] for name in ("id", "cycle_id", "kind", "title", "role", "status", "pause_reason",
                                          "review_verdict", "cycle_count", "created_at", "updated_at")}
    return {**data, "attempt": attempt_id(task)}


def _cycle_data(store, cycle_id):
    cycle, tasks = store.cycle(cycle_id), store.tasks(cycle_id)
    work = _last_work(tasks)
    verdicts = [task["review_verdict"] for task in tasks if task["kind"] == "review" and task["review_verdict"]]
    who, what = _next_step(store, cycle_id)
    return {
        "id": cycle_id,
        "title": tasks[0]["title"] if tasks else None,
        "state": cycle["state"] if cycle else None,
        "reason": cycle["reason"] if cycle else None,
        "closed_by_owner": bool(cycle and closed_by_owner(cycle)),
        "project": cycle["project"] if cycle else None,
        "round": tasks[-1]["cycle_count"] if tasks else None,
        "max_rounds": MAX_ROUNDS,
        "verdict": verdicts[-1] if verdicts else None,
        "waiting_for": who,
        "next_step": what,
        "damage": _damage(cycle, tasks),
        "written": [{"project": project, "files": done, "remaining": left}
                    for project, done, left in (_written(store, work["id"])[1] if work else [])],
        "tasks": [_task_data(task) for task in tasks],
    }


def _unfinished_data(store):
    return [{"task_id": row["task_id"], "project": row["project"]} for row in files.unfinished(store)]


def overview_data(store, show_all=False):
    cycles, hidden = _shown_cycles(store, show_all)
    return {
        "version": JSON_VERSION,
        "quotas": _quotas_data(store),
        "cycles": [_cycle_data(store, cycle_id) for cycle_id in cycles],
        "hidden_closed_cycles": hidden,
        "unfinished": _unfinished_data(store),
    }


def details_data(store, task_id):
    task = store.task(task_id)
    return {
        "version": JSON_VERSION,
        "quotas": _quotas_data(store),
        "task": {
            **_task_data(task),
            "description": task["description"],
            "result": task["result"],
            "files": [{"path": row["path"], "size": len(row["content"]), "sha256": row["sha256"]}
                      for row in store.files(task_id)],
            "events": [{"at": row["at"], "type": row["type"], "from_status": row["from_status"],
                        "to_status": row["to_status"], "details": json.loads(row["details"])}
                       for row in store.events(task_id)],
        },
        "cycle": _cycle_data(store, task["cycle_id"]),
        "unfinished": [row for row in _unfinished_data(store) if row["task_id"] == task_id],
    }


def _check_database(store):
    lines = [f"  версия {store.db.execute('PRAGMA user_version').fetchone()[0]}"]
    broken = [row[0] for row in store.db.execute("PRAGMA integrity_check").fetchall() if row[0] != "ok"]
    broken += [f"строка {row['rowid']} таблицы {row['table']} ссылается на отсутствующую запись в {row['parent']}"
               for row in store.db.execute("PRAGMA foreign_key_check").fetchall()]
    for cycle in store.db.execute("SELECT * FROM cycles ORDER BY id").fetchall():
        damage = _damage(cycle, store.tasks(cycle["id"]))
        if damage:
            broken.append(f"цикл {cycle['id']} ({cycle['state']}): {damage}")
    if broken:
        lines.append("  ПОВРЕЖДЕНА. Остановите работу, сохраните копию файла и не удаляйте его: в нём точки отката.")
        return lines + [f"  {text}" for text in broken], True
    return lines + ["  исправна"], False


def _check_unfinished(store):
    lines = []
    for row in files.unfinished(store):
        name = f"запись {row['id']} задачи {row['task_id']} в {row['project']}"
        lines.append((f"  откат прерван, начат {row['rollback_started_at']}: {name}" if row["rollback_started_at"] else
                      f"  apply прерван, начат {row['created_at']}: {name}")
                     + f". Выполните rollback {row['task_id']}")
        if not os.path.isdir(row["project"]):
            lines.append("    папки проекта сейчас нет: верните её на место, иначе rollback откажет")
    return lines or ["  нет"], bool(lines)


def _check_cycles(store):
    found = [f"  {text}" for text in checks.cycles(store)]
    return found or ["  расхождений нет"], bool(found)


def _check_files(store):
    found = [f"  {text}" for text in checks.files_and_applies(store)]
    return found or ["  расхождений нет"], bool(found)


def _check_backups(store):
    found = backup.existing(store.path)
    lines = [f"  {len(found)}, последняя: {found[-1]}" if found else "  нет"]
    if not backup.enabled():
        lines.append(f"  новые не создаются: задана переменная {backup.SWITCH}")
    return lines, False


def _check_quotas(store):
    return [f"  {quota_text(store, role)}" for role in ROLES], False


def _check_decisions(store):
    lines = []
    for row in store.db.execute("SELECT * FROM cycles WHERE state = 'needs_owner_decision' ORDER BY id").fetchall():
        tasks = store.tasks(row["id"])
        title = f"задача {tasks[-1]['id']} «{tasks[0]['title']}»" if tasks else f"цикл {row['id']}"
        lines.append(f"  {title} — {row['reason']}")
        if tasks:
            lines.append(f"    {_close_hint(tasks[-1]['id'])}")
        work = _last_work(tasks)
        if work:
            lines += [f"    {text}" for text in _written_text(store, work["id"])]
    return lines or ["  нет"], False


def doctor(store):
    """Возвращает (строки, есть ли неисправность). Ничего не исправляет.

    Разделы независимы: если один прочитать нельзя, остальные всё равно выводятся.
    """
    lines, failed = [], False
    for title, check in (
        (f"База: {store.path}", _check_database),
        ("Задачи, циклы и журнал:", _check_cycles),
        ("Файлы результата и записи в проект:", _check_files),
        ("Незавершённые apply и rollback:", _check_unfinished),
        ("Квоты:", _check_quotas),
        ("Ждут решения владельца (needs_owner_decision):", _check_decisions),
        ("Резервные копии базы:", _check_backups),
    ):
        try:
            # Одно состояние на раздел: команда в соседнем окне не должна выглядеть расхождением.
            store.db.execute("BEGIN")
            found, bad = check(store)
        except Exception as error:  # в повреждённой базе значение может быть любым, а отчёт нужен целиком
            found, bad = [f"  НЕ УДАЛОСЬ ПРОЧИТАТЬ: {error}. Сохраните копию файла базы и не удаляйте его."], True
        finally:
            if store.db.in_transaction:
                store.db.execute("ROLLBACK")
        lines += [title, *found]
        failed = failed or bad
    return lines + ["Итог: " + ("нужно вмешательство, см. выше." if failed else "неисправностей нет.")], failed
