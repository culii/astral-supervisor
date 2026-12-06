from pathlib import Path
import tempfile
from threading import Event
import time
import unittest

try:
    import tkinter as tk
except ImportError:
    tk = None

from astral.edit import git
from astral.models import MODEL_SETTINGS
from astral.runner import ProcessResult
from astral.storage import DATABASE, list_tasks
from astral.tasks import get_task, smoke


@unittest.skipIf(tk is None, "Tkinter is unavailable")
class DesktopTests(unittest.TestCase):
    def setUp(self):
        from astral.ui import AstralWindow

        self.window_class = AstralWindow
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        self.app = base / "astral"
        self.app.mkdir()
        self.repo = base / "target repo"
        self.repo.mkdir()
        self.target = self.repo / "README.md"
        self.target.write_text("# Example\n", encoding="utf-8")
        git(self.repo, "init", "--quiet")
        git(self.repo, "add", "--", "README.md")
        git(
            self.repo, "-c", "user.name=Astral test", "-c", "user.email=astral@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Initial README",
        )
        self.root = None
        self.addCleanup(self.destroy)

    def open_window(self, runner):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.root.withdraw()
        self.window = self.window_class(self.root, self.app, runner)
        self.root.update()

    def destroy(self):
        if self.root is not None:
            self.root.after_cancel(self.window.poll_job)
            self.root.destroy()
            self.root = None

    def pump_until(self, done):
        deadline = time.monotonic() + 6
        while not done():
            self.root.update()
            if time.monotonic() >= deadline:
                self.fail(f"Timed out waiting for UI. Status was {self.window.status.get()!r}")
            time.sleep(0.01)

    def fill_form(self):
        self.window.project.set(str(self.repo))
        self.window.expected_file.set("README.md")
        self.window.expected_line.set("Ready for review")
        self.window.request.insert("1.0", "Append Ready for review to README.md.")
        self.root.update()

    def test_load_existing_history_run_fake_edit_and_reopen(self):
        def seed_smoke(root, prompt, last_message, timeout):
            last_message.write_text("ASTRAL_OK", encoding="utf-8")
            return ProcessResult(0)

        old_id, _ = smoke(self.app, 10, seed_smoke)
        settings = self.app / MODEL_SETTINGS
        settings.write_text('{"everyday_model": "gpt-preview"}', encoding="utf-8")
        ready = Event()
        release = Event()
        received = []

        def edit(root, prompt, last_message, timeout, *, model=None):
            received.append((root, model))
            ready.set()
            if not release.wait(5):
                return ProcessResult(1)
            self.target.write_text("# Example\nReady for review\n", encoding="utf-8")
            last_message.write_text("Edited the README.", encoding="utf-8")
            return ProcessResult(0, usage={"output_tokens": 5}, actual_model=model)

        self.open_window(edit)
        self.assertEqual(self.window.tasks.selection(), (old_id,))
        self.assertIn("ASTRAL_OK", self.window.answer.get("1.0", "end"))
        self.assertIn("Token usage: unknown", self.window.summary.get("1.0", "end"))
        self.fill_form()
        preview = self.window.preview.get("1.0", "end")
        self.assertIn(str(self.repo), preview)
        self.assertIn("Append Ready for review to README.md.", preview)
        self.assertIn("exact line 'Ready for review'", preview)
        self.assertIn("gpt-preview", self.window.route.get())
        self.assertIn("everyday route", self.window.route.get())
        settings.write_text('{"everyday_model": "gpt-changed"}', encoding="utf-8")
        self.window.run_button.invoke()
        try:
            self.pump_until(lambda: ready.is_set() and "· running" in self.window.status.get())
            self.assertTrue(self.window.run_button.instate(["disabled"]))
            self.window.run_button.invoke()
            self.assertEqual(received, [(self.repo, "gpt-preview")])
        finally:
            release.set()
        self.pump_until(lambda: not self.window.active)
        task_id = self.window.tasks.selection()[0]
        self.assertIn("· success", self.window.status.get())
        self.assertEqual(len(list_tasks(self.app)), 2)
        self.assertFalse((self.repo / DATABASE).exists())
        self.assertIn("+Ready for review", get_task(self.app, task_id).attempts[0]["diff"])
        self.window.close()
        self.root = None

        self.open_window(self.fail)
        self.assertEqual(self.window.tasks.selection(), (task_id,))
        info = self.window.summary.get("1.0", "end")
        self.assertIn("Verification: passed", info)
        self.assertIn("Requested model: gpt-preview", info)
        self.assertIn('"output_tokens": 5', info)
        self.assertIn("Edited the README.", self.window.answer.get("1.0", "end"))
        self.assertIn("+Ready for review", self.window.diff.get("1.0", "end"))

    def test_workspace_error_and_unchanged_edit_are_visible(self):
        def blocked(root, prompt, last_message, timeout):
            last_message.write_text("The Windows sandbox could not write to the workspace.", encoding="utf-8")
            return ProcessResult(0)

        self.open_window(blocked)
        self.fill_form()
        self.assertIn("using the CLI default", self.window.route.get())
        self.window.project.set(str(self.app))
        self.window.run_button.invoke()
        self.pump_until(lambda: not self.window.active)
        self.assertIn("must be a Git working tree", self.window.status.get())
        self.assertEqual(list_tasks(self.app), [])
        self.window.project.set(str(self.repo))
        self.window.run_button.invoke()
        self.pump_until(lambda: not self.window.active)
        self.assertIn("missing_change", self.window.status.get())
        self.assertIn("could not write to the workspace", self.window.answer.get("1.0", "end"))
        self.assertIn("No Git changes", self.window.diff.get("1.0", "end"))
