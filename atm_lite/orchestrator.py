"""Правила работы: назначение, квоты, автоматический обмен Claude <-> Codex, лимит 3/3."""

from . import briefs
from . import files as project_files
from .briefs import attempt_id
from .store import (
    CLOSED_BY_OWNER, PAUSE_REASONS, QUOTA_STATES, ROLES, VERDICTS, AtmError, UsageError, closed_by_owner,
    decision_reason, now,
)


def _required(text, name):
    if not text or not text.strip():
        raise AtmError(f"{name}: текст не может быть пустым.")
    return text.strip()


def _choice(value, allowed, name):
    if value not in allowed:
        raise AtmError(f"{name}: недопустимое значение {value!r}. Варианты: {', '.join(allowed)}.")
    return value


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

    def dispatch(self, task_id, out=None, template=None):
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
            return self.brief(task_id, out, template)

    @staticmethod
    def _answer_attempt(attempt, text):
        """Попытка из параметра или первой строки ответа. Если есть обе, они обязаны совпасть."""
        written = briefs.attempt_from_answer(text)
        if attempt and written and attempt != written:
            raise AtmError(f"В --attempt указано {attempt}, а в первой строке ответа — попытка {written}. "
                           "Ответ не принят: проверьте, что взяли нужный ответ.")
        return attempt or written

    @staticmethod
    def _check_attempt(task, attempt):
        """Ответ принимается только от текущего запуска."""
        if task["status"] == "running" and attempt != attempt_id(task):
            raise AtmError(
                f"Ответ относится к попытке {attempt}, а сейчас выполняется {attempt_id(task)}. Ответ не принят."
            )

    def result(self, task_id, attempt, text, source=None, paths=(), failed=False, allow_missing=False):
        """Принимает итог работы. Возвращает номер автоматически созданного ревью или None.

        Если attempt не задан, он берётся из первой строки ответа.
        """
        text = _required(text, "Результат")
        attempt = self._answer_attempt(attempt, text)
        if not attempt:
            raise UsageError("В первой строке ответа нет попытки вида «Попытка: 1.1». Укажите её: --attempt N.M.")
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
            if not failed and task["kind"] == "review":
                raise AtmError(f"Это ревью. Запишите вердикт командой: review {task_id} --verdict ...")
            self.store.check_transition(task, "failed" if failed else "completed")
            if not failed and task["cycle_count"] > 1 and not allow_missing:
                previous = self._step(task["cycle_id"], "work", task["cycle_count"] - 1)
                missing = [row["path"] for row in self.store.files(previous["id"]) if row["path"] not in contents]
                if missing:
                    raise AtmError(
                        "Результат круга должен содержать полный набор файлов. Не указаны файлы прошлого круга: "
                        f"{', '.join(missing)}. Если они больше не нужны, добавьте --allow-missing."
                    )
            self.store.backup()
            if failed:
                self.store.change_status(task, "failed", result=text, attempt=attempt)
                self.store.set_cycle(task, "needs_owner_decision",
                                     decision_reason(task_id, "failed", None, task["cycle_count"]))
                return None
            self.store.change_status(task, "completed", result=text, files=paths, attempt=attempt)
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
        self._answer_attempt(attempt, text)
        with self.store.transaction():
            task = self.store.task(task_id)
            if task["kind"] == "work":  # можно назвать и саму задачу Claude
                task = self._step(task["cycle_id"], "review", task["cycle_count"])
                if task is None:
                    raise AtmError(f"Для задачи {task_id} ревью ещё не создано: сначала нужен её результат.")
            self._check_attempt(task, attempt)
            self.store.check_transition(task, "completed")
            self.store.backup()
            self.store.change_status(task, "completed", result=text, verdict=verdict, attempt=attempt)
            work = self._step(task["cycle_id"], "work", task["cycle_count"])
            self.store.db.execute(
                "UPDATE tasks SET review_verdict = ?, updated_at = ? WHERE id IN (?, ?)",
                (verdict, now(), task["id"], work["id"]),
            )
            self.store.add_event(work["id"], "verdict_received", verdict=verdict, review_task=task["id"])
            reason = decision_reason(task["id"], "completed", verdict, task["cycle_count"])
            if verdict.startswith("APPROVED"):
                self.store.set_cycle(task, "approved")
            elif reason:
                self.store.set_cycle(task, "needs_owner_decision", reason)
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
            self.store.check_transition(task, "cancelled")
            self.store.backup()
            self.store.change_status(task, "cancelled")
            self.store.set_cycle(task, "cancelled", f"отменена задача {task_id}")

    def close(self, task_id, reason):
        """Владелец закрывает цикл, который ждёт его решения. Задачи, вердикты и файлы не меняются."""
        reason = " ".join(_required(reason, "Причина закрытия").split())
        with self.store.transaction():
            task = self.store.task(task_id)
            cycle = self.store.cycle(task["cycle_id"])
            if cycle is None:
                raise AtmError(f"Цикл задачи {task_id} повреждён. Выполните doctor.")
            if closed_by_owner(cycle):
                raise AtmError(f"Цикл задачи {task_id} уже {cycle['reason']}.")
            if cycle["state"] != "needs_owner_decision":
                hint = " Чтобы прекратить начатую работу, используйте cancel." if cycle["state"] == "active" else ""
                raise AtmError(f"Закрыть можно только цикл, который ждёт решения владельца (needs_owner_decision), "
                               f"а цикл задачи {task_id} сейчас {cycle['state']}.{hint}")
            numbers = {row["id"] for row in self.store.tasks(cycle["id"])}
            for row in project_files.unfinished(self.store):
                if row["task_id"] in numbers:
                    raise AtmError(f"В этом цикле не завершена запись или откат. Сначала выполните: "
                                   f"rollback {row['task_id']}.")
            self.store.backup()
            self.store.set_cycle(task, "finished", CLOSED_BY_OWNER + reason, event="closed",
                                 decision_was_needed=cycle["reason"])

    def _step(self, cycle_id, kind, number):
        return self.store.db.execute(
            "SELECT * FROM tasks WHERE cycle_id = ? AND kind = ? AND cycle_count = ?", (cycle_id, kind, number)
        ).fetchone()

    def brief(self, task_id, out=None, template=None):
        """Полный текст задания. С out кладёт его и материалы прошлой работы в новую или пустую папку."""
        return briefs.build(self.store, task_id, out, template)
