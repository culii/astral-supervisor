"""Offline creator journeys. Only file transport to a disposable Git server is permitted."""

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from astral.conversation import converse
from astral.edit import git, prepare_edit, status
from astral.memory import search_memory
from astral.objectives import objective
from astral.plan_recovery import recover_interrupted
from astral.plans import get_plan
from astral.progression import reusable_inspection
from astral.quota import Allowance, Quota
from astral.references import Reference
from astral.replay import continue_task, replay_task
from astral.runner import ProcessResult
from astral.savi import (PROMPT_SEPARATOR, available_prompt, handoff_image_paths, lock_in_balance,
                         save_lock_in_balance)
from astral.savi_assets import image_prompt_numbers
from astral.savi_image import ImageResult, write_flower_reference
from astral.savi_monitor import StaleHandoff, verify_probe
from astral.spawn_workspace import send_to_dev
from astral.storage import connect
from astral.tasks import get_task, retry, run_edit
from test_savi_monitor import MonitorFixture, REMOTE, WORLD


CHANGE = 'Change "score = 0" to "score = 1" in game.py'
GATE = "Build a blue gate named NorthGate"
EXPAND = ("Decide which parts to give Savi and which to do yourself. "
          "Expand the arena with a connected combat area and integrate enemy pursuit across the gate.")
CHECK = "Player Mode: cross the gate twice"


class CreatorJourneys(MonitorFixture, unittest.TestCase):
    def cli_edit(self, instruction):
        def edit(repo, prompt, output, timeout, **kwargs):
            (repo / "game.py").write_text("score = 1\n")
            output.write_text("Score changed.")
            return ProcessResult(0)
        target = prepare_edit(self.repo, "game.py", "score = 1")
        return run_edit(self.app, target, instruction, 10, edit)

    def test_cli_local_only_also_skips_dev(self):
        with patch("astral.tasks.send_to_dev", side_effect=AssertionError):
            self.task, outcome = self.cli_edit(CHANGE + ". Local only.")
        self.assertEqual(outcome, "success")
        self.assertIn("No dev deployment attempted", self.rows[0]["diagnostic"])
        self.assertFalse(self.pushes)

    def test_cli_unconfirmed_deployment_cannot_repeat(self):
        with patch("astral.tasks.send_to_dev", side_effect=ValueError("Lost confirmation")):
            self.task, outcome = self.cli_edit(CHANGE)
        self.assertEqual(outcome, "dev_push_failed")
        with self.assertRaisesRegex(ValueError, "Reconcile"):
            retry(self.app, self.task, runner=self.fail)
        self.assertEqual(len(self.rows), 1)

    def setUp(self):
        super().setUp()
        git(self.server, "config", "receive.denyCurrentBranch", "updateInstead")
        self.push.side_effect = send_to_dev
        self.pushes = []
        self.writer = self.draft
        self.answers = []
        self.notices = []
        self.enterContext(patch("astral.savi.generate_reference", side_effect=self.image))
        self.enterContext(patch("astral.spawn_layout.fetch_reference", side_effect=AssertionError))

    def network(self, args, token, username):
        if "push" not in args:
            return super().network(args, token, username)
        self.assertEqual(username, "tester")
        self.assertEqual(args[-2], REMOTE)
        self.assertRegex(args[-1], r"^[a-f0-9]{40}:refs/heads/main$")
        self.pushes.append(args[-1])
        return subprocess.run(["git", *args[:-2], str(self.server), args[-1]], capture_output=True, timeout=10)

    def image(self, path, prompt, **kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        write_flower_reference(path)
        return ImageResult(True, "Synthetic PNG", "fixture-image")

    def draft(self, root, prompt, output, timeout, **options):
        self.calls.append(("Draft", prompt, options))
        self.assertEqual(options["sandbox"], "read-only")
        data = self.answers.pop(0) if self.answers else dict(prompts=[dict(
            text=GATE, phase=dict(provides=["gate"], object_names=["NorthGate"]))])
        output.write_text(json.dumps(data))
        return ProcessResult(0)

    def worker(self, root, prompt, output, timeout, **options):
        stage = prompt.split()[0]
        self.calls.append((stage, prompt, options))
        self.assertEqual(options["sandbox"], "workspace-write" if stage == "Edit" else "read-only")
        response = dict(findings="Checked the score", remaining_work=[], proposed_checks=[],
                        affected_files=["game.py"])
        if stage == "Edit":
            (root / "game.py").write_text("score = 1\n")
            response["proposed_checks"] = [CHECK]
            response["remaining_work"] = getattr(self, "incomplete", [])
        elif "List delivered tracked paths" in prompt:
            response.update(delivery_ready=True, delivery_files=["world.json"],
                            prompt_evidence=["NorthGate is blue and placed in world.json"])
            if "Saved Astral scope: \n" not in prompt:
                response["edit_plan"] = dict(path="game.py", replacements=[dict(before="0", after="1")])
        else:
            response.update(preparation_ready=True, work_route=dict(
                mode="mixed", direct_scope="Integrate pursuit scoring", savi_scope=GATE,
                order="savi_first", reason="A named lane entrance is needed before scoring."))
        output.write_text(json.dumps(response))
        return ProcessResult(0)

    def start(self, text, **kw):
        self.task = converse(self.app, self.repo, text, self.worker, self.notices.append,
                             connection_context=WORLD, savi_writer=self.writer, **kw)
        if self.plan.current:
            self.phase = self.plan.current.phase_id

    def reply(self, text, **kw):
        return continue_task(self.app, self.task, text, expected_attempt=self.rows[-1]["number"],
                             runner=self.fail, notify=self.notices.append, savi_writer=self.writer, **kw)

    @property
    def rows(self):
        return get_task(self.app, self.task).attempts

    def measured(self, *stages):
        self.assertEqual([s for s, _, _ in self.calls], list(stages))
        self.assertEqual(sum(r["model_calls"] or 0 for r in self.rows), len(stages))
        self.assertEqual(sum(r["prompt_chars"] or 0 for r in self.rows),
                         sum(len(prompt) for _, prompt, _ in self.calls))
        self.plan.validate()

    def deliver(self):
        self.act("start")
        self.save([dict(self.gate, color="blue")])
        probe = self.stable()
        verify_probe(self.app, probe, runner=self.worker, savi_writer=self.writer)
        with self.assertRaises(StaleHandoff):
            verify_probe(self.app, probe, runner=self.fail)

    def test_a_literal_gameplay_change(self):
        self.start(CHANGE)
        self.measured("Edit")
        self.assertEqual((self.server / "game.py").read_text(), "score = 1\n")
        self.assertEqual(len(self.pushes), 1)
        self.assertFalse(status(self.repo))

    def test_b_visual_only(self):
        self.start("Build a decorative forest level with a blue gate named NorthGate")
        self.assertEqual(self.plan.route, "savi")
        self.assertEqual(self.plan.current.status, "awaiting_savi")
        self.assertIsNone(self.handoff.started)
        self.assertFalse(self.pushes)
        self.measured("Draft")

    def test_c_historical_lane_delegation(self):
        # 50622067c0f64dc98902b512d4e0e7a6
        self.start(EXPAND)
        for text in ("sounds good, continue", "continue", "continue"):
            self.reply(text)
        self.measured("Inspect", "Draft")
        self.deliver()
        self.measured("Inspect", "Draft", "Inspect", "Edit")
        self.assertEqual(len(self.pushes), 1)
        self.assertEqual(self.plan.playtest_revision, git(self.server, "rev-parse", "--short=12", "HEAD").decode().strip())
        self.assertEqual(self.plan.current.kind, "playtest")
        self.assertIn(CHECK, self.plan.current.checks)

    def test_d_explicit_preparation_then_verification_only(self):
        self.start("Astral inspect the spawn points then Savi build a blue gate named NorthGate")
        self.assertEqual(self.plan.phases[0].status, "completed")
        self.deliver()
        self.measured("Inspect", "Draft", "Inspect")
        self.assertFalse(self.pushes)
        self.assertEqual(self.plan.current.kind, "playtest")

    def test_e_explicit_second_build_waits_for_integration(self):
        self.start("Savi build a blue gate named NorthGate then Astral integrate scoring "
                   "then Savi build a scoreboard named ScoreSign")
        self.assertNotIn("ScoreSign", self.plan.current.deliverable)
        self.answers.append(dict(prompts=[dict(text="Build a scoreboard named ScoreSign",
                                                phase=dict(provides=["scoreboard"], object_names=["ScoreSign"]))]))
        self.deliver()
        self.assertEqual(self.plan.current.kind, "build")
        self.assertIn("ScoreSign", self.plan.current.deliverable)
        for stage, prompt, _ in self.calls[2:4]:
            self.assertIn("NorthGate", prompt, stage)
            self.assertIn("world.json", prompt, stage)
        self.assertIsNone(self.handoff.started)
        self.assertEqual(self.handoff.baseline, git(self.server, "rev-parse", "HEAD").decode().strip())
        self.phase = self.plan.current.phase_id
        self.act("start", now=200)
        head = self.save([dict(self.gate, color="blue"), dict(name="ScoreSign", type="scoreboard", position=[2, 1, 3])])
        verify_probe(self.app, self.stable(210), runner=self.worker, savi_writer=self.fail)
        self.assertEqual(self.plan.playtest_revision, head)
        self.assertIn(CHECK, self.plan.current.checks)
        self.assertEqual(len(self.pushes), 1)
        self.measured("Draft", "Inspect", "Edit", "Draft", "Inspect")

    def test_f_historical_dirty_world_status(self):
        # b6b3c42f239f491cab0473cd65592767
        (self.repo / "game.py").write_text("score = 99\n")
        self.start(EXPAND)
        self.assertEqual(self.rows[-1]["outcome"], "blocked")
        for text in ("what next ?", "What should I do next?", "looks good, what do i do now ?"):
            self.assertEqual(converse(self.app, self.repo, text, self.fail, self.notices.append,
                                      connection_context=WORLD), self.task)
            self.assertIn("local changes", self.notices[-1])
        self.assertEqual(len(self.rows), 1)
        self.assertEqual(self.transport.call_count, 0)
        self.assertEqual((self.repo / "game.py").read_text(), "score = 99\n")
        self.measured()

    def test_g_historical_boss_order_and_image_associations(self):
        # 1b76a5d74ea2432e977423ff1e30b385
        self.answers.append(dict(prompts=["Build rooms and progression."]))
        self.start("Use Savi to overhaul enemy rooms, stage four, a boss and the lift")
        self.act("start")
        original = self.plan
        self.answers.extend([
            dict(prompts=[dict(text="Check the boss.", phase=dict(requires=["boss"])),
                          dict(text="Build a boss.", phase=dict(provides=["boss"]))]),
            dict(prompts=[dict(text="Build enemy rooms.", phase=dict(provides=["rooms"])),
                          dict(text="Build the boss and unlock the lift.", phase=dict(
                              requires=["rooms"], provides=["boss"]))],
                 stage_reason="The boss depends on completed rooms.",
                 image_prompts=[dict(prompt="Overhead view of " + subject, prompt_numbers=[i], purpose=subject)
                                for i, subject in enumerate(("rooms", "boss"), 1)])])
        self.reply("Do not mention boss in the first Savi prompt. Generate exactly two new references.")
        self.assertEqual(self.plan.version, 2)
        self.assertEqual(get_plan(self.app, self.task, 1), original)
        self.assertIsNone(self.handoff.started)
        self.assertIsNone(self.probe(200))
        latest = self.rows[-1]
        self.assertEqual(latest["outcome"], "handoff_recommended", latest["diagnostic"])
        first, second = latest["final_answer"].split(PROMPT_SEPARATOR)
        self.assertNotIn("boss", first.lower())
        self.assertIn("boss", second.lower())
        paths = handoff_image_paths(latest)
        self.assertEqual(len(paths), 2)
        for i, path in enumerate(paths, 1):
            self.assertTrue(Path(path).is_file())
            self.assertEqual(image_prompt_numbers(latest["savi_attachments"], path), [i])
        self.measured("Draft", "Draft", "Draft")

    def test_h_zero_report_in_mixed_request_overrides_previous_positive(self):
        save_lock_in_balance(self.app, "owner", 2)
        self.answers.append(dict(prompts=[GATE], lock_in=dict(recommended=True, reason="Large build")))
        self.start(EXPAND + " I have zero Lock-ins remaining.")
        self.assertEqual(lock_in_balance(self.app, "owner").remaining, 0)
        self.assertNotIn("/lock-in", self.rows[-1]["final_answer"])
        self.assertNotIn("/lock-in", available_prompt(self.app, "/lock-in " + GATE, WORLD))

    def test_i_low_short_window_conserves_effort(self):
        fake = self.worker
        quota = Quota(Allowance(8), Allowance(92), datetime.now(timezone.utc))
        with patch("astral.objectives.run_codex", fake), patch("astral.objectives.current_quota", return_value=quota), \
             patch("astral.objectives.available_models", return_value=("gpt-6-luna",)), \
             patch("astral.effort.supported_efforts", return_value=("low", "medium", "high")):
            self.task = objective(self.app, self.repo, CHANGE, fake)
        self.assertIn("5-hour 8%", self.rows[0]["model_reason"])
        self.assertEqual(self.calls[0][2]["effort"], "low")
        self.measured("Edit")

    def test_j_unrelated_stable_revision(self):
        self.start("Use Savi to build a blue gate named NorthGate")
        self.act("start")
        self.save([dict(name="Pond", type="water", position=[1, 2, 3])])
        verify_probe(self.app, self.stable(), runner=self.fail)
        self.assertIn("No relevant", self.handoff.message)
        self.assertIsNone(self.probe(200).ready)
        self.assertEqual(self.plan.current.kind, "build")
        self.assertFalse(self.pushes)
        self.measured("Draft")

    def test_k_restart_after_lost_push_confirmation(self):
        def interrupted(*args, **kwargs):
            send_to_dev(*args, **kwargs)
            raise SystemExit
        self.push.side_effect = interrupted
        ids = []
        with self.assertRaises(SystemExit):
            objective(self.app, self.repo, CHANGE, self.worker, on_started=ids.append)
        self.task, = ids
        self.assertEqual(recover_interrupted(self.app), [])
        self.assertTrue(self.rows[-1]["diff"])
        self.assertEqual(self.plan.current.status, "blocked")
        self.assertIsNone(self.plan.playtest_revision)
        self.reply("Continue")
        self.assertEqual(len(self.pushes), 1)

    def test_l_unconfirmed_edit_must_not_repeat(self):
        self.push.side_effect = ValueError("Fixture rejected deployment.")
        self.start(CHANGE)
        self.assertEqual(self.rows[-1]["outcome"], "dev_push_failed")
        self.assertEqual(status(self.repo), {"game.py"})
        self.reply("What next?")
        self.assertIn("Reconcile", self.notices[-1])
        self.reply("continue")
        with self.assertRaisesRegex(ValueError, "Reconcile"):
            replay_task(self.app, self.task, objective_runner=self.fail)
        self.push.assert_called_once()
        self.measured("Edit")

    def test_m_confirmed_dev_does_not_sign_off_player_mode(self):
        self.start(CHANGE)
        self.reply("Looks good")
        self.assertEqual(self.plan.current.kind, "playtest")
        self.assertFalse(self.plan.signed_off)
        self.reply("all good")
        self.assertTrue(self.plan.signed_off)
        for reply in ("keep going", "carry on", "continue with the workflow"):
            self.reply(reply)
        self.measured("Edit")
        self.assertEqual(len(self.pushes), 1)

    def test_n_similar_worlds_do_not_share_context(self):
        save_lock_in_balance(self.app, "other", 3)
        save_lock_in_balance(self.app, "owner", 0)
        for world, secret in (("@other/test", "Violet"), (WORLD, "Amber")):
            converse(self.app, None, "Use Savi to build a gate", self.fail, self.notices.append,
                     connection_context=world, references=[Reference("design.md", secret)], savi_writer=self.writer)
        self.assertNotIn("Violet", self.calls[-1][1])
        self.assertIn("Amber", self.calls[-1][1])
        self.assertEqual(len(search_memory(self.app, None, WORLD, "gate")), 1)
        with self.assertRaisesRegex(ValueError, "world|target"):
            self.start(CHANGE + " for @other/test using the saved reference")
        with self.assertRaisesRegex(ValueError, "single target"):
            self.start(CHANGE + " for @owner/test and @other/test")
        self.assertEqual(lock_in_balance(self.app, "other").remaining, 3)
        self.assertEqual(lock_in_balance(self.app, "owner").remaining, 0)
        self.assertFalse(self.pushes)
        self.assertEqual(len(self.calls), 2)

    def test_o_pre_plan_history_is_local(self):
        with closing(connect(self.app, create=True)) as db, db:
            db.execute("INSERT INTO tasks(task_id, workspace, prompt) VALUES ('old', ?, 'Build the gate')",
                       (str(self.repo),))
            db.execute("""INSERT INTO attempts(task_id, number, started_at, outcome, diagnostic)
                          VALUES ('old',1,'2025-01-01','blocked','Local changes preserved')""")
        self.task = "old"
        self.reply("What next?")
        self.assertIn("Local changes", self.notices[-1])
        self.assertIsNone(self.plan)
        self.assertEqual(len(self.rows), 1)
        self.assertEqual(self.transport.call_count, 0)

    def test_incomplete_fragment_cannot_deploy(self):
        self.incomplete = ["Enemy pursuit still missing"]
        self.start(CHANGE)
        self.assertEqual(self.rows[-1]["outcome"], "needs_review")
        self.assertIn("incomplete", self.rows[-1]["verification"])
        self.assertTrue(self.rows[-1]["diff"])
        self.push.assert_not_called()

    def test_unverified_manual_report_cannot_release_build(self):
        self.no_advertisement = True
        self.start("Use Savi to build a blue gate named NorthGate")
        self.save([self.gate])
        def incomplete(root, prompt, output, timeout, **kw):
            output.write_text(json.dumps(dict(findings="Gate unfinished", affected_files=["world.json"],
                              delivery_ready=True, delivery_files=["world.json"], proposed_checks=[],
                              remaining_work=["Gate trigger missing"])))
            return ProcessResult(0)
        continue_task(self.app, self.task, "Savi finished", expected_attempt=1, runner=incomplete)
        self.assertEqual(self.plan.current.kind, "build")
        self.assertIsNone(self.plan.playtest_revision)
        self.push.assert_not_called()

    def test_signoff_keeps_documents_for_corrections(self):
        self.answers.append(dict(prompts=[dict(text="Build a gate named NorthGate",
                                                phase=dict(provides=["gate"], object_names=["NorthGate"]))]))
        self.start(CHANGE, references=[Reference("plan.md", "Preserve the amber canopy")])
        self.reply("all good")
        continue_task(self.app, self.task, "Use Savi to build a blue gate", expected_attempt=2,
                      runner=self.fail, savi_writer=self.writer)
        self.assertIn("Preserve the amber canopy", self.calls[-1][1])

    def test_out_of_scope_legacy_plan_is_not_reusable(self):
        row = dict(objective_stage="Inspect", outcome="needs_review", diff=None, final_answer=json.dumps(
            dict(out_of_scope=True, edit_plan=dict(path="game.py"))))
        self.assertFalse(reusable_inspection(row))

    def test_zero_balance_survives_legacy_headers_and_embedded_commands(self):
        save_lock_in_balance(self.app, "owner", 0)
        prompt = "Target world: @owner/test\n/lock-in /lock-in Build the gate.\n/lock-in Add signs."
        self.assertNotIn("/lock-in", available_prompt(self.app, prompt, WORLD))
        self.answers.extend([dict(prompts=[prompt]), dict(prompts=[GATE])])
        self.start("Use Savi to build a gate")
        self.assertEqual(self.rows[-1]["final_answer"], GATE)
        self.measured("Draft", "Draft")

    def test_latest_preparation_precedes_optional_memory(self):
        self.task = objective(self.app, self.repo, EXPAND, self.worker, savi_writer=self.writer,
                              conversation="Earlier background. " * 350)
        self.assertIn("Checked the score", self.calls[-1][1])
        self.measured("Inspect", "Draft")

    def test_full_multipart_brief_reaches_delivery_inspection(self):
        self.answers.append(dict(stage_reason="Only decorate the placed gate.",
            prompts=[dict(text=GATE + ". " + "Keep the route clear. " * 230,
                          phase=dict(provides=["gate"], object_names=["NorthGate"])),
                     dict(text="Decorate the gate. " + "Leave room to turn. " * 115 + "Blue enamel only.",
                          phase=dict(requires=["gate"]))]))
        self.start("Use Savi to build and decorate the gate in two stages")
        self.act("start")
        self.save([dict(self.gate, color="blue")])
        def inspect(root, prompt, output, timeout, **options):
            self.assertIn("Blue enamel only.", prompt)
            output.write_text(json.dumps(dict(findings="Verified the gate", delivery_ready=True,
                  delivery_files=["world.json"], affected_files=["world.json"], remaining_work=[],
                  proposed_checks=[], prompt_evidence=["NorthGate placed at [1,2,3]", "Painted with blue enamel"])))
            return ProcessResult(0)
        verify_probe(self.app, self.stable(), runner=inspect)
        self.assertEqual(self.plan.current.kind, "playtest")
