from contextlib import closing
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

try:
    import tkinter as tk
except ImportError:
    tk = None

from astral.edit import git, prepare_edit
from astral.models import CLI_DEFAULT, MODEL_SETTINGS
from astral.runner import ProcessResult
from astral.storage import DATABASE, connect, list_tasks
from astral.tasks import EDIT_RUNNER, get_task, run_edit, smoke, start_attempt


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

    def fill_objective(self):
        self.window.project.set(str(self.repo))
        self.window.objective_input.insert("1.0", "Append Ready for review to README.md.")
        self.root.update()

    def open_usage(self):
        self.window.nav_buttons[self.window.usage_tab].invoke()
        self.root.update()
        return self.window.usage_tab

    def test_finished_event_offers_exact_attempt(self):
        def worker(root, prompt, output, timeout):
            output.write_text("ASTRAL_OK", encoding="utf-8")
            return ProcessResult(0)

        task_id, _ = smoke(self.app, 10, runner=worker)
        self.open_window(worker)
        self.window.active = True
        self.window.events.put(("finished", task_id))
        self.pump_until(lambda: hasattr(self.window, "finish_notification"))
        notification = self.window.finish_notification
        button = next(child for child in notification.winfo_children()[0].winfo_children()
                      if child.winfo_class() == "TButton" and child.cget("text") == "Open attempt")
        with patch.object(self.window, "open_saved_attempt") as open_attempt:
            button.invoke()
        open_attempt.assert_called_once_with(task_id, 1)
        self.assertFalse(notification.winfo_exists())

    def test_final_answer_shows_saved_next_steps_at_both_window_sizes(self):
        guidance = json.dumps(dict(
            user_summary="Have Savi finish the crusher and then playtest the lane.",
            findings="The expanded area is connected. " * 30,
            remaining_work=["Add the stationary crusher.", "Playtest the lane and boss encounter."],
        ))
        with closing(connect(self.app, create=True)) as db, db:
            db.execute("INSERT INTO tasks(task_id,workspace,prompt) VALUES ('next',?,'What should I do next?')",
                       (str(self.repo),))
            db.execute("""INSERT INTO attempts(task_id,number,started_at,outcome,objective_stage,final_answer)
                          VALUES ('next',1,'2026-01-01','answered','Answer',?)""", (guidance,))
        self.open_window(self.fail)
        self.window.open_saved_attempt("next", 1)
        answer = self.window.answer
        self.window.result_tabs.select(answer.master)
        self.root.deiconify()
        for size in ("1220x850", "900x730"):
            self.root.geometry(size)
            self.root.update()
            self.assertTrue(answer.winfo_viewable())
            self.assertIsNotNone(answer.bbox("2.0"))
            self.assertEqual(answer.get("2.0", "2.end"), "1. Add the stationary crusher.")
            self.assertLessEqual(answer.winfo_rooty() + answer.winfo_height(),
                                 self.root.winfo_rooty() + self.root.winfo_height())
        answer.yview_moveto(1)
        self.root.update()
        self.assertEqual(answer.yview()[1], 1.0)
        self.assertEqual(answer.get("1.0", "end").count("The expanded area is connected."), 30)
        self.assertTrue(answer.tag_ranges("heading"))
        dialog = self.window.expand_answer()
        self.root.update()
        expanded = next(child for frame in dialog.winfo_children() for child in frame.winfo_children()
                        if child.winfo_class() == "Text")
        self.assertEqual(expanded.get("1.0", "end"), answer.get("1.0", "end"))
        self.assertGreater(expanded.winfo_height(), answer.winfo_height())
        dialog.destroy()

    def test_memory_search_reopens_exact_spawn_attempt_and_refreshes(self):
        from astral.storage import active_world

        world = "@example/park"
        active_world(self.app, world)

        def seed(db, task_id, number, *, stage, outcome, scope=world, **evidence):
            if number == 1:
                db.execute("INSERT INTO tasks(task_id, workspace, prompt) VALUES (?, ?, ?)",
                           (task_id, str(self.repo), "Refine the parkour jumps"))
            stamp = f"2026-12-09T10:0{number}:00+00:00"
            row = dict(task_id=task_id, number=number, started_at=stamp, finished_at=stamp,
                       savi_world=scope, objective_stage=stage, outcome=outcome, **evidence)
            db.execute(f"INSERT INTO attempts ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                       tuple(row.values()))

        diagnostic = "Spawn dev updated to abc123def456. https://www.spawn.co/@example/park@dev"
        with closing(connect(self.app, create=True)) as db, db:
            seed(db, "parkour-task", 1, stage="Inspect", outcome="stage_complete",
                 work_route='{"mode":"direct","reason":"Keep normal jumps"}',
                 final_answer='{"findings":"Spacing was too uniform."}')
            seed(db, "parkour-task", 2, stage="Edit", outcome="needs_review", diff="+change",
                 verification="local checks passed; playtest pending", diagnostic=diagnostic)
            seed(db, "parkour-task", 3, stage="Review", outcome="needs_review", user_feedback="Keep jump pads")
            seed(db, "other-world", 1, stage="Edit", outcome="success", scope="@example/elsewhere")
            seed(db, "older-record", 1, stage=None, outcome="success")

        never_run = Mock(side_effect=AssertionError("Memory must not use inference"))
        for width, height in ((1220, 850), (900, 730)):
            self.open_window(never_run)
            self.window.objective_runner = self.window.savi_writer = never_run
            self.root.geometry(f"{width}x{height}")
            self.root.deiconify()
            panel = self.window.memory_page
            self.window.nav_buttons[panel].invoke()
            panel.query.set("parkour")
            self.pump_until(lambda: len(panel.entries) == 4)
            self.assertIn(world, panel.scope.get())
            self.assertEqual({row.task_id for row in panel.entries}, {"parkour-task", "older-record"})
            inspection = next(i for i, row in enumerate(panel.entries)
                              if (row.task_id, row.number) == ("parkour-task", 1))
            panel.results.selection_set(str(inspection))
            self.root.update()
            self.assertIn("Refine the parkour jumps", panel.detail.get("1.0", "end"))
            self.assertIn("Keep normal jumps", panel.detail.get("1.0", "end"))
            pushed = next(i for i, row in enumerate(panel.entries) if row.number == 2)
            panel.results.selection_set(str(pushed))
            self.root.update()
            self.assertIn(diagnostic, panel.detail.get("1.0", "end"))
            self.assertEqual((self.root.winfo_width(), self.root.winfo_height()), (width, height))
            for control in (panel.search, panel.results, panel.detail, panel.open_button):
                self.assertTrue(control.winfo_viewable())
                self.assertLessEqual(control.winfo_rootx() + control.winfo_width(), self.root.winfo_rootx() + width)
                self.assertLessEqual(control.winfo_rooty() + control.winfo_height(), self.root.winfo_rooty() + height)
            panel.open_button.invoke()
            self.assertEqual(self.window.history.task["task_id"], "parkour-task")
            self.assertEqual(self.window.attempts.selection(), ("2",))
            if width == 1220:
                self.destroy()

        self.window.show_page(panel)
        panel.query.set("no such result")
        self.pump_until(lambda: panel.status.get() == "No matching attempts")
        self.assertTrue(panel.open_button.instate(["disabled"]))
        panel.query.set("jump pads")
        self.pump_until(lambda: [row.number for row in panel.entries] == [3])
        with closing(connect(self.app)) as db, db:
            seed(db, "parkour-task", 4, stage="Savi handoff", outcome="handoff_recommended",
                 final_answer="Keep jump pads in the new route")
        self.window.refresh_after_worker("parkour-task")
        self.pump_until(lambda: [row.number for row in panel.entries] == [4, 3])
        panel.category.set("Savi briefs")
        self.pump_until(lambda: [row.number for row in panel.entries] == [4])
        never_run.assert_not_called()

    def test_agents_shows_authoritative_quota_without_inference(self):
        from datetime import datetime, timezone
        from astral.quota import Allowance, Quota
        snapshot = Quota(Allowance(0, 1800000000), Allowance(37, 1800600000),
                         datetime(2026, 12, 7, tzinfo=timezone.utc), False)
        with patch("astral.usage.current_quota", return_value=snapshot) as read:
            self.open_window(lambda *_args, **_kwargs: self.fail("Viewing Agents must not run a worker."))
            self.open_usage()
            self.pump_until(lambda: "Weekly: 37% remaining" in self.window.usage_tab.quota.get())
            self.assertIn("5-hour: 0% remaining", self.window.usage_tab.quota.get())
            self.assertIn("Source: signed-in Codex account", self.window.usage_tab.quota.get())
            usage = self.window.usage_tab
            self.root.deiconify()
            self.root.geometry("900x730")
            self.root.update()
            for label, (title, window) in zip(usage.allowance_windows, (
                ("5-hour: 0%", snapshot.five_hour), ("Weekly: 37%", snapshot.weekly),
            )):
                reset = datetime.fromtimestamp(window.resets_at, timezone.utc).strftime("%d %b %H:%M UTC")
                self.assertIn(title, label.cget("text"))
                self.assertIn(reset, label.cget("text"))
                self.assertTrue(label.winfo_viewable())
                self.assertLessEqual(label.winfo_rootx() + label.winfo_width(),
                                     self.root.winfo_rootx() + self.root.winfo_width())
                self.assertGreaterEqual(label.winfo_height(), label.winfo_reqheight())
            usage.quota.set("5-hour: Unknown\nWeekly: Unknown\nSource: signed-in Codex account · unavailable")
            self.assertEqual([label.cget("text") for label in usage.allowance_windows],
                             ["5-hour: Unknown", "Weekly: Unknown"])
            read.assert_called()

    def test_command_centre_submission(self):
        self.open_window(self.fail)
        self.assertEqual(self.window.current_page, self.window.command)
        def worker(root, prompt, output, timeout, *, sandbox, model):
            self.assertEqual(sandbox, "workspace-write")
            self.target.write_text("# Example\nReady for review\n", encoding="utf-8")
            output.write_text('{"findings":"README updated","affected_files":["README.md"],'
                              '"remaining_work":[],"proposed_checks":[]}', encoding="utf-8")
            return ProcessResult(0)
        self.window.objective_runner = worker
        self.window.project.set(str(self.repo))
        self.window.objective_input.insert("1.0", "Append Ready for review to README.md")
        self.window.objective_button.invoke()
        self.pump_until(lambda: not self.window.active)
        self.assertIn("project documentation updated", self.window.workflow.get().lower())

    def test_review_feedback_controls_continue_same_task_and_reopen(self):
        from test_feedback import seed_review
        seed_review(self.app, self.repo)
        self.open_window(self.fail)
        self.window.show_page(self.window.history_page)
        self.window.feedback_button.invoke()
        self.root.update()
        self.assertEqual(self.window.result_tabs.select(), str(self.window.feedback_tab))
        self.assertIn("attempt 1", self.window.feedback_info.get())
        self.window.continue_button.invoke()
        self.assertIn("Enter your feedback", self.window.status.get())
        self.assertFalse(self.window.active)
        feedback = 'Change "Example" to "Ready" in README.md.'
        self.window.feedback_input.insert("1.0", feedback)
        screenshot = self.app / "feedback.png"
        screenshot.touch()
        with patch("astral.ui.filedialog.askopenfilenames", return_value=(str(screenshot),)):
            self.window.attach_feedback_button.invoke()
        self.assertIn("1 image", self.window.feedback_image_status["text"])
        self.assertEqual(self.window.images, ())
        self.window.show_page(self.window.command)
        self.window.show_page(self.window.history_page)
        self.assertEqual(self.window.feedback_input.get("1.0", "end-1c"), feedback)
        self.window.feedback_button.invoke()
        for size in ("1220x850", "900x730"):
            self.root.deiconify()
            self.root.geometry(size)
            self.root.update()
            self.assertTrue(self.window.continue_button.winfo_ismapped())
            self.assertGreater(self.window.feedback_input.winfo_height(), 35)
        calls = []
        def worker(root, prompt, output, timeout, **kwargs):
            calls.append(prompt.split()[0])
            self.assertIn(feedback, prompt)
            if calls[-1] == "Inspect":
                self.assertEqual(kwargs["images"], (screenshot.resolve(),))
            if calls[-1] == "Edit":
                self.target.write_text("# Ready\n")
            output.write_text(json.dumps(dict(findings="Title updated", affected_files=["README.md"], remaining_work=[], proposed_checks=[])))
            return ProcessResult(0)
        self.window.objective_runner = worker
        self.window.pending_objective = "review"
        self.window.continue_button.invoke()
        self.assertTrue(self.window.active)
        self.assertEqual(str(self.window.continue_button["state"]), "disabled")
        self.window.submit_feedback()
        self.pump_until(lambda: not self.window.active)
        self.assertEqual(calls, ["Inspect", "Edit"])
        self.assertIsNone(self.window.pending_objective)
        self.assertEqual(self.window.tasks.selection(), ("review",))
        self.assertEqual(len(get_task(self.app, "review").attempts), 3)
        self.assertEqual(self.window.feedback_image_status["text"], "")
        self.destroy()
        self.open_window(self.fail)
        self.window.open_saved_attempt("review", 2)
        self.assertIn("Your feedback: " + feedback, self.window.summary.get("1.0", "end"))
        self.assertIn("Improve the README", self.window.summary.get("1.0", "end"))

    def test_mixed_route_is_visible_and_savi_work_is_pending(self):
        self.open_window(self.fail)
        def worker(root, prompt, output, timeout, **kwargs):
            self.assertIn('scope is ONLY Astral', prompt)
            output.write_text(json.dumps(dict(findings='Existing project inspected.', affected_files=['README.md'],
                remaining_work=[], proposed_checks=[], preparation_ready=True,
                post_build_checks=['Check integration after Savi builds the level.'])))
            return ProcessResult(0)
        self.window.objective_runner = worker
        self.window.project.set(str(self.repo))
        self.window.objective_input.insert('1.0', 'Inspect the project then Savi build a forest level')
        self.window.objective_button.invoke()
        self.pump_until(lambda: not self.window.active)
        task = self.window.history.task['task_id']
        self.window.open_saved_attempt(task, 2)
        self.assertEqual(self.window.history.attempts[-1]['outcome'], 'handoff_recommended')
        self.assertIn('Mixed', self.window.latest_result.get())
        self.assertIn('Not verified', self.window.latest_result.get())
        self.assertIn('Work route: Mixed', self.window.summary.get('1.0', 'end'))
        usage = self.open_usage()
        usage.table.selection_set(f'{task}:2')
        usage.selection_changed()
        self.assertIn('Work route: Mixed', usage.detail.get())

    def test_status_is_inline_without_repeating_handoff_notification(self):
        from astral.objectives import objective
        task = objective(self.app, self.repo, "Use Savi to build a garden", self.fail)
        self.open_window(self.fail)
        self.window.open_saved_attempt(task, 1)
        self.window.objective_runner = self.window.savi_writer = self.fail
        with patch.object(self.root, "bell") as bell:
            self.window.notify_finished(task)
            self.window.notify_finished(task)
            self.assertEqual(bell.call_count, 1)
            self.window.feedback_input.insert("1.0", "What next?")
            self.window.continue_button.invoke()
            self.pump_until(lambda: not self.window.active)
            self.assertIn("Share the brief", self.window.status.get())
            self.assertEqual(len(get_task(self.app, task).attempts), 1)
            self.assertEqual(bell.call_count, 1)

    def test_savi_actions_and_background_probe_leave_tk_responsive(self):
        from astral.savi import record_handoff
        task = record_handoff(self.app, self.repo, "Build the garden", "Local fixture", None, lambda _: None)
        self.open_window(self.fail)
        self.window.open_saved_attempt(task, 1)
        self.window.objective_runner = self.window.savi_writer = self.fail
        self.window.handoff_menu.invoke(0)
        self.pump_until(lambda: not self.window.active)
        self.assertIsNotNone(get_task(self.app, task).plan.current.handoff.started)
        self.window.feedback_input.insert("1.0", "The garden is halfway done.")
        self.window.handoff_menu.invoke(3)
        self.pump_until(lambda: not self.window.active)
        self.assertEqual(get_task(self.app, task).plan.current.handoff.notes, ["The garden is halfway done."])
        started, release = Event(), Event()

        def probe(app):
            started.set()
            release.wait(4)

        with patch("astral.ui.probe_due", side_effect=probe) as check:
            self.window.next_probe = 0
            self.pump_until(started.is_set)
            try:
                self.window.nav_buttons[self.window.spawn_page].invoke()
                self.assertIs(self.window.current_page, self.window.spawn_page)
                self.assertFalse(self.window.active)
                self.assertTrue(self.window.probing)
                check.assert_called_once()
            finally:
                release.set()
            self.pump_until(lambda: not self.window.probing)

    @unittest.skipUnless(os.name == "nt", "Windows preview decoder")
    def test_slow_preview_allows_navigation_and_reuses_cached_thumbnail(self):
        self.open_window(self.fail)
        page = self.window.spawn_page
        paths = [self.app / "slow.png", self.app / "next.png"]
        for path, color in zip(paths, ("#ee2222", "#2244ee")):
            image = tk.PhotoImage(master=self.root, width=20, height=20)
            image.put(color, to=(0, 0, 20, 20))
            image.write(str(path), format="png")
        with closing(connect(self.app, create=True)) as db, db:
            db.execute("INSERT INTO tasks(task_id,workspace,prompt) VALUES ('art',?,'Build a scene')", (str(self.app),))
            db.execute("""INSERT INTO attempts(task_id,number,started_at,outcome,objective_stage,
                          final_answer,savi_world,savi_references)
                          VALUES ('art',1,'2026-01-01','handoff_recommended','Savi handoff',
                                  'Build a scene','@example/art',?)""", (json.dumps(list(map(str, paths))),))

        release = Event()
        started = Event()

        def decode(path, *_):
            if path == paths[0]:
                started.set()
                release.wait(5)
            return base64.b64encode(path.read_bytes())

        with patch("astral.spawn_panel.windows_image", side_effect=decode) as resize:
            try:
                self.window.show_page(page)
                self.assertTrue(started.wait(1))
                self.assertIsNone(page.preview_photo)
                self.window.show_page(self.window.command)
                self.window.show_page(page)
                page.references.selection_set("1")
                page.show_preview()
            finally:
                release.set()
            self.pump_until(lambda: page.preview_photo is not None)
            self.assertEqual(page.preview_photo.get(0, 0), (34, 68, 238))
            self.window.show_page(self.window.command)
            self.window.show_page(page)
            self.assertEqual(page.preview_photo.get(0, 0), (34, 68, 238))
            self.assertEqual(resize.call_count, 2)

    def test_reference_pixels_selection_and_history_links(self):
        self.open_window(self.fail)
        paths = [self.app / "red.png", self.app / "blue.png"]
        for path, color in zip(paths, ("#ee2222", "#2244ee")):
            image = tk.PhotoImage(master=self.root, width=600, height=400)
            image.put(color, to=(0, 0, 600, 400))
            image.write(str(path), format="png")
        with closing(connect(self.app, create=True)) as db, db:
            db.execute("INSERT INTO tasks(task_id,workspace,prompt) VALUES ('art',?,'Build a scene')", (str(self.app),))
            for number, references in ((1, [str(paths[0])]), (2, list(map(str, paths)))):
                db.execute("""
                    INSERT INTO attempts(task_id,number,started_at,outcome,objective_stage,final_answer,
                                         savi_world,savi_references)
                    VALUES ('art',?,'2026-01-01','handoff_recommended','Savi handoff',
                            'Target world: @example/art\nBuild it','@example/art',?)
                """, (number, json.dumps(references)))
            db.execute("UPDATE attempts SET savi_attachments=?, final_answer=? WHERE task_id='art' AND number=2", (
                json.dumps([{"path": str(paths[0]), "prompt_numbers": [1], "purpose": "Use the red palette."},
                            {"path": str(paths[1]), "prompt_numbers": [2], "purpose": "Use the blue palette."}]),
                "Target world: @example/art\nBuild it.\n\n--- Next Savi prompt ---\n\nUse the blue palette.",
            ))
        page = self.window.spawn_page
        self.window.show_page(page)
        self.pump_until(lambda: page.preview_photo is not None)
        self.assertEqual(page.preview_photo.get(20, 20), (238, 34, 34))
        page.references.selection_set("1")
        page.show_preview()
        self.pump_until(lambda: page.preview_photo is not None)
        self.assertEqual(page.preview_photo.get(20, 20), (34, 68, 238))
        self.assertEqual(page.references.set("1", "prompts"), "Prompt 2")
        page.references.selection_set("0")
        page.show_preview()
        page.prompt_picker.current(1)
        page.prompt_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertEqual(page.references.selection(), ("1",))
        page.refresh()
        self.assertEqual(page.references.selection(), ("1",))
        self.assertEqual(page.preview_photo.get(20, 20), (34, 68, 238))
        enlarged = page.open_preview()
        self.assertEqual(enlarged.image_path, paths[1])
        self.pump_until(lambda: enlarged.winfo_children()[0].image is not None)
        self.assertEqual(enlarged.winfo_children()[0].image.get(20, 20), (34, 68, 238))
        enlarged.destroy()
        with patch("astral.ui.copy_image", return_value=True) as copy:
            page.copy_image.invoke()
            self.pump_until(lambda: not self.window.image_copy_active)
            copy.assert_called_once_with(paths[1])
        self.window.open_saved_attempt("art", 1)
        text = self.window.history_images.get("1.0", "end")
        self.assertIn(str(paths[0]), text)
        self.assertNotIn(str(paths[1]), text)
        self.assertTrue(self.root.tk.call(self.window.history_images._w, "tag", "bind", "reference_0", "<Button-1>"))
        enlarged = self.window.open_history_image(paths[0])
        self.pump_until(lambda: enlarged.winfo_children()[0].image is not None)
        self.assertEqual(enlarged.winfo_children()[0].image.get(20, 20), (238, 34, 34))
        enlarged.destroy()
        self.window.open_saved_attempt("art", 2)
        self.assertIn(str(paths[1]), self.window.history_images.get("1.0", "end"))
        self.assertIn("Prompt 2", self.window.history_images.get("1.0", "end"))
        self.destroy()
        paths[1].unlink()
        self.open_window(self.fail)
        self.window.open_saved_attempt("art", 2)
        self.assertIn("blue.png · Missing", self.window.history_images.get("1.0", "end"))

    @unittest.skipUnless(os.name == "nt", "Windows preview decoder")
    def test_enlarged_preview_loads_without_blocking_and_shares_cache(self):
        self.open_window(self.fail)
        path = self.app / "reference.png"
        fixture = tk.PhotoImage(master=self.root, width=30, height=30)
        fixture.put("#2244ee", to=(0, 0, 30, 30))
        fixture.write(str(path), format="png")
        started, release = Event(), Event()

        def decode(source, *_):
            started.set()
            release.wait(5)
            return base64.b64encode(source.read_bytes())

        with patch("astral.image_clipboard.windows_image", side_effect=decode) as resize:
            try:
                window = self.window.open_history_image(path)
                self.assertTrue(started.wait(1))
                label = window.winfo_children()[0]
                self.assertIsNone(label.image)
                self.assertEqual(label.cget("text"), "Loading preview…")
                self.window.show_page(self.window.spawn_page)
                tick = Event()
                self.root.after(0, tick.set)
                self.pump_until(tick.is_set)
            finally:
                release.set()
            self.pump_until(lambda: label.image is not None)
            self.assertEqual(label.image.get(0, 0), (34, 68, 238))
            window.destroy()
            self.window.spawn_page.preview_path = path
            reopened = self.window.spawn_page.open_preview()
            self.assertEqual(reopened.winfo_children()[0].image.get(0, 0), (34, 68, 238))
            self.assertEqual(resize.call_count, 1)
            reopened.destroy()

        with patch("astral.image_clipboard.windows_image", side_effect=OSError):
            fixture.put("#ee2222", to=(0, 0, 30, 30))
            fixture.write(str(path), format="png")
            window = self.window.open_history_image(path)
            label = window.winfo_children()[0]
            self.pump_until(lambda: label.cget("text") == "Preview unavailable")
            self.assertIsNone(label.image)
            window.destroy()

    def test_overview_reference_file_reaches_worker_and_saved_history(self):
        from astral.tasks import get_task

        export = self.app / "other-chat.md"
        export.write_text("# Plan\nAppend Ready for review after the title.", encoding="utf-8")
        self.open_window(self.fail)
        with patch("astral.ui.filedialog.askopenfilenames", return_value=(str(export),)):
            self.window.reference_button.invoke()
        self.assertIn("other-chat.md", self.window.image_status.get())
        self.open_usage()
        self.window.show_page(self.window.command)
        export.unlink()

        def worker(root, prompt, output, timeout, **kwargs):
            self.assertIn("Append Ready for review after the title.", prompt)
            self.assertIn("quoted source material", prompt)
            self.assertIn("other-chat.md", prompt)
            self.target.write_text("# Example\nReady for review\n", encoding="utf-8")
            output.write_text('{"findings":"README updated","affected_files":["README.md"],'
                              '"remaining_work":[],"proposed_checks":[]}', encoding="utf-8")
            return ProcessResult(0)

        self.window.objective_runner = worker
        self.window.project.set(str(self.repo))
        self.window.objective_input.insert("1.0", "Append Ready for review to README.md")
        self.window.objective_button.invoke()
        self.pump_until(lambda: not self.window.active)
        task_id, = self.window.tasks.get_children()
        self.assertEqual(get_task(self.app, task_id).attempts[0]["outcome"], "success")
        self.assertIn("other-chat.md", get_task(self.app, task_id).attempts[0]["reference_context"])
        self.assertEqual(self.window.references, ())

    def test_spawn_paste_bypasses_normal_objective(self):
        self.open_window(self.fail)
        self.window.objective_runner = self.fail
        invite = "sbk_fake_ui_invite"
        pasted = f"You're joining Example on Spawn at @example/test. spawn login --invite {invite}."
        with (
            patch.object(self.root, "clipboard_get", return_value=pasted),
            patch("astral.ui.enroll", return_value="Codex · @@test · @example/test · verified · permission: editor") as enroll,
        ):
            self.assertEqual(self.window.paste_objective(None), "break")
            self.assertNotIn(invite, self.window.objective_input.get("1.0", "end"))
            self.window.objective_button.invoke()
            self.pump_until(lambda: not self.window.active)
        self.assertEqual(enroll.call_args.args[0].invite, invite)
        self.assertNotIn(invite, self.window.workflow.get())
        self.assertEqual(list_tasks(self.app), [])

    def test_spawn_panel_restores_worlds_handoff_and_references(self):
        from astral.savi import lock_in_balance, record_handoff, save_lock_in_balance
        from astral.savi_image import write_flower_reference
        from astral.spawn import Identity, Join, enroll

        directory = self.app / "spawn"
        world, other = "@creator/park", "@other/arena"
        images = tuple(self.app / name for name in ("layout.png", "lighting.png"))
        for path in images:
            write_flower_reference(path)
        identity = Identity("@@builder", {world: "editor"})
        client = Mock()
        client.identity.side_effect = [identity, None, Identity("@@builder", {world: "editor", other: "viewer"}),
                                       Identity("@@builder", {world: "editor", other: "viewer"}), None]
        with patch("astral.spawn.private_directory", side_effect=lambda path: path.mkdir(parents=True, exist_ok=True)):
            enroll(Join("sbk_test_second_world", other), client=client, providers=("Codex",), directory=directory)
            enroll(Join("sbk_test_first_world", world), client=client, providers=("Codex",), directory=directory)
        save_lock_in_balance(self.app, "creator", 0)
        save_lock_in_balance(self.app, "other", 3)
        request = "Overhaul terrain, multiplayer and progression"
        def writer(root, prompt, output, timeout, **kwargs):
            output.write_text(json.dumps({"prompts": [
                {"text": "Build the terrain.", "phase": {"provides": ["terrain"]}},
                {"text": "Use the terrain to lay out cooperative checkpoints.", "phase": {"requires": ["terrain"]}},
            ], "stage_reason": "Establish traversal before placing cooperative checkpoints.", "input_images": [
                {"image_index": 1, "prompt_numbers": [1], "purpose": "First layout"},
                {"image_index": 2, "prompt_numbers": [2], "purpose": "Second lighting"},
            ]}))
            return ProcessResult(0)

        task_id = record_handoff(self.app, None, request, "Test handoff", world, lambda _: None,
                                 images=images, writer=writer)
        record_handoff(self.app, None, "Refine the arena", "Older workflow", other, lambda _: None)
        with closing(connect(self.app)) as db, db:
            db.execute("UPDATE attempts SET savi_world=NULL, savi_references=NULL, final_answer=? WHERE task_id<>?",
                       (f"Target world: {other}\n\nRefine the arena.", task_id))
        with patch("astral.spawn.spawn_directory", return_value=directory), patch(
            "astral.spawn.OfficialClient.identity", side_effect=AssertionError("Offline screen made a live check"),
        ):
            self.open_window(self.fail)
            self.window.nav_buttons[self.window.spawn_page].invoke()
            self.destroy()
            self.open_window(self.fail)
            page = self.window.spawn_page
            self.window.nav_buttons[page].invoke()
            self.assertEqual(set(page.world_picker["values"]), {world, other})
            self.assertEqual(page.handoff["prompt"], "Refine the arena")
            self.assertEqual(page.references.set("empty", "file"), "No saved paths")
            page.world.set(world)
            page.show_world()
            self.assertIn("Previously verified", page.link_status.get())
            labels = [widget.cget("text") for widget in page.connection_list.winfo_children()]
            self.assertIn("Codex · @@builder", labels)
            self.assertIn("Permission: editor", labels[1])
            self.assertRegex(labels[1], r"Last verified: \d{4}-\d{2}-\d{2}")
            self.assertIn("@creator · 0 last reported", page.balance.get())
            self.assertIn("Source: Creator report", page.balance.get())
            self.assertIn(lock_in_balance(self.app, "creator").checked_at[:19].replace("T", " "), page.balance.get())
            self.assertIn(request, page.objective.get("1.0", "end"))
            self.assertEqual(page.brief_status.get(), "Draft ready to copy · Delivery unconfirmed")
            self.assertEqual(len(page.prompts), 2)
            self.assertFalse(page.prompts[0].startswith("/lock-in"))
            page.prompt_picker.current(1)
            page.show_prompt(object())
            self.assertEqual(page.references.selection(), ("1",))
            self.assertEqual(page.references.set("1", "prompts"), "Prompt 2")
            self.pump_until(lambda: page.purpose.cget("text") == "Second lighting")
            images[0].unlink()
            page.show_references()
            self.assertEqual(page.references.set("0", "status"), "Missing")
            self.assertEqual(page.references.set("1", "status"), "Available")
            with patch.object(self.root, "clipboard_clear"), patch.object(self.root, "clipboard_append") as copy:
                page.copy_prompt.invoke()
                page.copy_prompt.invoke()
                copied = [call.args[0] for call in copy.call_args_list]
                self.assertEqual(copied, [page.prompt_text(1)] * 2)
                self.assertTrue(copied[0].startswith(page.prompts[1] + "\n\n"))
                self.assertIn("Prompt 2 of 2", copied[0])
                self.assertIn(f"ASTRAL RETURN {page.phase.handoff.return_id}", copied[0])
                self.assertNotIn("ASTRAL RETURN ", page.prompts[1])
                self.assertEqual(page.brief_status.get(), "Draft ready to copy · Delivery unconfirmed")
                page.references.selection_set("0")
                page.show_preview()
                page.references.selection_set("1")
                page.show_preview()
                self.pump_until(lambda: page.preview_photo is not None)
                self.assertIsNotNone(page.preview_photo)
                larger = page.open_preview()
                self.pump_until(lambda: larger.winfo_children()[0].image is not None)
                self.assertGreater(larger.winfo_children()[0].image.width(), page.preview_photo.width())
                larger.destroy()
                with patch("astral.ui.copy_image", return_value=True) as native_copy:
                    page.copy_image.invoke()
                    self.pump_until(lambda: not self.window.image_copy_active)
                native_copy.assert_called_once_with(images[1])
                self.assertEqual(copy.call_count, 2)
            self.assertEqual(page.references.set("0", "status"), "Missing")
            self.assertEqual(page.references.set("1", "file"), images[1].name)
            self.root.deiconify()
            for size in ("1220x850", "900x730"):
                self.root.geometry(size)
                self.root.update()
                for widget in (page.world_picker, page.prompt_picker, page.prompt, page.references, page.copy_image):
                    self.assertTrue(widget.winfo_viewable())
                    self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(),
                                         self.root.winfo_rooty() + self.root.winfo_height())
            page.open_task.invoke()
            self.assertEqual(self.window.tasks.selection(), (task_id,))
            self.assertEqual(self.window.attempts.selection(), ("1",))
            self.assertIn("Ready to copy", self.window.latest_result.get())
            for size in ("1220x850", "900x730"):
                self.root.geometry(size)
                self.root.update()
                for widget in (self.window.tasks, self.window.attempts, self.window.result_tabs):
                    self.assertTrue(widget.winfo_viewable())
                    self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(),
                                         self.root.winfo_rooty() + self.root.winfo_height())

    def test_spawn_panel_empty_store(self):
        with patch("astral.spawn.spawn_directory", return_value=self.app / "missing"):
            self.open_window(self.fail)
            page = self.window.spawn_page
            self.window.nav_buttons[page].invoke()
        self.assertEqual(page.world.get(), "")
        self.assertIn("No prepared brief", page.brief_status.get())
        self.assertIn("Remaining: Unknown", page.balance.get())
        self.assertTrue(page.open_task.instate(["disabled"]))

    def test_failed_savi_draft_is_not_offered_as_ready_to_copy(self):
        from astral.savi import record_handoff
        def broken_writer(*args, **kwargs):
            raise OSError("cannot launch")
        task = record_handoff(self.app, None, "Prepare a Savi brief", "Test", "@example/mutant",
                              lambda _: None, writer=broken_writer)
        self.open_window(self.fail)
        page = self.window.spawn_page
        self.window.show_page(page)
        self.assertEqual(page.handoff["task_id"], task)
        self.assertIn("generation failed", page.brief_status.get())
        self.assertTrue(page.copy_prompt.instate(["disabled"]))
        self.assertEqual(page.prompts, ())

    def test_visible_reattempt_reuses_savi_request_context_and_task_id(self):
        from astral.models import ModelSelection
        from astral.references import Reference
        from astral.savi import record_handoff, save_lock_in_balance

        request = "Give Savi the next Mutant milestone"
        save_lock_in_balance(self.app, "example", 0)
        task = record_handoff(self.app, None, request, "Test", "@example/mutant", lambda _: None,
                              references=(Reference("plan.md", "Mutations are selected at a terminal."),),
                              selection=ModelSelection("gpt-original", "Explicit model choice."))
        ready, release = Event(), Event()
        calls = []
        def writer(root, prompt, output, timeout, **kwargs):
            calls.append(kwargs["model"])
            self.assertIn(request, prompt)
            self.assertIn("Mutations are selected at a terminal", prompt)
            self.assertIn("@example/mutant", prompt)
            ready.set()
            self.assertTrue(release.wait(6))
            output.write_text(json.dumps({"prompts": ["Savi, add one terminal and test selecting a mutation."],
                                          "image_prompts": [], "lock_in": {"recommended": True}}))
            return ProcessResult(0)
        self.open_window(self.fail)
        self.window.savi_writer = writer
        self.window.show_page(self.window.history_page)
        self.assertEqual(self.window.retry_button.cget("text"), "Re-attempt task")
        self.assertTrue(self.window.retry_button.instate(["!disabled"]))
        self.window.select_spawn_world("@other/world")
        self.window.retry_button.invoke()
        try:
            self.pump_until(lambda: ready.is_set())
            self.assertTrue(self.window.retry_button.instate(["disabled"]))
            self.window.submit_retry()
            self.assertEqual(calls, ["gpt-original"])
        finally:
            release.set()
        self.pump_until(lambda: not self.window.active)
        saved = get_task(self.app, task)
        self.assertEqual(self.window.tasks.get_children(), (task,))
        self.assertEqual(len(saved.attempts), 2)
        self.assertEqual(saved.task["prompt"], request)
        self.assertEqual(saved.attempts[1]["reference_context"], saved.attempts[0]["reference_context"])
        self.assertEqual(saved.attempts[1]["savi_world"], "@example/mutant")
        self.assertFalse(saved.attempts[1]["final_answer"].startswith("/lock-in"))
        self.window.retry_override.set("gpt-override")
        self.window.retry_button.invoke()
        self.pump_until(lambda: not self.window.active)
        self.assertEqual(calls, ["gpt-original", "gpt-override"])
        self.assertEqual(len(get_task(self.app, task).attempts), 3)

    def test_retry_recovers_misrouted_savi_prompt_under_same_task(self):
        workspace = self.app / ".astral" / "worlds" / "example" / "mutant"
        request = "The report mentions design.md. I need the next set of prompts for Savi, no lockins remaining."
        with closing(connect(self.app, create=True)) as db, db:
            db.execute("INSERT INTO tasks(task_id,workspace,prompt) VALUES ('misrouted',?,?)", (str(workspace), request))
            db.execute("""
                INSERT INTO attempts(task_id,number,started_at,outcome,objective_stage,savi_world,
                                     reference_context,diagnostic)
                VALUES ('misrouted',1,'2026-01-01','blocked','Inspect','@example/mutant',
                        'Design update: keep the latest-trait rule.',
                        'Codex reported that the approval request failed or was denied.')
            """)
        def writer(root, prompt, output, timeout, **kwargs):
            self.assertIn("keep the latest-trait rule", prompt)
            output.write_text(json.dumps({"prompts": ["Savi, test the next room in dev."], "image_prompts": []}))
            return ProcessResult(0)
        self.open_window(self.fail)
        self.window.savi_writer = writer
        self.window.objective_runner = self.fail
        self.window.retry_button.invoke()
        self.pump_until(lambda: not self.window.active)
        history = get_task(self.app, "misrouted")
        self.assertEqual([attempt["outcome"] for attempt in history.attempts], ["blocked", "handoff_recommended"])
        self.assertEqual(history.attempts[1]["objective_stage"], "Savi handoff")
        self.assertFalse(history.attempts[1]["final_answer"].startswith("/lock-in"))

    def test_spawn_dropdown_selects_execution_world_and_restores_it(self):
        worlds = {"@example/first", "@example/second"}
        links = [(world, "Codex", "@@builder", "editor", None) for world in sorted(worlds)]
        with patch("astral.ui.saved_worlds", return_value=worlds), patch(
            "astral.spawn_panel.saved_links", return_value=links,
        ), patch("astral.objectives.open_world", return_value=(self.repo, "@example/second")) as checkout:
            self.open_window(self.fail)
            page = self.window.spawn_page
            self.window.project.set(str(self.app))
            self.window.show_page(page)
            page.world.set("@example/second")
            page.world_picker.event_generate("<<ComboboxSelected>>")
            self.root.update()
            self.assertEqual(self.window.spawn_context, "@example/second")
            self.assertEqual(self.window.project.get(), "")
            self.assertIn("@example/second", self.window.spawn_status.get())
            self.window.show_page(self.window.command)

            def worker(root, prompt, output, timeout, **kwargs):
                self.assertEqual(root, self.repo)
                self.target.write_text("# Example\nReady for review\n", encoding="utf-8")
                output.write_text('{"findings":"Updated","affected_files":["README.md"],'
                                  '"remaining_work":[],"proposed_checks":[]}', encoding="utf-8")
                return ProcessResult(0)

            self.window.objective_runner = worker
            self.window.objective_input.insert("1.0", "Append Ready for review to README.md")
            self.window.objective_button.invoke()
            self.pump_until(lambda: not self.window.active)
            checkout.assert_called_once_with(self.app, "@example/second")
            self.assertIn("Updated.", self.window.workflow.get())
            self.destroy()
            self.open_window(self.fail)
            self.assertEqual(self.window.spawn_context, "@example/second")
            self.window.show_page(self.window.spawn_page)
            self.assertEqual(self.window.spawn_page.world.get(), "@example/second")

    def test_settings_save_discard_sync_failure_and_reopen(self):
        from astral.models import load_models, new_edit_model, retry_model
        from astral.providers import load_supervisor

        self.open_window(self.fail)
        settings = self.window.settings_page
        self.window.show_page(settings)
        settings.provider.set("claude")
        settings.supervisor_model.set("sonnet")
        settings.everyday.set("daily")
        settings.stronger.set("strong")
        settings.save_button.invoke()
        self.root.update()
        self.assertEqual(self.window.usage_tab.header_model.get(), "Claude Code · sonnet")
        self.assertEqual(self.window.usage_tab.supervisor_model.get(), "sonnet")
        self.assertEqual(load_models(self.app), ("daily", "strong"))
        self.assertIn("Simple Overview edit\nCodex · daily", settings.effective.get())
        self.assertIn("Difficult Overview inspection\nClaude Code · sonnet", settings.effective.get())
        self.assertIn("CLI run --complex\nstrong", settings.effective.get())
        self.assertIn("Reuses prior-model", settings.effective.get())
        self.root.deiconify()
        for size in ("1220x850", "900x730"):
            self.root.geometry(size)
            self.root.update()
            for widget in (settings.everyday_picker, settings.stronger_picker, settings.save_button):
                self.assertTrue(widget.winfo_viewable())
                self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(),
                                     self.root.winfo_rooty() + self.root.winfo_height())
        self.assertEqual(new_edit_model(self.app, None, complex_edit=False).model_id, "daily")
        self.assertEqual(new_edit_model(self.app, None, complex_edit=True).model_id, "strong")
        self.assertEqual(retry_model(None, "prior-model", 1).model_id, "prior-model")
        settings.supervisor_model.set("other")
        settings.everyday.set("bad model")
        settings.save()
        self.assertIn("Could not save", settings.message.get())
        self.assertEqual(load_supervisor(self.app).model, "sonnet")
        self.assertEqual(load_models(self.app), ("daily", "strong"))
        settings.discard()
        self.assertEqual(settings.everyday.get(), "daily")
        settings.everyday.set("new-daily")
        with patch("astral.settings.save_preferences", side_effect=OSError("read only")):
            settings.save()
        self.assertIn("read only", settings.message.get())
        self.assertIn("daily", settings.effective.get())
        self.assertEqual(load_models(self.app), ("daily", "strong"))
        panel = self.window.usage_tab
        panel.header_model.set("Astra (Default)")
        panel.header_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.window.show_page(self.window.command)
        self.window.show_page(settings)
        self.assertEqual(settings.provider.get(), "codex")
        self.assertEqual(settings.supervisor_model.get(), "")
        settings.everyday.set("")
        settings.stronger.set("")
        settings.save()
        self.assertIsNone(new_edit_model(self.app, None, complex_edit=False).model_id)
        self.assertIn("Codex CLI default", settings.effective.get())
        self.destroy()
        self.open_window(self.fail)
        self.assertEqual(load_models(self.app), (None, None))
        self.assertEqual(self.window.settings_page.everyday.get(), "")
        self.assertEqual(self.window.usage_tab.header_model.get(), "Astra (Default)")

    def test_adaptive_settings_preview_dashboard_and_rollback(self):
        from astral.codex_catalog import CatalogModel
        from astral.preferences import load_behavior
        from astral.resource_management import QUOTA_SCENARIOS

        self.open_window(self.fail)
        settings = self.window.settings_page
        self.window.show_page(settings)
        self.assertEqual(settings.profile.get(), "Balanced")
        settings.switches["adaptive_execution"].set(True)
        settings.profile.set("Custom")
        settings.five_hour.set("60")
        settings.save()
        self.assertIn("0 to 50", settings.message.get())
        self.assertFalse(load_behavior(self.app).adaptive_execution)
        settings.five_hour.set("7")
        settings.weekly.set("12")
        settings.recoveries.set("0")
        settings.model_selection.set("Choose automatically")
        settings.escalation.set(False)
        settings.save()
        self.assertEqual(load_behavior(self.app).adaptive_options.weekly_reserve, 12)
        self.destroy()
        self.open_window(self.fail)
        settings = self.window.settings_page
        self.window.show_page(settings)
        self.assertEqual((settings.profile.get(), settings.five_hour.get()), ("Custom", "7"))
        settings.preview_quota.set(QUOTA_SCENARIOS[1])
        settings.simulation.master.master.select(settings.simulation.master)
        self.root.deiconify()
        with patch("astral.settings_panel.cached_catalog", return_value=(CatalogModel("daily", ("low", "high")),)):
            settings.simulate()
            self.pump_until(lambda: "Adaptive proposal" in settings.simulation.body.get("1.0", "end"))
        for size in ("1220x850", "900x730"):
            self.root.geometry(size)
            self.root.update()
            self.assertTrue(settings.simulation.body.winfo_viewable())
            self.assertGreater(settings.simulation.body.winfo_height(), 50)
        with patch("astral.usage.current_quota", return_value=None):
            usage = self.open_usage()
            usage.adaptive_summary.master.select(usage.adaptive_summary)
            self.pump_until(lambda: "Active profile · Custom" in usage.adaptive_summary.body.get("1.0", "end"))
        settings.switches["adaptive_execution"].set(False)
        settings.save()
        self.assertFalse(load_behavior(self.app).adaptive_execution)
        self.assertEqual(load_behavior(self.app).adaptive_options.five_hour_reserve, 7)

    def test_automation_form_rejects_invalid_interval_and_preserves_unsaved_edits(self):
        from astral.preferences import Behavior, load_behavior
        from astral.providers import load_supervisor

        self.open_window(self.fail)
        settings = self.window.settings_page
        self.window.show_page(settings)
        settings.switches["automatic_workers"].set(False)
        settings.switches["monitor_savi"].set(False)
        settings.effort.set("High")
        settings.supervisor_model.set("custom")
        settings.monitor_seconds.set("29")
        settings.save_button.invoke()
        self.assertIn("Could not save", settings.message.get())
        self.assertEqual(load_behavior(self.app), Behavior())
        self.assertIsNone(load_supervisor(self.app).model)
        self.assertEqual(settings.monitor_seconds.get(), "29")
        self.assertTrue(settings.tie_toggle.instate(["disabled"]))
        settings.monitor_seconds.set("45")
        settings.save_button.invoke()
        self.assertEqual(load_supervisor(self.app).model, "custom")
        self.destroy()
        self.open_window(self.fail)
        settings = self.window.settings_page
        self.assertFalse(settings.switches["monitor_savi"].get())
        self.assertEqual(settings.monitor_seconds.get(), "45")
        self.assertEqual(settings.effort.get(), "High")
        settings.monitor_seconds.set("120")
        settings.discard()
        self.assertEqual(settings.monitor_seconds.get(), "45")

    def test_worker_dropdowns_use_discovery_save_clear_and_reopen(self):
        from astral.models import load_models
        self.open_window(self.fail)
        settings = self.window.settings_page
        self.window.show_page(settings)
        catalog = ("gpt-6-luna", "gpt-6.2-sol", "gpt-6.2-astra")
        with patch("astral.settings_panel.cached_models", return_value=catalog):
            settings.refresh_choices()
            self.assertEqual(tuple(settings.everyday_picker["values"]), ("", *catalog))
            self.assertEqual(tuple(settings.stronger_picker["values"]), ("", *catalog))
            settings.everyday_picker.current(1)
            settings.stronger_picker.current(3)
            settings.save_button.invoke()
            self.assertEqual(load_models(self.app), (catalog[0], catalog[2]))
            settings.everyday.set("unsaved-draft")
            settings.refresh_choices()
            self.assertEqual(settings.everyday.get(), "unsaved-draft")
            settings.discard()
        self.destroy()
        self.open_window(self.fail)
        settings = self.window.settings_page
        self.assertEqual(settings.everyday.get(), catalog[0])
        self.assertEqual(settings.stronger.get(), catalog[2])
        settings.everyday_picker.current(0)
        settings.stronger_picker.current(0)
        settings.save()
        self.assertEqual(load_models(self.app), (None, None))

    def test_command_centre_can_copy_the_saved_savi_brief(self):
        self.open_window(self.fail)
        self.window.objective_runner = self.fail
        self.window.objective_input.insert("1.0", "Design a cooperative quest for @example/park")
        self.window.objective_button.invoke()
        self.pump_until(lambda: not self.window.active)
        self.assertIn("Savi brief is ready to copy", self.window.workflow.get())
        with patch.object(self.root, "clipboard_clear"), patch.object(self.root, "clipboard_append") as copy:
            self.window.copy_brief.invoke()
        saved = get_task(self.app, self.window.tasks.selection()[0]).attempts[0]
        copy.assert_called_once()
        copied = copy.call_args.args[0]
        self.assertTrue(copied.startswith(saved["final_answer"]))
        self.assertIn("ASTRAL RETURN ", copied)
        self.assertNotIn("ASTRAL RETURN ", saved["final_answer"])

    def test_agents_tab_saves_supervisor_provider_and_model(self):
        from astral.providers import DEFAULT_ASTRA, load_supervisor

        self.open_window(self.fail)
        panel = self.open_usage()
        self.assertIn(DEFAULT_ASTRA, panel.supervisor_status.get())
        panel.supervisor_provider.set("Claude Code")
        panel.supervisor_model.set("sonnet")
        panel.save_supervisor()
        saved = load_supervisor(self.app)
        self.assertEqual((saved.provider, saved.model), ("claude", "sonnet"))
        self.assertIn("Claude Code", panel.supervisor_status.get())
        self.assertEqual(panel.header_model.get(), "Claude Code · sonnet")
        panel.update_supervisor_choices(("gpt-example",))
        panel.header_model.set("gpt-example")
        panel.header_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertEqual(panel.supervisor_provider.get(), "Codex")
        self.assertEqual(panel.supervisor_model.get(), "gpt-example")
        self.destroy()
        self.open_window(self.fail)
        self.assertEqual(self.window.usage_tab.header_model.get(), "gpt-example")
        self.assertEqual(self.window.usage_tab.supervisor_model.get(), "gpt-example")

    def test_sidebar_keeps_objective_draft_and_images(self):
        self.open_window(self.fail)
        self.fill_objective()
        draft = self.window.objective_input.get("1.0", "end-1c")
        reference = self.app / "reference.png"
        reference.touch()
        with patch("astral.ui.filedialog.askopenfilenames", return_value=(str(reference),)):
            self.window.attach_images()
        self.open_usage()
        self.window.nav_buttons[self.window.history_page].invoke()
        self.window.nav_buttons[self.window.command].invoke()
        self.assertEqual(self.window.objective_input.get("1.0", "end-1c"), draft)
        self.assertEqual(self.window.images, (reference.resolve(),))
        self.assertTrue(self.window.nav_buttons[self.window.command].instate(["selected"]))

    def test_savi_attachment_and_single_local_lock_in_prompt(self):
        from astral.savi import save_lock_in_balance

        reference = self.app / "layout.png"
        reference.touch()
        save_lock_in_balance(self.app, "@example", 1)
        self.open_window(self.fail)
        self.window.objective_runner = self.fail
        with patch("astral.ui.filedialog.askopenfilenames", return_value=(str(reference),)):
            self.window.attach_images()
        self.assertIn("layout.png", self.window.image_status.get())
        self.window.objective_input.insert("1.0", "Overhaul terrain, multiplayer and progression for @example/park")
        self.window.objective_button.invoke()
        self.pump_until(lambda: not self.window.active)
        self.assertIn("Select a world", self.window.lock_in_status.get())
        self.assertIn("Attach its reference images", self.window.workflow.get())
        with patch.object(self.root, "clipboard_clear"), patch.object(self.root, "clipboard_append") as copy:
            self.window.copy_brief.invoke()
            self.assertTrue(copy.call_args.args[0].startswith("/lock-in "))
            self.window.copy_brief.invoke()
            self.assertIn("Build any missing prerequisites", copy.call_args.args[0])
            with patch("astral.ui.copy_image", return_value=True) as native_copy:
                self.window.copy_references.invoke()
                self.pump_until(lambda: not self.window.image_copy_active)
            native_copy.assert_called_once_with(reference.resolve())

    def test_image_copy_keeps_navigation_responsive_and_reports_completion(self):
        self.open_window(self.fail)
        path = self.app / "reference.png"
        path.touch()
        started, release = Event(), Event()

        def slow_copy(source):
            started.set()
            return release.wait(5)

        page = self.window.spawn_page
        self.window.show_page(page)
        page.paths = [path]
        page.show_references()
        with patch("astral.ui.copy_image", side_effect=slow_copy) as copy:
            try:
                page.copy_image.invoke()
                self.assertTrue(started.wait(1))
                self.assertEqual(page.copy_image.cget("text"), "Copying…")
                self.assertIn("Copying", self.window.status.get())
                self.assertTrue(page.copy_image.instate(["disabled"]))
                self.window.show_page(self.window.command)
                self.window.savi_images = (str(path),)
                self.window.copy_reference_image()
                tick = Event()
                self.root.after(0, tick.set)
                self.pump_until(tick.is_set)
            finally:
                release.set()
            self.pump_until(lambda: not self.window.image_copy_active)
            self.assertIn("Copied reference.png", self.window.status.get())
            self.assertFalse(page.copy_image.instate(["disabled"]))
            copy.assert_called_once_with(path)
        with patch("astral.ui.copy_image", return_value=False):
            self.window.copy_reference_image()
            self.pump_until(lambda: not self.window.image_copy_active)
            self.assertEqual(self.window.status.get(), "Could not copy reference.png.")

    def test_reopened_command_centre_uses_saved_spawn_world(self):
        from astral.storage import list_tasks
        world = "@example/park"
        with patch("astral.ui.saved_worlds", return_value={world}), patch(
            "astral.objectives.saved_worlds", return_value={world}
        ), patch("astral.objectives.open_world", return_value=(self.repo, world)) as checkout, patch("astral.ui.enroll") as enroll:
            self.open_window(self.fail)
            self.assertIn(world, self.window.spawn_status.get())
            self.assertFalse(self.window.project.get())

            def worker(root, prompt, output, timeout, *, sandbox, model):
                self.assertEqual(root, self.repo)
                self.target.write_text("# Example\nReady for review\n", encoding="utf-8")
                output.write_text('{"findings":"README updated","affected_files":["README.md"],'
                                  '"remaining_work":[],"proposed_checks":[]}', encoding="utf-8")
                return ProcessResult(0)

            self.window.objective_runner = worker
            self.window.objective_input.insert("1.0", "Append Ready for review to README.md")
            self.window.objective_button.invoke()
            self.pump_until(lambda: not self.window.active)
        checkout.assert_called_once_with(self.app, world)
        enroll.assert_not_called()
        self.assertEqual(list_tasks(self.app)[0]["outcome"], "success")
        self.destroy()
        with patch("astral.ui.saved_worlds", return_value={world}):
            self.open_window(self.fail)
        self.assertIn(world, self.window.spawn_status.get())
        self.assertEqual(len(self.window.recent_tasks.get_children()), 1)

    def test_overview_loads_empty_and_older_history_without_inference(self):
        self.open_window(self.fail)
        self.window.objective_runner = self.fail
        self.assertEqual(self.window.recent_tasks.get_children(), ())
        self.assertEqual(self.window.recent_status.get(), "No saved tasks yet.")
        with closing(connect(self.app, create=True)) as connection, connection:
            connection.execute("INSERT INTO tasks (task_id, workspace, prompt) VALUES (?, ?, ?)",
                               ("older", str(self.repo), "Saved objective"))
            connection.execute("""
                INSERT INTO attempts (task_id, number, started_at, outcome)
                VALUES ('older', 1, '2025-01-01', 'success')
            """)
        self.open_usage()
        self.window.nav_buttons[self.window.command].invoke()
        self.assertEqual(self.window.recent_tasks.get_children(), ("older",))
        self.assertEqual(self.window.recent_tasks.set("older", "status"), "success")
        self.assertIn("Selected model: Unknown", self.window.route.get())
        self.assertIn("Reported model: Unknown", self.window.route.get())
        self.assertIn("Provider: Unknown", self.window.route.get())
        self.assertFalse(self.window.active)

    def test_overview_tracks_route_changes_and_opens_latest_attempt(self):
        from astral.providers import save_supervisor

        save_supervisor(self.app, "codex", "gpt-inspector")
        inspecting, editing = Event(), Event()
        release_inspection, release_edit = Event(), Event()
        calls = []

        def worker(root, prompt, output, timeout, *, sandbox, model):
            stage = prompt.split()[0]
            calls.append((stage, model))
            if stage == "Inspect":
                inspecting.set()
                self.assertTrue(release_inspection.wait(6))
            else:
                editing.set()
                self.assertTrue(release_edit.wait(6))
                self.target.write_text("# Updated\n", encoding="utf-8")
            output.write_text('{"findings":"Checked README","affected_files":["README.md"],'
                              '"remaining_work":[],"proposed_checks":[]}', encoding="utf-8")
            return ProcessResult(0, actual_model="gpt-inspector" if stage == "Inspect" else None)

        self.open_window(self.fail)
        self.window.objective_runner = worker
        self.window.project.set(str(self.repo))
        self.window.objective_input.insert("1.0", 'Investigate the README and change "Example" to "Updated"')
        self.window.objective_button.invoke()
        try:
            self.pump_until(lambda: inspecting.is_set() and "Stage: Inspect" in self.window.route.get())
            self.assertIn("Provider: Codex", self.window.route.get())
            self.assertIn("Selected model: gpt-inspector", self.window.route.get())
            self.assertTrue(self.window.objective_button.instate(["disabled"]))
            self.window.submit_objective()
            release_inspection.set()
            self.pump_until(lambda: editing.is_set() and "Stage: Edit" in self.window.route.get())
            self.assertIn("Selected model: Codex CLI default", self.window.route.get())
            self.assertIn("Reported model: Unknown", self.window.route.get())
            self.assertIn("Inspection narrowed", self.window.route.get())
            task_id, = self.window.recent_tasks.get_children()
            self.assertEqual(self.window.recent_tasks.set(task_id, "status"), "running")
        finally:
            release_inspection.set()
            release_edit.set()
        self.pump_until(lambda: not self.window.active)
        self.assertEqual(calls, [("Inspect", "gpt-inspector"), ("Edit", None)])
        self.assertEqual(self.window.recent_tasks.set(task_id, "status"), "success")
        self.assertIn("Stage: Edit · success", self.window.route.get())
        self.window.recent_tasks.selection_set(task_id)
        self.root.update()
        self.assertEqual(self.window.current_page, self.window.history_page)
        self.assertEqual(self.window.tasks.selection(), (task_id,))
        self.assertEqual(self.window.attempts.selection(), ("2",))

    def test_overview_world_balances_and_draft_survive_navigation(self):
        from astral.savi import save_lock_in_balance
        from astral.storage import active_world
        from astral.references import Reference

        save_lock_in_balance(self.app, "alice", 0)
        save_lock_in_balance(self.app, "bob", 3)
        active_world(self.app, "@alice/park")
        self.open_window(self.fail)
        self.assertIn("@alice reported 0", self.window.lock_in_status.get())
        self.assertIn("Creator report", self.window.lock_in_status.get())
        self.window.objective_input.insert("1.0", "A draft objective")
        self.window.images = (self.app / "draft.png",)
        self.window.references = (Reference("design.md", "Draft reference"),)
        self.window.select_spawn_world("@bob/world")
        self.assertIn("@bob reported 3", self.window.lock_in_status.get())
        self.window.select_spawn_world("@charlie/world")
        self.assertIn("Unknown", self.window.lock_in_status.get())
        self.window.show_page(self.window.settings_page)
        self.window.show_page(self.window.command)
        self.assertEqual(self.window.objective_input.get("1.0", "end-1c"), "A draft objective")
        self.assertEqual(len(self.window.images), 1)
        self.assertEqual(len(self.window.references), 1)
        self.destroy()
        self.open_window(self.fail)
        self.assertIn("@charlie/world", self.window.spawn_status.get())
        self.assertIn("Unknown", self.window.lock_in_status.get())

    def test_overview_controls_fit_both_window_sizes(self):
        self.open_window(self.fail)
        self.root.deiconify()
        for width, height in ((1220, 850), (900, 730)):
            self.root.geometry(f"{width}x{height}")
            self.root.update()
            for widget in (self.window.objective_input, self.window.reference_button,
                           self.window.objective_button, self.window.recent_tasks):
                self.assertTrue(widget.winfo_viewable())
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), self.root.winfo_rootx() + width)
                self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(), self.root.winfo_rooty() + height)

    def test_usage_routes_totals_and_attempt_navigation(self):
        with closing(connect(self.app, create=True)) as connection, connection:
            connection.executemany(
                "INSERT INTO tasks (task_id, workspace, prompt) VALUES (?, ?, ?)",
                [(task_id, str(self.repo), task_id) for task_id in ("retried", "partial", "older")],
            )
            connection.executemany(
                """
                INSERT INTO attempts (task_id, number, started_at, outcome, requested_model,
                                      actual_model, model_reason, token_usage, final_answer)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("retried", 1, "2026-01-04T13:02:00+00:00", "tool_failure", None, None,
                     "Delegated to the Codex CLI.", '{"input_tokens":12,"output_tokens":0}', "First answer"),
                    ("retried", 2, "2026-01-04T13:03:00+00:00", "success", "gpt-choice", "gpt-report",
                     "Explicit retry --model override.",
                     '{"input_tokens":0,"output_tokens":5,"cached_input_tokens":0,"reasoning_output_tokens":2}',
                     "Retry answer"),
                    ("older", 1, "2025-12-01T10:00:00+00:00", "success", None, None, None, None, "Older answer"),
                    ("partial", 1, "2026-01-04T13:01:00+00:00", "success", None, None,
                     "Delegated to the Codex CLI.", '{"input_tokens":7}', None),
                ],
            )
        (self.app / MODEL_SETTINGS).write_text(
            '{"everyday_model":"gpt-everyday","stronger_model":"gpt-stronger"}', encoding="utf-8",
        )
        self.open_window(self.fail)
        usage = self.open_usage()
        self.assertEqual(usage.everyday.get(), "Everyday: gpt-everyday")
        self.assertEqual(usage.stronger.get(), "Stronger: gpt-stronger")
        self.assertEqual(usage.table.get_children(), ("retried:2", "retried:1", "partial:1", "older:1"))
        self.assertEqual(usage.table.set("retried:1", "status"), "tool_failure")
        self.assertEqual(usage.table.set("retried:1", "requested"), "Codex CLI default")
        self.assertEqual(usage.table.set("retried:1", "reported"), "Unknown")
        self.assertEqual(str(usage.table.set("retried:1", "output")), "0")
        self.assertEqual(usage.table.set("older:1", "input"), "Unknown")
        self.assertEqual(usage.table.set("older:1", "output"), "Unknown")
        self.assertEqual(usage.table.set("retried:2", "requested"), "gpt-choice")
        self.assertEqual(usage.table.set("retried:2", "reported"), "gpt-report")
        self.assertEqual(usage.totals.get(), "Input tokens: 19\nOutput tokens: 5\nAttempts missing input or output: 2")

        usage.table.selection_set("retried:2")
        self.root.update()
        self.assertIn("Cached input tokens: 0", usage.detail.get())
        self.assertIn("Reasoning tokens: 2", usage.detail.get())
        usage.table.selection_set("retried:1")
        self.root.update()
        usage.open_button.invoke()
        self.root.update()
        self.assertEqual(self.window.current_page, self.window.history_page)
        self.assertEqual(self.window.page_title.get(), "Task Orchestrator")
        self.assertEqual(self.window.tasks.selection(), ("retried",))
        self.assertEqual(self.window.attempts.selection(), ("1",))
        self.assertIn("First answer", self.window.answer.get("1.0", "end"))
        self.window.nav_buttons[self.window.command].invoke()
        self.window.nav_buttons[self.window.history_page].invoke()
        self.assertEqual(self.window.attempts.selection(), ("1",))

    def test_empty_usage_and_reported_zero_after_refresh(self):
        self.open_window(self.fail)
        usage = self.open_usage()
        self.assertEqual(usage.everyday.get(), "Everyday: Codex CLI default")
        self.assertEqual(usage.stronger.get(), "Stronger: Not configured")
        self.assertEqual(usage.table.get_children(), ())
        self.assertEqual(
            usage.totals.get(), "Input tokens: Unknown\nOutput tokens: Unknown\nAttempts missing input or output: 0",
        )

        def seed_smoke(root, prompt, last_message, timeout):
            last_message.write_text("ASTRAL_OK", encoding="utf-8")
            return ProcessResult(0, usage={"input_tokens": 0})

        task_id, _ = smoke(self.app, 10, seed_smoke)
        usage.refresh()
        self.assertEqual(usage.table.get_children(), (f"{task_id}:1",))
        self.assertEqual(
            usage.totals.get(), "Input tokens: 0\nOutput tokens: Unknown\nAttempts missing input or output: 1",
        )

    def test_agents_provider_evidence_is_independent_of_preferences(self):
        from astral.providers import PROVIDERS, Provider
        from astral.storage import list_attempts

        with closing(connect(self.app, create=True)) as db, db:
            db.execute("INSERT INTO tasks(task_id, workspace, prompt) VALUES ('task', ?, 'Edit')", (str(self.repo),))
            db.executemany("""
                INSERT INTO attempts(task_id, number, started_at, outcome, model_provider,
                                     requested_model, actual_model, model_reason, token_usage)
                VALUES ('task', ?, '2026-01-01', ?, ?, ?, ?, ?, ?)
            """, [
                (1, "tool_failure", "Codex", None, None, "Delegated to the Codex CLI.", None),
                (2, "success", "Codex", "override", "reported", "Explicit override.",
                 '{"input_tokens":0,"output_tokens":8}'),
            ])
        with patch.dict(PROVIDERS, {"extra": Provider("Extra provider", self.fail, "extra-default")}), patch(
            "astral.providers.shutil.which", side_effect=lambda name: "codex.exe" if name == "codex" else None,
        ), patch("astral.usage.cached_models", return_value=()):
            self.open_window(self.fail)
            usage = self.open_usage()
            usage.update_discovery("codex", ("discovered-model",))
            groups = {usage.workforce.item(item, "text"): item for item in usage.workforce.get_children()}
            self.assertEqual(set(groups), {"Codex", "Claude Code", "Extra provider"})
            self.assertIn("Unavailable", usage.workforce.set(groups["Claude Code"], "evidence"))
            self.assertEqual(usage.workforce.set(groups["Extra provider"], "evidence"), "Unchecked")
            evidence = [(usage.workforce.item(item, "text"), usage.workforce.set(item, "evidence"))
                        for item in usage.workforce.get_children(groups["Codex"])]
            self.assertIn(("discovered-model", "Discovered model"), evidence)
            self.assertIn(("reported", "Reported by a run"), evidence)
            self.assertEqual(usage.table.set("task:1", "requested"), "Codex CLI default")
            self.assertEqual(usage.table.set("task:1", "reported"), "Unknown")
            self.assertEqual(usage.table.set("task:2", "input"), "0")
            before = [dict(row) for row in list_attempts(self.app)]
            usage.supervisor_model.set("new-preference")
            usage.save_supervisor()
            self.assertIn("Difficult Overview inspection\nCodex · new-preference",
                          self.window.settings_page.effective.get())
            self.assertEqual([dict(row) for row in list_attempts(self.app)], before)
            usage.table.selection_set("task:1")
            usage.open_selected()
            self.assertEqual(self.window.tasks.selection(), ("task",))
            self.assertEqual(self.window.attempts.selection(), ("1",))

    def test_agents_routing_and_model_details_are_visible_at_both_sizes(self):
        self.open_window(self.fail)
        usage = self.open_usage()
        with closing(connect(self.app, create=True)) as db, db:
            db.execute("INSERT INTO tasks(task_id,workspace,prompt) VALUES ('route',?,'Fixture')", (str(self.repo),))
            db.execute("""INSERT INTO attempts(task_id,number,started_at,outcome,model_provider,
                          requested_model,actual_model,model_reason,objective_stage)
                          VALUES ('route',1,'2026-01-01','success','Codex','chosen','reported',
                                  'Explicit direct execution.','Edit')""")
        with patch("astral.usage.cached_models", return_value=()):
            usage.refresh()
        self.root.update()
        self.assertEqual(usage.table.selection(), ("route:1",))
        self.assertIn("Requested: chosen · Reported: reported", usage.detail.get())
        self.assertIn("Explicit direct execution", usage.detail.get())
        self.assertIn("takes priority over Savi", usage.routing_text.get("1.0", "end"))
        for size in ("1220x850", "900x730"):
            self.root.deiconify()
            self.root.geometry(size)
            self.root.update()
            self.assertTrue(usage.routing_text.winfo_ismapped())
            self.assertGreater(usage.routing_text.winfo_width(), 140)
            self.assertGreater(usage.table.winfo_height(), 70)
            for column in ("provider", "requested", "reported"):
                x, y, width, height = usage.table.bbox("route:1", column)
                self.assertLessEqual(x + width, usage.table.winfo_width())
            self.assertLessEqual(usage.routing_text.winfo_rootx() + usage.routing_text.winfo_width(),
                                 self.root.winfo_rootx() + self.root.winfo_width())
        usage.table.selection_set("route:1")
        usage.open_selected()
        self.assertEqual(self.window.attempts.selection(), ("1",))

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

        def edit(root, prompt, last_message, timeout, *, sandbox, model=None):
            received.append((root, model))
            ready.set()
            if not release.wait(5):
                return ProcessResult(1)
            self.target.write_text("# Example\nReady for review\n", encoding="utf-8")
            last_message.write_text('{"findings":"Edited the README.","affected_files":["README.md"],'
                                    '"remaining_work":[],"proposed_checks":[]}', encoding="utf-8")
            return ProcessResult(0, usage={"output_tokens": 5}, actual_model=model)

        self.open_window(self.fail)
        self.window.objective_runner = edit
        self.assertEqual(self.window.tasks.selection(), (old_id,))
        self.assertEqual(self.window.tasks.item(old_id, "values")[1:3], (self.app.name, "success"))
        self.assertIn("connection check passed", self.window.answer.get("1.0", "end"))
        self.assertIn("ASTRAL_OK", self.window.worker_output.get("1.0", "end"))
        self.assertIn("Token usage: unknown", self.window.summary.get("1.0", "end"))
        self.fill_objective()
        self.window.objective_button.invoke()
        try:
            self.pump_until(lambda: ready.is_set() and "Edit · gpt-preview" in self.window.workflow.get())
            self.assertTrue(self.window.objective_button.instate(["disabled"]))
            self.open_usage()
            self.window.nav_buttons[self.window.command].invoke()
            self.assertTrue(self.window.active)
            self.window.objective_button.invoke()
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
        self.assertIn("Edited the project documentation.", self.window.answer.get("1.0", "end"))
        self.assertNotIn("README", self.window.answer.get("1.0", "end"))
        self.assertIn("+Ready for review", self.window.diff.get("1.0", "end"))

    def test_invalid_workspace_and_unchanged_edit_are_visible(self):
        def blocked(root, prompt, last_message, timeout, *, sandbox, model):
            last_message.write_text('{"findings":"The edit was not applied.","affected_files":[],'
                                    '"remaining_work":[],"proposed_checks":[]}', encoding="utf-8")
            return ProcessResult(0)

        self.open_window(self.fail)
        self.window.objective_runner = blocked
        self.fill_objective()
        self.window.project.set(str(self.app))
        self.window.objective_button.invoke()
        self.pump_until(lambda: not self.window.active)
        self.assertIn("not a git repository", self.window.status.get())
        self.assertEqual(list_tasks(self.app), [])
        self.window.project.set(str(self.repo))
        self.window.objective_button.invoke()
        self.pump_until(lambda: not self.window.active)
        self.assertIn("needs_review", self.window.status.get())
        self.assertIn("The edit was not applied.", self.window.answer.get("1.0", "end"))
        self.assertIn(
            "Diagnostic: Verification failed: the exact replacement was not observed.",
            self.window.summary.get("1.0", "end"),
        )
        self.assertIn("No Git changes", self.window.diff.get("1.0", "end"))

    def test_retry_fake_codex_process_and_reopen_both_attempts(self):
        script = self.app / "fake_codex.py"
        script.write_text(
            r"""import json
from pathlib import Path
import sys

attempt, *args = sys.argv[1:]
result = Path(args[args.index("--output-last-message") + 1])
if attempt == "1":
    print("Error: Windows sandbox failed: open sandbox provisioning service. private process detail",
          file=sys.stderr)
    result.write_text("The first attempt made no edit.", encoding="utf-8")
else:
    with Path("README.md").open("a", encoding="utf-8") as target:
        target.write("Ready for review\n")
    result.write_text("Edited the README on retry.", encoding="utf-8")
print(json.dumps({"type": "turn.completed", "usage": {"output_tokens": 5}}))
""",
            encoding="utf-8",
        )
        popen = subprocess.Popen
        commands = []

        def launch(command, **kwargs):
            if command[0] == sys.executable:
                commands.append(command)
                command = [sys.executable, str(script), str(len(commands)), *command[1:]]
            return popen(command, **kwargs)

        with (
            patch("astral.runner.resolve_codex", return_value=sys.executable),
            patch("astral.runner.subprocess.Popen", side_effect=launch),
        ):
            target = prepare_edit(self.repo, "README.md", "Ready for review")
            task_id, outcome = run_edit(self.app, target, "Append Ready for review to README.md.",
                                        30, EDIT_RUNNER, model="gpt-first")
            self.open_window(EDIT_RUNNER)
            self.assertEqual(self.window.tasks.selection(), (task_id,))
            self.assertEqual(outcome, "tool_failure")
            self.assertIn("Retry model: gpt-first from attempt 1", self.window.retry_info.get())
            self.assertIn("Request: Append Ready for review to README.md.", self.window.summary.get("1.0", "end"))
            self.assertIn("Only README.md may change", self.window.summary.get("1.0", "end"))
            self.assertEqual(git(self.repo, "status", "--porcelain"), b"")
            first = get_task(self.app, task_id).attempts[0]
            self.assertEqual(first["verification"], "missing_change")
            self.assertEqual(first["diff"], "")

            original = self.target.read_bytes()
            self.target.write_bytes(b"# Keep this local edit\n")
            self.window.retry_button.invoke()
            self.pump_until(lambda: not self.window.active)
            self.assertIn("The Git working tree must be clean", self.window.status.get())
            self.assertEqual(self.target.read_bytes(), b"# Keep this local edit\n")
            self.assertEqual(len(commands), 1)
            self.target.write_bytes(original)

            self.window.retry_button.invoke()
            usage = self.open_usage()
            self.pump_until(lambda: not self.window.active)
            self.assertEqual(usage.table.get_children(), (f"{task_id}:2", f"{task_id}:1"))
            self.assertEqual(usage.table.set(f"{task_id}:2", "status"), "success")
            self.assertIn("Output tokens: 10", usage.totals.get())
            self.assertEqual(self.window.tasks.selection(), (task_id,))
            self.assertIn("· success", self.window.status.get())

        self.assertEqual(len(commands), 2)
        for command in commands:
            self.assertEqual(command[command.index("--sandbox") + 1], "workspace-write")
            self.assertEqual(command[command.index("--model") + 1], "gpt-first")
        self.window.close()
        self.root = None
        self.open_window(self.fail)
        self.assertEqual(self.window.tasks.get_children(), (task_id,))
        self.assertEqual(self.window.attempts.get_children(), ("1", "2"))
        self.assertEqual(self.window.attempts.set("1", "outcome"), "tool_failure")
        self.assertEqual(self.window.attempts.set("2", "outcome"), "success")
        self.assertIn("success · Attempt 2", self.window.latest_result.get())
        second = get_task(self.app, task_id).attempts[1]
        updated = second["finished_at"][:19].replace("T", " ")
        self.assertEqual(self.window.tasks.item(task_id, "values")[1:4], (self.repo.name, "success", updated))
        self.assertIn("+Ready for review", self.window.diff.get("1.0", "end"))
        self.assertIn("Edited the project documentation on retry.", self.window.answer.get("1.0", "end"))
        self.assertIn("Reusing the requested model from attempt 1.", self.window.summary.get("1.0", "end"))
        self.window.attempts.selection_set("1")
        self.window.show_attempt()
        summary = self.window.summary.get("1.0", "end")
        self.assertIn("Codex reported a sandbox startup failure.", summary)
        self.assertIn("Verification: missing_change", summary)
        self.assertNotIn("private process detail", summary)
        self.assertIn("success · Attempt 2", self.window.latest_result.get())

    def test_task_history_reopens_deployment_and_older_evidence(self):
        world = self.app / ".astral" / "worlds" / "example" / "park"
        link = "https://www.spawn.co/@example/park@dev"
        with closing(connect(self.app, create=True)) as connection, connection:
            connection.executemany("INSERT INTO tasks (task_id, workspace, prompt) VALUES (?, ?, ?)", [
                ("parkour", str(world), "Stagger platform gaps"),
                ("older", str(self.repo), "An earlier objective"),
            ])
            connection.executemany("""
                INSERT INTO attempts (task_id, number, started_at, finished_at, outcome, objective_stage,
                                      verification, diagnostic, diff)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [
                ("parkour", 1, "2026-01-02T10:02:00+00:00", "2026-01-02T10:04:00+00:00", "needs_review",
                 "Trail spacing", "local layout checks passed; playtest pending",
                 "Playtest the route at normal speed before publishing.", "+Adjusted gaps"),
                ("parkour", 2, "2026-01-02T10:05:00+00:00", "2026-01-02T10:06:00+00:00", "needs_review",
                 "Spawn dev", "local layout checks passed; playtest pending",
                 f"Spawn dev updated to 74a8a6783dc6. {link}", "+Adjusted gaps"),
                ("older", 1, "2025-12-01T10:00:00+00:00", None, "success",
                 None, None, None, None),
            ])
        self.open_window(self.fail)
        self.destroy()
        self.open_window(self.fail)
        self.window.nav_buttons[self.window.history_page].invoke()
        self.assertEqual(self.window.tasks.selection(), ("parkour",))
        self.assertEqual(self.window.attempts.get_children(), ("1", "2"))
        self.assertEqual(self.window.attempts.set("1", "started"), "2026-01-02 10:02:00")
        self.assertEqual(self.window.attempts.selection(), ("2",))
        result = self.window.latest_result.get()
        self.assertIn("needs_review", result)
        self.assertIn("Local verification: local layout checks passed", result)
        self.assertIn("Spawn dev: Confirmed at 74a8a6783dc6", result)
        self.assertIn("Player Mode: Playtest pending", result)
        with patch("astral.ui.webbrowser.open") as browser:
            self.window.dev_button.invoke()
            browser.assert_called_once_with(link)
        self.window.attempts.selection_set("1")
        self.root.update()
        self.assertIn("Playtest the route at normal speed", self.window.summary.get("1.0", "end"))
        self.assertIn("Finished (UTC): 2026-01-02T10:04:00+00:00", self.window.summary.get("1.0", "end"))
        self.assertIn("Confirmed at 74a8a6783dc6", self.window.latest_result.get())
        self.window.tasks.selection_set("older")
        self.root.update()
        self.assertIn("success · Attempt 1", self.window.latest_result.get())
        self.assertIsNone(self.window.dev_url)
        older = self.window.summary.get("1.0", "end")
        self.assertIn("Verification: unavailable", older)
        self.assertIn("Finished (UTC): unavailable", older)
        self.assertIn("Model selection reason: unknown", older)
        with closing(connect(self.app)) as connection, connection:
            connection.execute("DELETE FROM attempts WHERE task_id='parkour' AND number=2")
        self.window.refresh_history("parkour")
        result = self.window.latest_result.get()
        self.assertIn("Player Mode: Waiting for confirmed Spawn dev deployment", result)
        self.assertIsNone(self.window.dev_url)

    def test_retry_override_and_active_attempt_reason(self):
        calls = []

        def runner(root, prompt, last_message, timeout, *, model=None):
            calls.append(model)
            last_message.write_text("No edit was made.", encoding="utf-8")
            return ProcessResult(0)

        target = prepare_edit(self.repo, "README.md", "Ready for review")
        task_id, _ = run_edit(self.app, target, "Append Ready for review to README.md.", 30, runner)
        self.open_window(runner)
        self.assertEqual(self.window.tasks.selection(), (task_id,))
        self.window.retry_override.set("gpt-replacement")
        self.window.retry_button.invoke()
        self.pump_until(lambda: not self.window.active)
        self.assertEqual(calls, [None, "gpt-replacement"])
        self.assertEqual(get_task(self.app, task_id).attempts[1]["requested_model"], "gpt-replacement")

        with closing(connect(self.app)) as connection, connection:
            start_attempt(connection, task_id, 3, CLI_DEFAULT)
        self.window.retry_button.invoke()
        self.pump_until(lambda: not self.window.active)
        self.assertIn("Attempt 3 is already marked as running.", self.window.status.get())
        self.assertEqual(self.window.retry_info.get(), "Attempt 3 is already marked as running.")
        self.assertEqual(len(calls), 2)
