"""Проверка путей и управляемая запись файлов с точкой отката."""

import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path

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


def folder(text):
    path = Path(text).resolve()
    if not path.is_dir():
        raise AtmError(f"Папка {path} не существует.")
    return path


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


def apply(store, task_id, paths=None, project=None, owner_decision=None):
    """Записывает выбранные файлы результата (paths=None — все). Возвращает (номер, папка, файлы)."""
    with store.transaction():
        task = store.task(task_id)
        cycle = store.cycle(task["cycle_id"])
        if task["kind"] != "work" or task["status"] != "completed":
            raise AtmError("Apply возможен только для завершённой рабочей задачи (не для ревью).")
        if not (task["review_verdict"] or "").startswith("APPROVED") and not owner_decision:
            raise AtmError(
                f"Задача {task_id} не одобрена ревью (вердикт: {task['review_verdict'] or 'нет'}). "
                "Владелец может разрешить запись явно: --owner-decision \"причина\"."
            )
        requested = str(folder(project)) if project else None
        if cycle["project"] and requested and os.path.normcase(cycle["project"]) != os.path.normcase(requested):
            raise AtmError(f"Для задачи разрешён только проект {cycle['project']}.")
        if not (cycle["project"] or requested):
            raise AtmError("Для задачи не задан проект. Укажите папку: --project ПАПКА.")
        root = folder(cycle["project"] or requested)

        available = {row["path"]: row["content"] for row in store.files(task_id)}
        chosen = list(available) if paths is None else clean_paths(paths)
        unknown = [path for path in chosen if path not in available]
        if unknown:
            raise AtmError(f"Этих файлов нет в результате задачи {task_id}: {', '.join(unknown)}.")
        if not chosen:
            raise AtmError(f"В результате задачи {task_id} нет файлов.")
        unfinished = store.db.execute(
            "SELECT task_id FROM applies WHERE project = ? AND state = 'prepared'", (str(root),)
        ).fetchone()
        if unfinished:
            raise AtmError(
                f"В этом проекте есть прерванная запись. Сначала выполните: rollback {unfinished['task_id']}."
            )

        before, new_dirs = {}, []
        for path in chosen:
            target = locate(root, path)
            if os.path.normcase(target).startswith(os.path.normcase(store.path)):
                raise AtmError("Нельзя записывать поверх базы ATM-Lite.")
            before[path] = read(root, path)
            parent = path.rpartition("/")[0]
            while parent and not (root / parent).exists():
                if parent not in new_dirs:
                    new_dirs.append(parent)
                parent = parent.rpartition("/")[0]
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


def rollback(store, task_id):
    """Отменяет последнюю неотменённую запись задачи. Возвращает (номер, папка, файлы)."""
    store.task(task_id)
    row = store.db.execute(
        "SELECT * FROM applies WHERE task_id = ? AND state <> 'rolled_back' ORDER BY id DESC", (task_id,)
    ).fetchone()
    if row is None:
        raise AtmError(f"У задачи {task_id} нет записи, которую можно отменить.")
    newer = store.db.execute(
        "SELECT a.task_id, f.path FROM applies a JOIN apply_files f ON f.apply_id = a.id"
        " JOIN apply_files mine ON mine.apply_id = ? AND mine.path = f.path"
        " WHERE a.id > ? AND a.project = ? AND a.state <> 'rolled_back' ORDER BY a.id DESC",
        (row["id"], row["id"], row["project"]),
    ).fetchone()
    if newer:
        raise AtmError(
            f"{newer['path']} позже записан задачей {newer['task_id']}. Сначала выполните: rollback {newer['task_id']}."
        )
    return row["id"], Path(row["project"]), _undo(store, row["id"])


def _undo(store, apply_id):
    record = store.db.execute("SELECT * FROM applies WHERE id = ?", (apply_id,)).fetchone()
    files = store.db.execute("SELECT * FROM apply_files WHERE apply_id = ? ORDER BY path", (apply_id,)).fetchall()
    root = folder(record["project"])
    # Сначала проверяем всё: чужие правки, сделанные после записи, не затираем.
    changed = [row["path"] for row in files if read(root, row["path"]) not in (row["before"], row["after"])]
    if changed:
        raise AtmError(f"После записи файлы изменены, откат их затёр бы: {', '.join(changed)}. Ничего не изменено.")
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
    for path in json.loads(record["created_dirs"]):  # от вложенных к внешним
        try:
            (root / path).rmdir()
        except OSError:
            pass  # папки уже нет или в ней появились другие файлы
    with store.transaction():
        store.db.execute("UPDATE applies SET state = 'rolled_back' WHERE id = ?", (apply_id,))
        store.add_event(record["task_id"], "rolled_back", apply_id=apply_id)
    return [row["path"] for row in files]
