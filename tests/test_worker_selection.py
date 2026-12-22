"""Offline worker selection against independent Git and SQLite fixtures."""

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.edit import git
from astral.objectives import objective
from astral.plans import get_plan
from astral.preferences import Behavior
from astral.replay import continue_task
from astral.routing import choose_work_route
from astral.runner import ProcessResult
from astral.savi import save_lock_in_balance
from astral.settings import save_execution
from astral.tasks import get_task
from astral.workers import Resources, SAVI


# Reconstructed intent only. No saved task or world is loaded by these tests.
EXPANSION = """Help me plan the next Savi iteration for the existing playable build. Expand the scrapyard by one connected combat area. Keep the opening fight in the Starting Yard. Open the gate to Crusher Lane after the first group falls. Let the player cross both ways during the same four-minute shift.

Give it a wide entrance, straight lane and looping side exit with room to dodge. Use the crusher as a decorative landmark with hazard stripes. Place a visible one-use scrap pile in the lane.

Keep the angled camera following the rover across both areas. Enemies must pursue through the gate and around the loop. Keep the wave timer running across both areas and spawn enemies near the player. The boss must work in either area. Preserve the eight-bot unlock, controls, upgrades and restart flow. Test whether players notice the gate and lure bots into a line for a throw."""
DECIDE = "I want you to decide which parts of this to work on yourself and which to give Savi handoffs for.\n\n"


class SelectionTests(unittest.TestCase):
    def test_worker_choice_is_not_an_assignment(self):
        cases = [
            ("Fix the boss taking damage twice.", "direct"),
            ("Build a decorative zen garden.", "savi"),
            ("Adjust an existing damage multiplier.", "direct"),
            ("Add a crusher landmark beside a conveyor.", "savi"),
            ("Decide whether Astral or Savi should fix a typo.", "direct"),
            ("Build an arena and integrate custom combat mechanics.", "mixed"),
            ("Investigate a broken checkpoint without changing anything.", "read_only"),
            ("Use Astral to construct a garden.", "direct"),
            ("Use Savi to complete the entire task, fix the crash and build the arena.", "savi"),
            ("Give Savi the whole task. Fix the typo and verify it.", "savi"),
            ("Astral, choose the best worker to build a forest level.", "savi"),
            ("How do I use Savi for game design?", "read_only"),
            ("Build a garden that waters itself.", "savi"),
            ("Create a first playable racing prototype and check the lap flow.", "savi"),
            ("Fix the boss damage in the existing arena.", "direct"),
            ("Astral, decide whether to use Savi or yourself. Fix the typo.", "direct"),
            ("Astral, inspect the code, then have Savi build the level.", "mixed"),
            ("Assign the layout to Savi and the combat to Astral.", "mixed"),
            ("I want a decorative garden near the river.", "savi"),
            ("Polish the arena visuals.", "savi"),
            ("Fix the lighting bug. Polish the arena visuals.", "direct"),
            ("Savi is unavailable. Create a new forest level.", "direct"),
            ("Choose between Astral and Savi for the typo.", "direct"),
            ("Astral, choose the best worker. Investigate the checkpoint.", "read_only"),
        ]
        for request, expected in cases:
            with self.subTest(request=request):
                self.assertEqual(choose_work_route(request).mode, expected)

    def test_references_are_not_instructions(self):
        for request, expected in [
            ('Fix the typo in the text "Use Savi to build a forest".', "direct"),
            ("The previous prompt said ‘Use Astral’. Build a forest.", "savi"),
            ("Savi built the last arena. Fix its performance.", "direct"),
            ("Use Savi's previous work as context and fix the bug.", "direct"),
            ("The last Savi build added a boss. Fix the boss damage.", "direct"),
            ("Build an arena where you can see yourself.", "savi"),
            ("Build a garden with a sign saying “do this yourself”.", "savi"),
            ("Previously I asked Savi to do this. Fix the crash.", "direct"),
            ("The Savi iteration has a bug. Fix the HUD.", "direct"),
        ]:
            with self.subTest(request=request):
                result = choose_work_route(request)
                self.assertNotEqual(result.policy, "explicit")
                self.assertEqual(result.mode, expected)

    def test_unavailable_builder_is_different_from_no_lock_ins(self):
        q = "Build a forest level"
        self.assertEqual(choose_work_route(q, resources=Resources(lock_ins=0)).mode, "savi")
        unavailable = Resources(savi=replace(SAVI, available=False))
        self.assertEqual(choose_work_route(q, resources=unavailable).mode, "direct")


class InspectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = Path(tmp.name).resolve()
        self.repo = self.app / "repo"
        self.repo.mkdir()
        git(self.repo, "init")
        self.source = self.repo / "level.py"
        self.calls = []
        for target in ("astral.objectives.current_quota", "astral.objectives.available_models",
                       "astral.objectives.open_world", "astral.objectives.send_to_dev",
                       "astral.objectives.refresh_world", "astral.savi.inspect_dev_checkout"):
            self.enterContext(patch(target, side_effect=AssertionError(target)))

    def commit(self, implementation):
        self.source.write_text(implementation)
        git(self.repo, "add", "level.py")
        git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Fixture")

    def writer(self, root, prompt, output, timeout, **kwargs):
        self.calls.append("draft")
        self.brief = prompt
        output.write_text(json.dumps({"prompts": ["Construct the assigned layout."]}))
        return ProcessResult(0)

    def report(self, output, **fields):
        data = dict(findings="Inspected level.py", affected_files=["level.py"],
                    proposed_checks=[], remaining_work=[])
        output.write_text(json.dumps(dict(data, **fields)))
        return ProcessResult(0)

    def test_saved_worker_preferences_change_dispatch_and_preserve_explicit_assignment(self):
        self.commit("bounds = (20, 15)\n")
        request = "Polish the arena visuals."
        first = objective(self.app, self.repo, request, self.fail, savi_writer=self.writer)
        historical = dict(get_task(self.app, first).attempts[0])
        self.assertEqual(self.calls, ["draft"])

        def inspect(root, prompt, output, timeout, **kwargs):
            self.calls.append("inspect")
            return self.report(output, question="Which arena appearance should change?")

        save_execution(self.app, "codex", "", "", "", behavior=Behavior(prefer_savi=False))
        task = objective(self.app, self.repo, request, inspect, savi_writer=self.writer)
        self.assertEqual(get_plan(self.app, task).route, "direct")
        save_execution(self.app, "codex", "", "", "", behavior=Behavior(automatic_workers=False))
        task = objective(self.app, self.repo, "Build a large garden.", inspect, savi_writer=self.writer)
        self.assertEqual(get_plan(self.app, task).routing_policy, "configured")
        explicit = objective(self.app, self.repo, "Use Savi to build a large garden.", self.fail,
                             savi_writer=self.writer)
        self.assertEqual(get_plan(self.app, explicit).route, "savi")
        self.assertEqual(self.calls, ["draft", "inspect", "inspect", "draft"])
        self.assertEqual(dict(get_task(self.app, first).attempts[0]), historical)

    def test_historical_expansions_require_both_capabilities_and_ordered_delivery(self):
        self.commit("bounds = (20, 15)\nspawn_limit = bounds\n")
        save_lock_in_balance(self.app, "fixture", 0)

        def inspect(root, prompt, output, timeout, **options):
            self.calls.append("Inspect")
            self.assertIn("work_route", prompt)
            self.assertIn("eight-bot unlock", prompt)
            self.assertIn("Reported Savi Lock-ins 0", prompt)
            self.assertEqual(options["sandbox"], "read-only")
            self.assertIn("spawn_limit = bounds", (root / "level.py").read_text())
            return self.report(output, preparation_ready=True, post_build_checks=["Check pursuit across the gate"],
                work_route=dict(order="savi_first",
                    reason="New connected geometry changes movement and spawn limits.",
                    evidence=["level.py confines spawning to the initial rectangle."],
                    requirements=[
                        dict(capability="integration", scope="Integrate camera, pursuit, spawns and boss behavior after delivery."),
                        dict(capability="construction", scope="Build the lane, loop, gate, landmark and one-use pile.")]))

        for prefix in (DECIDE, ""):
            request = prefix + EXPANSION
            with self.subTest(prefix=prefix):
                candidate = choose_work_route(request)
                self.assertEqual(candidate.mode, "mixed")
                self.assertIn("across connected spaces", candidate.reason)
                self.assertIn("wave timer", candidate.direct_scope)
                self.assertIn("landmark", candidate.savi_scope)
                task = objective(self.app, self.repo, request, inspect, savi_writer=self.writer,
                                 connection_context="@fixture/yard")
                plan = get_plan(self.app, task)
                self.assertEqual(plan.original_objective, request)
                self.assertIn("rectangle", plan.routing_evidence[0])
                self.assertIn("spawn limits", plan.routing_reason)
                self.assertEqual((plan.route, plan.routing_order), ("mixed", "savi_first"))
                self.assertEqual(plan.current.kind, "build")
                self.assertEqual(plan.current.status, "awaiting_savi")
                verify = next(p for p in plan.phases if p.kind == "verify")
                self.assertEqual(verify.dependencies, [plan.current.phase_id])
                self.assertIn("pursuit", verify.deliverable)
                self.assertIn('"objective": "Build the lane', self.brief)
                self.assertEqual(self.calls, ["Inspect", "draft"])
                self.calls.clear()

    def test_same_goal_depends_on_the_actual_implementation(self):
        request = "Add a moving platform to the level."

        def worker(root, prompt, output, timeout, **options):
            self.calls.append(prompt.split()[0])
            if options["sandbox"] == "workspace-write":
                self.source.write_text("moving_platform = True\n")
                return self.report(output)
            self.assertIn("work_route", prompt)
            if "moving_platform" in (root / "level.py").read_text():
                return self.report(output, work_route=dict(requirements=[dict(capability="bounded", scope="Enable the existing switch")],
                    reason="Only the existing switch needs changing.",
                    evidence=["level.py has a disabled platform"]),
                    edit_plan=dict(path="level.py", replacements=[dict(before="False", after="True")]))
            return self.report(output, work_route=dict(requirements=[dict(capability="construction", scope="Build a platform")],
                               reason="The scene needs a new platform.",
                               evidence=["No platform in level.py"]))

        self.commit("empty_scene = True\n")
        first = objective(self.app, self.repo, request, worker, savi_writer=self.writer)
        self.assertEqual(self.calls, ["Inspect", "draft"])
        self.assertEqual(get_plan(self.app, first).route, "savi")
        self.calls.clear()
        self.commit("moving_platform = False\n")
        second = objective(self.app, self.repo, request, worker, savi_writer=self.fail)
        self.assertEqual(self.calls, ["Inspect", "Edit"])
        plan = get_plan(self.app, second)
        self.assertEqual(plan.route, "direct")
        self.assertEqual(plan.routing_evidence, ["level.py has a disabled platform"])
        self.assertIsNone(plan.current)
        self.assertEqual(self.source.read_text(), "moving_platform = True\n")

    def test_mixed_candidate_can_become_one_worker_or_read_only(self):
        self.commit("arena = True\n")
        for mode in ("savi", "direct", "read_only"):
            def worker(root, prompt, output, timeout, **options):
                self.assertEqual(options["sandbox"], "read-only")
                return self.report(output, work_route=dict(mode=mode, reason="One existing prefab covers the mechanics.",
                                                           evidence=["arena = True"]))
            task = objective(self.app, self.repo, "Build an arena and integrate custom combat mechanics.",
                             worker, savi_writer=self.writer if mode == "savi" else self.fail)
            saved = get_task(self.app, task)
            self.assertEqual(saved.plan.route, mode)
            self.assertEqual(json.loads(saved.attempts[0]["work_route"])["mode"], mode)
            pending = [p.kind for p in saved.plan.phases if p.status not in ("completed", "superseded")]
            self.assertEqual("build" in pending, mode == "savi")

    def test_ambiguous_scope_can_become_savi_only_without_an_edit(self):
        self.commit("empty_scene = True\n")
        request = "Astral, choose the best worker. Bring the entrance to life."
        self.assertEqual(choose_work_route(request).mode, "direct")

        def worker(root, prompt, output, timeout, **options):
            self.calls.append("Inspect")
            self.assertEqual(options["sandbox"], "read-only")
            return self.report(output, work_route=dict(reason="A visual pass covers the entire change.",
                evidence=["Scene contains no entrance art."], requirements=[
                    dict(capability="visual", scope="Dress the entryway"),
                    dict(capability="verification", scope="Check visibility")]))

        task = objective(self.app, self.repo, request, worker, savi_writer=self.writer)
        plan = get_plan(self.app, task)
        self.assertEqual(self.calls, ["Inspect", "draft"])
        self.assertEqual(plan.route, "savi")
        self.assertFalse(plan.direct_scope)
        self.assertEqual(plan.savi_scope, "Dress the entryway\nCheck visibility")
        self.assertEqual(plan.current.status, "awaiting_savi")

    def test_explicit_handoff_after_investigation_revises_the_plan(self):
        self.commit("enabled = True\n")

        def investigator(root, prompt, output, timeout, **options):
            return self.report(output)

        task = objective(self.app, self.repo, "Investigate the platform.", investigator, savi_writer=self.fail)
        continue_task(self.app, task, "Use Savi to rebuild the platform.", expected_attempt=1,
                      runner=self.fail, savi_writer=self.writer)
        self.assertEqual(get_plan(self.app, task, 1).route, "read_only")
        self.assertEqual(get_plan(self.app, task).route, "savi")
        self.assertEqual(self.calls, ["draft"])

    def test_invalid_decision_cannot_trigger_a_patch_or_handoff(self):
        self.commit("enabled = False\n")

        def worker(root, prompt, output, timeout, **options):
            self.assertEqual(options["sandbox"], "read-only")
            return self.report(output, work_route=dict(reason="Invalid split", requirements=[
                dict(capability="engineering", scope="Same change"),
                dict(capability="construction", scope="Same change")]),
                edit_plan=dict(path="level.py", replacements=[dict(before="False", after="True")]))

        task = objective(self.app, self.repo, "Improve this entrance.", worker, savi_writer=self.fail)
        saved = get_task(self.app, task)
        self.assertEqual(len(saved.attempts), 1)
        self.assertIn("duplicated", saved.attempts[0]["diagnostic"])
        self.assertEqual(saved.plan.current.status, "awaiting_creator_input")
        self.assertEqual(self.source.read_text(), "enabled = False\n")

    def test_read_only_and_explicit_assignments_cannot_be_overridden(self):
        self.commit("checkpoint = False\n")

        def inspector(root, prompt, output, timeout, **options):
            self.assertEqual(options["sandbox"], "read-only")
            return self.report(output, work_route=dict(mode="direct", reason="Change the checkpoint"),
                               edit_plan=dict(path="level.py", replacements=[dict(before="False", after="True")]))

        task = objective(self.app, self.repo, "Investigate a broken checkpoint without changing anything.",
                         inspector, savi_writer=self.fail)
        self.assertEqual(get_plan(self.app, task).route, "read_only")
        self.assertEqual(get_task(self.app, task).attempts[0]["outcome"], "answered")
        task = objective(self.app, self.repo, 'Savi, build a gate marked "Exit". Astral, integrate the checkpoint.',
                         inspector, savi_writer=self.writer)
        plan = get_plan(self.app, task)
        self.assertEqual(plan.route, "mixed")
        self.assertEqual(plan.routing_order, "savi_first")
        self.assertIn('"Exit"', plan.savi_scope)
        self.assertEqual(self.source.read_text(), "checkpoint = False\n")
        self.assertEqual(self.calls, ["draft"])
        continue_task(self.app, task, "Investigate the checkpoint without changing anything.",
                      expected_attempt=1, runner=inspector, savi_writer=self.fail)
        after = get_plan(self.app, task)
        self.assertEqual(after.current.phase_id, plan.current.phase_id)
        self.assertEqual(after.current.status, "awaiting_savi")

