"""Командная строка ATM-Lite."""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import files, snapshot, views
from .briefs import attempt_from_answer, attempt_id
from .orchestrator import Orchestrator
from .store import PAUSE_REASONS, QUOTA_STATES, ROLES, AtmError, Store, UsageError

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

    def brief_options(sub, out):
        sub.add_argument("--out", metavar="ПАПКА", help=out)
        sub.add_argument("--template", metavar="ФАЙЛ", help="свой шаблон задания вместо встроенного")

    sub = command("status", "сводка по циклам и квотам или подробности одной задачи", with_id=False, aliases=["list"])
    sub.add_argument("id", type=int, nargs="?", help="номер задачи")
    sub.add_argument("--all", action="store_true", help="без номера: показать и закрытые владельцем циклы")
    sub.add_argument("--json", action="store_true", help="машиночитаемый вывод для скриптов")
    sub.add_argument("--brief", action="store_true", help="показать задание для агента")
    brief_options(sub, "вместе с --brief: выгрузить задание и файлы")

    command("history", "полный журнал событий задачи")
    command("doctor", "проверить базу, незавершённые записи, квоты и решения, которых ждут от владельца", with_id=False)

    sub = command("quota", "показать или записать наблюдение квоты", with_id=False)
    sub.add_argument("role", nargs="?", choices=ROLES)
    sub.add_argument("state", nargs="?", choices=tuple(QUOTA_STATES))
    sub.add_argument("--note", default="", help="примечание, например время сброса")

    command("assign", "назначить роль").add_argument("role", choices=ROLES)
    brief_options(command("dispatch", "запустить задачу и получить задание для агента"),
                  "выгрузить задание и файлы в новую папку")

    def attempt_option(sub, required):
        sub.add_argument("--attempt", required=required, metavar="N.M",
                         help="попытка, к которой относится ответ: строка «Попытка» в ответе агента"
                         + ("" if required else "; нужна, если в первой строке ответа её нет"))

    sub = command("result", "записать результат; ревью Codex создаётся само")
    attempt_option(sub, required=False)
    text_options(sub, "итог работы")
    sub.add_argument("--source", metavar="ПАПКА", help="папка с подготовленными файлами")
    sub.add_argument("--file", action="append", default=[], metavar="ПУТЬ", help="файл результата, можно повторять")
    sub.add_argument("--failed", action="store_true", help="работа не удалась")
    sub.add_argument("--allow-missing", action="store_true", help="разрешить не повторять файлы прошлого круга")

    sub = command("review", "записать вердикт Codex; он возвращается в задачу сам")
    attempt_option(sub, required=True)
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
    command("close", "закрыть цикл, который ждёт решения владельца").add_argument(
        "--reason", required=True, metavar="ПРИЧИНА", help="почему владелец закрывает цикл; попадёт в журнал")

    command("export", "выгрузить цикл задачи в папку: метаданные, тексты, файлы результата, журнал").add_argument(
        "--out", required=True, metavar="ПАПКА", help="новая или пустая папка")
    sub = command("import", "загрузить цикл из папки export; задачи получат новые номера", with_id=False)
    sub.add_argument("--from", dest="source", required=True, metavar="ПАПКА", help="папка, созданная export")
    sub.add_argument("--project", metavar="ПАПКА", help="закрепить проект; путь из снимка сам не закрепляется")
    return parser


def _text(args):
    if not args.text_file:
        return args.text
    data = sys.stdin.buffer.read() if args.text_file == "-" else Path(args.text_file).read_bytes()
    return data.decode("utf-8-sig")


def _print_brief(store, args, brief):
    """В stdout идёт только текст задания, пояснения оператору — в stderr."""
    print("----- Задание для агента: скопируйте текст ниже -----", file=sys.stderr, flush=True)
    print(brief, end="", flush=True)
    print("----- Конец задания -----", file=sys.stderr)
    if args.out:
        root = Path(args.out).resolve()
        print(f"Папка для агента: {root}\nВ ней: {', '.join(sorted(path.name for path in root.iterdir()))}",
              file=sys.stderr)
    elif store.task(args.id)["kind"] == "review" or store.task(args.id)["cycle_count"] > 1:
        print(f"Файлы результата, если они есть, выгрузит команда: status {args.id} --brief --out ПАПКА",
              file=sys.stderr)


def _print_json(data):
    # Только ASCII: кириллица записана как \uXXXX и не портится ни в какой кодировке консоли.
    print(json.dumps(data, indent=2))


def _import(store, index, project):
    ids = snapshot.restore(store, index, project)
    print("Цикл загружен. Номера задач: " + ", ".join(f"{old} → {new}" for old, new in ids.items()) + ".")
    last = index["tasks"][-1]
    if last["status"] == "running":
        print(f"Задача {last['id']} выполнялась, поэтому здесь она на паузе. Ответ на прежнюю попытку записывайте "
              "в исходную базу, а здесь запустите задачу заново.")
    if index["cycle"]["project"] and not project:
        print(f"Проект из снимка не закреплён: {index['cycle']['project']}. Папку нужно указать при apply.")
    _print_cycle(store, ids[last["id"]])


def _run(args):
    path = args.db or os.environ.get("ATM_DB") or DEFAULT_DB
    index = None
    if args.command == "import":  # всё проверяется до открытия базы: отказ не создаст пустую
        index = snapshot.load(args.source)
        if args.project:
            files.folder(args.project)
    with Store(path, create=args.command in ("create", "quota", "import")) as store:
        atm = Orchestrator(store)
        name = args.command
        if name == "create":
            task_id = atm.create(args.title, _text(args), args.role, args.project)
            print(f"Создана задача {task_id}.")
        elif name == "export":
            root, numbers = snapshot.export(store, args.id, args.out)
            print(f"Цикл задачи {args.id} выгружен в {root}: задачи {', '.join(map(str, numbers))}.\n"
                  "Точки отката не выгружаются: rollback возможен только в этой базе.\n"
                  f"Загрузить в другую базу: import --from {views.quote(str(root))}")
        elif name == "import":
            _import(store, index, args.project)
        elif name in ("status", "list"):
            if args.json and (args.brief or args.out or args.template):
                raise AtmError("--json не сочетается с --brief, --out и --template.")
            if args.id is None:
                if args.brief or args.out or args.template:
                    raise AtmError("Для --brief, --out и --template нужен номер задачи.")
                if args.json:
                    _print_json(views.overview_data(store, args.all))
                else:
                    print("\n".join(views.overview(store, args.all)))
            elif args.all:
                raise AtmError("--all работает только без номера задачи.")
            elif args.json:
                _print_json(views.details_data(store, args.id))
            elif args.brief:
                _print_brief(store, args, atm.brief(args.id, args.out, args.template))
            elif args.out or args.template:
                raise AtmError("--out и --template работают только вместе с --brief.")
            else:
                print("\n".join(views.details(store, args.id)))
        elif name == "history":
            print("\n".join(views.history(store, args.id)))
        elif name == "doctor":
            lines, failed = views.doctor(store)
            print("\n".join(lines))
            return int(failed)
        elif name == "quota":
            if args.role and not args.state:
                raise AtmError("Укажите состояние квоты: " + ", ".join(QUOTA_STATES) + ".")
            if args.role:
                atm.set_quota(args.role, args.state, args.note)
            for role in ROLES:
                print(views.quota_text(store, role))
        elif name == "assign":
            atm.assign(args.id, args.role)
            print(f"Задача {args.id} назначена: {args.role}.")
        elif name == "dispatch":
            brief = atm.dispatch(args.id, args.out, args.template)
            if brief is None:
                task = store.task(args.id)
                print(f"Задача {args.id} не запущена: квота {task['role']} не available, статус paused "
                      f"({task['pause_reason']}).\nКогда квота появится: quota {task['role']} available, "
                      f"затем resume {args.id} и dispatch {args.id}.")
                return PAUSED_BY_QUOTA
            _print_brief(store, args, brief)
            print(f"Задача {args.id} запущена (running), попытка {attempt_id(store.task(args.id))}.\n"
                  f"Ждём: {views.waiting(store, store.task(args.id)['cycle_id'])}", file=sys.stderr)
        elif name == "result":
            text = _text(args)
            review_id = atm.result(args.id, args.attempt, text, args.source, args.file, args.failed,
                                   args.allow_missing)
            if not args.attempt:
                print(f"Попытка {attempt_from_answer(text)} взята из первой строки ответа.")
            print(f"Результат задачи {args.id} записан." + (f" Codex поставлено ревью {review_id}." if review_id else ""))
            _print_cycle(store, args.id)
        elif name == "review":
            next_id = atm.review(args.id, args.attempt, args.verdict, _text(args))
            print("Вердикт записан и возвращён в задачу." + (f" Claude поставлено исправление {next_id}." if next_id else ""))
            _print_cycle(store, args.id)
        elif name == "apply":
            number, root, paths = files.apply(store, args.id, None if args.all else args.file, args.project,
                                              args.owner_decision)
            if not files.approved(store.task(args.id)):
                print("Внимание: записано без одобрения Codex, по решению владельца.")
            print(f"Запись {number} в {root}: {', '.join(paths)}. Отмена: rollback {args.id}.")
        elif name == "rollback":
            number, root, paths = files.rollback(store, args.id)
            print(f"Запись {number} в {root} отменена: {', '.join(paths)}.")
        elif name == "close":
            atm.close(args.id, args.reason)
            print(f"Цикл задачи {args.id} «{store.task(args.id)['title']}» закрыт.")
            _print_cycle(store, args.id)
        else:
            if name == "pause":
                atm.pause(args.id, args.reason)
            else:
                getattr(atm, name)(args.id)
            print(f"Задача {args.id}: {store.task(args.id)['status']}.")
    return 0


def _print_cycle(store, task_id):
    print("\n".join(views.summary(store, store.task(task_id)["cycle_id"])))


def _explain(error):
    """Системная ошибка понятными словами; подробности остаются в скобках."""
    if isinstance(error, AtmError):
        return str(error)
    if isinstance(error, FileNotFoundError):
        return f"Файл или папка не найдены: {error.filename} ({error})"
    if isinstance(error, PermissionError):
        return f"Нет доступа: {error.filename}. Возможно, файл открыт в другой программе ({error})"
    if isinstance(error, UnicodeError):
        return f"Текст должен быть в кодировке UTF-8 ({error})"
    if isinstance(error, sqlite3.OperationalError) and "locked" in str(error):
        return f"База занята другой командой ATM-Lite. Дождитесь её завершения и повторите ({error})"
    return str(error)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # консоль Windows не всегда знает все символы
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except (AtmError, OSError, UnicodeError, sqlite3.Error) as error:
        print(f"Ошибка: {_explain(error)}", file=sys.stderr)
        return 2 if isinstance(error, UsageError) else 1
