import contextlib
import io
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from atm_lite import backup, files, snapshot, views
from atm_lite.briefs import attempt_from_answer
from atm_lite.cli import main
from atm_lite.orchestrator import Orchestrator, attempt_id
from atm_lite.store import TRANSITIONS, AtmError, Store


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.project = self.root / "project"
        self.source = self.root / "source"
        self.project.mkdir()
        self.source.mkdir()
        self.db = self.root / "atm.db"
        self.store = Store(self.db, create=True)
        self.addCleanup(self.store.close)
        self.atm = Orchestrator(self.store)

    def quotas(self, state="available"):
        for role in ("claude", "codex"):
            self.atm.set_quota(role, state)

    def status(self, task_id):
        return self.store.task(task_id)["status"]

    def cycle(self, task_id):
        return self.store.cycle(self.store.task(task_id)["cycle_id"])

    def running(self, role="claude", **options):
        self.quotas()
        task_id = self.atm.create("Задача", "Сделать", role, **options)
        self.atm.dispatch(task_id)
        return task_id

    def result(self, task_id, *args, **options):
        """Ответ текущей попытки."""
        return self.atm.result(task_id, attempt_id(self.store.task(task_id)), *args, **options)

    def review(self, task_id, *args):
        task = self.store.task(task_id)
        review = self.store.db.execute(
            "SELECT * FROM tasks WHERE cycle_id = ? AND kind = 'review' AND cycle_count = ?",
            (task["cycle_id"], task["cycle_count"])).fetchone()
        return self.atm.review(task_id, review and attempt_id(review), *args)

    def approved(self, contents, verdict="APPROVED"):
        """Одобренная задача с файлами."""
        for path, text in contents.items():
            target = self.source / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        task_id = self.running(project=self.project)
        review_id = self.result(task_id, "готово", self.source, list(contents))
        self.atm.dispatch(review_id)
        self.review(review_id, verdict, "замечания")
        return task_id

    def tree(self):
        return {p.relative_to(self.project).as_posix(): p.read_bytes() if p.is_file() else None
                for p in self.project.rglob("*")}


class Tasks(Case):
    def test_create_and_assign(self):
        task_id = self.atm.create("Название", "Текст")
        with self.assertRaisesRegex(AtmError, "роль"):
            self.atm.dispatch(task_id)
        self.atm.assign(task_id, "claude")
        task = self.store.task(task_id)
        self.assertEqual((task["title"], task["description"], task["role"], task["status"], task["cycle_count"]),
                         ("Название", "Текст", "claude", "queued", 1))
        self.assertEqual([e["type"] for e in self.store.events(task_id)], ["status", "assigned"])

    def test_every_transition(self):
        for old in TRANSITIONS:
            for new in TRANSITIONS:
                task_id = self.running()
                if old != "running":
                    if old == "queued":
                        self.atm.pause(task_id)
                        self.atm.resume(task_id)
                    else:
                        with self.store.transaction():
                            self.store.change_status(self.store.task(task_id), old, result="x",
                                                     pause_reason="OWNER" if old == "paused" else None)
                before = len(self.store.events(task_id))
                reason = "OWNER" if new == "paused" else None
                with self.subTest(old=old, new=new):
                    if new in TRANSITIONS[old]:
                        with self.store.transaction():
                            self.store.change_status(self.store.task(task_id), new, reason, "x")
                        event = self.store.events(task_id)[-1]
                        self.assertEqual((event["from_status"], event["to_status"]), (old, new))
                        self.assertEqual(self.status(task_id), new)
                    else:
                        with self.assertRaises(AtmError), self.store.transaction():
                            self.store.change_status(self.store.task(task_id), new, reason, "x")
                        with self.assertRaises(sqlite3.IntegrityError):  # и сама база не пропускает
                            self.store.db.execute("UPDATE tasks SET status=?, pause_reason=?, result='x' WHERE id=?",
                                                  (new, reason, task_id))
                        self.assertEqual(self.status(task_id), old)
                        self.assertEqual(len(self.store.events(task_id)), before)

    def test_event_log_is_append_only(self):
        self.atm.create("a")
        for sql in ("DELETE FROM events", "UPDATE events SET type='x'"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.db.execute(sql)

    def test_foreign_database_is_refused_and_unchanged(self):
        path = self.root / "other.db"
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE x (y)")
            db.commit()
        before = path.read_bytes()
        with self.assertRaisesRegex(AtmError, "не является"):
            Store(path, create=True)
        self.assertEqual(path.read_bytes(), before)
        text = self.root / "text.db"
        text.write_text("это не база" * 200, encoding="utf-8")
        with self.assertRaises(AtmError):
            Store(text)


    def test_first_version_database_is_upgraded(self):
        task_id = self.running()
        self.atm.pause(task_id)
        self.atm.resume(task_id)
        self.atm.dispatch(task_id)
        for sql in ("ALTER TABLE tasks DROP COLUMN attempt", "ALTER TABLE applies DROP COLUMN rollback_started_at",
                    "PRAGMA user_version = 1"):
            self.store.db.execute(sql)
        with Store(self.db) as store:
            self.assertEqual(attempt_id(store.task(task_id)), f"{task_id}.2")
            self.assertEqual(files.unfinished(store), [])
        with Store(self.db) as store:
            self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], 2)


class Quota(Case):
    def test_only_available_starts(self):
        reasons = {None: "WAITING_FOR_QUOTA_POLICY", "unknown": "WAITING_FOR_QUOTA_POLICY",
                   "confirmed_exhausted": "CONFIRMED_EXHAUSTED", "suspected_exhausted": "SUSPECTED_EXHAUSTED"}
        for state, reason in reasons.items():
            with self.subTest(state=state):
                if state:
                    self.atm.set_quota("claude", state)
                self.atm.set_quota("codex", "available")  # чужая квота не помогает
                task_id = self.atm.create("a", role="claude")
                self.assertIsNone(self.atm.dispatch(task_id))
                task = self.store.task(task_id)
                self.assertEqual((task["status"], task["pause_reason"]), ("paused", reason))
        self.atm.set_quota("claude", "available")
        self.assertEqual(self.status(task_id), "paused")  # сама не запускается
        self.atm.resume(task_id)
        self.assertIsNone(self.store.task(task_id)["pause_reason"])
        self.assertIn("Задание", self.atm.dispatch(task_id))
        self.assertEqual(self.status(task_id), "running")

    def test_quota_blocks_review_too(self):
        task_id = self.running()
        review_id = self.result(task_id, "готово")
        self.atm.set_quota("codex", "confirmed_exhausted")
        self.assertIsNone(self.atm.dispatch(review_id))
        self.assertEqual(self.status(review_id), "paused")


class Exchange(Case):
    def test_result_and_verdict_move_automatically(self):
        (self.source / "a.txt").write_text("один", encoding="utf-8")
        task_id = self.running()
        review_id = self.result(task_id, "РЕЗУЛЬТАТ-1", self.source, ["a.txt"])
        review = self.store.task(review_id)
        self.assertEqual((review["role"], review["status"], review["cycle_count"]), ("codex", "queued", 1))
        out = self.root / "out"
        brief = self.atm.dispatch(review_id, out)
        self.assertIn("РЕЗУЛЬТАТ-1", brief)
        self.assertEqual((out / "files" / "a.txt").read_text(encoding="utf-8"), "один")
        self.assertEqual((out / "brief.md").read_text(encoding="utf-8"), brief)
        next_id = self.review(task_id, "changes_required", "ЗАМЕЧАНИЕ-1")  # по номеру задачи Claude
        self.assertEqual(self.store.task(task_id)["review_verdict"], "CHANGES REQUIRED")
        fix = self.store.task(next_id)
        self.assertEqual((fix["role"], fix["status"], fix["cycle_count"]), ("claude", "queued", 2))
        self.assertIn("ЗАМЕЧАНИЕ-1", self.atm.dispatch(next_id))
        with self.assertRaisesRegex(AtmError, "a.txt"):
            self.result(next_id, "второй")
        self.assertEqual(self.status(next_id), "running")
        self.result(next_id, "второй", allow_missing=True)

    def test_limit_three_and_three(self):
        task_id = self.running()
        for number in (1, 2, 3):
            review_id = self.result(task_id, f"р{number}")
            self.atm.dispatch(review_id)
            next_id = self.review(review_id, "CHANGES REQUIRED", f"з{number}")
            if number < 3:
                self.atm.dispatch(next_id)
                task_id = next_id
        self.assertIsNone(next_id)
        self.assertEqual(self.cycle(task_id)["state"], "needs_owner_decision")
        tasks = self.store.tasks(self.store.task(task_id)["cycle_id"])
        self.assertEqual([t["role"] for t in tasks], ["claude", "codex"] * 3)
        for kind, role in (("work", "claude"), ("review", "codex")):  # четвёртый круг не даёт и база
            with self.assertRaises(sqlite3.IntegrityError), self.store.transaction():
                self.store.add_task(tasks[0]["cycle_id"], kind, "t", "", role, 4)

    def test_early_endings(self):
        for verdict, state in (("APPROVED", "approved"), ("APPROVED WITH NOTES", "approved"),
                               ("REJECTED", "needs_owner_decision")):
            review_id = self.result(self.running(), "р")
            self.atm.dispatch(review_id)
            self.assertIsNone(self.review(review_id, verdict, "т"))
            self.assertEqual(self.cycle(review_id)["state"], state)
        task_id = self.running()
        self.assertIsNone(self.result(task_id, "не вышло", failed=True))
        self.assertEqual((self.status(task_id), self.cycle(task_id)["state"]), ("failed", "needs_owner_decision"))
        task_id = self.running("codex")
        self.assertIsNone(self.result(task_id, "анализ"))
        self.assertEqual(self.cycle(task_id)["state"], "finished")
        task_id = self.running()
        self.atm.cancel(task_id)
        self.assertEqual(self.cycle(task_id)["state"], "cancelled")

    def test_review_must_be_running_and_role_is_fixed(self):
        task_id = self.running()
        with self.assertRaisesRegex(AtmError, "ещё не создано"):
            self.review(task_id, "APPROVED", "т")
        review_id = self.result(task_id, "р")
        with self.assertRaisesRegex(AtmError, "запрещён"):
            self.review(review_id, "APPROVED", "т")
        self.assertIsNone(self.store.task(task_id)["review_verdict"])
        with self.assertRaises(AtmError):
            self.atm.assign(review_id, "claude")
        self.atm.dispatch(review_id)
        with self.assertRaises(AtmError):
            self.result(review_id, "р")

    def test_dispatch_is_not_recorded_if_output_fails(self):
        self.quotas()
        task_id = self.atm.create("a", role="claude")
        with self.assertRaisesRegex(AtmError, "не пуста"):
            self.atm.dispatch(task_id, self.root)
        self.assertEqual(self.status(task_id), "queued")


class Attempts(Case):
    def restart(self, task_id, role=None):
        self.atm.pause(task_id)
        self.atm.resume(task_id)
        if role:
            self.atm.assign(task_id, role)
        return self.atm.dispatch(task_id)

    def refused(self, task_id, call, *args, **options):
        before = (tuple(self.store.task(task_id)), len(self.store.tasks()), len(self.store.events(task_id)))
        with self.assertRaisesRegex(AtmError, "попытке"):
            call(*args, **options)
        after = (tuple(self.store.task(task_id)), len(self.store.tasks()), len(self.store.events(task_id)))
        self.assertEqual(after, before)
        self.assertEqual(self.status(task_id), "running")

    def test_late_result_of_another_role_or_same_role(self):
        for role in ("codex", None):
            for first in ("claude", "codex"):
                with self.subTest(first=first, then=role or first):
                    task_id = self.running(first)
                    self.assertIn(f"Попытка: {task_id}.2\n", self.restart(task_id, role))
                    self.refused(task_id, self.atm.result, task_id, f"{task_id}.1", "старый ответ")
                    self.refused(task_id, self.atm.result, task_id, f"{task_id}.1", "сбой", failed=True)
                    self.atm.result(task_id, f"{task_id}.2", "новый ответ")
                    self.assertEqual(self.status(task_id), "completed")

    def test_late_review(self):
        task_id = self.running()
        review_id = self.result(task_id, "р")
        self.atm.dispatch(review_id)
        self.restart(review_id)
        for name in (task_id, review_id):
            self.refused(review_id, self.atm.review, name, f"{review_id}.1", "APPROVED", "старый")
        self.refused(review_id, self.atm.result, review_id, f"{review_id}.1", "сбой", failed=True)
        self.assertIsNone(self.store.task(task_id)["review_verdict"])
        self.atm.review(review_id, f"{review_id}.2", "APPROVED", "новый")
        self.assertEqual(self.store.task(task_id)["review_verdict"], "APPROVED")

    def test_answer_of_another_task(self):
        first, second = self.running(), self.running()
        self.refused(second, self.atm.result, second, f"{first}.1", "чужой ответ")

    def test_quota_pause_is_not_an_attempt(self):
        task_id = self.atm.create("a", role="claude")
        self.atm.dispatch(task_id)
        self.assertIsNone(attempt_id(self.store.task(task_id)))


class Apply(Case):
    def test_apply_only_named_files_and_rollback(self):
        (self.project / "a.txt").write_text("старый", encoding="utf-8")
        (self.project / "keep.txt").write_text("свой", encoding="utf-8")
        before = self.tree()
        task_id = self.approved({"a.txt": "новый", "x/y/b.txt": "б", "c.txt": "в"})
        (self.source / "a.txt").write_text("подменён после ревью", encoding="utf-8")
        files.apply(self.store, task_id, ["a.txt", "x\\y\\b.txt"])
        self.assertEqual({k: v.decode() for k, v in self.tree().items() if v is not None},
                         {"a.txt": "новый", "x/y/b.txt": "б", "keep.txt": "свой"})
        files.rollback(self.store, task_id)
        self.assertEqual(self.tree(), before)
        with self.assertRaisesRegex(AtmError, "нет записи"):
            files.rollback(self.store, task_id)
        self.assertEqual([e["type"] for e in self.store.events(task_id)][-4:],
                         ["apply_prepared", "applied", "rollback_started", "rolled_back"])

    def test_not_approved_needs_owner_decision(self):
        task_id = self.approved({"a.txt": "1"}, "REJECTED")
        with self.assertRaisesRegex(AtmError, "не одобрена"):
            files.apply(self.store, task_id)
        self.assertEqual(self.tree(), {})
        files.apply(self.store, task_id, owner_decision="принимаю")
        self.assertIn("a.txt", self.tree())

    def test_wrong_project_and_unknown_file(self):
        task_id = self.approved({"a.txt": "1"})
        with self.assertRaisesRegex(AtmError, "только проект"):
            files.apply(self.store, task_id, project=self.source)
        with self.assertRaisesRegex(AtmError, "нет в результате"):
            files.apply(self.store, task_id, ["b.txt"])
        self.assertEqual(self.tree(), {})

    def test_failure_restores_everything(self):
        (self.project / "a.txt").write_text("старый", encoding="utf-8")
        before = self.tree()
        task_id = self.approved({"a.txt": "новый", "d/b.txt": "б"})
        real = files.write

        def broken(root, path, content):
            if path == "d/b.txt":
                raise OSError("диск полон")
            real(root, path, content)

        with mock.patch.object(files, "write", broken), self.assertRaisesRegex(AtmError, "исходное состояние"):
            files.apply(self.store, task_id)
        self.assertEqual(self.tree(), before)

    def test_crash_in_the_middle_can_be_rolled_back(self):
        (self.project / "a.txt").write_text("старый", encoding="utf-8")
        before = self.tree()
        task_id = self.approved({"a.txt": "новый", "d/b.txt": "б"})
        real = files.write

        def crash(root, path, content):
            if path == "d/b.txt":
                raise KeyboardInterrupt
            real(root, path, content)

        with mock.patch.object(files, "write", crash), self.assertRaises(KeyboardInterrupt):
            files.apply(self.store, task_id)
        self.assertNotEqual(self.tree(), before)
        with self.assertRaisesRegex(AtmError, "не завершена запись"):
            files.apply(self.store, task_id)
        files.rollback(self.store, task_id)
        self.assertEqual(self.tree(), before)

    def test_rollback_keeps_later_edits(self):
        task_id = self.approved({"a.txt": "1", "b.txt": "2"})
        files.apply(self.store, task_id)
        (self.project / "b.txt").write_text("правка владельца", encoding="utf-8")
        before = self.tree()
        with self.assertRaisesRegex(AtmError, "b.txt"):
            files.rollback(self.store, task_id)
        self.assertEqual(self.tree(), before)

    def test_rollback_order(self):
        first, second = self.approved({"a.txt": "1"}), self.approved({"a.txt": "1", "b.txt": "2"})
        files.apply(self.store, first)
        files.apply(self.store, second)
        with self.assertRaisesRegex(AtmError, f"rollback {second}"):
            files.rollback(self.store, first)
        files.rollback(self.store, second)
        files.rollback(self.store, first)
        self.assertEqual(self.tree(), {})

    def test_rollback_order_with_different_case(self):
        """H1: на Windows One.txt и one.txt — один файл, и откат обязан это видеть."""
        first, second = self.approved({"One.txt": "A"}), self.approved({"one.txt": "A"})
        files.apply(self.store, first)
        same = (self.project / "one.txt").exists()
        files.apply(self.store, second)
        if same:
            with self.assertRaisesRegex(AtmError, f"rollback {second}"):
                files.rollback(self.store, first)
            self.assertEqual((self.project / "One.txt").read_text(encoding="utf-8"), "A")
        else:  # файловая система различает регистр: это два независимых файла
            files.rollback(self.store, first)
            self.assertEqual(set(self.tree()), {"one.txt"})
        files.rollback(self.store, second)
        if same:
            files.rollback(self.store, first)
        self.assertEqual(self.tree(), {})

    def test_one_file_under_two_names(self):
        """То же на любой системе: второе имя того же файла создаёт жёсткая ссылка."""
        first, second = self.approved({"One.txt": "A"}), self.approved({"two.txt": "A"})
        files.apply(self.store, first)
        os.link(self.project / "One.txt", self.project / "two.txt")
        files.apply(self.store, second)
        with self.assertRaisesRegex(AtmError, f"rollback {second}"):
            files.rollback(self.store, first)
        self.assertTrue((self.project / "One.txt").exists())
        files.rollback(self.store, second)
        files.rollback(self.store, first)

    def test_rollback_order_with_nested_projects(self):
        outer = self.approved({"sub/a.txt": "A"})
        files.apply(self.store, outer)
        project, self.project = self.project, self.project / "sub"
        inner = self.approved({"a.txt": "A"})
        files.apply(self.store, inner)
        with self.assertRaisesRegex(AtmError, f"rollback {inner}"):
            files.rollback(self.store, outer)
        files.rollback(self.store, inner)
        files.rollback(self.store, outer)
        self.assertEqual(list(project.iterdir()), [])

    def test_rollback_refuses_manual_delete_or_restore(self):
        """M1: до первой правки каждый файл должен быть таким, каким его записал apply."""
        (self.project / "old.txt").write_text("старый", encoding="utf-8")
        contents = {"alpha.txt": "а", "beta.txt": "б", "old.txt": "новый"}
        task_id = self.approved(contents)
        files.apply(self.store, task_id)
        (self.project / "alpha.txt").unlink()
        (self.project / "old.txt").write_text("старый", encoding="utf-8")
        before = self.tree()
        with self.assertRaisesRegex(AtmError, "alpha.txt, old.txt"):
            files.rollback(self.store, task_id)
        self.assertEqual(self.tree(), before)
        self.assertEqual(files.unfinished(self.store), [])  # откат не начинался
        for name in ("alpha.txt", "old.txt"):
            (self.project / name).write_text(contents[name], encoding="utf-8")
        files.rollback(self.store, task_id)
        self.assertEqual({k: v.decode() for k, v in self.tree().items()}, {"old.txt": "старый"})

    def test_interrupted_rollback_blocks_apply_and_continues(self):
        """M2: начатый откат виден после повторного открытия базы и не даёт писать в проект."""
        for name in ("a.txt", "b.txt"):
            (self.project / name).write_text("old", encoding="utf-8")
        before = self.tree()
        task_id = self.approved({"a.txt": "new", "b.txt": "new"})
        other = self.approved({"a.txt": "other"})
        files.apply(self.store, task_id)
        real = files.write

        def broken(root, path, content):
            if path == "b.txt":
                raise OSError("файл занят")
            real(root, path, content)

        with mock.patch.object(files, "write", broken), self.assertRaisesRegex(AtmError, f"rollback {task_id}"):
            files.rollback(self.store, task_id)
        self.assertEqual({k: v.decode() for k, v in self.tree().items()}, {"a.txt": "old", "b.txt": "new"})
        with Store(self.db) as store:
            for blocked in (other, task_id):
                with self.assertRaisesRegex(AtmError, f"rollback {task_id}"):
                    files.apply(store, blocked)
            (self.project / "b.txt").write_text("чужое", encoding="utf-8")
            with self.assertRaisesRegex(AtmError, "b.txt"):  # чужую правку не затираем и при повторе
                files.rollback(store, task_id)
            (self.project / "b.txt").write_text("new", encoding="utf-8")
            files.rollback(store, task_id)
            self.assertEqual(self.tree(), before)
            files.apply(store, other)
        types = [e["type"] for e in self.store.events(task_id)]
        self.assertEqual(types[-3:], ["applied", "rollback_started", "rolled_back"])

    def test_created_folders_are_removed(self):
        """L1: соседние ветви убираются, папка с посторонним файлом остаётся."""
        task_id = self.approved({"a/b/x.txt": "1", "a/c/y.txt": "2"})
        files.apply(self.store, task_id)
        files.rollback(self.store, task_id)
        self.assertEqual(self.tree(), {})
        files.apply(self.store, task_id)
        (self.project / "a" / "c" / "own.txt").write_text("свой", encoding="utf-8")
        files.rollback(self.store, task_id)
        self.assertEqual(set(self.tree()), {"a", "a/c", "a/c/own.txt"})

    def test_bad_paths(self):
        for path in ("", "/etc/x", "../x", "a/../../x", "C:/x", "C:\\x", "a//b", ".git/config", "a/.GIT/x",
                     "a.txt:stream", "nul", "con.txt", "a.", "a ", "dir/"):
            with self.subTest(path=path), self.assertRaises(AtmError):
                files.clean_path(path)
        self.assertEqual(files.clean_path(".\\a\\b.txt"), "a/b.txt")
        with self.assertRaises(AtmError):
            files.clean_paths(["a.txt", "A.txt"])

    def check_link(self):
        task_id = self.approved({"d/a.txt": "1"})
        with self.assertRaisesRegex(AtmError, "ссылка"):
            files.apply(self.store, task_id)
        self.assertEqual(list((self.root / "outside").iterdir()), [])

    def test_symlinks_are_refused(self):
        (self.root / "outside").mkdir()
        try:
            os.symlink(self.root / "outside", self.project / "d", target_is_directory=True)
        except OSError as error:
            self.skipTest(f"символические ссылки недоступны: {error}")
        self.check_link()

    @unittest.skipUnless(os.name == "nt", "точки соединения есть только в Windows")
    def test_junctions_are_refused(self):
        import _winapi

        (self.root / "outside").mkdir()
        _winapi.CreateJunction(str(self.root / "outside"), str(self.project / "d"))
        self.addCleanup(os.rmdir, self.project / "d")
        self.check_link()

    def test_only_database_files_are_protected(self):
        self.project = self.root
        for name in ("atm.db", "atm.db-journal", "atm.db-wal/x"):
            task_id = self.approved({name: "1"})
            with self.subTest(name=name), self.assertRaisesRegex(AtmError, "базы"):
                files.apply(self.store, task_id)
        task_id = self.approved({"atm.db.txt": "1"})
        files.apply(self.store, task_id)
        self.assertTrue((self.root / "atm.db.txt").exists())
        files.rollback(self.store, task_id)
        self.assertFalse((self.root / "atm.db.txt").exists())


class CliCase(Case):
    def run_both(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            actual = main(["--db", str(self.db), *map(str, args)])
        self.assertEqual(actual, code, out.getvalue() + err.getvalue())
        return out.getvalue(), err.getvalue()

    def run_cli(self, *args, code=0):
        return "".join(self.run_both(*args, code=code))


class Cli(CliCase):

    def test_whole_cycle(self):
        (self.source / "a.txt").write_text("код", encoding="utf-8")
        task = self.root / "task.md"
        task.write_text("Постановка из файла", encoding="utf-8-sig")
        self.assertIn("задача 1", self.run_cli("create", "Задача", "--text-file", task, "--project", self.project))
        self.run_cli("assign", 1, "claude")
        self.assertIn("WAITING_FOR_QUOTA_POLICY", self.run_cli("dispatch", 1, code=3))
        self.run_cli("quota", "claude", "available")
        self.run_cli("quota", "codex", "available", "--note", "проверено")
        self.run_cli("resume", 1)
        self.assertIn("Постановка из файла", self.run_cli("dispatch", 1, "--out", self.root / "b1"))
        self.assertIn("ревью 2", self.run_cli("result", 1, "--attempt", "1.1", "--text", "готово", "--source", self.source,
                                              "--file", "a.txt"))
        self.run_cli("dispatch", 2)
        self.assertIn("approved", self.run_cli("review", 2, "--attempt", "2.1", "--verdict",
                                               "APPROVED_WITH_NOTES", "--text", "хорошо"))
        self.run_cli("apply", 1, "--file", "a.txt")
        self.assertIn("a.txt", self.tree())
        self.run_cli("rollback", 1)
        self.assertEqual(self.tree(), {})
        self.assertIn("APPROVED WITH NOTES", self.run_cli("list"))
        self.assertIn("running -> completed", self.run_cli("status", 1))
        self.run_cli("cancel", 1, code=1)

    def test_pause_resume_cancel_and_errors(self):
        self.run_cli("create", "a", "--role", "codex")
        self.assertIn("paused", self.run_cli("pause", 1))
        self.assertIn("(OWNER)", self.run_cli("status"))
        self.run_cli("resume", 1)
        self.assertIn("cancelled", self.run_cli("cancel", 1))
        self.assertIn("Ошибка", self.run_cli("resume", 1, code=1))
        self.assertIn("нет", self.run_cli("status", 99, code=1))

    def test_separate_process_and_missing_database(self):
        def run(db, *args):
            return subprocess.run([sys.executable, "-B", "-m", "atm_lite", "--db", str(db), *args],
                                  cwd=Path(__file__).resolve().parent.parent, capture_output=True, timeout=60)
        self.assertEqual(run(self.db, "create", "Задача").returncode, 0)
        self.assertEqual(self.store.task(1)["title"], "Задача")
        missing = self.root / "missing.db"
        self.assertEqual(run(missing, "list").returncode, 1)
        self.assertFalse(missing.exists())


class Briefs(CliCase):
    def second_round(self):
        """Исправление во втором круге: у первого круга есть файл и замечание."""
        (self.source / "a.txt").write_text("один", encoding="utf-8")
        task_id = self.running(project=self.project)
        review_id = self.result(task_id, "РЕЗУЛЬТАТ-1", self.source, ["a.txt"])
        self.atm.dispatch(review_id)
        return self.review(review_id, "CHANGES REQUIRED", "ЗАМЕЧАНИЕ-1: цена $5")

    def test_builtin_templates_by_role_and_round(self):
        first = self.atm.brief(self.running())
        self.assertTrue(first.startswith("# Задание"))
        self.assertIn("Исполнитель: Claude. Круг 1 из 3", first)
        self.assertNotIn("Что исправить", first)
        self.assertIn("самостоятельная работа", self.atm.brief(self.running("codex")))
        fix_id = self.second_round()
        fix = self.atm.dispatch(fix_id)
        self.assertTrue(fix.startswith("# Исправление"))
        for text in (f"Попытка: {fix_id}.1\n", "Круг 2 из 3", "Что исправить: ревью Codex, круг 1, CHANGES REQUIRED",
                     "РЕЗУЛЬТАТ-1", "a.txt (SHA-256"):
            self.assertIn(text, fix)
        self.assertEqual(fix.count("ЗАМЕЧАНИЕ-1: цена $5"), 1)
        review = self.atm.brief(self.result(fix_id, "РЕЗУЛЬТАТ-2", allow_missing=True))
        self.assertTrue(review.startswith("# Ревью"))
        self.assertIn("APPROVED / APPROVED WITH NOTES / CHANGES REQUIRED / REJECTED", review)
        self.assertLess(review.index("РЕЗУЛЬТАТ-2"), review.index("РЕЗУЛЬТАТ-1"))

    def test_output_folder_has_previous_round(self):
        def tree(root):
            return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
        first = self.root / "o1"
        self.atm.brief(self.running(), first)
        self.assertEqual(tree(first), ["brief.md"])
        fix_id, out = self.second_round(), self.root / "o2"
        self.atm.dispatch(fix_id, out)
        self.assertEqual(tree(out), ["brief.md", "files/a.txt", "previous_review.md"])
        self.assertIn("ЗАМЕЧАНИЕ-1", (out / "previous_review.md").read_text(encoding="utf-8"))
        (self.source / "a.txt").write_text("два", encoding="utf-8")
        review_id, out = self.result(fix_id, "р2", self.source, ["a.txt"]), self.root / "o3"
        self.atm.dispatch(review_id, out)
        self.assertEqual(tree(out), ["brief.md", "files/a.txt", "previous_files/a.txt", "previous_review.md"])
        self.assertEqual([(out / name / "a.txt").read_text(encoding="utf-8") for name in ("files", "previous_files")],
                         ["два", "один"])

    def test_own_template(self):
        self.quotas()
        task_id = self.atm.create("a", "стоит $10 и $title", "claude")
        path = self.root / "own.md"
        fields = "$attempt $description $remarks $files $history"
        for text, error in (("$attempt", "обязательных"), (fields + " $nope", "неизвестные"), (fields + " $ ", r"\$\$")):
            path.write_text(text, encoding="utf-8")
            with self.subTest(text=text), self.assertRaisesRegex(AtmError, error):
                self.atm.dispatch(task_id, template=path)
            self.assertEqual((self.status(task_id), self.store.task(task_id)["attempt"]), ("queued", 0))
        path.write_text("СВОЙ $$ " + fields, encoding="utf-8")
        out, _ = self.run_both("dispatch", task_id, "--template", path)
        self.assertTrue(out.startswith(f"СВОЙ $ {task_id}.1 стоит $10 и $title"))
        self.run_cli("status", task_id, "--template", path, code=1)
        with self.assertRaisesRegex(AtmError, "прочитать шаблон"):
            self.atm.brief(task_id, template=self.root / "none.md")

    def test_stdout_is_exactly_the_brief(self):
        self.quotas()
        task_id = self.atm.create("a", role="claude")
        out, err = self.run_both("dispatch", task_id, "--out", self.root / "o")
        self.assertEqual(out, (self.root / "o" / "brief.md").read_text(encoding="utf-8"))
        self.assertIn("скопируйте", err)
        self.assertEqual(self.run_both("status", task_id, "--brief")[0], out)


class AnswerAttempt(CliCase):
    def test_first_line(self):
        for text in ("Попытка: 1.12", "\ufeffпопытка: 1.12\r\nдальше", "\n\n**Попытка: 1.12**\nдальше",
                     "## Попытка 1.12", "`Попытка: 1.12`", "«Попытка: 1.12».", "**Попытка:** 1.12"):
            with self.subTest(text=text):
                self.assertEqual(attempt_from_answer(text), "1.12")
        for text in ("", "готово\nПопытка: 1.12", "Попытка: 1.12.3", "Попытка: 1", "Попытка: 1.1 или 1.2",
                     "Попытка: ещё не запущена", "Версия 1.12"):
            with self.subTest(text=text):
                self.assertIsNone(attempt_from_answer(text))

    def test_result_takes_attempt_from_answer(self):
        task_id = self.running()
        self.assertIn("--attempt", self.run_cli("result", task_id, "--text", "готово", code=2))
        self.assertEqual(self.status(task_id), "running")
        answer = self.root / "answer.md"
        answer.write_text(f"Попытка: {task_id}.1\n\nготово", encoding="utf-8-sig")
        self.assertIn(f"Попытка {task_id}.1 взята", self.run_cli("result", task_id, "--text-file", answer))
        self.assertEqual(self.status(task_id), "completed")

    def test_late_answer_is_refused(self):
        task_id = self.running()
        self.atm.pause(task_id)
        self.atm.resume(task_id)
        self.atm.dispatch(task_id)
        late = f"Попытка: {task_id}.1\nстарый ответ"
        self.assertIn("не принят", self.run_cli("result", task_id, "--text", late, code=1))
        self.assertIn("не принят", self.run_cli("result", task_id, "--text", late, "--failed", code=1))
        # Номер, взятый из status, не выдаст старый ответ за новый.
        self.assertIn("не принят", self.run_cli("result", task_id, "--attempt", f"{task_id}.2", "--text", late, code=1))
        self.assertEqual(self.status(task_id), "running")


    def test_late_review_answer_is_refused(self):
        """H1: старый ответ Codex не проходит с номером текущей попытки."""
        task_id = self.approved_later()
        review_id = task_id + 1
        late = self.root / "late.md"
        late.write_text(f"Попытка: {review_id}.1\nвсё хорошо", encoding="utf-8")
        for name in (review_id, task_id):
            for attempt in (f"{review_id}.2", f"{review_id}.1"):
                with self.subTest(name=name, attempt=attempt):
                    out = self.run_cli("review", name, "--attempt", attempt, "--verdict", "APPROVED", "--text-file", late,
                                       code=1)
                    self.assertIn("не принят", out)
                    self.assertEqual(self.status(review_id), "running")
                    self.assertIsNone(self.store.task(task_id)["review_verdict"])
        self.run_cli("apply", task_id, "--all", code=1)
        self.assertEqual(self.tree(), {})
        self.run_cli("review", review_id, "--attempt", f"{review_id}.2", "--verdict", "APPROVED", "--text",
                     f"Попытка: {review_id}.2\nхорошо")
        self.run_cli("apply", task_id, "--all")

    def test_review_without_first_line_still_works(self):
        review_id = self.approved_later() + 1
        self.run_cli("review", review_id, "--attempt", f"{review_id}.2", "--verdict", "APPROVED", "--text", "хорошо")

    def approved_later(self):
        """Задача с файлом, ревью которой запущено второй раз."""
        (self.source / "a.txt").write_text("1", encoding="utf-8")
        task_id = self.running(project=self.project)
        review_id = self.result(task_id, "р", self.source, ["a.txt"])
        self.atm.dispatch(review_id)
        self.atm.pause(review_id)
        self.atm.resume(review_id)
        self.atm.dispatch(review_id)
        return task_id


class Overview(CliCase):
    def hint(self, task_id):
        """Команда из строки «Ждём» сводки, разобранная как в командной строке."""
        line = next(line for line in self.run_cli("status", task_id).splitlines() if "Ждём:" in line)
        command = line.split("файлы: ", 1)[1]
        return [part.replace("/", os.sep) if os.path.isabs(part) else part
                for part in shlex.split(command.replace("\\", "/"))]

    def test_hint_after_partial_apply_keeps_manual_edit(self):
        """M1: предложенная команда дописывает остаток и не трогает уже записанное."""
        task_id = self.approved({"a.txt": "new", "b c.txt": "new", "d.txt": "new"})
        self.run_cli("apply", task_id, "--file", "a.txt")
        (self.project / "a.txt").write_text("edit", encoding="utf-8")
        command = self.hint(task_id)
        self.assertEqual(command, ["apply", str(task_id), "--file", "b c.txt", "--file", "d.txt"])
        self.run_cli(*command)
        self.assertEqual({name: data.decode() for name, data in self.tree().items()},
                         {"a.txt": "edit", "b c.txt": "new", "d.txt": "new"})
        self.assertIn("Ждём: никого", self.run_cli("list"))

    def without_project(self, verdict):
        for name in ("a", "b"):
            (self.source / name).write_text(name, encoding="utf-8")
        task_id = self.running()
        review_id = self.result(task_id, "р", self.source, ["a", "b"])
        self.atm.dispatch(review_id)
        self.review(review_id, verdict, "т")
        folders = [self.root / "P 1", self.root / "Q"]
        for path in folders:
            path.mkdir()
        return task_id, *folders

    def test_projects_are_counted_separately(self):
        """M2: a в P и b в Q — это не полный набор ни в одном из проектов."""
        task_id, first, second = self.without_project("APPROVED")
        out = self.run_cli("list")
        self.assertIn("Проект: не закреплён", out)
        self.assertIn(f"apply {task_id} --project ПАПКА --all", out)
        self.run_cli("apply", task_id, "--project", first, "--file", "a")
        self.assertEqual(self.hint(task_id), ["apply", str(task_id), "--project", str(first), "--file", "b"])
        self.run_cli("apply", task_id, "--project", second, "--file", "b")
        out = self.run_cli("status", task_id)
        self.assertIn(f"Записано в {first}: a; осталось: b", out)
        self.assertIn(f"Записано в {second}: b; осталось: a", out)
        self.assertNotIn("Ждём: никого", out)
        self.run_cli("rollback", task_id)
        self.assertNotIn(f"Записано в {second}", self.run_cli("list"))
        self.run_cli(*self.hint(task_id))
        self.assertEqual(sorted(path.name for path in first.iterdir()), ["a", "b"])
        out = self.run_cli("list")
        self.assertIn(f"Записано в {first}: a, b (все файлы)", out)
        self.assertIn("Ждём: никого", out)
        self.run_cli("rollback", task_id)
        self.assertEqual(self.hint(task_id)[-2:], ["--file", "b"])

    def test_doctor_counts_projects_separately(self):
        task_id, first, second = self.without_project("REJECTED")
        for path, name in ((first, "a"), (second, "b")):
            self.run_cli("apply", task_id, "--project", path, "--file", name, "--owner-decision", "да")
        out = self.run_cli("doctor")
        self.assertIn(f"записано в {first}: a; осталось: b", out)
        self.assertIn(f"записано в {second}: b; осталось: a", out)
        self.assertNotIn("все файлы", out)

    def test_unfinished_apply_is_the_next_step(self):
        task_id = self.approved({"a.txt": "1"})
        with mock.patch.object(files, "write", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            files.apply(self.store, task_id)
        self.assertIn(f"Ждём: владельца — не завершена запись или откат: rollback {task_id}", self.run_cli("list"))

    def test_list_shows_who_is_waited_for(self):
        def shows(*texts):
            out = self.run_cli("list")
            for text in texts:
                self.assertIn(text, out)
        self.run_cli("doctor")
        shows("Задач нет", "claude: unknown")
        task_id = self.atm.create("Задача", project=self.project)
        shows("круг 1 из 3, active", "Ждём: владельца — не назначена роль")
        self.atm.assign(task_id, "claude")
        shows("Ждём: claude — ждёт запуска: quota claude available")
        self.atm.dispatch(task_id)
        shows("paused (WAITING_FOR_QUOTA_POLICY)", "состояние квоты неизвестно", f"затем resume {task_id}")
        self.quotas()
        self.atm.resume(task_id)
        shows(f"ждёт запуска: dispatch {task_id}")
        self.atm.dispatch(task_id)
        shows(f"попытка {task_id}.1", f"затем: result {task_id}")
        for name in ("a.txt", "b.txt"):
            (self.source / name).write_text("1", encoding="utf-8")
        review_id = self.result(task_id, "р", self.source, ["a.txt", "b.txt"])
        shows(f"Ждём: codex — ждёт запуска: dispatch {review_id}")
        self.atm.dispatch(review_id)
        shows(f"затем: review {review_id} --attempt N.M")
        self.assertNotIn(f"--attempt {review_id}", self.run_cli("list") + self.run_cli("status", review_id))
        self.review(review_id, "APPROVED", "т")
        shows("Вердикт Codex: APPROVED (круг 1)", f"можно записать файлы: apply {task_id} --all")
        files.apply(self.store, task_id, ["a.txt"])
        shows(f"Записано в {self.project}: a.txt; осталось: b.txt", f"оставшиеся файлы: apply {task_id} --file b.txt")
        self.assertNotIn("--all", self.run_cli("list"))
        files.apply(self.store, task_id, ["b.txt"])
        shows("Ждём: никого — работа одобрена, файлы записаны")
        self.assertIn("Вердикт Codex: APPROVED", self.run_cli("status", task_id))

    def test_history_is_complete_and_ordered(self):
        task_id = self.approved({"a.txt": "1"})
        files.apply(self.store, task_id)
        files.rollback(self.store, task_id)
        lines = self.run_cli("history", task_id).splitlines()
        marks = ["-> queued", "queued -> running", "running -> completed", "получен вердикт", "запись в проект начата",
                 "запись в проект завершена", "откат начат", "откат завершён"]
        events = lines[1:-1]
        self.assertEqual(len(events), len(self.store.events(task_id)))
        self.assertEqual(len(events), len(marks))
        for line, mark in zip(events, marks):
            self.assertIn(mark, line)
        self.assertIn("attempt: 1.1", events[1])
        self.run_cli("history", 99, code=1)

    def test_apply_and_rollback_messages(self):
        task_id = self.approved({"a.txt": "1"}, "REJECTED")
        self.assertIn("Предупреждение", self.run_cli("apply", task_id, "--all", code=1))
        self.assertIn("Предупреждение", self.run_cli("apply", task_id, "--all", "--owner-decision", " ", code=1))
        self.assertEqual(self.tree(), {})
        self.assertIn(f"apply {task_id}", self.run_cli("apply", task_id + 1, "--all", code=1))
        self.assertIn("без одобрения", self.run_cli("apply", task_id, "--all", "--owner-decision", "да"))
        self.assertIn("рабочей задачи", self.run_cli("rollback", task_id + 1, code=1))
        self.run_cli("rollback", task_id)
        self.assertIn("уже отменены", self.run_cli("rollback", task_id, code=1))
        self.assertIn(f"result {task_id + 2}", self.run_cli("apply", self.running(), "--all", code=1))
        self.assertIn("не найдены", self.run_cli("result", task_id + 2, "--text-file", self.root / "нет.md", code=1))
        (self.root / "cp.md").write_bytes("привет".encode("cp1251"))
        self.assertIn("UTF-8", self.run_cli("result", task_id + 2, "--text-file", self.root / "cp.md", code=1))


class Close(CliCase):
    def test_closed_cycle_stops_asking(self):
        task_id = self.approved({"a.txt": "1"}, "REJECTED")
        self.assertIn(f"close {task_id + 1} --reason", self.run_cli("list"))
        self.assertIn(f"close {task_id + 1} --reason", self.run_cli("doctor"))
        self.assertEqual(self.cycle(task_id)["state"], "needs_owner_decision")
        other = self.atm.create("Другая", role="claude")
        before = [tuple(row) for row in self.store.tasks()]

        out = self.run_cli("close", task_id, "--reason", " Больше\nне нужно ")
        self.assertIn("закрыт владельцем: Больше не нужно", out)
        self.assertEqual([tuple(row) for row in self.store.tasks()], before)

        out = self.run_cli("list")
        self.assertNotIn("«Задача»", out)
        self.assertNotIn("needs_owner_decision", out)
        self.assertIn("«Другая»", out)
        self.assertIn("Скрыто закрытых владельцем циклов: 1", out)
        out = self.run_cli("list", "--all")
        self.assertIn("«Задача»", out)
        self.assertNotIn("Скрыто", out)
        self.run_cli("list", other, "--all", code=1)
        out = self.run_cli("doctor")
        self.assertNotIn("«Задача»", out)
        self.assertIn("неисправностей нет", out)
        for number in (task_id, task_id + 1):
            out = self.run_cli("status", number)
            self.assertIn("finished — закрыт владельцем: Больше не нужно", out)
            self.assertIn("Ждём: никого — цикл закрыт владельцем", out)

        event = self.run_cli("history", task_id).splitlines()[-2]
        for text in ("цикл закрыт владельцем", "Больше не нужно", "работа отклонена ревью"):
            self.assertIn(text, event)

    def test_reason_is_required(self):
        task_id = self.running()
        self.result(task_id, "не вышло", failed=True)
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
            main(["--db", str(self.db), "close", str(task_id)])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("не может быть пустым", self.run_cli("close", task_id, "--reason", "  ", code=1))
        self.assertEqual(self.cycle(task_id)["state"], "needs_owner_decision")
        self.run_cli("close", task_id, "--reason", "да")
        self.assertIn("уже закрыт владельцем: да", self.run_cli("close", task_id, "--reason", "ещё", code=1))
        self.assertEqual([e["type"] for e in self.store.events(task_id)].count("closed"), 1)
        self.run_cli("close", 99, "--reason", "да", code=1)

    def test_only_cycles_waiting_for_owner(self):
        active = self.running()
        approved = self.approved({"a.txt": "1"})
        finished = self.running("codex")
        self.result(finished, "анализ")
        cancelled = self.atm.create("a")
        self.atm.cancel(cancelled)
        for task_id, state in ((active, "active"), (approved, "approved"), (finished, "finished"),
                               (cancelled, "cancelled")):
            with self.subTest(state=state):
                events = len(self.store.events(task_id))
                self.assertIn(f"сейчас {state}", self.run_cli("close", task_id, "--reason", "да", code=1))
                self.assertEqual((self.cycle(task_id)["state"], len(self.store.events(task_id))), (state, events))
        out = self.run_cli("list")
        self.assertNotIn("Скрыто", out)
        self.assertIn("Ждём: никого — работа завершена", out)

    def test_limit_of_rounds(self):
        task_id = self.running()
        for number in range(3):
            review_id = self.result(task_id, "р")
            self.atm.dispatch(review_id)
            next_id = self.review(review_id, "CHANGES_REQUIRED", "т")
            if next_id:
                task_id = next_id
                self.atm.dispatch(task_id)
        self.run_cli("close", 1, "--reason", "хватит")
        self.assertIn("исчерпан лимит", self.run_cli("history", 1))
        self.assertIn("  нет", self.run_cli("doctor").split("needs_owner_decision")[1])

    def test_unfinished_apply_blocks_and_rollback_survives(self):
        task_id = self.approved({"a.txt": "1"}, "REJECTED")
        with mock.patch.object(files, "write", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            files.apply(self.store, task_id, owner_decision="да")
        self.assertIn(f"rollback {task_id}", self.run_cli("close", task_id + 1, "--reason", "да", code=1))
        self.run_cli("rollback", task_id)
        self.run_cli("apply", task_id, "--all", "--owner-decision", "да")
        self.run_cli("close", task_id, "--reason", "принято")
        self.assertIn(f"Записано в {self.project}: a.txt", self.run_cli("status", task_id))
        self.run_cli("rollback", task_id)
        self.assertEqual(self.tree(), {})

    def test_damaged_closed_cycle_stays_visible(self):
        cycle_id = self.store.db.execute(
            "INSERT INTO cycles (state, reason) VALUES ('needs_owner_decision', 'x')").lastrowid
        with self.store.transaction():
            review_id = self.store.add_task(cycle_id, "review", "Ревью", "", "codex", 1)
        self.run_cli("close", review_id, "--reason", "да")
        self.assertIn("ПОВРЕЖДЁН", self.run_cli("list"))
        self.run_cli("doctor", code=1)


class CloseHint(CliCase):
    def test_copied_hint_does_not_close(self):
        """L1: подсказка не содержит готовой причины, поэтому скопированная команда отклоняется."""
        task_id = self.approved({"a.txt": "1"}, "REJECTED")
        for command in ("list", "doctor"):
            out = self.run_cli(command)
            self.assertNotIn("ПРИЧИНА", out)
            line = next(line for line in out.splitlines() if "закрыть цикл: " in line)
            hint = line.split("закрыть цикл: ")[1]
            self.assertTrue(hint.startswith(f"close {task_id + 1} --reason — "), hint)
            self.assertIn("допишите", hint)
            for copied in (hint.split(" — ")[0], hint):
                with self.subTest(command=command, copied=copied), self.assertRaises(SystemExit) as caught, \
                        contextlib.redirect_stderr(io.StringIO()):
                    main(["--db", str(self.db), *copied.split()])
                self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.cycle(task_id)["state"], "needs_owner_decision")


class Quoting(CliCase):
    NAMES = ("a b.txt", "it's.txt", "$HOME.txt", "a`b.txt", "x & y;(1).txt", "100%.txt", "-dash.txt", "- $x'.txt",
             "“кавычки”.txt", "#1,[2]{3}@~!^=.txt", "кириллица.txt")

    def test_windows_rules(self):
        for text, expected in (("D:\\Work\\a.txt", "D:\\Work\\a.txt"), ("D:\\My Work", '"D:\\My Work"'),
                               ("it's", '"it\'s"'), ("a&b", '"a&b"'), ("$x's", "'$x''s'"), ("a`b", "'a`b'"),
                               ("“a”", "'“a”'"), ("$’", "'$’’'"), ("\\\\srv\\my share\\", '"\\\\srv\\my share\\\\"'),
                               ("-a", '"-a"')):
            with self.subTest(text=text):
                self.assertEqual(views.quote(text, windows=True), expected)

    def shells(self):
        """Оболочки, для которых предназначены подсказки на этой системе."""
        if os.name != "nt":
            return [["sh", "-c"]]
        return [[name, "-NoProfile", "-NonInteractive", "-Command"] for name in ("powershell", "pwsh") if shutil.which(name)]

    def test_shell_reads_hint_back(self):
        """Настоящая оболочка возвращает из подсказки ровно те имена, которые в неё попали."""
        script = self.root / "echo.py"
        script.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
        options = " ".join(views._option("--file", name) for name in self.NAMES)
        expected = [part for name in self.NAMES
                    for part in ([f"--file={name}"] if name.startswith("-") else ["--file", name])]
        call = "& " if os.name == "nt" else ""
        for shell in self.shells():
            with self.subTest(shell=shell[0]):
                done = subprocess.run([*shell, f"{call}{views.quote(sys.executable)} {views.quote(str(script))} {options}"],
                                      capture_output=True, timeout=60)
                self.assertEqual(json.loads(done.stdout), expected, done.stderr)

    def test_hint_works_for_special_names(self):
        project = self.root / "My $project & co"
        project.mkdir()
        for name in ("first", *self.NAMES):
            (self.source / name).write_text("1", encoding="utf-8")
        task_id = self.running()
        review_id = self.result(task_id, "р", self.source, ["first", *self.NAMES])
        self.atm.dispatch(review_id)
        self.review(review_id, "APPROVED", "т")
        self.run_cli("apply", task_id, "--project", project, "--file", "first")
        hint = self.run_cli("list").split("оставшиеся файлы: ")[1].splitlines()[0]
        if os.name != "nt":
            self.run_cli(*shlex.split(hint))
            self.assertEqual({path.name for path in project.iterdir()}, {"first", *self.NAMES})
        self.assertIn(views.quote(str(project)), hint)


class Json(CliCase):
    def read(self, *args):
        out, err = self.run_both(*args, "--json")
        self.assertEqual(err, "")
        self.assertTrue(out.isascii())
        return json.loads(out)

    def test_empty_and_keys(self):
        self.assertEqual(self.read("list"), {
            "version": 1, "cycles": [], "hidden_closed_cycles": 0, "unfinished": [],
            "quotas": {role: {"state": "unknown", "note": "", "observed_at": None} for role in ("claude", "codex")}})
        task_id = self.approved({"a.txt": "1", "b c.txt": "22"})
        data = self.read("list")
        self.assertEqual(self.read("status"), data)
        cycle = data["cycles"][0]
        self.assertEqual(set(cycle), {
            "id", "title", "state", "reason", "closed_by_owner", "project", "round", "max_rounds", "verdict", "waiting_for",
            "next_step", "damage", "written", "tasks"})
        self.assertEqual(set(cycle["tasks"][0]), {
            "id", "cycle_id", "kind", "title", "role", "status", "pause_reason", "review_verdict", "cycle_count",
            "created_at", "updated_at", "attempt"})
        self.assertEqual((cycle["title"], cycle["state"], cycle["verdict"], cycle["waiting_for"], cycle["round"]),
                         ("Задача", "approved", "APPROVED", "owner", 1))
        self.assertEqual([task["attempt"] for task in cycle["tasks"]], [f"{task_id}.1", f"{task_id + 1}.1"])
        self.run_cli("apply", task_id, "--file", "a.txt")
        data = self.read("status", task_id)
        self.assertEqual(set(data), {"version", "quotas", "task", "cycle", "unfinished"})
        self.assertEqual(data["cycle"]["written"],
                         [{"project": str(self.project), "files": ["a.txt"], "remaining": ["b c.txt"]}])
        self.assertEqual((data["task"]["description"], data["task"]["result"]), ("Сделать", "готово"))
        self.assertEqual(data["task"]["files"][1], {"path": "b c.txt", "size": 2, "sha256": files.sha256(b"22")})
        self.assertEqual(data["task"]["events"][-1]["type"], "applied")
        self.assertEqual(set(data["task"]["events"][-1]), {"at", "type", "from_status", "to_status", "details"})
        self.run_cli("apply", task_id, "--file", "b c.txt")
        self.assertIsNone(self.read("status", task_id)["cycle"]["waiting_for"])

    def test_closed_unfinished_and_damaged(self):
        closed = self.running()
        self.result(closed, "сбой", failed=True)
        self.run_cli("close", closed, "--reason", "хватит")
        task_id = self.approved({"a.txt": "1"})
        with mock.patch.object(files, "write", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            files.apply(self.store, task_id)
        data = self.read("list")
        self.assertEqual((len(data["cycles"]), data["hidden_closed_cycles"]), (1, 1))
        self.assertEqual(data["unfinished"], [{"task_id": task_id, "project": str(self.project)}])
        self.assertEqual(self.read("status", closed)["unfinished"], [])
        data = self.read("list", "--all")
        self.assertEqual((len(data["cycles"]), data["hidden_closed_cycles"]), (2, 0))
        self.assertTrue(data["cycles"][0]["closed_by_owner"])
        self.store.db.execute("PRAGMA foreign_keys = OFF")
        self.store.db.execute("DELETE FROM cycles WHERE id = 1")
        damaged = self.read("list")["cycles"][0]
        self.assertEqual((damaged["damage"], damaged["state"], damaged["waiting_for"]),
                         ("нет записи о цикле", None, "owner"))

    def test_errors_leave_stdout_empty(self):
        self.atm.create("a")
        for args in (("status", 99), ("status", 1, "--brief"), ("list", "--out", "x"), ("status", 1, "--all")):
            out, err = self.run_both(*args, "--json", code=1)
            self.assertEqual(out, "")
            self.assertIn("Ошибка", err)


class Snapshot(CliCase):
    def setUp(self):
        super().setUp()
        self.out = self.root / "снимок 1"
        self.other_db = self.root / "other.db"

    def load(self, *args, code=0, db=None):
        """import в другую базу."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            actual = main(["--db", str(db or self.other_db), "import", "--from", str(self.out), *map(str, args)])
        self.assertEqual(actual, code, out.getvalue() + err.getvalue())
        return out.getvalue() + err.getvalue()

    def other(self):
        store = Store(self.other_db)
        self.addCleanup(store.close)
        return store

    def two_rounds(self):
        """Цикл из двух кругов: первый с замечаниями, второй одобрен."""
        self.running()  # сдвигает номера, чтобы новые отличались от прежних
        first = self.approved({"src/a b.txt": "один\r\n", "x.bin": "\0\1"}, "CHANGES_REQUIRED")
        self.atm.dispatch(first + 2)
        review = self.result(first + 2, "второй\r\nответ", self.source, ["src/a b.txt", "x.bin"])
        self.atm.dispatch(review)
        self.review(review, "APPROVED", "хорошо")
        return first

    def test_round_trip(self):
        first = self.two_rounds()
        self.run_cli("apply", first + 2, "--all")
        before = self.db.read_bytes()
        out = self.run_cli("export", first + 1, "--out", self.out)
        self.assertEqual(self.db.read_bytes(), before)  # база не меняется
        self.assertIn(f"import --from {views.quote(str(self.out))}", out)
        self.assertEqual((self.out / "tasks" / str(first + 2) / "result.md").read_bytes(), "второй\r\nответ".encode())
        self.assertTrue((self.out / "tasks" / str(first) / "files" / "src" / "a b.txt").is_file())

        out = self.load()
        self.assertIn(f"{first} → 1, {first + 1} → 2, {first + 2} → 3, {first + 3} → 4", out)
        self.assertIn(f"Проект из снимка не закреплён: {self.project}", out)
        store = self.other()
        old, new = self.store.tasks(self.store.task(first)["cycle_id"]), store.tasks()
        same = [name for name in old[0].keys() if name not in ("id", "cycle_id")]
        self.assertEqual([[row[name] for name in same] for row in new], [[row[name] for name in same] for row in old])
        for old_task, new_task in zip(old, new):
            self.assertEqual([tuple(row)[1:] for row in store.files(new_task["id"])],
                             [tuple(row)[1:] for row in self.store.files(old_task["id"])])
            events = store.events(new_task["id"])
            self.assertEqual([tuple(row)[2:] for row in events[:-1]],
                             [tuple(row)[2:] for row in self.store.events(old_task["id"])])
            self.assertEqual(events[-1]["type"], "imported")
            self.assertEqual(json.loads(events[-1]["details"])["source_task"], old_task["id"])
        self.assertEqual(tuple(store.cycle(1))[1:], ("approved", "", None))
        self.assertIn("загружена из снимка", "\n".join(views.history(store, 3)))
        self.assertFalse(views.doctor(store)[1])
        with self.assertRaisesRegex(AtmError, "не задан проект"):  # путь из снимка права записи не даёт
            files.apply(store, 3)
        with self.assertRaisesRegex(AtmError, "нет записи"):
            files.rollback(store, 3)
        target = self.root / "target"
        target.mkdir()
        files.apply(store, 3, project=target)
        self.assertEqual((target / "src" / "a b.txt").read_bytes(), (self.source / "src" / "a b.txt").read_bytes())

    def test_same_database_gets_a_copy(self):
        first = self.two_rounds()
        count = len(self.store.tasks())
        original = [tuple(row) for row in self.store.tasks()]
        self.run_cli("export", first, "--out", self.out)
        self.assertIn("approved", self.load("--project", self.project, db=self.db))
        self.assertEqual([tuple(row) for row in self.store.tasks()][:count], original)
        self.assertEqual(len(self.store.tasks()), count + 4)
        self.assertEqual(self.cycle(count + 1)["project"], str(self.project))
        self.run_cli("apply", count + 3, "--all")

    def test_exported_again_after_import(self):
        self.run_cli("export", self.two_rounds(), "--out", self.out)
        self.load()
        snapshot.export(self.other(), 1, self.root / "again")
        first, second = (snapshot.load(path) for path in (self.out, self.root / "again"))
        self.assertEqual([task["contents"] for task in first["tasks"]], [task["contents"] for task in second["tasks"]])
        # Номера в журнале остались от первой базы, и это не мешает второму переносу.
        self.assertEqual(snapshot.restore(self.other(), second), {1: 5, 2: 6, 3: 7, 4: 8})

    def test_every_state_and_work_goes_on(self):
        self.quotas()
        queued = self.atm.create("Очередь", role="claude")
        unassigned = self.atm.create("Без роли")
        paused = self.running()
        self.atm.pause(paused, "CONFIRMED_EXHAUSTED")
        running = self.running()
        failed = self.running()
        self.result(failed, "сбой", failed=True)
        closed = self.running()
        self.result(closed, "сбой", failed=True)
        self.atm.close(closed, "задача 1 не выполнена, но это слова владельца")
        cancelled = self.running()
        self.atm.cancel(cancelled)
        finished = self.running("codex")
        self.result(finished, "анализ")
        failed_review = self.result(self.running(), "р")
        self.atm.dispatch(failed_review)
        self.result(failed_review, "сбой", failed=True)
        rejected = self.approved({"a": "1"}, "REJECTED")
        limit = self.running()
        for number in range(3):
            review_id = self.result(limit, "р")
            self.atm.dispatch(review_id)
            limit = self.review(review_id, "CHANGES_REQUIRED", "т") or limit
            if number < 2:
                self.atm.dispatch(limit)
        store, ids = Store(self.other_db, create=True), {}
        self.addCleanup(store.close)
        Orchestrator(store).create("сдвигает номера")
        for task_id in (queued, unassigned, paused, running, failed, closed, cancelled, finished, failed_review, rejected,
                        limit):
            with self.subTest(title=self.store.task(task_id)["title"], state=self.cycle(task_id)["state"]):
                out = self.root / f"out{task_id}"
                snapshot.export(self.store, task_id, out)
                ids.update(snapshot.restore(store, snapshot.load(out)))
                task, copy = self.store.task(task_id), store.task(ids[task_id])
                self.assertEqual(copy["status"], "paused" if task_id == running else task["status"])
                self.assertEqual(store.cycle(copy["cycle_id"])["state"], self.cycle(task_id)["state"])
                snapshot.export(store, copy["id"], self.root / f"again{task_id}")  # и переносится дальше

        def reason(task_id):
            return store.cycle(store.task(ids[task_id])["cycle_id"])["reason"]
        self.assertNotEqual(ids[failed_review], failed_review)
        self.assertEqual(reason(failed_review), f"задача {ids[failed_review]} не выполнена")
        self.assertEqual(reason(cancelled), f"отменена задача {ids[cancelled]}")
        self.assertEqual(reason(closed), "закрыт владельцем: задача 1 не выполнена, но это слова владельца")

        # Прерванный запуск продолжается новой попыткой, ответ на старую не принимается.
        atm, number = Orchestrator(store), ids[running]
        atm.set_quota("claude", "available")
        atm.resume(number)
        self.assertIn(f"Попытка: {number}.2", atm.dispatch(number))
        with self.assertRaises(AtmError):
            atm.result(number, None, f"Попытка: {running}.1\nстарый")
        self.assertIsNotNone(atm.result(number, None, f"Попытка: {number}.2\nновый"))

    def test_export_refusals(self):
        task_id = self.approved({"a.txt": "1"})
        self.assertIn("не пуста", self.run_cli("export", task_id, "--out", self.source, code=1))
        self.run_cli("export", 99, "--out", self.out, code=1)
        with mock.patch.object(files, "write", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            files.apply(self.store, task_id)
        self.assertIn(f"rollback {task_id}", self.run_cli("export", task_id, "--out", self.out, code=1))
        self.run_cli("rollback", task_id)
        self.store.db.execute("UPDATE task_files SET content = x'00'")
        self.assertIn("повреждён", self.run_cli("export", task_id, "--out", self.out, code=1))
        self.store.db.execute("UPDATE cycles SET state = 'active'")
        self.assertIn("повреждён", self.run_cli("export", task_id, "--out", self.out, code=1))
        self.assertFalse(self.out.exists())

    def test_interrupted_export_is_not_a_snapshot(self):
        task_id = self.approved({"a.txt": "1"})
        real = files.write

        def broken(root, path, content):
            if path == snapshot.INDEX:
                raise OSError("диск заполнен")
            real(root, path, content)
        with mock.patch.object(files, "write", broken):
            self.run_cli("export", task_id, "--out", self.out, code=1)
        self.assertIn("не снимок", self.load(code=1))

    def test_damaged_snapshot_is_refused_completely(self):
        first = self.two_rounds()
        self.run_cli("export", first, "--out", self.out)
        path = self.out / snapshot.INDEX
        good = path.read_text(encoding="utf-8")

        def change(edit):
            index = json.loads(good)
            edit(index)
            path.write_text(json.dumps(index), encoding="utf-8")
        edits = {
            "формат": lambda i: i.update(format="x"),
            "версия": lambda i: i.update(version=2),
            "нет поля": lambda i: i["tasks"][0].pop("title"),
            "тип": lambda i: i["tasks"][0].update(attempt="1"),
            "попытка": lambda i: i["tasks"][0].update(attempt=10 ** 30),
            "роль": lambda i: i["tasks"][0].update(role="grok"),
            "нет задач": lambda i: i.update(tasks=[]),
            "порядок": lambda i: i["tasks"].reverse(),
            "номера": lambda i: i["tasks"][1].update(id=i["tasks"][0]["id"]),
            "чужое событие": lambda i: i["events"][0].update(task_id=999),
            "детали": lambda i: i["events"][0].update(details=[]),
            "состояние": lambda i: i["cycle"].update(state="active"),
            "вердикт": lambda i: i["tasks"][2].update(review_verdict=None),
            "выход из папки": lambda i: i["tasks"][0]["files"][0].update(path="../../../../source/x.bin"),
            "полный путь": lambda i: i["tasks"][0]["files"][0].update(path=str(self.source / "x.bin")),
            "нет файла": lambda i: i["tasks"][0]["files"][0].update(path="нет"),
            "повтор": lambda i: i["tasks"][0]["files"].append(i["tasks"][0]["files"][0]),
        }
        with Store(self.other_db, create=True):
            pass
        for name, edit in edits.items():
            with self.subTest(name):
                change(edit)
                self.load(code=1)
        for text in ("", "[]", "{", "[" * 100000):
            with self.subTest(text[:3]):
                path.write_text(text, encoding="utf-8")
                self.load(code=1)
        path.write_text(good, encoding="utf-8")
        for name in ("description.md", "result.md", "files/x.bin"):
            with self.subTest(name):
                target = self.out / "tasks" / str(first) / name
                data = target.read_bytes()
                target.write_bytes(data + b"!")
                self.assertIn("изменён после выгрузки", self.load(code=1))
                target.unlink()
                self.assertIn("неполный", self.load(code=1))
                target.write_bytes(data)
        store = self.other()
        for table in ("cycles", "tasks", "events", "task_files"):
            self.assertEqual(store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0, table)
        self.load("--project", self.root / "нет", code=1)
        self.load()

    def test_bad_snapshot_does_not_create_database(self):
        self.out.mkdir()
        self.load(code=1)
        self.assertFalse(self.other_db.exists())

    def edited(self):
        """Снимок одобренной задачи 1 с файлами a и b; возвращает функцию, которая правит оглавление заново."""
        self.run_cli("export", self.approved({"a": "1", "b": "2"}) + 1, "--out", self.out)
        path = self.out / snapshot.INDEX
        good = path.read_text(encoding="utf-8")

        def edit(change):
            index = json.loads(good)
            change(index)
            path.write_text(json.dumps(index), encoding="utf-8")
        return edit

    def refused(self, *texts):
        """Отказ не создаёт базу, а в существующей не меняет ни одной строки."""
        self.assertFalse(self.other_db.exists())
        out = self.load(code=1)
        self.assertFalse(self.other_db.exists())
        before = list(self.store.db.iterdump())
        self.load(db=self.db, code=1)
        self.assertEqual(list(self.store.db.iterdump()), before)
        for text in texts:
            self.assertIn(text, out)

    def test_lost_result_file_is_refused(self):
        """H1: одобрение не переносится на неполный набор файлов."""
        edit = self.edited()
        edit(lambda i: i["tasks"][0]["files"].pop(1))
        self.refused("задача 1", "b — есть в журнале завершения, но нет в списке")

        def completed(index):
            return next(event["details"] for event in index["events"] if event["to_status"] == "completed")
        edit(lambda i: completed(i)["files"].remove("b"))
        self.refused("задача 1", "b — есть в списке файлов результата, но нет в журнале")

        def both(index):
            index["tasks"][0]["files"].pop(1)
            completed(index)["files"].remove("b")
        edit(both)
        self.refused("tasks/1/files/b", "в snapshot.json его нет")
        for bad in (None, "ab", [1]):
            edit(lambda i: completed(i).update(files=bad))
            self.refused("неверный список файлов")
        edit(lambda i: None)
        extra = self.out / "tasks" / "1" / "files" / "лишний"
        extra.write_text("x", encoding="utf-8")
        self.refused("tasks/1/files/лишний")
        extra.unlink()
        self.load()

    def test_incomplete_history_is_refused(self):
        """M1: журнал обязан объяснять статус, попытки и вердикт каждой задачи."""
        edit = self.edited()

        def drop(condition):
            return lambda i: i.update(events=[event for event in i["events"] if not condition(event)])
        for name, condition, text in (
            ("пусто", lambda e: True, "задача 1: в журнале нет её истории"),
            ("одна задача", lambda e: e["task_id"] == 2, "задача 2: в журнале нет её истории"),
            ("создание", lambda e: e["task_id"] == 1 and e["to_status"] == "queued", "нарушен переход"),
            ("запуск", lambda e: e["task_id"] == 1 and e["to_status"] == "running", "нарушен переход"),
            ("завершение", lambda e: e["task_id"] == 1 and e["to_status"] == "completed", "последний статус в журнале running"),
            ("завершение ревью", lambda e: e["task_id"] == 2 and e["to_status"] == "completed", "задача 2: последний статус"),
            ("вердикт", lambda e: e["type"] == "verdict_received", "задача 1: вердикт не совпадает"),
            ("итог цикла", lambda e: e["type"] == "cycle", "состояние цикла не совпадает с журналом"),
        ):
            with self.subTest(name):
                edit(drop(condition))
                self.refused(text)
        for name, change, text in (
            ("попытки", lambda i: i["tasks"][0].update(attempt=2), "число попыток"),
            ("порядок", lambda i: i["events"].reverse(), "нарушен переход"),
            ("другой вердикт", lambda i: [t.update(review_verdict="APPROVED WITH NOTES") for t in i["tasks"]], "вердикт"),
        ):
            with self.subTest(name):
                edit(change)
                self.refused(text)
        edit(lambda i: None)
        self.load()

    def test_paused_reason_matches_history(self):
        task_id = self.running()
        self.atm.pause(task_id, "CONFIRMED_EXHAUSTED")
        self.run_cli("export", task_id, "--out", self.out)
        path = self.out / snapshot.INDEX
        index = json.loads(path.read_text(encoding="utf-8"))
        index["tasks"][0]["pause_reason"] = "OWNER"
        path.write_text(json.dumps(index), encoding="utf-8")
        self.refused("причина паузы не совпадает с журналом")

    def test_wrong_values_are_refused_before_database_is_created(self):
        """L1: перечисления и прочие ограничения базы проверяются до её открытия."""
        edit = self.edited()
        for field in ("role", "status", "pause_reason", "review_verdict", "kind"):
            with self.subTest(field):
                edit(lambda i: i["tasks"][0].update({field: "invalid"}))
                self.refused(field)
        for name, change in {
            "роль ревью": lambda i: i["tasks"][1].update(role="claude"),
            "нет роли": lambda i: i["tasks"][0].update(role=None),
            "пауза": lambda i: i["tasks"][0].update(pause_reason="OWNER"),
            "нет ответа": lambda i: i["tasks"][0].update(result_sha256=None),
            "состояние цикла": lambda i: i["cycle"].update(state="invalid"),
            "название": lambda i: i["tasks"][0].update(title=" "),
            "не UTF-8": lambda i: i["tasks"][0].update(title="\ud800"),
        }.items():
            with self.subTest(name):
                edit(change)
                self.refused("повреждён")
        edit(lambda i: None)
        self.load("--project", self.root / "нет", code=1)
        self.assertFalse(self.other_db.exists())

    def test_size_limit_is_the_same_for_export_and_import(self):
        """M2: что выгрузилось, то и загрузится; слишком большое отклоняется до создания папки."""
        limit = 5000
        (self.source / "f").write_bytes(b"f" * limit)
        with mock.patch.object(files, "MAX_FILE_BYTES", limit):
            for extra, code in ((0, 0), (1, 1)):
                for part in ("description", "result"):
                    with self.subTest(part=part, extra=extra):
                        self.quotas()
                        # Кириллица: предел считается в байтах, а не в знаках.
                        text = "я" * (limit // 2) + "a" * extra
                        task_id = self.atm.create("Большая", text if part == "description" else "", "claude")
                        self.atm.dispatch(task_id)
                        self.result(task_id, text if part == "result" else "р", self.source, ["f"])
                        self.out = self.root / f"{part}{extra}"
                        out = self.run_cli("export", task_id, "--out", self.out, code=code)
                        self.assertEqual(self.out.exists(), not code)
                        if code:
                            self.assertIn(f"{part}.md займёт {limit + 1} байт", out)
                        else:
                            self.load()

    def test_size_limit_of_index(self):
        task_id = self.approved({"a": "1"})
        snapshot.export(self.store, task_id, self.root / "проба")
        size = (self.root / "проба" / snapshot.INDEX).stat().st_size
        with mock.patch.object(files, "MAX_FILE_BYTES", size - 1):
            self.assertIn(f"{snapshot.INDEX} займёт {size} байт", self.run_cli("export", task_id, "--out", self.out, code=1))
            self.assertFalse(self.out.exists())
        with mock.patch.object(files, "MAX_FILE_BYTES", size):
            self.run_cli("export", task_id, "--out", self.out)
            self.load()

    def test_export_reads_the_folder_back(self):
        """Успех сообщается, только если записанную папку можно загрузить."""
        task_id = self.approved({"a": "1"})
        real = files.write

        def broken(root, path, content):
            real(root, path, content[:-1] if path.endswith("files/a") else content)
        with mock.patch.object(files, "write", broken):
            self.assertIn("не прошёл проверку", self.run_cli("export", task_id, "--out", self.out, code=1))
        self.assertIn("не снимок", self.load(code=1))


class Doctor(CliCase):
    def test_owner_decisions_and_unfinished(self):
        self.assertIn("неисправностей нет", self.run_cli("doctor"))
        rejected = self.approved({"a.txt": "1"}, "REJECTED")
        out = self.run_cli("doctor")
        self.assertIn("claude: available", out)
        self.assertIn(f"задача {rejected + 1} «Задача» — работа отклонена", out)
        self.assertNotIn("записано в", out)
        files.apply(self.store, rejected, owner_decision="да")
        self.assertIn(f"записано в {self.project}: a.txt (все файлы)", self.run_cli("doctor"))
        files.rollback(self.store, rejected)
        with mock.patch.object(files, "write", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            files.apply(self.store, rejected, owner_decision="да")
        before = self.db.read_bytes()
        self.assertIn(f"rollback {rejected}", self.run_cli("doctor", code=1))
        self.assertEqual(self.db.read_bytes(), before)  # только смотрит
        files.rollback(self.store, rejected)
        self.run_cli("doctor")

    def test_cycle_without_work_task(self):
        """M3: пустой цикл и цикл без рабочей задачи попадают в отчёт, а не роняют его."""
        self.quotas()
        add = "INSERT INTO cycles (state, reason) VALUES ('needs_owner_decision', ?)"
        empty = self.store.db.execute(add, ("пустой",)).lastrowid
        lonely = self.store.db.execute(add, ("одно ревью",)).lastrowid
        with self.store.transaction():
            review_id = self.store.add_task(lonely, "review", "Ревью", "", "codex", 1)
        for broken_reference in (False, True):
            if broken_reference:
                self.store.db.execute("PRAGMA foreign_keys = OFF")
                self.store.db.execute("INSERT INTO task_files VALUES (77, 'a', x'00', '0')")
            with self.subTest(broken_reference=broken_reference):
                out = self.run_cli("doctor", code=1)
                for text in ("ПОВРЕЖДЕНА", f"цикл {empty} (needs_owner_decision): в цикле нет ни одной задачи",
                             f"цикл {lonely} (needs_owner_decision): в цикле нет рабочей задачи",
                             "Незавершённые apply", "claude: available", f"цикл {empty} — пустой",
                             f"задача {review_id} «Ревью» — одно ревью", "Итог: нужно вмешательство"):
                    self.assertIn(text, out)
                self.assertEqual("task_files" in out, broken_reference)
        for command in (["list"], ["status", review_id]):
            self.assertIn("ПОВРЕЖДЁН", self.run_cli(*command))

    def test_unreadable_section_does_not_hide_others(self):
        self.quotas()
        self.store.db.execute("DROP TABLE apply_files")
        self.store.db.execute("DROP TABLE applies")
        out = self.run_cli("doctor", code=1)
        self.assertIn("НЕ УДАЛОСЬ ПРОЧИТАТЬ", out)
        self.assertIn("codex: available", out)
        self.assertIn("needs_owner_decision", out)

    def test_broken_references_and_damaged_file(self):
        self.running()
        self.store.db.execute("PRAGMA foreign_keys = OFF")
        self.store.db.execute("INSERT INTO task_files VALUES (77, 'a', x'00', '0')")
        out = self.run_cli("doctor", code=1)
        self.assertIn("ПОВРЕЖДЕНА", out)
        self.assertIn("task_files", out)
        self.store.close()
        data = bytearray(self.db.read_bytes())
        data[4096:] = b"\xff" * (len(data) - 4096)
        self.db.write_bytes(data)
        self.run_cli("doctor", code=1)

    def damaged(self, sql, *args):
        """Отчёт doctor после порчи, которую штатные команды сделать не могут. Портится копия."""
        copy = self.root / "damaged.db"
        with contextlib.closing(sqlite3.connect(copy)) as db:
            self.store.db.backup(db)
            db.execute("PRAGMA ignore_check_constraints = ON")
            for name in ("tasks_transition", "events_no_update", "events_no_delete"):
                db.execute(f"DROP TRIGGER {name}")
            self.assertGreater(db.execute(sql, args).rowcount, 0, sql)
            db.commit()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--db", str(copy), "doctor"])
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("Итог: нужно вмешательство", out.getvalue())
        return out.getvalue()

    def test_status_and_journal_mismatch(self):
        task_id = self.approved({"a.txt": "1"})
        running = self.running()
        self.assertIn("неисправностей нет", self.run_cli("doctor"))
        for sql, text in (
            (f"UPDATE tasks SET status = 'queued' WHERE id = {running}",
             f"задача {running}: последний статус в журнале running, а у задачи queued"),
            (f"DELETE FROM events WHERE task_id = {running}", f"задача {running}: в журнале нет её истории"),
            (f"DELETE FROM events WHERE task_id = {task_id} AND to_status = 'running'",
             f"задача {task_id}: в журнале пропущен или нарушен переход (running -> completed после queued)"),
            (f"UPDATE tasks SET attempt = 5 WHERE id = {running}", "число попыток не совпадает"),
            (f"UPDATE tasks SET role = 'codex' WHERE id = {running}", "роль codex, а в журнале claude"),
            (f"UPDATE tasks SET review_verdict = 'REJECTED' WHERE id = {task_id}", "вердикт не совпадает с журналом"),
            ("UPDATE cycles SET state = 'active' WHERE id = 1", "состояние цикла не совпадает с журналом"),
            ("UPDATE cycles SET state = 'finished' WHERE id = 2",
             "цикл 2: состояние цикла не соответствует его последней задаче"),
        ):
            with self.subTest(sql=sql):
                self.assertIn(text, self.damaged(sql))

    def test_all_problems_are_listed(self):
        first, second = self.running(), self.running()
        out = self.damaged("UPDATE tasks SET status = 'queued', attempt = 7")
        for task_id in (first, second):
            self.assertIn(f"задача {task_id}: последний статус", out)
            self.assertIn(f"задача {task_id}: число попыток", out)

    def test_missing_fields(self):
        task_id = self.approved({"a.txt": "1"})
        for sql, text in (
            (f"UPDATE tasks SET title = ' ' WHERE id = {task_id}", f"задача {task_id}: пустое название"),
            (f"UPDATE tasks SET title = x'00' WHERE id = {task_id}", "поле title не заполнено"),
            (f"UPDATE tasks SET result = NULL WHERE id = {task_id}", "статус completed, а ответа агента нет"),
            (f"UPDATE tasks SET result = '' WHERE id = {task_id}", "статус completed, а ответа агента нет"),
            ("UPDATE tasks SET updated_at = ''", "в поле updated_at нет правильной даты"),
            ("UPDATE events SET details = '{' WHERE id = 1", "событие 1 задачи 1: подробности не читаются"),
            ("UPDATE events SET details = '[]' WHERE id = 1", "событие 1 задачи 1: подробности не читаются"),
        ):
            with self.subTest(sql=sql):
                out = self.damaged(sql)
                self.assertIn(text, out)
                self.assertNotIn("НЕ УДАЛОСЬ", out)

    def test_result_files_and_applies(self):
        task_id = self.approved({"src/a.txt": "1", "b.txt": "2"})
        files.apply(self.store, task_id)
        files.rollback(self.store, task_id)
        files.apply(self.store, task_id)
        self.assertIn("неисправностей нет", self.run_cli("doctor"))
        for sql, text in (
            ("UPDATE task_files SET content = x'00' WHERE path = 'b.txt'",
             f"задача {task_id}, файл результата b.txt: содержимое повреждено"),
            ("DELETE FROM task_files WHERE path = 'b.txt'", "b.txt — есть в журнале завершения, но нет в списке"),
            ("DELETE FROM task_files WHERE path = 'b.txt'", "запись 2, файл b.txt: такого файла нет в результате"),
            ("UPDATE task_files SET path = '../b.txt' WHERE path = 'b.txt'", "Недопустимый путь файла"),
            ("UPDATE apply_files SET after = x'00' WHERE apply_id = 2 AND path = 'b.txt'",
             "запись 2, файл b.txt: содержимое отличается"),
            ("DELETE FROM apply_files WHERE apply_id = 2", f"запись 2 задачи {task_id}: точка отката пуста"),
            ("DELETE FROM apply_files WHERE apply_id = 2 AND path = 'b.txt'", "список файлов не совпадает с журналом"),
            ("UPDATE applies SET created_dirs = 'x' WHERE id = 2", "список созданных папок не читается"),
            ("UPDATE applies SET state = 'rolled_back' WHERE id = 2", "состояние rolled_back, а по журналу applied"),
            ("UPDATE applies SET state = 'applied' WHERE id = 1", "состояние applied, а по журналу rolled_back"),
            ("UPDATE applies SET rollback_started_at = NULL WHERE id = 1", "отметка о начале отката не совпадает"),
            ("DELETE FROM applies WHERE id = 2", f"запись 2 задачи {task_id}: есть в журнале, но её точка отката потеряна"),
            ("DELETE FROM events WHERE type = 'apply_prepared'", "в журнале нет её начала"),
        ):
            with self.subTest(sql=sql, text=text):
                self.assertIn(text, self.damaged(sql))

    def test_unfinished_apply_and_rollback_differ(self):
        task_id = self.approved({"a.txt": "1"})
        for step, text in ((files.apply, "apply прерван"), (files.rollback, "откат прерван")):
            if step is files.rollback:
                files.rollback(self.store, task_id)
                files.apply(self.store, task_id)
            with self.subTest(text=text):
                with mock.patch.object(Path, "unlink", side_effect=KeyboardInterrupt) if step is files.rollback else \
                        mock.patch.object(files, "write", side_effect=KeyboardInterrupt):
                    with mock.patch.object(Store, "backup"), self.assertRaises(KeyboardInterrupt):
                        step(self.store, task_id)
                out = self.run_cli("doctor", code=1)
                self.assertIn(text, out)
                self.assertIn(f"rollback {task_id}", out)
        self.project.rename(self.root / "moved")
        self.assertIn("папки проекта сейчас нет", self.run_cli("doctor", code=1))

    def test_stale_owner_decision(self):
        rejected = self.approved({"a.txt": "1"}, "REJECTED")
        failed = self.running()
        self.result(failed, "сбой", failed=True)
        fixing = self.approved({"a.txt": "1"}, "CHANGES REQUIRED")
        self.assertIn("неисправностей нет", self.run_cli("doctor"))
        cycle = "UPDATE cycles SET reason = ? WHERE id = ?"
        self.assertIn("цикл 1: ждёт решения владельца, но причина не указана", self.damaged(cycle, " ", 1))
        self.assertIn(f"записано «задача 99 не выполнена», а по данным задач «задача {failed} не выполнена»",
                      self.damaged(cycle, "задача 99 не выполнена", 2))
        out = self.damaged("UPDATE cycles SET state = 'needs_owner_decision', reason = 'спор' WHERE id = 3")
        self.assertIn(f"цикл 3: ждёт решения владельца («спор»), но последняя задача {fixing + 2} его не требует", out)
        self.atm.close(rejected, "хватит")
        self.assertIn("неисправностей нет", self.run_cli("doctor"))
        self.assertIn("не совпадает с журналом: «закрыт владельцем: хватит»",
                      self.damaged(cycle, "закрыт владельцем: другое", 1))

    def test_imported_cycles_are_healthy(self):
        """Номера задач и записей в перенесённом журнале относятся к исходной базе."""
        written = self.approved({"a.txt": "1"})
        files.apply(self.store, written)
        failed = self.running()
        self.result(failed, "сбой", failed=True)
        for number in (failed, written, written):
            out = self.root / f"out{len(list(self.root.iterdir()))}"
            self.run_cli("export", number, "--out", out)
            self.run_cli("import", "--from", out, "--project", self.project)
        files.rollback(self.store, written)
        files.apply(self.store, self.store.tasks()[-2]["id"])
        self.assertIn("неисправностей нет", self.run_cli("doctor"))

    def test_read_only_and_survives_any_value(self):
        self.approved({"a.txt": "1"})
        before = self.db.read_bytes()
        self.run_cli("doctor")
        self.assertEqual(self.db.read_bytes(), before)
        self.assertIn("НЕ УДАЛОСЬ ПРОЧИТАТЬ", self.damaged("UPDATE task_files SET path = x'00'"))


class Backup(CliCase):
    def copies(self):
        return backup.existing(self.db)

    def dump(self, path):
        with contextlib.closing(sqlite3.connect(path)) as db:
            return list(db.iterdump())

    def test_copy_before_every_irreversible_command(self):
        rejected = self.approved({"a.txt": "1"}, "REJECTED")
        out = self.root / "out"
        self.run_cli("export", rejected, "--out", out)
        self.run_cli("create", "a", "--role", "claude")
        waiting = self.store.tasks()[-1]["id"]
        self.run_cli("create", "b", "--role", "claude")
        self.run_cli("dispatch", waiting + 1)
        for args in (
            ("apply", rejected, "--all", "--owner-decision", "да"),
            ("rollback", rejected),
            ("close", rejected, "--reason", "хватит"),
            ("import", "--from", out),
            ("cancel", waiting),
            ("result", waiting + 1, "--attempt", f"{waiting + 1}.1", "--text", "готово"),
        ):
            with self.subTest(command=args[0]):
                old, before = self.copies(), self.dump(self.db)
                self.run_cli(*args)
                new = [path for path in self.copies() if path not in old]
                self.assertEqual(len(new), 1)
                self.assertEqual(self.dump(new[0]), before)  # состояние прямо перед командой
                self.assertNotEqual(self.dump(self.db), before)
        review = self.store.tasks()[-1]["id"]
        self.run_cli("dispatch", review)
        before = self.dump(self.db)
        self.run_cli("review", review, "--attempt", f"{review}.1", "--verdict", "APPROVED", "--text", "да")
        self.assertEqual(self.dump(self.copies()[-1]), before)
        self.assertEqual([path.name for path in self.root.glob("*.bak-tmp*")], [])

    def test_no_copy_for_reading_and_refusals(self):
        task_id = self.approved({"a.txt": "1"})
        before = self.copies()
        for args in (("list",), ("list", "--json"), ("status", task_id), ("status", task_id, "--json"),
                     ("status", task_id, "--brief"), ("history", task_id), ("doctor",), ("quota",),
                     ("export", task_id, "--out", self.root / "out")):
            self.run_cli(*args)
        for args in (("close", task_id, "--reason", "x"), ("rollback", task_id), ("cancel", task_id),
                     ("apply", task_id, "--file", "нет.txt"), ("import", "--from", self.project),
                     ("result", task_id, "--attempt", "1.1", "--text", "x"),
                     ("review", task_id, "--attempt", "2.1", "--verdict", "APPROVED", "--text", "x")):
            self.run_cli(*args, code=1)
        self.assertEqual(self.copies(), before)
        files.apply(self.store, task_id)
        (self.project / "a.txt").write_text("правка", encoding="utf-8")
        before = self.copies()
        self.run_cli("rollback", task_id, code=1)
        self.assertEqual(self.copies(), before)

    def test_old_copies_are_removed_and_foreign_kept(self):
        mine = [self.root / name for name in ("atm.db.bak", "atm.db.20200101-000000.bak", "other.db.20200101-000000-000000.bak")]
        for path in mine:
            path.write_bytes(b"x")
        future = self.root / "atm.db.29990101-000000-000000.bak"  # часы переводили назад
        future.write_bytes(b"x")
        for _ in range(backup.KEEP + 2):
            self.atm.cancel(self.atm.create("a"))
            newest = self.dump(self.copies()[-2])
        self.assertEqual(len(self.copies()), backup.KEEP)
        self.assertIn(future, self.copies())
        self.assertIn("queued", "".join(newest))
        self.assertTrue(all(path.exists() for path in mine))

    def test_restore_by_copying(self):
        task_id = self.approved({"a.txt": "1"}, "REJECTED")
        self.run_cli("close", task_id, "--reason", "ошибка")
        self.assertEqual(self.cycle(task_id)["state"], "finished")
        self.store.close()
        shutil.copyfile(self.copies()[-1], self.db)
        self.assertIn("неисправностей нет", self.run_cli("doctor"))
        self.assertIn("нужно решение", self.run_cli("status", task_id))
        self.run_cli("close", task_id, "--reason", "теперь верно")

    def test_doctor_and_lost_database_name_the_copy(self):
        task_id = self.atm.create("a")
        self.assertIn("Резервные копии базы:\n  нет\n", self.run_cli("doctor"))
        self.atm.cancel(task_id)
        last = str(self.copies()[-1])
        self.assertIn(f"  1, последняя: {last}", self.run_cli("doctor"))
        self.store.close()
        self.db.write_bytes(b"x" * 5000)
        self.assertIn(last, self.run_cli("doctor", code=1))
        self.db.unlink()
        self.assertIn(last, self.run_cli("list", code=1))

    def test_failed_copy_stops_the_command(self):
        task_id = self.approved({"a.txt": "1"})
        before, copies = self.dump(self.db), self.copies()
        with mock.patch.object(backup.os, "replace", side_effect=OSError("диск полон")):
            self.assertIn("Не удалось сделать резервную копию базы: диск полон",
                          self.run_cli("apply", task_id, "--all", code=1))
        self.assertEqual((self.dump(self.db), self.copies(), self.tree()), (before, copies, {}))
        self.assertEqual(list(self.root.glob("*.bak-tmp*")), [])

    def test_damaged_database_does_not_push_out_good_copies(self):
        for _ in range(backup.KEEP):
            self.atm.cancel(self.atm.create("a" * 3000))
        task_id, copies = self.atm.create("b"), self.copies()
        page = self.store.db.execute("SELECT rootpage FROM sqlite_master WHERE name = 'events'").fetchone()[0]
        size = self.store.db.execute("PRAGMA page_size").fetchone()[0]
        self.store.close()
        data = bytearray(self.db.read_bytes())
        data[(page - 1) * size:page * size] = b"\xff" * size
        self.db.write_bytes(data)
        self.assertIn("резервную копию", self.run_cli("cancel", task_id, code=1))
        self.assertEqual(self.copies(), copies)

    def test_switch(self):
        task_id = self.atm.create("a")
        with mock.patch.dict(os.environ, {backup.SWITCH: "1"}):
            self.run_cli("cancel", task_id)
            self.assertIn(f"задана переменная {backup.SWITCH}", self.run_cli("doctor"))
        self.assertEqual(self.copies(), [])

    def test_large_answer_does_not_block_the_copy(self):
        """Большой текст выходит за кэш SQLite и блокирует базу: копия обязана быть сделана раньше."""
        task_id = self.running()
        review_id = self.result(task_id, "x" * 5_000_000)
        self.atm.dispatch(review_id)
        self.review(review_id, "APPROVED", "y" * 5_000_000)
        self.assertEqual(len(self.copies()), 2)


if __name__ == "__main__":
    unittest.main()
