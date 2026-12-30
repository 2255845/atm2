"""Правила работы: назначение, квоты, автоматический обмен Claude <-> Codex, лимит 3/3."""

from pathlib import Path

from . import files as project_files
from .store import MAX_ROUNDS, PAUSE_REASONS, QUOTA_STATES, ROLES, VERDICTS, AtmError, now


def _required(text, name):
    if not text or not text.strip():
        raise AtmError(f"{name}: текст не может быть пустым.")
    return text.strip()


def _choice(value, allowed, name):
    if value not in allowed:
        raise AtmError(f"{name}: недопустимое значение {value!r}. Варианты: {', '.join(allowed)}.")
    return value


def attempt_id(task):
    """Идентификатор запуска, например 3.2 — второй запуск задачи 3. None, если запусков не было."""
    return f"{task['id']}.{task['attempt']}" if task["attempt"] else None


class Orchestrator:
    def __init__(self, store):
        self.store = store

    def create(self, title, description="", role=None, project=None):
        title = _required(title, "Название")
        if role is not None:
            _choice(role, ROLES, "Роль")
        root = str(project_files.folder(project)) if project else None
        with self.store.transaction():
            cycle_id = self.store.db.execute(
                "INSERT INTO cycles (state, project) VALUES ('active', ?)", (root,)
            ).lastrowid
            return self.store.add_task(cycle_id, "work", title, description.strip(), role, 1)

    def assign(self, task_id, role):
        _choice(role, ROLES, "Роль")
        with self.store.transaction():
            task = self.store.task(task_id)
            if task["kind"] != "work" or task["cycle_count"] != 1:
                raise AtmError("Роль ревью и заданий на исправление назначается автоматически и не меняется.")
            if task["status"] not in ("queued", "paused"):
                raise AtmError(f"Роль нельзя менять в статусе {task['status']}.")
            self.store.db.execute("UPDATE tasks SET role = ?, updated_at = ? WHERE id = ?", (role, now(), task_id))
            self.store.add_event(task_id, "assigned", before_role=task["role"], role=role)

    def set_quota(self, role, state, note=""):
        _choice(role, ROLES, "Роль")
        _choice(state, tuple(QUOTA_STATES), "Квота")
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO quotas (role, state, note, observed_at) VALUES (?, ?, ?, ?) ON CONFLICT (role)"
                " DO UPDATE SET state = excluded.state, note = excluded.note, observed_at = excluded.observed_at",
                (role, state, note, now()),
            )

    def dispatch(self, task_id, out=None):
        """Запускает задачу. Возвращает задание для агента или None, если её остановила квота."""
        with self.store.transaction():
            task = self.store.task(task_id)
            if task["status"] != "queued":
                hint = " Сначала выполните resume." if task["status"] == "paused" else ""
                raise AtmError(f"Запустить можно только задачу в статусе queued, сейчас {task['status']}.{hint}")
            if task["role"] is None:
                raise AtmError(f"Задаче {task_id} не назначена роль. Выполните: assign {task_id} claude.")
            quota = self.store.quota(task["role"])
            state = quota["state"] if quota else "unknown"
            observed_at = quota["observed_at"] if quota else None
            reason = QUOTA_STATES[state]
            if reason:
                self.store.change_status(task, "paused", pause_reason=reason, quota=state, observed_at=observed_at)
                return None
            self.store.db.execute("UPDATE tasks SET attempt = attempt + 1 WHERE id = ?", (task_id,))
            self.store.change_status(task, "running", quota=state, observed_at=observed_at,
                                     attempt=attempt_id(self.store.task(task_id)))
            # Если папку записать не удалось, запуск не фиксируется.
            return self.brief(task_id, out)

    @staticmethod
    def _check_attempt(task, attempt):
        """Ответ принимается только от текущего запуска."""
        if task["status"] == "running" and attempt != attempt_id(task):
            raise AtmError(
                f"Ответ относится к попытке {attempt}, а сейчас выполняется {attempt_id(task)}. Ответ не принят."
            )

    def result(self, task_id, attempt, text, source=None, paths=(), failed=False, allow_missing=False):
        """Принимает итог работы. Возвращает номер автоматически созданного ревью или None."""
        text = _required(text, "Результат")
        paths = project_files.clean_paths(paths)
        if paths and not source:
            raise AtmError("Для файлов результата укажите папку, из которой их взять: --source ПАПКА.")
        if paths and failed:
            raise AtmError("К неудачному результату файлы не прикладываются.")
        contents = {}
        for path in paths:
            contents[path] = project_files.read(project_files.folder(source), path)
            if contents[path] is None:
                raise AtmError(f"Файл {path} не найден в {source}.")
        with self.store.transaction():
            task = self.store.task(task_id)
            self._check_attempt(task, attempt)
            if failed:
                self.store.change_status(task, "failed", result=text, attempt=attempt)
                self.store.set_cycle(task, "needs_owner_decision", f"задача {task_id} не выполнена")
                return None
            if task["kind"] == "review":
                raise AtmError(f"Это ревью. Запишите вердикт командой: review {task_id} --verdict ...")
            self.store.change_status(task, "completed", result=text, files=paths, attempt=attempt)
            if task["cycle_count"] > 1 and not allow_missing:
                previous = self._step(task["cycle_id"], "work", task["cycle_count"] - 1)
                missing = [row["path"] for row in self.store.files(previous["id"]) if row["path"] not in contents]
                if missing:
                    raise AtmError(
                        "Результат круга должен содержать полный набор файлов. Не указаны файлы прошлого круга: "
                        f"{', '.join(missing)}. Если они больше не нужны, добавьте --allow-missing."
                    )
            self.store.db.executemany(
                "INSERT INTO task_files (task_id, path, content, sha256) VALUES (?, ?, ?, ?)",
                [(task_id, path, data, project_files.sha256(data)) for path, data in contents.items()],
            )
            if task["role"] == "codex":  # самостоятельная работа Codex: ревьюировать её некому
                self.store.set_cycle(task, "finished")
                return None
            return self.store.add_task(
                task["cycle_id"], "review", task["title"], task["description"], "codex", task["cycle_count"]
            )

    def review(self, task_id, attempt, verdict, text):
        """Записывает вердикт. Возвращает номер следующего задания Claude или None, если цикл окончен."""
        verdict = " ".join(verdict.upper().replace("_", " ").replace("-", " ").split())
        _choice(verdict, VERDICTS, "Вердикт")
        text = _required(text, "Ревью")
        with self.store.transaction():
            task = self.store.task(task_id)
            if task["kind"] == "work":  # можно назвать и саму задачу Claude
                task = self._step(task["cycle_id"], "review", task["cycle_count"])
                if task is None:
                    raise AtmError(f"Для задачи {task_id} ревью ещё не создано: сначала нужен её результат.")
            self._check_attempt(task, attempt)
            self.store.change_status(task, "completed", result=text, verdict=verdict, attempt=attempt)
            work = self._step(task["cycle_id"], "work", task["cycle_count"])
            self.store.db.execute(
                "UPDATE tasks SET review_verdict = ?, updated_at = ? WHERE id IN (?, ?)",
                (verdict, now(), task["id"], work["id"]),
            )
            self.store.add_event(work["id"], "verdict_received", verdict=verdict, review_task=task["id"])
            if verdict.startswith("APPROVED"):
                self.store.set_cycle(task, "approved")
            elif verdict == "REJECTED":
                self.store.set_cycle(task, "needs_owner_decision", "работа отклонена ревью")
            elif task["cycle_count"] >= MAX_ROUNDS:
                self.store.set_cycle(
                    task, "needs_owner_decision", f"исчерпан лимит: {MAX_ROUNDS} задания Claude и {MAX_ROUNDS} ревью"
                )
            else:
                return self.store.add_task(
                    task["cycle_id"], "work", task["title"], task["description"], "claude", task["cycle_count"] + 1
                )
            return None

    def pause(self, task_id, reason="OWNER"):
        _choice(reason, PAUSE_REASONS, "Причина паузы")
        with self.store.transaction():
            self.store.change_status(self.store.task(task_id), "paused", pause_reason=reason)

    def resume(self, task_id):
        with self.store.transaction():
            self.store.change_status(self.store.task(task_id), "queued")

    def cancel(self, task_id):
        with self.store.transaction():
            task = self.store.task(task_id)
            self.store.change_status(task, "cancelled")
            self.store.set_cycle(task, "cancelled", f"отменена задача {task_id}")

    def _step(self, cycle_id, kind, number):
        return self.store.db.execute(
            "SELECT * FROM tasks WHERE cycle_id = ? AND kind = ? AND cycle_count = ?", (cycle_id, kind, number)
        ).fetchone()

    # --- задание для агента ---

    def brief(self, task_id, out=None):
        """Полный текст задания. С out кладёт brief.md и файлы в новую или пустую папку."""
        task = self.store.task(task_id)
        cycle = self.store.cycle(task["cycle_id"])
        review = task["kind"] == "review"
        number = task["cycle_count"]
        history = [row for row in self.store.tasks(task["cycle_id"]) if row["id"] < task["id"]]
        lines = [
            f"# {'Ревью' if review else 'Задание'} {task_id}: {task['title']}",
            "",
            f"Исполнитель: {task['role'] or 'не назначен'}. Круг {number} из {MAX_ROUNDS}.",
            f"Попытка: {attempt_id(task) or 'ещё не запущена'}",
        ]
        if cycle["project"]:
            lines.append(f"Проект: {cycle['project']}")
        lines += ["", "## Постановка", "", task["description"] or "(описания нет)", ""]
        for row in history:
            if row["kind"] == "work":
                lines += [f"## Результат Claude, круг {row['cycle_count']}", "", row["result"], ""]
            else:
                lines += [f"## Ревью Codex, круг {row['cycle_count']}: {row['review_verdict']}", "", row["result"], ""]
        works = [row for row in history if row["kind"] == "work"]
        files = self.store.files(works[-1]["id"]) if works else []
        if files:
            lines += [f"## Файлы результата, круг {works[-1]['cycle_count']}", ""]
            lines += [f"- {row['path']} (SHA-256 {row['sha256']})" for row in files]
            lines += ["", "Файлы лежат в папке files рядом с этим заданием." if out else
                      f"Выгрузить файлы: status {task_id} --brief --out ПАПКА", ""]
        lines += ["## Что сделать", "", "Начни ответ со строки «Попытка: ...» из начала этого задания."]
        if review:
            lines += [
                "Проверь результат последнего круга по постановке. Код не меняй. Для замечаний укажи уровень"
                " (Critical / High / Medium / Low) и доказательства.",
                f"Итог — один вердикт: {' / '.join(VERDICTS)}.",
            ]
        else:
            if number > 1:
                lines.append("Исправь подтверждённые замечания последнего ревью.")
            lines += [
                "Выполни постановку в её границах. Не делай commit, push и merge, не пиши прямо в проект:"
                " подготовь файлы в отдельной папке.",
                "В итоге опиши, что сделано, что проверено и какие ограничения остались, и перечисли все файлы"
                " результата.",
            ]
        text = "\n".join(lines) + "\n"
        if out:
            root = Path(out).resolve()
            if root.exists() and (not root.is_dir() or any(root.iterdir())):
                raise AtmError(f"{root} уже существует и не пуста. Укажите новую папку.")
            root.mkdir(parents=True, exist_ok=True)
            if files:
                (root / "files").mkdir()
                project_files.export(files, root / "files")
            (root / "brief.md").write_text(text, encoding="utf-8")
        return text
