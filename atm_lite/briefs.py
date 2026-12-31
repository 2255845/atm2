"""Задание для агента: шаблон, данные цикла и папка с файлами."""

import re
from pathlib import Path
from string import Template

from . import files as project_files
from .store import MAX_ROUNDS, VERDICTS, AtmError

TEMPLATES = Path(__file__).resolve().parent / "templates"
REQUIRED = ("attempt", "description", "remarks", "files", "history")
_ATTEMPT_LINE = re.compile(r"[\s#>*_`«\"]*попытка[\s*_`]*:?[\s*_`]*([0-9]+\.[0-9]+)[\s*_`»\".]*", re.IGNORECASE)


def attempt_id(task):
    """Идентификатор запуска, например 3.2 — второй запуск задачи 3. None, если запусков не было."""
    return f"{task['id']}.{task['attempt']}" if task["attempt"] else None


def attempt_from_answer(text):
    """Попытка из первой непустой строки ответа («Попытка: 3.2») или None."""
    lines = text.lstrip("\ufeff").strip().splitlines()
    match = _ATTEMPT_LINE.fullmatch(lines[0]) if lines else None
    return match and match[1]


def _template(task, path):
    if path is None:
        if task["kind"] == "review":
            name = "codex_review"
        elif task["role"] == "codex":
            name = "codex_work"
        else:
            name = "claude" if task["cycle_count"] == 1 else "claude_fix"
        path = TEMPLATES / f"{name}.md"
    try:
        template = Template(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError) as error:
        raise AtmError(f"Не удалось прочитать шаблон {path}: {error}") from error
    return path, template


def _fill(path, template, values, needed):
    names = template.get_identifiers()
    unknown = [name for name in names if name not in values]
    if unknown:
        raise AtmError(f"Шаблон {path}: неизвестные поля ${', $'.join(unknown)}. Доступны: ${', $'.join(values)}.")
    missing = [name for name in needed if name not in names]
    if missing:
        raise AtmError(f"Шаблон {path}: нет обязательных полей ${', $'.join(missing)}, без них агент получит не всё.")
    try:
        text = template.substitute(values)
    except ValueError as error:
        raise AtmError(f"Шаблон {path}: одиночный знак $ нужно писать как $$ ({error}).") from error
    return text.rstrip("\n") + "\n"


def _files_section(title, rows, place):
    lines = [f"## {title}", ""] + [f"- {row['path']} (SHA-256 {row['sha256']})" for row in rows]
    return "\n".join(lines + ["", place, ""]) + "\n"


def build(store, task_id, out=None, template=None):
    """Полный текст задания. С out кладёт brief.md и материалы прошлой работы в новую или пустую папку."""
    task = store.task(task_id)
    cycle = store.cycle(task["cycle_id"])
    review = task["kind"] == "review"
    history = [row for row in store.tasks(task["cycle_id"]) if row["id"] < task["id"]]
    works = [row for row in history if row["kind"] == "work"]
    reviews = [row for row in history if row["kind"] == "review"]
    # Для исправления последний результат — прошлый круг, для ревью — то, что сейчас проверяется.
    current = store.files(works[-1]["id"]) if works else []
    previous = store.files(works[-2]["id"]) if review and len(works) > 1 else []
    last_review = reviews[-1] if reviews else None

    remarks = ""
    if last_review:
        remarks = (f"## {'Прошлые замечания' if review else 'Что исправить'}: ревью Codex, круг "
                   f"{last_review['cycle_count']}, {last_review['review_verdict']}\n\n{last_review['result']}\n")
    listing = ""
    for title, rows, name in (("Файлы результата", current, "files"),
                              ("Файлы предыдущего круга для сравнения", previous, "previous_files")):
        if rows:
            number = works[-1 if rows is current else -2]["cycle_count"]
            place = (f"Файлы лежат в папке {name} рядом с этим заданием." if out else
                     "К этому тексту содержимое файлов не приложено. Если его нет, попроси его у оператора.")
            listing += _files_section(f"{title}, круг {number}", rows, place)
    story = []
    for row in reversed(history):
        if row["kind"] == "work":
            story.append(f"## Результат Claude, круг {row['cycle_count']}\n\n{row['result']}\n")
        elif row is not last_review:
            story.append(f"## Ревью Codex, круг {row['cycle_count']}: {row['review_verdict']}\n\n{row['result']}\n")
    path, pattern = _template(task, template)
    text = _fill(path, pattern, {
        "id": task_id,
        "title": task["title"],
        "role": {"claude": "Claude", "codex": "Codex"}.get(task["role"], "не назначен"),
        "round": task["cycle_count"],
        "max_rounds": MAX_ROUNDS,
        "attempt": attempt_id(task) or "ещё не запущена",
        "project": cycle["project"] or "не задан",
        "description": task["description"] or "(описания нет)",
        "remarks": remarks,
        "files": listing,
        "history": "\n".join(story),
        "verdicts": " / ".join(VERDICTS),
    }, REQUIRED if template else ())
    if out:
        root = Path(out).resolve()
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            raise AtmError(f"{root} уже существует и не пуста. Укажите новую папку.")
        root.mkdir(parents=True, exist_ok=True)
        for name, rows in (("files", current), ("previous_files", previous)):
            if rows:
                (root / name).mkdir()
                project_files.export(rows, root / name)
        if last_review:
            (root / "previous_review.md").write_text(remarks[1:], encoding="utf-8")
        (root / "brief.md").write_text(text, encoding="utf-8")
    return text
