"""All refs, identities, deployments, model calls and time are private fixtures."""

from contextlib import closing
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from astral.edit import git
from astral.plans import get_plan
from astral.replay import continue_task
from astral.runner import ProcessResult
from astral.savi import available_prompt, record_handoff, save_lock_in_balance
from astral.savi_monitor import Policy, StaleHandoff, handoff_action, probe_due, verify_probe
from astral.spawn import Identity
from astral.storage import WorkspaceBusy, active_world, connect, workspace_operation
from astral.tasks import get_task
from astral.workers import WorkRoute


WORLD = "@owner/test"
REMOTE = "https://git.spawn.co/@owner/test.git"
POLICY = Policy(10, 20, 600)


class MonitorFixture:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name).resolve()
        self.server = self.app / "fake"
        self.server.mkdir()
        git(self.server, "init", "-b", "main")
        (self.server / "game.py").write_text("score = 0\n")
        self.base = self.save([])
        self.repo = self.app / ".astral/worlds/owner/test"
        self.repo.parent.mkdir(parents=True)
        git(self.app, "clone", str(self.server), str(self.repo))
        git(self.repo, "remote", "set-url", "origin", REMOTE)
        self.identities = [("Codex", Identity("@@tester", {WORLD: "editor"}), self.app / "no-token")]
        self.enterContext(patch("astral.spawn_workspace.verified_accounts", return_value=self.identities))
        self.enterContext(patch("astral.savi.saved_links", return_value=[(WORLD, "Codex", "@@tester", "editor", "")]))
        self.enterContext(patch("astral.spawn.OfficialClient.identity", side_effect=AssertionError("No live identity")))
        self.transport = self.enterContext(patch("astral.spawn_workspace.spawn_git", side_effect=self.network))
        self.push = self.enterContext(patch("astral.objectives.send_to_dev",
                                           return_value="Spawn dev updated to abcdef123456."))
        self.calls = []
        self.reads = 0
        self.fetches = 0
        self.no_advertisement = False
        self.gate = dict(name="NorthGate", type="gate", position=[1, 2, 3])

    def network(self, args, token, username):
        self.assertIn(REMOTE, args)
        self.assertEqual(username, "tester")
        if "fetch" in args:
            self.fetches += 1
        else:
            self.assertIn("ls-remote", args)
            self.reads += 1
            if self.no_advertisement:
                return subprocess.CompletedProcess(args, 1, b"", b"sak_private")
        return subprocess.run(["git", *[str(self.server) if part == REMOTE else part for part in args]],
                              capture_output=True, timeout=10)

    def save(self, objects=None):
        if objects is not None:
            (self.server / "world.json").write_text(json.dumps({"objects": objects}))
        git(self.server, "add", ".")
        git(self.server, "-c", "user.name=Test", "-c", "user.email=test@invalid", "-c", "commit.gpgsign=false",
            "commit", "-m", "Simulated save")
        return git(self.server, "rev-parse", "HEAD").decode().strip()

    def prepare(self, scope="Build a gate named NorthGate", *, direct="", phases=None, order="savi_first",
                images=(), assignments=()):
        def writer(root, prompt, output, timeout, **kwargs):
            draft = {"prompts": phases or [{"text": scope, "phase": {
                "provides": ["gate"], "object_names": ["NorthGate"]}}]}
            if assignments:
                draft["stage_reason"] = "Place the gate before checking it in the lane."
                draft["input_images"] = assignments
            output.write_text(json.dumps(draft))
            return ProcessResult(0)

        self.writer = writer
        route = WorkRoute("mixed" if direct else "savi", "Fake build", direct, scope,
                          order=order if direct else "")
        self.task = record_handoff(self.app, None, scope, route.reason, WORLD, lambda _: None,
                                   writer=writer, work_route=route, images=images)
        self.phase = self.plan.current.phase_id

    @property
    def plan(self):
        return get_plan(self.app, self.task)

    @property
    def handoff(self):
        return self.plan.current.handoff

    def act(self, action, now=100, **kwargs):
        return handoff_action(self.app, self.task, action, phase_id=self.phase, now=now,
                              policy=POLICY, runner=self.fail, savi_writer=self.writer, **kwargs)

    def probe(self, now):
        return probe_due(self.app, now=now, policy=POLICY)

    def stable(self, now=110):
        self.assertIsNone(self.probe(now).ready)
        self.assertIsNone(self.probe(now + 10))
        result = self.probe(now + 20)
        self.assertIsNotNone(result.ready)
        return result


class MonitorTests(MonitorFixture, unittest.TestCase):
    def test_legacy_number_gap_does_not_change_brief_identity(self):
        from astral.savi_monitor import _saved_brief
        self.prepare()
        history = get_task(self.app, self.task)
        handoff = history.plan.current.handoff
        handoff.attempt = 4
        history.attempts[:] = [dict(history.attempts[0], number=4)]
        self.assertEqual(_saved_brief(history, handoff)["number"], 4)
        handoff.attempt = 1
        with self.assertRaises(StaleHandoff):
            _saved_brief(history, handoff)

    def test_saved_monitoring_toggle_and_interval_control_real_polling(self):
        from astral.preferences import Behavior
        from astral.settings import save_execution

        self.prepare()
        save_execution(self.app, "codex", "", "", "",
                       behavior=Behavior(monitor_savi=False, monitor_seconds=45))
        start = handoff_action(self.app, self.task, "start", phase_id=self.phase, now=100)
        self.assertIn("monitoring is off", start)
        self.assertEqual(self.handoff.next_poll, 145)
        reads = self.reads
        self.assertIsNone(probe_due(self.app, now=150))
        self.assertEqual(self.reads, reads)
        self.assertIn("No change", self.act("check", now=150))
        self.assertEqual(self.reads, reads + 1)

        save_execution(self.app, "codex", "", "", "", behavior=Behavior(monitor_seconds=60))
        due = self.handoff.next_poll
        self.assertIsNone(probe_due(self.app, now=due - 1))
        self.assertIn("No change", probe_due(self.app, now=due).message)
        self.assertEqual(self.handoff.next_poll, due + 60)
        self.assertEqual(self.fetches, 0)

    def test_copy_and_unchanged_polls_never_fetch_or_infer(self):
        self.prepare()
        brief = get_task(self.app, self.task).attempts[0]
        available_prompt(self.app, brief["final_answer"], WORLD)
        self.assertIsNone(self.probe(1000))
        self.assertIsNone(self.handoff.started)
        self.assertEqual(self.handoff.baseline, self.base)
        self.assertEqual((self.handoff.handle, self.handoff.provider), ("@@tester", "Codex"))
        self.assertEqual(self.handoff.prompts[0]["object_names"], ["NorthGate"])
        with patch("astral.objectives.objective", side_effect=AssertionError), patch(
                "astral.runner.run_codex", side_effect=AssertionError):
            self.act("start")
            self.assertIn("No change", self.probe(110).message)
            self.assertIsNone(self.probe(110))
            self.assertIn("No change", self.probe(120).message)
        self.assertEqual((self.fetches, self.reads), (0, 3))
        self.assertEqual(len(get_task(self.app, self.task).attempts), 1)

    def test_spawn_screen_drives_persistent_monitoring_and_saved_versions(self):
        import tkinter as tk

        from astral.savi_image import write_flower_reference
        from astral.ui import AstralWindow

        arena = "@other/arena"
        links = [(WORLD, "Codex", "@@tester", "editor", "2026-12-12T15:00:00+00:00"),
                 (arena, "Claude", "@@builder", "owner", "2026-12-12T16:00:00+00:00")]
        missing = self.app / "layout.png"
        image = self.app / "lighting.png"
        for fixture in (missing, image):
            write_flower_reference(fixture)
        self.prepare(phases=[
            {"text": "Build the gate named NorthGate.", "phase": {
                "provides": ["gate"], "object_names": ["NorthGate"]}},
            {"text": "Check the gate in the lane.", "phase": {"requires": ["gate"]}},
        ], images=(missing, image), assignments=[
            {"image_index": 1, "prompt_numbers": [1], "purpose": "Place the gate"},
            {"image_index": 2, "prompt_numbers": [2], "purpose": "Check the lighting"},
        ])
        missing.unlink()
        save_lock_in_balance(self.app, "owner", 0)
        save_lock_in_balance(self.app, "other", 3, source="Fixture report")
        active_world(self.app, WORLD)
        with closing(connect(self.app, create=True)) as db, db:
            db.execute("INSERT INTO tasks(task_id, workspace, prompt) VALUES ('legacy', ?, 'Refine the arena')",
                       (str(self.app),))
            db.execute("""INSERT INTO attempts(task_id, number, started_at, outcome, objective_stage, final_answer)
                          VALUES ('legacy', 1, '2026-01-01', 'handoff_recommended', 'Savi handoff', ?)""",
                       (f"Target world: {arena}\nRefine the arena",))

        now = 100
        self.enterContext(patch("astral.ui.saved_worlds", return_value={WORLD, arena}))
        self.enterContext(patch("astral.spawn_panel.saved_links", return_value=links))
        self.enterContext(patch("astral.ui.handoff_action", side_effect=lambda *args, **kwargs: handoff_action(
            *args, **kwargs, now=now, policy=POLICY)))
        self.enterContext(patch("astral.ui.probe_due", side_effect=lambda app: self.probe(now)))
        image_copy = self.enterContext(patch("astral.ui.copy_image", return_value=True))

        def inspect(root, prompt, output, timeout, **kwargs):
            self.assertEqual(kwargs["sandbox"], "read-only")
            return self.report(output, delivery_ready=False, remaining_work=["Review the gate in the lane."])

        def settle(root):
            for _ in range(2000):
                if not root.tk.dooneevent(tk._tkinter.DONT_WAIT):
                    return
            self.fail("The Spawn screen kept scheduling Tk events without settling.")

        def open_window():
            try:
                root = tk.Tk()
            except tk.TclError as error:
                self.skipTest(f"Tk display unavailable: {error}")
            root.withdraw()
            window = AstralWindow(root, self.app, self.fail, objective_runner=inspect, savi_writer=self.writer)
            window.next_probe = float("inf")
            window.show_page(window.spawn_page)
            settle(root)
            return root, window, window.spawn_page

        def pump(done):
            deadline = time.monotonic() + 10
            while not done():
                settle(root)
                if time.monotonic() >= deadline:
                    self.fail(f"Timed out waiting for the Spawn screen. {window.status.get()}")
                time.sleep(0.01)
            settle(root)

        def select(world):
            page.world.set(world)
            page.world_picker.event_generate("<<ComboboxSelected>>")
            settle(root)

        def poll(at):
            nonlocal now
            now = at
            window.next_probe = 0
            pump(lambda: window.probing)
            pump(lambda: not window.probing and not window.active)
            window.next_probe = float("inf")

        root, window, page = open_window()
        try:
            self.assertIn("@owner · 0 last reported", page.balance.get())
            self.assertIn(f"{WORLD}@dev", page.destination.cget("text"))
            self.assertEqual(page.references.set("0", "status"), "Missing")
            self.assertEqual(page.references.set("1", "status"), "Available")
            self.assertEqual(page.state_badge.cget("text"), "Ready to copy")
            page.prompt_picker.current(1)
            page.show_prompt(object())
            self.assertEqual(page.preview_path, image)
            self.assertIn("Requires gate", page.ordering.cget("text"))
            with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as clipboard:
                page.copy_prompt.invoke()
                clipboard.assert_called_once_with(page.prompt_text(1))
            page.copy_image.invoke()
            pump(lambda: not window.image_copy_active)
            image_copy.assert_called_once_with(image)
            self.assertIsNone(self.handoff.started)
            page.primary.invoke()
            pump(lambda: not window.active)
            self.assertEqual(page.state_badge.cget("text"), "Monitoring dev")
            self.assertEqual(page.prompt_picker.current(), 1)
        finally:
            root.after_cancel(window.poll_job)
            root.destroy()

        root, window, page = open_window()
        try:
            self.assertEqual(page.state_badge.cget("text"), "Monitoring dev")
            with patch("astral.spawn_panel.HandoffText") as dialog:
                dialog.return_value.result = "Savi has begun placing the gate."
                page.invoke("note")
                pump(lambda: not window.active)
            self.assertEqual(self.handoff.notes, ["Savi has begun placing the gate."])
            page.invoke("pause")
            pump(lambda: not window.active)
            self.assertIsNone(self.handoff.next_poll)
            page.invoke("start")
            pump(lambda: not window.active)
            self.assertIsNotNone(self.handoff.next_poll)

            (self.server / "game.py").write_text("score = 1\n")
            unrelated = self.save()
            select(arena)
            self.assertEqual(window.spawn_context, arena)
            self.assertIn("@other · 3 last reported", page.balance.get())
            self.assertIn("Fixture report", page.balance.get())
            self.assertIn("Lifecycle unrecorded", page.state_badge.cget("text"))
            self.assertIsNone(page.preview_path)
            poll(110)
            self.assertIn("Lifecycle unrecorded", page.state_badge.cget("text"))
            self.assertNotIn(unrelated[:12], page.monitor_detail.cget("text"))
            select(WORLD)
            self.assertEqual(page.state_badge.cget("text"), "Changes detected")
            self.assertIn(unrelated[:12], page.monitor_detail.cget("text"))
            self.assertEqual(self.handoff.last_check, 110)
            poll(130)
            self.assertIn("No relevant construction", page.monitor_message.cget("text"))
            self.assertIsNone(self.plan.playtest_revision)

            revision = self.save([self.gate])
            now = 140
            page.finish.invoke()
            pump(lambda: not window.active)
            self.assertEqual(page.state_badge.cget("text"), "Changes detected")
            now = 160
            page.primary.invoke()
            pump(lambda: not window.active)
            self.assertEqual(page.state_badge.cget("text"), "Verification required")
            self.assertEqual(self.handoff.review, revision)
            with patch("astral.spawn_panel.messagebox.askyesno", return_value=True):
                page.invoke("confirm")
                pump(lambda: not window.active)
            self.assertEqual(self.plan.playtest_revision, revision)
            self.assertEqual(page.state_badge.cget("text"), "Verified")
            self.assertEqual(page.handoff["number"], 1)

            self.prepare("Build a gate named NorthGate on the eastern path")
            page.refresh()
            with patch("astral.spawn_panel.HandoffText") as dialog:
                dialog.return_value.result = "Put the gate beside the eastern path instead."
                page.invoke("revise")
                pump(lambda: not window.active)
            self.assertEqual(page.handoff["number"], 2)
            historical = next(i for i, label in enumerate(page.handoff_picker["values"])
                              if label.startswith("Superseded · Attempt 1"))
            page.handoff_picker.current(historical)
            page.select_handoff()
            self.assertEqual(page.state_badge.cget("text"), "Superseded")
            self.assertFalse(page.actionable)
            page.open_task.invoke()
            self.assertEqual(window.tasks.selection(), (self.task,))
            self.assertEqual(window.attempts.selection(), ("1",))
        finally:
            root.after_cancel(window.poll_job)
            root.destroy()

    def test_different_world_and_expired_identity_back_off_and_timeout(self):
        self.prepare()
        self.act("start")
        self.identities[0] = ("Codex", Identity("@@tester", {"@owner/other": "editor"}), self.app)
        self.assertIn("unavailable", self.probe(110).message)
        self.assertIsNone(self.probe(120))
        self.identities[0] = ("Claude", Identity("@@tester", {WORLD: "editor"}), self.app)
        self.assertIn("unavailable", self.probe(130).message)
        self.identities.clear()
        self.assertIn("unavailable", self.probe(170).message)
        self.assertIn("timed out", self.probe(800).message)
        self.assertIsNone(self.probe(900))
        self.assertEqual(self.reads, 1)
        self.assertEqual(self.fetches, 0)

    def test_manual_fetch_when_advertised_ref_becomes_unavailable(self):
        self.prepare()
        revision = self.save([self.gate])
        self.no_advertisement = True
        self.assertIn("Ref polling unavailable", self.act("finish"))
        self.assertIsNone(self.handoff.next_poll)
        self.assertIsNone(self.probe(110))
        self.act("check", 120)
        self.assertEqual(self.plan.playtest_revision, revision)
        self.push.assert_not_called()

    def test_missing_ref_at_drafting_uses_an_explicit_manual_inspection(self):
        self.no_advertisement = True
        self.prepare()
        self.assertIsNone(self.handoff.baseline)
        self.assertIn("manually", self.act("start"))
        self.assertIsNone(self.probe(500))
        self.save([self.gate])

        def inspect(root, prompt, output, timeout, **kw):
            self.assertEqual(kw["sandbox"], "read-only")
            self.assertIn("No verified dev baseline", prompt)
            return self.report(output)

        handoff_action(self.app, self.task, "check", phase_id=self.phase, runner=inspect)
        self.assertEqual(self.plan.current.kind, "playtest")
        self.assertNotIn("creator_report", [e.kind for e in self.plan.phases[1].evidence])

    def test_missing_required_interface_and_unrelated_existing_object(self):
        self.prepare(phases=[{"text": "Add the gate interface", "phase": {
            "object_names": ["NorthGate"], "interfaces": ["openGate"]}}])
        self.act("start")
        self.save([self.gate])
        self.assertIn("missing openGate", verify_probe(self.app, self.stable(), runner=self.fail))
        self.assertEqual(self.plan.current.kind, "build")
        self.assertIsNone(self.handoff.review)
        self.act("pause")
        self.prepare()
        self.act("start")
        self.save([self.gate, dict(name="Flower", type="plant")])
        self.assertIn("No relevant", verify_probe(self.app, self.stable(), runner=self.fail))
        self.assertEqual(self.plan.current.kind, "build")

    def test_stable_ref_moves_during_fetch_retains_old_checkout_then_recovers(self):
        self.prepare()
        self.act("start")
        self.save([dict(name="NorthGate")])
        queued = self.stable()
        revision = self.save([self.gate])
        self.assertIn("moved", verify_probe(self.app, queued, runner=self.fail))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").decode().strip(), self.base)
        verify_probe(self.app, self.stable(140), runner=self.fail)
        self.assertEqual(self.plan.playtest_revision, revision)

    def test_interrupted_inspection_is_not_replayed(self):
        self.prepare("Build a decorated gate named NorthGate")
        self.act("start")
        self.save([self.gate])
        ready = self.stable()
        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            verify_probe(self.app, ready, runner=interrupt)
        self.assertIsNone(self.probe(170))
        with self.assertRaises(StaleHandoff):
            verify_probe(self.app, ready, runner=self.fail)
        self.assertIn("interrupted", [e.kind for e in self.plan.current.evidence])
        self.push.assert_not_called()

    def test_unrelated_revision_saved_once_preserved_then_incremental_saves(self):
        self.prepare()
        self.act("start")
        (self.server / "notes.md").write_text("NorthGate delivered!")
        (self.server / "game.py").write_text("score = 2\n")
        self.save()
        self.assertIn("No relevant", verify_probe(self.app, self.stable(), runner=self.fail))
        self.assertIsNone(self.probe(140).ready)
        self.assertEqual(self.fetches, 1)
        self.save([dict(name="NorthGate")])
        self.assertIsNone(self.probe(150).ready)
        revision = self.save([self.gate])
        self.assertIsNone(self.probe(170).ready)
        self.assertIsNone(self.probe(180))
        ready = self.probe(190)
        self.assertEqual(verify_probe(self.app, ready, runner=self.fail), self.task)
        self.assertEqual(self.plan.current.kind, "playtest")
        self.assertEqual(self.plan.playtest_revision, revision)
        local_check = get_task(self.app, self.task).attempts[-1]
        self.assertEqual((local_check["model_calls"], local_check["prompt_chars"]), (0, 0))
        self.assertEqual((self.repo / "game.py").read_text(), "score = 2\n")
        self.assertEqual(self.fetches, 2)
        self.assertIsNone(self.probe(300))
        with self.assertRaises(StaleHandoff):
            verify_probe(self.app, ready, runner=self.fail)
        self.push.assert_not_called()

    def test_multiple_prompts_partial_then_semantic_inspection_once(self):
        phases = [{"text": "Build the gate.", "phase": {"provides": ["gate"], "object_names": ["NorthGate"]}},
                  {"text": "Add a bell.", "phase": {"requires": ["gate"], "provides": ["bell"],
                                                      "object_names": ["Bell"], "interfaces": ["ring"],
                                                      "acceptance_checks": ["Ring when opened"]}}]
        self.prepare("Build a gate then add a bell", phases=phases)
        self.assertEqual(self.handoff.prompts[1]["requires"], ["gate"])
        self.assertIn("Ring when opened", self.handoff.checks)
        self.act("start")
        self.save([self.gate])
        self.assertIn("missing Bell", verify_probe(self.app, self.stable(), runner=self.fail))
        from astral.savi import transfer_text
        repair = self.handoff.repairs[-1]
        self.assertEqual(repair["prompts"], [2])
        self.assertNotEqual(repair["id"], self.handoff.return_id)
        transfer = transfer_text(self.app, "Original gate instruction", WORLD, None, self.handoff, 0, 2)
        self.assertIn("ASTRAL RETURN " + repair["id"], transfer)
        self.assertIn("Bell", transfer)
        self.assertNotIn("Original gate instruction", transfer)
        self.assertEqual(self.plan.current.kind, "build")

        def inspect(root, prompt, output, timeout, **kw):
            self.assertEqual(kw["sandbox"], "read-only")
            self.assertLessEqual(timeout, 180)
            self.assertIn("Ring when opened", prompt)
            self.assertIn(self.base, prompt)
            self.calls.append(prompt)
            return self.report(output, prompt_evidence=["NorthGate is placed", "The bell rings on open"])

        revision = self.save([self.gate, dict(name="Bell", ring="NorthGate.open")])
        verify_probe(self.app, self.stable(140), runner=inspect)
        self.assertEqual(self.plan.playtest_revision, revision)
        self.assertEqual(len(self.calls), 1)
        self.push.assert_not_called()

    def report(self, output, **kwargs):
        data = dict(findings="Checked construction", delivery_ready=True, delivery_files=["world.json"],
                    prompt_evidence=["NorthGate is placed in the level"], affected_files=["world.json"],
                    remaining_work=[], proposed_checks=[])
        output.write_text(json.dumps(dict(data, **kwargs)))
        return ProcessResult(0)

    def test_uncertainty_requires_a_reviewed_revision_and_does_not_repeat_inspection(self):
        self.prepare("Build a decorated gate named NorthGate")
        self.act("start")
        revision = self.save([self.gate])

        def uncertain(root, prompt, output, timeout, **kw):
            return self.report(output, delivery_ready=False)

        verify_probe(self.app, self.stable(), runner=uncertain)
        self.assertEqual(self.handoff.review, revision)
        self.assertEqual(self.plan.current.kind, "build")
        self.act("check", 150)
        self.assertEqual(self.fetches, 1)
        with self.assertRaises(StaleHandoff):
            self.act("confirm", revision="other")
        next_revision = self.save([self.gate, dict(name="Tree", position=[3, 4, 5])])
        verify_probe(self.app, self.stable(160), runner=self.fail)
        with self.assertRaises(StaleHandoff):
            self.act("confirm", revision=revision)
        self.act("confirm", revision=next_revision)
        self.assertEqual(self.plan.current.kind, "playtest")
        self.assertIn("creator_confirmation", [e.kind for e in self.plan.phases[1].evidence])

    def test_dirty_checkout_pauses_without_overwriting_and_can_recheck(self):
        self.prepare()
        self.act("start")
        self.save([self.gate])
        (self.repo / "game.py").write_text("my local changes")
        self.assertIn("local changes", verify_probe(self.app, self.stable(), runner=self.fail))
        self.assertEqual(self.fetches, 0)
        self.assertIsNone(self.probe(400))
        self.assertEqual((self.repo / "game.py").read_text(), "my local changes")
        (self.repo / "game.py").write_text("score = 0\n")
        self.act("check", 410)
        self.assertEqual(self.plan.current.kind, "playtest")

    def test_manual_report_notes_restart_and_pause_are_separate_from_proof(self):
        self.prepare()
        self.act("note", text="Savi says done. sak_private")
        self.assertIsNone(self.handoff.started)
        self.assertNotIn("sak_", self.handoff.notes[0])
        self.act("finish")
        kinds = [e.kind for e in self.plan.current.evidence]
        self.assertIn("creator_report", kinds)
        self.assertNotIn("delivery_checked", kinds)
        self.act("pause")
        self.save([self.gate])
        self.assertIsNone(self.probe(130))
        self.act("start", 140)
        self.probe(150)
        # All connections are closed, no in-memory monitor is carried forward.
        from astral.plan_recovery import recover_interrupted
        self.assertEqual(recover_interrupted(Path(self.app)), [])
        ready = probe_due(Path(self.app), now=170, policy=POLICY)
        verify_probe(Path(self.app), ready, runner=self.fail)
        self.assertEqual(self.plan.current.kind, "playtest")
        self.assertIn("delivery_checked", [e.kind for e in self.plan.phases[1].evidence])

    def test_savi_done_selects_only_one_active_build(self):
        from astral.conversation import converse
        self.prepare()
        other = self.task
        self.prepare()
        with self.assertRaisesRegex(ValueError, "Several Savi"):
            converse(self.app, self.repo, "Savi is done", self.fail, self.fail, connection_context=WORLD)
        notices = []
        converse(self.app, self.repo, "Savi is done", self.fail, notices.append,
                 task_id=other, connection_context=WORLD)
        self.assertIsNone(self.handoff.started)
        self.assertIsNotNone(get_plan(self.app, other).current.handoff.started)

    def test_text_report_without_changes_and_task_hold_never_launch_a_worker(self):
        self.prepare()
        for feedback in ("Savi finished the gate.", "pause"):
            continue_task(self.app, self.task, feedback, expected_attempt=1, runner=self.fail)
        self.assertIn("creator_report", [e.kind for e in self.plan.current.evidence])
        self.assertEqual(len(get_task(self.app, self.task).attempts), 1)
        self.assertIsNone(self.probe(self.handoff.next_poll + 1))
        self.assertEqual(self.fetches, 0)
        continue_task(self.app, self.task, "Resume task", expected_attempt=1, runner=self.fail)
        self.assertIn("No change", self.probe(self.handoff.next_poll + 1).message)

    def test_malformed_ref_cannot_activate_delivery(self):
        self.prepare()
        self.act("start")
        self.transport.side_effect = lambda *args: subprocess.CompletedProcess(
            [], 0, b"not-a-commit\trefs/heads/main\n", b"")
        self.assertIn("unavailable", self.probe(110).message)
        self.assertIsNone(self.handoff.candidate)
        self.assertEqual(self.plan.current.kind, "build")

    def test_revision_invalidates_monitor_and_old_queued_check(self):
        self.prepare()
        self.act("start")
        self.save([self.gate])
        ready = self.stable()
        self.act("revise", text="Paint the gate blue as well.")
        self.assertNotEqual(self.plan.current.phase_id, self.phase)
        self.assertIsNone(self.handoff.started)
        self.assertEqual(self.handoff.attempt, 2)
        with self.assertRaises(StaleHandoff):
            verify_probe(self.app, ready, runner=self.fail)
        self.assertIsNone(self.probe(500))

    def test_new_save_during_inspection_cannot_release_integration(self):
        self.prepare("Build a blue gate named NorthGate", direct="Integrate scoring")
        self.act("start")
        self.save([self.gate])

        def racing(root, prompt, output, timeout, **kw):
            self.save([dict(self.gate, position=[2, 3, 4])])
            return self.report(output)

        verify_probe(self.app, self.stable(), runner=racing)
        self.assertEqual(self.plan.current.kind, "build")
        self.assertIsNone(self.handoff.review)
        self.assertIn("changed during verification", self.handoff.message)
        self.push.assert_not_called()

    def test_completed_preparation_is_not_repeated_as_integration(self):
        self.prepare("Build a blue gate named NorthGate", direct="Change scoring", order="astral_first")
        self.act("start")
        self.save([dict(self.gate, color="blue")])

        def inspect(root, prompt, output, timeout, **kw):
            self.assertEqual(kw["sandbox"], "read-only")
            self.assertNotIn("Saved Astral scope: Change scoring", prompt)
            return self.report(output)

        verify_probe(self.app, self.stable(), runner=inspect)
        self.assertEqual(self.plan.current.kind, "playtest")
        self.push.assert_not_called()

    def test_combined_continues_and_followup_gets_a_new_inactive_baseline(self):
        self.prepare("Build a blue gate named NorthGate", direct="Integrate scoring")
        continue_task(self.app, self.task, "Savi has started", expected_attempt=1, runner=self.fail)
        self.assertIsNotNone(self.handoff.started)
        self.act("pause")
        self.act("start")
        self.save([dict(self.gate, color="blue")])

        def integrate(root, prompt, output, timeout, **kw):
            self.calls.append(kw["sandbox"])
            if kw["sandbox"] == "read-only":
                return self.report(output, affected_files=["game.py"], edit_plan={
                    "path": "game.py", "replacements": [{"before": "score = 0", "after": "score = 1"}]})
            (root / "game.py").write_text("score = 1\n")
            return self.report(output, affected_files=["game.py"], savi_followup="Add the score signs.")

        ready = self.stable()
        verify_probe(self.app, ready, runner=integrate, savi_writer=self.writer)
        self.assertEqual(self.calls, ["read-only", "workspace-write"])
        self.push.assert_called_once()
        self.assertNotEqual(self.plan.current.phase_id, self.phase)
        self.assertEqual(self.plan.current.status, "awaiting_savi")
        self.assertIsNone(self.handoff.started)
        self.assertNotEqual(self.handoff.baseline, self.base)
        self.assertIsNone(self.probe(400))
        with self.assertRaises(StaleHandoff):
            verify_probe(self.app, ready, runner=self.fail)
        self.push.assert_called_once()

    def test_workspace_exclusion_blocks_verification_in_another_window(self):
        from concurrent.futures import ThreadPoolExecutor
        self.prepare()
        self.act("start")
        self.save([self.gate])
        ready = self.stable()

        @workspace_operation
        def other_worker(app):
            with ThreadPoolExecutor(1) as pool:
                with self.assertRaises(WorkspaceBusy):
                    pool.submit(verify_probe, app, ready, runner=self.fail).result()

        other_worker(self.app)
        self.assertEqual(self.fetches, 0)
        verify_probe(self.app, ready, runner=self.fail)
        self.assertEqual(self.plan.current.kind, "playtest")
