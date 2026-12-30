"""Командная строка ATM-Lite."""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

from . import files
from .orchestrator import Orchestrator, attempt_id
from .store import MAX_ROUNDS, PAUSE_REASONS, QUOTA_STATES, ROLES, AtmError, Store

DEFAULT_DB = Path(__file__).resolve().parent.parent / "atm.db"
PAUSED_BY_QUOTA = 3


def _parser():
    parser = argparse.ArgumentParser(prog="python -m atm_lite", description="ATM-Lite: задачи для Claude и Codex.")
    parser.add_argument("--db", help="файл базы (по умолчанию переменная ATM_DB или atm.db в папке репозитория)")
    commands = parser.add_subparsers(dest="command", required=True, metavar="команда")

    def command(name, text, with_id=True, **options):
        sub = commands.add_parser(name, help=text, description=text, **options)
        if with_id:
            sub.add_argument("id", type=int, help="номер задачи")
        return sub

    def text_options(sub, what):
        group = sub.add_mutually_exclusive_group(required=True)
        group.add_argument("--text", help=what)
        group.add_argument("--text-file", metavar="ФАЙЛ", help=f"{what} из файла UTF-8, «-» — со стандартного ввода")

    sub = command("create", "создать задачу", with_id=False)
    sub.add_argument("title", help="название")
    group = sub.add_mutually_exclusive_group()
    group.add_argument("--text", default="", help="постановка")
    group.add_argument("--text-file", metavar="ФАЙЛ", help="постановка из файла UTF-8, «-» — со стандартного ввода")
    sub.add_argument("--role", choices=ROLES)
    sub.add_argument("--project", metavar="ПАПКА", help="единственный проект, куда разрешён apply")

    sub = command("status", "список задач или подробности одной", with_id=False, aliases=["list"])
    sub.add_argument("id", type=int, nargs="?", help="номер задачи")
    sub.add_argument("--brief", action="store_true", help="показать задание для агента")
    sub.add_argument("--out", metavar="ПАПКА", help="вместе с --brief: выгрузить задание и файлы")

    sub = command("quota", "показать или записать наблюдение квоты", with_id=False)
    sub.add_argument("role", nargs="?", choices=ROLES)
    sub.add_argument("state", nargs="?", choices=tuple(QUOTA_STATES))
    sub.add_argument("--note", default="", help="примечание, например время сброса")

    command("assign", "назначить роль").add_argument("role", choices=ROLES)
    command("dispatch", "запустить задачу и получить задание для агента").add_argument(
        "--out", metavar="ПАПКА", help="выгрузить задание и файлы в новую папку"
    )

    def attempt_option(sub):
        sub.add_argument("--attempt", required=True, metavar="N.M",
                         help="попытка, к которой относится ответ: строка «Попытка» в задании")

    sub = command("result", "записать результат; ревью Codex создаётся само")
    attempt_option(sub)
    text_options(sub, "итог работы")
    sub.add_argument("--source", metavar="ПАПКА", help="папка с подготовленными файлами")
    sub.add_argument("--file", action="append", default=[], metavar="ПУТЬ", help="файл результата, можно повторять")
    sub.add_argument("--failed", action="store_true", help="работа не удалась")
    sub.add_argument("--allow-missing", action="store_true", help="разрешить не повторять файлы прошлого круга")

    sub = command("review", "записать вердикт Codex; он возвращается в задачу сам")
    attempt_option(sub)
    sub.add_argument("--verdict", required=True,
                     help="APPROVED, APPROVED_WITH_NOTES, CHANGES_REQUIRED или REJECTED")
    text_options(sub, "замечания и доказательства")

    sub = command("apply", "записать файлы результата в проект")
    group = sub.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", action="append", metavar="ПУТЬ", help="какой файл записать, можно повторять")
    group.add_argument("--all", action="store_true", help="записать все файлы результата")
    sub.add_argument("--project", metavar="ПАПКА", help="проект, если он не задан при создании")
    sub.add_argument("--owner-decision", metavar="ПРИЧИНА", help="решение владельца записать без одобрения ревью")

    command("rollback", "отменить последнюю запись задачи")
    command("pause", "поставить на паузу").add_argument("--reason", choices=PAUSE_REASONS, default="OWNER")
    command("resume", "вернуть в очередь")
    command("cancel", "отменить задачу и её цикл")
    return parser


def _text(args):
    if not args.text_file:
        return args.text
    data = sys.stdin.buffer.read() if args.text_file == "-" else Path(args.text_file).read_bytes()
    return data.decode("utf-8-sig")


def _print_list(store):
    rows = store.tasks()
    if not rows:
        print("Задач нет.")
    for row in rows:
        kind = "ревью" if row["kind"] == "review" else "работа"
        status = row["status"] + (f" ({row['pause_reason']})" if row["pause_reason"] else "")
        extra = f" | {row['review_verdict']}" if row["review_verdict"] else ""
        print(f"{row['id']:>4} | {row['role'] or '-':6} | {kind} {row['cycle_count']}/{MAX_ROUNDS} | "
              f"{status}{extra} | {row['title']}")
    stopped = store.db.execute(
        "SELECT c.reason, max(t.id) AS id, min(t.title) AS title FROM cycles c JOIN tasks t ON t.cycle_id = c.id"
        " WHERE c.state = 'needs_owner_decision' GROUP BY c.id"
    ).fetchall()
    for row in files.unfinished(store):
        print(f"Не завершена запись или откат в {row['project']}: выполните rollback {row['task_id']}")
    for row in stopped:
        print(f"needs_owner_decision: задача {row['id']} «{row['title']}» — {row['reason']}")


def _print_task(store, task_id):
    task = store.task(task_id)
    cycle = store.cycle(task["cycle_id"])
    for name in ("id", "title", "description", "role", "status", "pause_reason", "result", "review_verdict",
                 "cycle_count", "created_at", "updated_at"):
        print(f"{name}: {task[name] if task[name] is not None else '-'}")
    print(f"попытка: {attempt_id(task) or '-'}")
    print(f"цикл: {cycle['state']}{' — ' + cycle['reason'] if cycle['reason'] else ''}")
    print("задачи цикла: " + ", ".join(
        f"{row['id']} ({row['role'] or '-'}, {row['status']})" for row in store.tasks(cycle["id"])))
    print(f"проект: {cycle['project'] or '-'}")
    for row in store.files(task_id):
        print(f"файл: {row['path']} ({len(row['content'])} байт)")
    print("журнал:")
    for row in store.events(task_id):
        change = f" {row['from_status'] or '-'} -> {row['to_status']}" if row["to_status"] else ""
        print(f"  {row['at']} {row['type']}{change} {row['details']}")


def _run(args):
    path = args.db or os.environ.get("ATM_DB") or DEFAULT_DB
    with Store(path, create=args.command in ("create", "quota")) as store:
        atm = Orchestrator(store)
        name = args.command
        if name == "create":
            task_id = atm.create(args.title, _text(args), args.role, args.project)
            print(f"Создана задача {task_id}.")
        elif name in ("status", "list"):
            if args.id is None:
                if args.brief or args.out:
                    raise AtmError("Для --brief и --out нужен номер задачи.")
                _print_list(store)
            elif args.brief:
                print(atm.brief(args.id, args.out), end="")
            elif args.out:
                raise AtmError("--out работает только вместе с --brief.")
            else:
                _print_task(store, args.id)
        elif name == "quota":
            if args.role and not args.state:
                raise AtmError("Укажите состояние квоты: " + ", ".join(QUOTA_STATES) + ".")
            if args.role:
                atm.set_quota(args.role, args.state, args.note)
            for role in ROLES:
                row = store.quota(role)
                print(f"{role}: {row['state']}, наблюдение {row['observed_at']} {row['note']}".rstrip() if row
                      else f"{role}: unknown, наблюдений нет")
        elif name == "assign":
            atm.assign(args.id, args.role)
            print(f"Задача {args.id} назначена: {args.role}.")
        elif name == "dispatch":
            brief = atm.dispatch(args.id, args.out)
            if brief is None:
                task = store.task(args.id)
                print(f"Задача {args.id} не запущена: квота {task['role']} не available, статус paused "
                      f"({task['pause_reason']}).\nКогда квота появится: quota {task['role']} available, "
                      f"затем resume {args.id} и dispatch {args.id}.")
                return PAUSED_BY_QUOTA
            print(brief, end="")
            print(f"--- Задача {args.id} запущена (running), попытка {attempt_id(store.task(args.id))}."
                  + (f" Задание и файлы: {Path(args.out).resolve()}" if args.out else ""))
        elif name == "result":
            review_id = atm.result(args.id, args.attempt, _text(args), args.source, args.file, args.failed,
                                   args.allow_missing)
            print(f"Результат задачи {args.id} записан." + (f" Codex поставлено ревью {review_id}." if review_id else ""))
            _print_cycle(store, args.id)
        elif name == "review":
            next_id = atm.review(args.id, args.attempt, args.verdict, _text(args))
            print("Вердикт записан и возвращён в задачу." + (f" Claude поставлено исправление {next_id}." if next_id else ""))
            _print_cycle(store, args.id)
        elif name == "apply":
            number, root, paths = files.apply(store, args.id, None if args.all else args.file, args.project,
                                              args.owner_decision)
            print(f"Запись {number} в {root}: {', '.join(paths)}. Отмена: rollback {args.id}.")
        elif name == "rollback":
            number, root, paths = files.rollback(store, args.id)
            print(f"Запись {number} в {root} отменена: {', '.join(paths)}.")
        else:
            if name == "pause":
                atm.pause(args.id, args.reason)
            else:
                getattr(atm, name)(args.id)
            print(f"Задача {args.id}: {store.task(args.id)['status']}.")
    return 0


def _print_cycle(store, task_id):
    cycle = store.cycle(store.task(task_id)["cycle_id"])
    if cycle["state"] != "active":
        print(f"Цикл: {cycle['state']}{' — ' + cycle['reason'] if cycle['reason'] else ''}.")


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # консоль Windows не всегда знает все символы
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except (AtmError, OSError, UnicodeError, sqlite3.Error) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
