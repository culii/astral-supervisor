from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.edit import git
from astral.plans import Evidence, Handoff, Phase, TaskPlan, read_plan, save_plan
from astral.storage import connect

try:
    import tkinter as tk
except ImportError:
    tk = None


def seed_workflows(app, repo, *, include_running=True):
    """Populate the real read path with deterministic plans and execution evidence."""
    goal = "Improve the forest trail and check the route in Player Mode"
    revision = "91cfa5c78e21"
    world = "@example/forest"
    url = f"https://www.spawn.co/{world}@dev"
    deployed = f"Spawn dev updated to {revision}. {url}"
    with closing(connect(app, create=True)) as db, db:
        def task(key, prompt, day, *attempts):
            db.execute("INSERT INTO tasks(task_id, workspace, prompt) VALUES (?, ?, ?)", (key, str(repo), prompt))
            for number, (outcome, stage, answer, verification, diagnostic) in enumerate(attempts, 1):
                started = f"2026-06-{day:02}T10:{number:02}:00+00:00"
                db.execute("""INSERT INTO attempts(task_id, number, started_at, finished_at, outcome, objective_stage,
                              final_answer, verification, diagnostic, model_provider, requested_model, actual_model)
                              VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'codex', 'gpt-test', NULL)""",
                           (key, number, started, None if outcome == "running" else started, outcome, stage,
                            answer, verification, diagnostic))

        def plan(key, prompt, phases, ref=None, route="direct"):
            for index, phase in enumerate(phases[1:], 1):
                phase.dependencies = [phases[index - 1].phase_id]
            save_plan(db, TaskPlan(key, prompt, prompt, str(repo), ref, route,
                                  "Prepare locally, then delegate construction." if route == "mixed" else
                                  "The objective can be handled in the selected workspace.", phases=phases))

        task("savi", "Prepare and build the forest trail", 7,
             ("preparation_complete", "Inspect", "Prepared the approach to the clearing.", "passed", ""),
             ("handoff_recommended", "Savi handoff", "Build the forest trail from the clearing.", None, ""))
        db.execute("UPDATE attempts SET savi_world=? WHERE task_id='savi' AND number=2", (world,))
        plan("savi", "Prepare and build the forest trail", [
            Phase("prepare", "astral", "Prepare the approach", [], status="completed",
                  evidence=[Evidence(1, 1, "preparation", "Approach prepared and checked.")]),
            Phase("brief", "astral", "Write the construction brief", [], status="completed",
                  evidence=[Evidence(1, 2, "handoff_prepared", "Construction brief saved.")]),
            Phase("build", "savi", "Build from the clearing to the overlook", ["Check the delivered trail"],
                  status="awaiting_savi", handoff=Handoff(2, world, None, None, revision, [], [])),
            Phase("verify", "astral", "Inspect the delivered files", []),
        ], world, "mixed")

        task("playtest", goal, 6,
             ("stage_complete", "Edit", "Widened the first landing and fixed marker alignment.", "Local checks passed", ""),
             ("needs_review", "Spawn dev", "The widened landing reached Spawn dev.", None, deployed))
        db.execute("UPDATE attempts SET diff='+Widened landing' WHERE task_id='playtest' AND number=2")
        plan("playtest", goal, [
            Phase("work", "astral", "Widen the first landing", [], status="completed",
                  evidence=[Evidence(1, 1, "local_checks", "Local layout checks passed.")]),
            Phase("deploy", "astral", "Deploy the updated route", [], status="completed",
                  evidence=[Evidence(1, 2, "dev_deployed", deployed, revision)]),
            Phase("playtest", "creator", "Playtest the first landing at normal speed",
                  ["Make the first jump without sprinting.", "Follow the route markers to the overlook."],
                  status="awaiting_creator_input"),
        ], world)

        task("blocked", "Deploy the updated trail markers", 5,
             ("dev_push_failed", "Spawn dev", "Updated the trail markers locally.", "Local layout checks passed",
              "Remote revision could not be confirmed."))
        plan("blocked", "Deploy the updated trail markers", [
            Phase("work", "astral", "Update the markers", [], status="completed",
                  evidence=[Evidence(1, 1, "local_checks", "Local layout checks passed.")]),
            Phase("deploy", "astral", "Confirm dev deployment", [], status="blocked",
                  evidence=[Evidence(1, 1, "deployment_unconfirmed", "Remote revision could not be confirmed.")]),
            Phase("playtest", "creator", "Playtest the trail", ["Check marker placement in Player Mode"]),
        ], world)

        task("feedback", "Review the trail signage", 4,
             ("needs_clarification", "Inspect", "Should signs show distance or travel time?", None, ""))
        plan("feedback", "Review the trail signage", [
            Phase("work", "astral", "Review the current signs", [], status="awaiting_creator_input",
                  evidence=[Evidence(1, 1, "decision", "Should signs show distance or travel time?")]),
        ])

        task("complete", "Document the route controls", 3,
             ("success", "Edit", "Documented the controls in the project guide.", "passed", ""))
        plan("complete", "Document the route controls", [
            Phase("work", "astral", "Document the controls", [], status="completed",
                  evidence=[Evidence(1, 1, "local_checks", "Documentation checks passed.")]),
        ])

        task("older", "Read the existing trail documentation", 2,
             ("answered", "Answer", "The guide covers route setup.", None, ""))

        if include_running:
            task("direct", "Inspect the landing markers", 1, ("running", "Inspect", None, None, ""))
            plan("direct", "Inspect the landing markers", [
                Phase("work", "astral", "Inspect the landing markers", [], status="running",
                      evidence=[Evidence(1, 1, "started", "Inspection started.")]),
            ])


@unittest.skipIf(tk is None, "Tkinter is unavailable")
class WorkflowDesktopTests(unittest.TestCase):
    def setUp(self):
        from astral.ui import AstralWindow

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.app = base / "astral"
        self.app.mkdir()
        self.repo = base / "sandbox"
        self.repo.mkdir()
        git(self.repo, "init", "--quiet")
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.root.withdraw()
        self.window = AstralWindow(self.root, self.app, self.fail, self.fail, savi_writer=self.fail)
        self.addCleanup(self.window.close)
        self.root.update()

    def test_worker_reply_does_not_replace_another_tasks_feedback_or_new_draft(self):
        seed_workflows(self.app, self.repo, include_running=False)
        window = self.window
        window.open_saved_attempt("playtest", 2)
        window.feedback_worker_task = "savi"
        window.objective_target = ("", window.spawn_context, "Original question")
        window.objective_input.insert("1.0", "Keep this next draft")
        window.events.put(("clarification", "savi"))
        window.events.put(("information", "Unrelated status reply"))
        self.root.after_cancel(window.poll_job)
        window.poll_events()
        self.assertNotIn("Unrelated", window.feedback_info.get())
        self.assertEqual(window.objective_input.get("1.0", "end-1c"), "Keep this next draft")
        self.assertIsNone(window.pending_objective)

    def test_overview_opens_latest_after_an_older_attempt_was_pinned(self):
        seed_workflows(self.app, self.repo, include_running=False)
        window = self.window
        window.open_saved_attempt("savi", 1)
        window.show_page(window.command)
        window.open_workflow_action("task")
        self.root.update()
        self.assertEqual(window.attempts.selection(), ("2",))

    def test_brief_links_and_late_events_stay_with_the_originating_world(self):
        seed_workflows(self.app, self.repo, include_running=False)
        window = self.window
        window.open_saved_attempt("savi", 2)
        row = window.history.attempts[-1]
        window.select_spawn_world("@example/forest")
        window.events.put(("savi_brief", row))
        self.root.after_cancel(window.poll_job)
        window.poll_events()
        window.savi_images = ("one.png", "two.png")
        with patch.object(window.spawn_page, "show_handoff") as show:
            window.copy_reference_image()
            show.assert_called_once_with(row, window.history.task["prompt"])
        window.objective_target = ("", window.spawn_context, "Forest request")
        window.select_spawn_world("@second/forest")
        window.events.put(("savi_brief", row))
        self.root.after_cancel(window.poll_job)
        window.poll_events()
        self.assertFalse(window.savi_brief)
        self.assertFalse(window.savi_images)
        self.assertFalse(window.copy_brief.winfo_manager())

    def test_bad_legacy_image_metadata_does_not_break_navigation(self):
        seed_workflows(self.app, self.repo, include_running=False)
        with closing(connect(self.app)) as db, db:
            db.execute("UPDATE attempts SET savi_references='invalid' WHERE task_id='savi' AND number=2")
        self.window.open_saved_attempt("savi", 2)
        self.assertIn("No reference images", self.window.history_images.get("1.0", "end"))

    def test_six_screens_and_selected_attempt_at_both_sizes(self):
        seed_workflows(self.app, self.repo, include_running=False)
        window = self.window
        self.root.deiconify()
        window.select_spawn_world("@example/forest")
        with patch("astral.usage.current_quota", return_value=None), patch(
                "astral.spawn_panel.saved_links", return_value=[]):
            self.assertEqual(len(window.nav_buttons), 6)
            for width, height in ((1220, 850), (900, 730)):
                self.root.geometry(f"{width}x{height}")
                self.root.update()
                for page, button in window.nav_buttons.items():
                    button.invoke()
                    if page == window.history_page:
                        window.open_saved_attempt("playtest", 2)
                    self.root.update()
                    self.assertTrue(page.winfo_viewable())
                    self.assertLessEqual(page.winfo_rootx() + page.winfo_width(), self.root.winfo_rootx() + width)
                    self.assertLessEqual(page.winfo_rooty() + page.winfo_height(), self.root.winfo_rooty() + height)
                    if page == window.history_page:
                        self.assertTrue(window.attempts.bbox("2"))
                        self.assertIsNotNone(window.plan_text.bbox("1.0"))
                    if page == window.spawn_page:
                        self.assertIn("Handoff baseline", page.destination.cget("text"))
                self.root.update()

    def test_live_workflow_and_exact_attempt_survive_navigation(self):
        window = self.window
        self.assertIn("Supervisor idle", window.overview_state.cget("text"))
        self.assertFalse(any(button.winfo_manager() for button in window.workflow_buttons))
        seed_workflows(self.app, self.repo)
        window.refresh_history()
        self.assertIn("Running", window.overview_state.cget("text"))
        self.assertIn("Astral · gpt-test", window.route_text.get("1.0", "end"))
        window.open_saved_attempt("direct", 1)
        window.show_page(window.command)
        window.objective_input.insert("1.0", "Unsubmitted draft")
        with closing(connect(self.app)) as db, db:
            db.execute("BEGIN")
            plan = read_plan(db, "direct")
            plan.transition(plan.current, "completed", Evidence(1, 1, "local_checks", "Markers checked."))
            save_plan(db, plan)
            db.execute("""UPDATE attempts SET outcome='success', finished_at=started_at WHERE task_id='direct'""")
            db.execute("""INSERT INTO attempts(task_id, number, started_at, outcome)
                          VALUES ('direct', 2, '2026-06-08T10:00:00+00:00', 'answered')""")
        window.show_page(window.history_page)
        self.root.update()
        self.assertEqual(window.attempts.selection(), ("1",))
        self.assertIn("1 complete / 0 remaining", window.plan_state.cget("text"))
        window.show_page(window.command)
        self.assertEqual(window.objective_input.get("1.0", "end-1c"), "Unsubmitted draft")
        self.assertIn("Completed", window.overview_state.cget("text"))

    def test_waiting_verified_blocked_and_legacy_workflows(self):
        seed_workflows(self.app, self.repo, include_running=False)
        window = self.window
        window.refresh_history()
        self.assertIn("Waiting for Savi", window.overview_state.cget("text"))
        self.assertIn("Share the brief", window.overview_next.get())
        self.assertTrue(window.workflow_buttons[1].winfo_manager())
        self.assertFalse(window.workflow_buttons[3].winfo_manager())
        window.workflow_buttons[1].invoke()
        self.assertEqual(window.spawn_page.handoff["number"], 2)
        self.assertIn("Build the forest trail", window.spawn_page.prompts[0])

        window.open_saved_attempt("playtest", 1)
        self.assertIn("Playtest the first landing", window.plan_next.get())
        self.assertIn("Local verification: Local checks passed", window.latest_result.get())
        self.assertIn("Player Mode: Playtest pending", window.latest_result.get())
        self.assertEqual(window.dev_url, "https://www.spawn.co/@example/forest@dev")
        self.assertIn("2 complete / 1 remaining", window.plan_state.cget("text"))
        self.assertIn("Depends on 2. Dev deployment", window.plan_text.get("1.0", "end"))

        window.open_saved_attempt("blocked", 1)
        self.assertIn("Reconcile", window.plan_next.get())
        self.assertIn("Waiting for confirmed Spawn dev deployment", window.latest_result.get())
        self.assertIsNone(window.dev_url)
        window.open_saved_attempt("feedback", 1)
        self.assertIn("Should signs show distance or travel time?", window.plan_next.get())
        window.open_saved_attempt("older", 1)
        self.assertIn("No saved plan", window.plan_state.cget("text"))
        self.assertIn("Attempt 1", window.evidence_text.get("1.0", "end"))
