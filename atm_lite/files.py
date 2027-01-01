"""Проверка путей и управляемая запись файлов с точкой отката."""

import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path

from .backup import existing as backups
from .store import AtmError, now

MAX_FILE_BYTES = 20 * 1024 * 1024
_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_RESERVED = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", re.IGNORECASE)


def clean_path(text):
    """Относительный путь с "/" внутри проекта, одинаково безопасный на Windows и Linux."""
    path = text.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    for part in path.split("/"):
        if part in ("", ".", "..") or part[-1] in ". " or _BAD_CHARS.search(part) or _RESERVED.fullmatch(part):
            raise AtmError(f"Недопустимый путь файла: {text!r}. Нужен относительный путь внутри папки.")
        if part.lower() == ".git":
            raise AtmError(f"Запись внутрь .git запрещена: {text!r}.")
    return path


def clean_paths(texts):
    paths = [clean_path(text) for text in texts]
    if len({path.casefold() for path in paths}) != len(paths):
        raise AtmError("Один и тот же файл указан несколько раз.")
    return paths


def same_path(first, second):
    """Один ли это файл или папка по правилам самой файловой системы (регистр, короткие имена)."""
    try:
        return os.path.samefile(first, second)
    except OSError:  # чего-то нет на диске: различие только в регистре считаем совпадением
        return str(first).casefold() == str(second).casefold()


def _overlap(first, second):
    """Совпадают ли папки или вложена ли одна в другую."""
    return any(same_path(path, second) for path in (first, *first.parents)) or any(
        same_path(path, first) for path in second.parents
    )


def folder(text):
    path = Path(text).resolve()
    if not path.is_dir():
        raise AtmError(f"Папка {path} не существует.")
    return path


def new_folder(text):
    """Новая или пустая папка для выгрузки."""
    root = Path(text).resolve()
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise AtmError(f"{root} уже существует и не пуста. Укажите новую папку.")
    root.mkdir(parents=True, exist_ok=True)
    return root


def locate(root, path):
    """Полный путь; отказ, если по дороге есть ссылка или вместо файла что-то другое."""
    target = root
    parts = path.split("/")
    for index, part in enumerate(parts):
        target = target / part
        last = index == len(parts) - 1
        if not os.path.lexists(target):
            continue
        # resolve() раскрывает и символические ссылки, и точки соединения Windows.
        if target.is_symlink() or os.path.normcase(target.resolve()) != os.path.normcase(
            target.parent.resolve() / part
        ):
            raise AtmError(f"{target} — ссылка; запись и чтение через ссылки запрещены.")
        if last and not target.is_file():
            raise AtmError(f"{target} — не обычный файл.")
        if not last and not target.is_dir():
            raise AtmError(f"{target} — не папка.")
    return root.joinpath(*parts)


def read(root, path):
    """Содержимое файла или None, если его нет."""
    target = locate(root, path)
    if not target.exists():
        return None
    if target.stat().st_size > MAX_FILE_BYTES:
        raise AtmError(f"{target} больше {MAX_FILE_BYTES // 1024 // 1024} МБ.")
    return target.read_bytes()


def sha256(content):
    return hashlib.sha256(content).hexdigest()


def write(root, path, content):
    """Записывает файл целиком через временный файл и замену."""
    target = locate(root, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / f".atm-tmp-{uuid.uuid4().hex}"
    try:
        with open(temporary, "xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if target.exists():
            shutil.copymode(target, temporary)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def export(files, out):
    """Кладёт файлы задачи в папку для передачи агенту."""
    for row in files:
        write(out, row["path"], row["content"])


# --- Apply / rollback ---


def approved(task):
    return (task["review_verdict"] or "").startswith("APPROVED")


def apply(store, task_id, paths=None, project=None, owner_decision=None):
    """Записывает выбранные файлы результата (paths=None — все). Возвращает (номер, папка, файлы)."""
    with store.transaction():
        task = store.task(task_id)
        cycle = store.cycle(task["cycle_id"])
        if task["kind"] == "review":
            work = store.db.execute(
                "SELECT id FROM tasks WHERE cycle_id = ? AND kind = 'work' AND cycle_count = ?",
                (task["cycle_id"], task["cycle_count"]),
            ).fetchone()
            raise AtmError(f"Задача {task_id} — ревью, файлов у неё нет. Файлы у рабочей задачи: apply {work['id']}.")
        if task["status"] != "completed":
            hint = f" Сначала запишите ответ агента: result {task_id}." if task["status"] == "running" else ""
            raise AtmError(f"Apply возможен только для завершённой задачи, а задача {task_id} сейчас "
                           f"{task['status']}.{hint}")
        owner_decision = (owner_decision or "").strip() or None
        if not approved(task) and not owner_decision:
            raise AtmError(
                f"Предупреждение: задача {task_id} не одобрена Codex (вердикт: {task['review_verdict'] or 'нет'}). "
                "В проект ничего не записано. Дождитесь одобрения или, если владелец принимает работу как есть, "
                "добавьте --owner-decision \"причина\"."
            )
        requested = str(folder(project)) if project else None
        if cycle["project"] and requested and not same_path(cycle["project"], requested):
            raise AtmError(f"Для задачи разрешён только проект {cycle['project']}.")
        if not (cycle["project"] or requested):
            raise AtmError("Для задачи не задан проект. Укажите папку: --project ПАПКА.")
        root = folder(cycle["project"] or requested)

        available = {row["path"]: row["content"] for row in store.files(task_id)}
        chosen = list(available) if paths is None else clean_paths(paths)
        unknown = [path for path in chosen if path not in available]
        if unknown:
            raise AtmError(f"Этих файлов нет в результате задачи {task_id}: {', '.join(unknown)}. "
                           f"Есть: {', '.join(available) or 'ни одного'}.")
        if not chosen:
            raise AtmError(f"В результате задачи {task_id} нет файлов.")
        for row in unfinished(store):
            if _overlap(root, Path(row["project"])):
                raise AtmError(
                    f"В этом проекте не завершена запись или откат. Сначала выполните: rollback {row['task_id']}."
                )

        protected = [f"{store.path}{suffix}" for suffix in ("", "-journal", "-wal", "-shm")] + backups(store.path)
        before, new_dirs = {}, []
        for path in chosen:
            target = locate(root, path)
            if any(same_path(part, name) for part in (target, *target.parents) for name in protected):
                raise AtmError("Нельзя записывать поверх базы ATM-Lite.")
            before[path] = read(root, path)
            parent = path.rpartition("/")[0]
            while parent and not (root / parent).exists():
                if parent not in new_dirs:
                    new_dirs.append(parent)
                parent = parent.rpartition("/")[0]
        store.backup()
        # Точка отката фиксируется в базе до первой записи в проект.
        apply_id = store.db.execute(
            "INSERT INTO applies (task_id, project, state, owner_decision, created_dirs, created_at)"
            " VALUES (?, ?, 'prepared', ?, ?, ?)",
            (task_id, str(root), owner_decision, json.dumps(new_dirs), now()),
        ).lastrowid
        store.db.executemany(
            "INSERT INTO apply_files (apply_id, path, before, after) VALUES (?, ?, ?, ?)",
            [(apply_id, path, before[path], available[path]) for path in chosen],
        )
        store.add_event(task_id, "apply_prepared", apply_id=apply_id, project=str(root), files=chosen,
                        owner_decision=owner_decision)

    try:
        for path in chosen:
            if read(root, path) != before[path]:
                raise AtmError(f"{path} изменился во время записи.")
            if before[path] != available[path]:
                write(root, path, available[path])
        with store.transaction():
            store.db.execute("UPDATE applies SET state = 'applied' WHERE id = ?", (apply_id,))
            store.add_event(task_id, "applied", apply_id=apply_id)
    except Exception as error:
        try:
            _undo(store, apply_id)
        except Exception as undo_error:
            raise AtmError(
                f"Запись не удалась: {error}. Автоматический откат тоже не завершён: {undo_error}. "
                f"Точка отката сохранена, повторите: rollback {task_id}."
            ) from error
        raise AtmError(f"Запись не удалась, проект возвращён в исходное состояние: {error}") from error
    return apply_id, root, chosen


def unfinished(store):
    """Прерванные записи и начатые, но не завершённые откаты."""
    return store.db.execute(
        "SELECT * FROM applies WHERE state = 'prepared' OR (state = 'applied' AND rollback_started_at IS NOT NULL)"
        " ORDER BY id"
    ).fetchall()


def rollback(store, task_id):
    """Отменяет последнюю неотменённую запись задачи. Возвращает (номер, папка, файлы)."""
    task = store.task(task_id)
    row = store.db.execute(
        "SELECT * FROM applies WHERE task_id = ? AND state <> 'rolled_back' ORDER BY id DESC", (task_id,)
    ).fetchone()
    if row is None:
        hint = ""
        if task["kind"] == "review":
            hint = " Это ревью: укажите номер рабочей задачи."
        elif store.db.execute("SELECT 1 FROM applies WHERE task_id = ?", (task_id,)).fetchone():
            hint = " Все её записи уже отменены."
        raise AtmError(f"У задачи {task_id} нет записи, которую можно отменить.{hint}")
    newer = store.db.execute(
        "SELECT a.task_id, a.project, f.path FROM applies a JOIN apply_files f ON f.apply_id = a.id"
        " WHERE a.id > ? AND a.state <> 'rolled_back' ORDER BY a.id DESC",
        (row["id"],),
    ).fetchall()
    mine = [
        Path(row["project"], file["path"])
        for file in store.db.execute("SELECT path FROM apply_files WHERE apply_id = ?", (row["id"],))
    ]
    # Сравниваем сами файлы, а не строки: на Windows One.txt и one.txt — один файл.
    for other in newer:
        if any(same_path(path, Path(other["project"], other["path"])) for path in mine):
            raise AtmError(
                f"{other['path']} позже записан задачей {other['task_id']}. "
                f"Сначала выполните: rollback {other['task_id']}."
            )
    try:
        return row["id"], Path(row["project"]), _undo(store, row["id"], backup=True)
    except OSError as error:
        raise AtmError(f"Откат не завершён: {error}. Устраните причину и повторите: rollback {task_id}.") from error


def _undo(store, apply_id, backup=False):
    record = store.db.execute("SELECT * FROM applies WHERE id = ?", (apply_id,)).fetchone()
    files = store.db.execute("SELECT * FROM apply_files WHERE apply_id = ? ORDER BY path", (apply_id,)).fetchall()
    root = folder(record["project"])
    # Прерванная операция оставляет смесь старых и новых файлов. Во всех остальных случаях
    # каждый файл обязан быть таким, каким его записал apply, иначе его менял кто-то другой.
    interrupted = record["state"] == "prepared" or record["rollback_started_at"] is not None
    changed = []
    for row in files:
        current = read(root, row["path"])
        if current != row["after"] and not (interrupted and current == row["before"]):
            changed.append(row["path"])
    if changed:
        raise AtmError(
            f"После записи файлы изменены или удалены: {', '.join(changed)}. Откат не выполнен, файлы не тронуты. "
            "Чтобы откатить, сохраните свои правки отдельно, верните этим файлам содержимое, записанное apply, "
            "и повторите команду."
        )
    with store.transaction():
        if backup:
            store.backup()
        if record["rollback_started_at"] is None:
            store.db.execute("UPDATE applies SET rollback_started_at = ? WHERE id = ?", (now(), apply_id))
            store.add_event(record["task_id"], "rollback_started", apply_id=apply_id)
    for row in files:
        current = read(root, row["path"])
        if current == row["before"]:
            continue
        if current != row["after"]:
            raise AtmError(f"{row['path']} изменился во время отката. Разберитесь с файлом и повторите rollback.")
        if row["before"] is None:
            locate(root, row["path"]).unlink()
        else:
            write(root, row["path"], row["before"])
    for path in sorted(json.loads(record["created_dirs"]), key=lambda path: path.count("/"), reverse=True):
        try:
            (root / path).rmdir()
        except OSError:
            pass  # папки уже нет или в ней появились другие файлы
    with store.transaction():
        store.db.execute("UPDATE applies SET state = 'rolled_back' WHERE id = ?", (apply_id,))
        store.add_event(record["task_id"], "rolled_back", apply_id=apply_id)
    return [row["path"] for row in files]
