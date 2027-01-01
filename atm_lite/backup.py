"""Резервные копии базы: файлы atm.db.ГГГГММДД-ЧЧММСС-микросекунды.bak рядом с ней, время UTC."""

import os
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

KEEP = 5
SWITCH = "ATM_NO_BACKUP"


def enabled():
    return os.environ.get(SWITCH, "") in ("", "0")


def existing(path):
    """Копии этой базы от старых к новым. Файлы с другими именами, в том числе ваши копии, не считаются."""
    name = re.compile(re.escape(path.name) + r"\.\d{8}-\d{6}-\d{6}\.bak")
    try:
        return sorted(item for item in path.parent.iterdir() if name.fullmatch(item.name))
    except OSError:
        return []


def hint(path):
    """Подсказка для случая, когда саму базу открыть нельзя."""
    found = existing(path)
    return f" Есть резервная копия: {found[-1]}. Как восстановить: HOW_TO_USE.md, «Резервные копии»." if found else ""


def create(path):
    """Полная проверенная копия последнего сохранённого состояния базы. Лишние старые копии удаляет."""
    if not enabled():
        return
    target = path.with_name(f"{path.name}.{datetime.now(timezone.utc):%Y%m%d-%H%M%S-%f}.bak")
    temporary = path.with_name(path.name + ".bak-tmp")  # недописанная копия не должна выглядеть готовой
    temporary.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(path, timeout=10)) as source, closing(sqlite3.connect(temporary)) as copy:
            # Чтение открывается заранее: backup() ждал бы занятую базу бесконечно, а запрос ждёт timeout.
            source.execute("BEGIN")
            source.execute("SELECT count(*) FROM sqlite_master").fetchone()
            source.backup(copy)
            problem = copy.execute("PRAGMA quick_check(1)").fetchone()[0]
            if problem != "ok":  # копия повреждённой базы вытеснила бы исправные
                raise sqlite3.DatabaseError(f"база повреждена ({problem})")
        shutil.copymode(path, temporary)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    others = [item for item in existing(path) if item != target]
    for item in others[:max(0, len(others) - KEEP + 1)]:
        try:
            item.unlink()
        except OSError:
            pass  # файл занят: уйдёт в следующий раз
