"""Exercise copyable handoffs with temporary game state and fake providers."""

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.budget import ExecutionBudget
from astral.edit import git
from astral.objectives import objective
from astral.recall import select_evidence
from astral.references import Reference
from astral.replay import continue_task
from astral.runner import ProcessResult
from astral.savi import PROMPT_SEPARATOR, handoff_image_paths, record_handoff, save_lock_in_balance
from astral.savi_assets import image_purpose
from astral.savi_image import write_flower_reference
from astral.spawn_workspace import DevRef
from astral.storage import active_world, connect
from astral.tasks import get_task
from astral.workers import WorkRoute


WORLD = "@fixture/garden"


def reply(output, prompts, **fields):
    output.write_text(json.dumps(dict(fields, prompts=prompts)), encoding="utf-8")
    return ProcessResult(0)


def step(text, **phase):
    return {"text": text, "phase": phase}


class ConstructionBriefTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.app = Path(directory).resolve()
        self.baseline = self.enterContext(patch("astral.savi._baseline", return_value=None))
        self.generate = self.enterContext(patch("astral.savi.generate_reference", side_effect=self.fake_image))

    @staticmethod
    def fake_image(path, prompt, **kwargs):
        write_flower_reference(path)
        return True

    def record(self, scope, writer, **options):
        return record_handoff(self.app, None, scope, "Temporary fixture", WORLD, lambda _: None,
                              writer=writer, **options)

    def save_scene(self, repo, content):
        (repo / "scene.json").write_text(content, encoding="utf-8")
        git(repo, "add", "scene.json")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Fixture scene")
        revision = git(repo, "rev-parse", "HEAD").decode().strip()
        self.baseline.return_value = DevRef(WORLD, "Codex", "@@fixture", revision)
        return revision

    def test_tight_budget_conditions_missing_specialist_check_in_one_call(self):
        feature = "starter_specialist_combat_interactions"
        text = "Tune specialist combat. If the runner exists, test its speed."

        def writer(root, prompt, output, timeout, **kwargs):
            return reply(output, [step(text, requires=[feature], check_in_dev=[feature, "runner"])])

        budget = ExecutionBudget("standard", 35, 15, True)
        with patch.object(ExecutionBudget, "for_scope", return_value=budget):
            task = get_task(self.app, self.record("Tune specialist combat", writer))
        saved = task.attempts[-1]
        self.assertEqual(saved["model_calls"], 1)
        self.assertEqual(saved["outcome"], "handoff_recommended")
        self.assertIn('check if dev contains the following features: "starter specialist combat interactions"',
                      saved["final_answer"])
        self.assertIn(text, saved["final_answer"])
        self.assertEqual(saved["final_answer"].count("runner"), 1)
        self.assertNotIn(feature, saved["final_answer"])
        self.assertIn(feature, task.plan.current.handoff.prompts[0]["check_in_dev"])

    def test_tight_budget_preserves_validation_error_and_stop_reason(self):
        def writer(root, prompt, output, timeout, **kwargs):
            return reply(output, [])

        budget = ExecutionBudget("standard", 36, 15, True)
        with patch.object(ExecutionBudget, "for_scope", return_value=budget):
            task = get_task(self.app, self.record("Build the runner", writer))
        saved = task.attempts[-1]
        self.assertEqual(saved["model_calls"], 1)
        for field in ("diagnostic", "final_answer"):
            self.assertIn("prompts must contain", saved[field])
            self.assertIn("allowance is too low", saved[field])

    def test_tight_budget_recovers_runner_before_requesting_retry(self):
        def writer(root, prompt, output, timeout, **kwargs):
            return reply(output, [step("Tune the runner speed.", requires=["runner"],
                                       verified_existing=["runner"],
                                       existing_evidence={"runner": {"path": "scene.json", "anchor": "runner"}})])

        budget = ExecutionBudget("standard", 36, 15, True)
        with patch.object(ExecutionBudget, "for_scope", return_value=budget):
            task = get_task(self.app, self.record("Tune the runner", writer))
        saved = task.attempts[-1]
        self.assertEqual(saved["model_calls"], 1)
        self.assertEqual(saved["outcome"], "handoff_recommended")
        self.assertIn("pause the steps", saved["final_answer"])
        self.assertEqual(task.plan.current.handoff.prompts[0]["check_in_dev"], ["runner"])

    def test_repeated_unverified_runner_becomes_a_dev_check(self):
        calls = []

        def writer(root, prompt, output, timeout, **kwargs):
            calls.append(prompt)
            if len(calls) == 2:
                self.assertIn("'runner' lacks current tracked evidence", prompt)
                self.assertIn("Remove unsupported IDs", prompt)
            return reply(output, [
                step("Tune the runner speed.", requires=["runner"], verified_existing=["runner"],
                     existing_evidence={"runner": {"path": "scene.json", "anchor": "runner"}}),
                step("Test the runner speed in the arena.", requires=["runner"]),
            ], stage_reason="Check movement before the arena test.")

        task = get_task(self.app, self.record("Tune and test the runner", writer))
        self.assertEqual(len(calls), 2)
        self.assertEqual(task.attempts[-1]["outcome"], "handoff_recommended")
        self.assertEqual(task.attempts[-1]["final_answer"].count("pause the steps"), 2)
        for phase in task.plan.current.handoff.prompts:
            self.assertEqual(phase["check_in_dev"], ["runner"])
            self.assertFalse(phase.get("verified_existing"))

    def test_recovery_cannot_condition_away_a_later_build(self):
        def writer(root, prompt, output, timeout, **kwargs):
            return reply(output, [
                step("Test the runner.", requires=["runner"], verified_existing=["runner"],
                     existing_evidence={"runner": {"path": "scene.json", "anchor": "runner"}}),
                step("Build the runner.", provides=["runner"]),
            ])

        task = get_task(self.app, self.record("Build and test the runner", writer))
        self.assertEqual(task.attempts[-1]["outcome"], "brief_failed")
        self.assertIn("before it is built", task.attempts[-1]["diagnostic"])

    def test_planned_boss_must_build_first_and_installed_boss_can_be_reused(self):
        repo = self.app / ".astral/worlds/fixture/garden"
        repo.mkdir(parents=True)
        git(repo, "init")
        git(repo, "remote", "add", "origin", f"https://git.spawn.co/{WORLD}.git")
        first_revision = self.save_scene(repo, '{"planned": ["boss"], "objects": []}')
        found = step("Connect the lift to the boss defeat and test the unlock in Player Mode.",
                     requires=["boss"], verified_existing=["boss"],
                     existing_evidence={"boss": {"path": "scene.json", "anchor": '"boss"'}})
        ordered = [step("Build the boss in the final chamber. Check that it spawns.", provides=["boss"]),
                   step("Build the lift and connect it to the boss defeat. Defeat the boss to test the unlock.",
                        requires=["boss"], provides=["lift"])]
        calls = []

        def writer(root, prompt, output, timeout, **kwargs):
            self.assertEqual(root, repo)
            calls.append(prompt)
            if len(calls) == 2:
                self.assertIn("lacks current tracked evidence", prompt)
                return reply(output, ordered, stage_reason="Verify the encounter before connecting the exit.")
            return reply(output, [found])

        first = get_task(self.app, self.record("Establish the boss encounter, then connect the lift", writer))
        self.assertEqual(first.attempts[-1]["final_answer"].split(PROMPT_SEPARATOR), [item["text"] for item in ordered])
        handoff = first.plan.current.handoff
        self.assertEqual(handoff.state_revision, first_revision)
        self.assertEqual(handoff.prompts[1]["requires"], ["boss"])
        self.assertEqual(first.plan.current.status, "awaiting_savi")
        second_revision = self.save_scene(repo, '{"objects": [{"kind": "boss", "enabled": true}]}')
        second = get_task(self.app, self.record("Connect the lift to the boss defeat", writer))
        self.assertEqual(second.attempts[-1]["final_answer"], found["text"])
        self.assertEqual(second.plan.current.handoff.state_revision, second_revision)
        self.assertEqual(second.plan.current.handoff.prompts[0]["verified_existing"], ["boss"])
        self.assertEqual(len(calls), 3)

    def test_mixed_brief_uses_construction_scope_and_inlines_design_after_repair(self):
        scope = "Build the two moss garden platforms and the bridge between them"
        direct = "Integrate player checkpoints and maintain the dev deployment pipeline"
        saved_route = WorkRoute("mixed", "Fixture split", direct, scope, order="savi_first")
        calls = []

        def writer(root, prompt, output, timeout, **kwargs):
            calls.append(prompt)
            self.assertIn(f'"construction_scope": "{scope}"', prompt)
            self.assertIn(f'"astral_scope_excluded_from_brief": "{direct}"', prompt)
            self.assertIn("Bridge clear width is 3 metres", prompt)
            self.assertNotIn("Inspect the checkout and check any integration edits", prompt)
            if len(calls) == 1:
                return reply(output, ["Build the bridge. Ask Astral to integrate the checkpoints."])
            self.assertIn("Remove delegation, Astral communications and workflow instructions", prompt)
            return reply(output, ["Build two moss-covered platforms and join them with a stone bridge. "
                                  "Keep the bridge 3 metres clear between the rails and walk it in Player Mode."])

        task = self.record(scope + " and " + direct, writer, work_route=saved_route,
                           references=(Reference("garden-design.md", "Bridge clear width is 3 metres. Use stone."),))
        saved = get_task(self.app, task)
        self.assertIn("3 metres clear", saved.attempts[-1]["final_answer"])
        self.assertNotIn("checkpoints", saved.attempts[-1]["final_answer"])
        self.assertNotIn("garden-design.md", saved.attempts[-1]["final_answer"])
        self.assertEqual(next(p for p in saved.plan.phases if p.kind == "verify").deliverable, direct)
        self.generate.assert_not_called()

    def test_reorder_garden_construction_and_keep_images_with_their_build_steps(self):
        soil = step("Shape the courtyard and lay a continuous stone path.", provides=["courtyard"])
        water = step("Build the koi pond and plant soft grasses around it.", provides=["koi pond"])
        joined = step("Join the courtyard path to the koi pond. Walk the complete loop.",
                      requires=["courtyard", "koi pond"], provides=["loop"])
        scene = {"prompt": "Naturalistic landscape architecture concept for a quiet zen garden, soft daylight, moss and stone",
                 "viewpoint": "Overhead plan showing the whole courtyard and continuous footpath",
                 "orientation": "Entrance at the bottom edge, path winding north",
                 "prompt_numbers": [1], "purpose": "Follow the placement and route of the courtyard path."}
        pond = {"prompt": "Naturalised koi pond with grasses and layered stone, realistic water and gentle daylight",
                "viewpoint": "Eye-level three-quarter view from the footpath", "orientation": "Pond in the right half",
                "prompt_numbers": [2], "purpose": "Use the pond edge and grasses to shape the water feature."}
        correction = "Build the koi pond before the courtyard so its waterline sets the path height. Keep both image concepts."
        calls = []

        def writer(root, prompt, output, timeout, **kwargs):
            calls.append(prompt)
            if len(calls) == 1:
                return reply(output, [soil, water, joined], image_prompts=[scene, pond],
                             stage_reason="Check the two distinct construction areas before joining the loop.")
            self.assertIn(correction, prompt)
            self.assertIn("Previous draft and construction plan", prompt)
            self.assertIn("Follow the placement and route of the courtyard path.", prompt)
            revised_soil = step("Shape the courtyard around the koi pond. Set the path height from its waterline.",
                                requires=["koi pond"], provides=["courtyard"])
            if len(calls) == 2:
                return reply(output, [revised_soil, water, joined])
            self.assertIn("requires koi pond before it is built", prompt)
            return reply(output, [water, revised_soil, joined], image_prompts=[
                dict(scene, prompt_numbers=[2]), dict(pond, prompt_numbers=[1])],
                stage_reason="The pond sets the height for construction of the courtyard path.")

        task = self.record("Build a naturalistic zen garden from scratch with a courtyard and koi pond. "
                           "Generate two visual references.", writer)
        continue_task(self.app, task, correction, expected_attempt=1, savi_writer=writer, runner=self.fail)
        first, revised = get_task(self.app, task).attempts
        paths = handoff_image_paths(first)
        self.assertEqual(handoff_image_paths(revised), paths)
        self.assertEqual(self.generate.call_count, 2)
        self.assertIn("Overhead plan", self.generate.call_args_list[0].args[1])
        self.assertIn("Naturalistic landscape", self.generate.call_args_list[0].args[1])
        assignments = {item["path"]: item["prompt_numbers"] for item in json.loads(revised["savi_attachments"])}
        self.assertEqual([assignments[path] for path in paths], [[2], [1]])
        self.assertIn("path", image_purpose(revised["savi_attachments"], paths[0]))
        self.assertTrue(revised["final_answer"].startswith(water["text"]))
        self.assertIn(correction, select_evidence(self.app, None, WORLD, "Change the koi pond path",
                                                  follow_up=False, reuse_reference=False)[2])
        self.assertNotIn(correction, select_evidence(self.app, None, "@fixture/other", "Change the koi pond path",
                                                     follow_up=False, reuse_reference=False)[2])

    def test_focused_decor_and_selected_accounts_balance(self):
        active_world(self.app, WORLD)
        save_lock_in_balance(self.app, "fixture", 0)
        save_lock_in_balance(self.app, "other", 4)

        def writer(root, prompt, output, timeout, **kwargs):
            self.assertIn('"reported_lock_ins": 0', prompt)
            return reply(output, ["Place one low stone lantern to the left of the garden entrance. "
                                  "Keep the path clear."], lock_in={"recommended": True, "reason": "Major work"})

        task = objective(self.app, None, "Ask Savi to add a decorative stone lantern. Use a Lock-in.",
                         runner=self.fail, savi_writer=writer)
        saved = get_task(self.app, task).attempts[-1]
        self.assertEqual(saved["savi_world"], WORLD)
        self.assertNotIn(PROMPT_SEPARATOR, saved["final_answer"])
        self.assertNotIn("/lock-in", saved["final_answer"])
        self.assertIn("reported 0", saved["diagnostic"])
        self.generate.assert_not_called()

    def test_stale_positive_balance_has_no_activation_marker(self):
        save_lock_in_balance(self.app, "fixture", 3)
        with closing(connect(self.app)) as db, db:
            db.execute("UPDATE savi_creator_balances SET checked_at='2001-01-01'")
        task = self.record("Build the arena from scratch", lambda root, prompt, output, timeout, **kwargs:
                           reply(output, ["Build the arena and check the entrance, spawn, and exit."]))
        saved = get_task(self.app, task).attempts[-1]
        self.assertFalse(saved["final_answer"].startswith("/lock-in"))
        self.assertIn("older than seven days", saved["diagnostic"])

    def test_balance_reported_during_drafting_overrides_the_model_recommendation(self):
        save_lock_in_balance(self.app, "fixture", 1)

        def writer(root, prompt, output, timeout, **kwargs):
            self.assertIn('"reported_lock_ins": 1', prompt)
            save_lock_in_balance(self.app, "fixture", 0)
            return reply(output, ["Build the arena and check the spawn and exit."],
                         lock_in={"recommended": True, "reason": "Initial game foundation"})

        saved = get_task(self.app, self.record("Build the arena from scratch", writer)).attempts[-1]
        self.assertFalse(saved["final_answer"].startswith("/lock-in"))
        self.assertIn("reported 0", saved["diagnostic"])
