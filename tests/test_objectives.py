import json
import struct
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.edit import git
from astral.objectives import objective
from astral.models import objective_route, pick_model
from astral.providers import DEFAULT_ASTRA, PROVIDERS, Provider, save_supervisor
from astral.runner import ProcessResult
from astral.savi import PROMPT_SEPARATOR, lock_in_balance, save_lock_in_balance
from astral.tasks import get_task


class ObjectiveTests(unittest.TestCase):
    def exercise(self, request, *, shared=False, blocked=False, timed_out=False, supervisor=None,
                 change_preferences=False, connection_context=None):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            repo = app / "project"
            repo.mkdir()
            (app / ".astral").mkdir()
            (app / ".astral/models.json").write_text('{"everyday_model":"daily","stronger_model":"strong"}')
            source = repo / "button.py"
            source.write_text('label = "Old"\n')
            if shared:
                (repo / "toolbar.py").write_text("import button\n")
            git(repo, "init")
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-m", "Initial")
            calls = []

            def worker(root, prompt, output, timeout, *, sandbox, model):
                stage = prompt.split()[0]
                calls.append((stage, model))
                if change_preferences and len(calls) == 1:
                    from astral.settings import save_execution
                    save_execution(app, "codex", "future-supervisor", "future-worker", "")
                self.assertEqual(sandbox, "workspace-write" if stage == "Edit" else "read-only")
                self.assertEqual(timeout, 600 if stage == "Edit" else 900)
                if timed_out:
                    return ProcessResult(1, timed_out=True, tool_failure="Approval was denied.")
                if blocked:
                    return ProcessResult(1, tool_failure="Codex reported a sandbox startup failure.")
                if stage == "Edit":
                    source.write_text('label = "New"\n')
                output.write_text(json.dumps(dict(findings="Checked button.py", affected_files=["button.py"],
                                                  remaining_work=[], proposed_checks=["syntax"])))
                return ProcessResult(0)

            if supervisor:
                save_supervisor(app, *supervisor)
            adapter = Provider("Claude Code", worker, "sonnet")
            with patch.dict(PROVIDERS, {"claude": adapter}):
                task_id = objective(app, repo, request, runner=worker, connection_context=connection_context)
            saved = get_task(app, task_id)
            self.assertEqual(saved.task["prompt"], request)
            self.assertEqual([a["objective_stage"] for a in saved.attempts], [c[0] for c in calls])
            return calls, saved.attempts

    def test_small_edit(self):
        calls, attempts = self.exercise('Change "Old" to "New" in button.py')
        self.assertEqual(calls, [("Edit", "daily")])
        self.assertEqual(attempts[-1]["outcome"], "success")
        self.assertIn("Python syntax", attempts[-1]["diagnostic"])

    def test_explicit_astral_request_edits_instead_of_preparing_a_spawn_brief(self):
        calls, attempts = self.exercise('Please change "Old" to "New" in button.py yourself.',
                                        connection_context="@example/game")
        self.assertEqual(calls, [("Inspect", "daily"), ("Edit", "daily")])
        self.assertEqual(attempts[-1]["outcome"], "success")
        self.assertIn("Savi handoff bypassed", attempts[0]["model_reason"])

    def test_shared_dependency(self):
        calls, attempts = self.exercise('Change "Old" to "New" in button.py', shared=True)
        self.assertEqual(calls, [("Edit", "daily"), ("Review", DEFAULT_ASTRA)])
        self.assertIn("Shared dependencies", attempts[-1]["model_reason"])
        self.assertIn("toolbar.py", attempts[-1]["diagnostic"])
        self.assertIn('+label = "New"', attempts[0]["diff"])

    def test_inspection_simplifies_scope(self):
        calls, attempts = self.exercise('Investigate the UI and change "Old" to "New"')
        self.assertEqual(calls, [("Inspect", "daily"), ("Edit", "daily")])
        self.assertIn("narrowed", attempts[-1]["model_reason"])
        self.assertEqual(attempts[-1]["outcome"], "success")

    def test_running_objective_keeps_its_preference_snapshot(self):
        calls, _ = self.exercise('Investigate the UI and change "Old" to "New"', change_preferences=True)
        self.assertEqual(calls, [("Inspect", "daily"), ("Edit", "daily")])

    def test_sandbox_failure_stops(self):
        calls, attempts = self.exercise('Change "Old" to "New" in button.py', blocked=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(attempts[-1]["outcome"], "blocked")
        self.assertIn("sandbox", attempts[-1]["diagnostic"])

    def test_inspection_timeout_is_reported_ahead_of_approval_warning(self):
        calls, attempts = self.exercise("Investigate the best approach", timed_out=True)
        self.assertEqual(calls, [("Inspect", "daily")])
        self.assertTrue(attempts[-1]["diagnostic"].startswith("Codex reached the 15-minute inspect timeout."))

    def test_selectable_claude_supervisor_leaves_edit_with_worker(self):
        calls, attempts = self.exercise('Investigate the UI and change "Old" to "New"',
                                        supervisor=("claude", "claude-custom"))
        self.assertEqual(calls, [("Inspect", "claude-custom"), ("Edit", "daily")])
        self.assertIn("Supervisor: Claude Code", attempts[0]["model_reason"])

    def test_catalog_routing_prefers_available_models_by_capability(self):
        catalog = ("gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-luna", "gpt-6.2-sol", "gpt-6.1-terra")
        self.assertEqual(pick_model(catalog, objective_route("Edit", "Fix a typo")), "gpt-6-luna")
        self.assertEqual(pick_model(catalog, objective_route("Inspect", "Inspect the checkpoint flow")), "gpt-6-luna")
        self.assertEqual(pick_model(catalog, objective_route("Inspect", "Review the screenshot")), "gpt-6.1-terra")
        self.assertEqual(pick_model(catalog, objective_route("Review", "Review cross-system behavior")), "gpt-6.2-astra")
        self.assertEqual(pick_model(("gpt-6.2-sol",), "focused"), "gpt-6.2-sol")

    def test_savi_brief_persists_without_a_model_call(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            updates = []
            with patch("astral.savi.saved_worlds", return_value={"@example/park"}):
                task_id = objective(app, None, "Design a cooperative quest for two players",
                                    runner=self.fail, notify=updates.append)
            attempt = get_task(app, task_id).attempts[0]
            self.assertEqual(attempt["outcome"], "handoff_recommended")
            self.assertIsNone(attempt["requested_model"])
            self.assertEqual(attempt["savi_world"], "@example/park")
            self.assertIn("cooperative quest for two players", attempt["final_answer"])
            self.assertIn("Savi brief is ready to copy", updates[-1])

    def test_savi_handoff_uses_explicit_world(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            task_id = objective(app, None, "Ask Savi to redesign the spawn area in @example/new",
                                runner=self.fail, connection_context="@example/old")
            attempt = get_task(app, task_id).attempts[0]
            brief = attempt["final_answer"]
            self.assertEqual(attempt["savi_world"], "@example/new")
            self.assertNotIn("Target world:", brief)
            self.assertNotIn("@example/old", brief)

    def test_linked_spawn_code_edit_stays_on_codex(self):
        calls, _ = self.exercise('Change "Old" to "New" in button.py for the Spawn world')
        self.assertEqual(calls, [("Edit", "daily")])

    def test_spawn_parkour_defaults_to_regular_savi(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            save_lock_in_balance(app, "@creator", 1)
            task_id = objective(app, None, "Vary the jumps in the @example/park parkour", runner=self.fail)
            attempt = get_task(app, task_id).attempts[0]
            self.assertEqual(attempt["outcome"], "handoff_recommended")
            self.assertNotIn("/lock-in", attempt["final_answer"])
            self.assertEqual(lock_in_balance(app).remaining, 1)

    def test_large_spawn_build_uses_reported_balance_and_reference_names(self):
        request = "Overhaul terrain, multiplayer matchmaking, and progression in @example/park"
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            reference = app / "references" / "layout.png"
            unknown_id = objective(app, None, request, runner=self.fail)
            self.assertIn("Check the remaining count", get_task(app, unknown_id).attempts[0]["diagnostic"])
            for remaining in (0, 2):
                save_lock_in_balance(app, "@example", remaining)
                task_id = objective(app, None, request, runner=self.fail, images=(reference,))
                attempt = get_task(app, task_id).attempts[0]
                first, = attempt["final_answer"].split(PROMPT_SEPARATOR)
                self.assertEqual(first.startswith("/lock-in "), remaining > 0)
                self.assertNotIn("layout.png", first)
                self.assertIn("layout.png", attempt["savi_attachments"])
                self.assertNotIn(str(app), attempt["final_answer"])
                self.assertIn("Build any missing prerequisites", first)
                self.assertIn(f"reported {remaining}", attempt["diagnostic"])
                self.assertEqual(lock_in_balance(app).remaining, remaining)

    def test_savi_builds_voxel_flower_brief_and_saves_generated_png(self):
        request = ("I need you to create a brief for savi to make a flower in the waiting area, "
                   "provide a referance image too for savi to use remember it needs to follow the worlds voxel design")
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            task_id = objective(app, None, request, runner=self.fail, connection_context="@example/park")
            history = get_task(app, task_id)
            attempt = history.attempts[0]
            self.assertEqual(history.task["prompt"], request)
            brief = attempt["final_answer"]
            self.assertNotIn("create a brief for savi", brief.lower())
            self.assertIn("Match the world's existing voxel scale", brief)
            self.assertIn("edge of the waiting area", brief)
            self.assertIn("Player Mode checks", brief)
            path, = map(Path, json.loads(attempt["savi_references"]))
            self.assertNotIn(path.name, brief)
            self.assertIn(path.name, attempt["savi_attachments"])
            self.assertEqual(path.parent.name, task_id)
            data = path.read_bytes()
            self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(struct.unpack(">II", data[16:24]), (480, 480))

    def test_savi_drafts_distinct_bridge_concepts_and_records_usage(self):
        calls = []

        def writer(root, prompt, output, timeout, **options):
            calls.append(options)
            self.assertIn("bridge across the ravine", prompt)
            output.write_text(json.dumps({
                "prompts": ["Build a narrow stone bridge with a passing bay at the midpoint.",
                            "In Player Mode, verify that two players can pass without falling."],
                "references": [
                    {"blocks": [[0, 0, 0, "88aa99"], [1, 0, 0, "88aa99"], [0, 0, 1, "99ccee"]],
                     "prompt_numbers": [1], "purpose": "shape the stone bridge."},
                    {"blocks": [[0, 0, 0, "aa6666"], [0, 0, 1, "55ccee"]],
                     "prompt_numbers": [2], "purpose": "check player clearance."},
                    {"blocks": [[99, 0, 0, "000000"]], "prompt_numbers": [1], "purpose": "compare bridge details."},
                ],
            }), encoding="utf-8")
            return ProcessResult(0, actual_model="gpt-test", usage={"output_tokens": 212})

        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            task_id = objective(app, None, "Add a bridge across the ravine in voxel style",
                                runner=self.fail, connection_context="@example/park", savi_writer=writer)
            attempt = get_task(app, task_id).attempts[0]
            self.assertEqual(calls, [{"sandbox": "read-only", "model": None, "images": ()}])
            self.assertIn("passing bay", attempt["final_answer"])
            self.assertEqual(attempt["actual_model"], "gpt-test")
            self.assertEqual(json.loads(attempt["token_usage"]), {"output_tokens": 212})
            files = list(map(Path, json.loads(attempt["savi_references"])))
            self.assertEqual(len(files), 2)
            self.assertNotEqual(files[0].read_bytes(), files[1].read_bytes())

    def test_savi_zen_garden_requests_non_voxel_image(self):
        request = "Write a brief for Savi for a Zen garden and create a reference image in ink wash style"

        def writer(root, prompt, output, timeout, **options):
            self.assertIn("ink wash style", prompt)
            output.write_text(json.dumps({
                "prompts": ["Build a quiet Zen garden with raked gravel and an accessible viewing path."],
                "image_prompts": [{"prompt": "Ink wash landscape with moss, gravel and a viewing path.",
                                   "viewpoint": "Elevated wide view that shows the full path",
                                   "orientation": "The path leads from the lower foreground into the garden",
                                   "prompt_numbers": [1], "purpose": "lay out the gravel and viewing path."}],
                "references": [],
            }), encoding="utf-8")
            return ProcessResult(0)

        with tempfile.TemporaryDirectory() as temp, patch("astral.savi.generate_reference", return_value=True) as generator:
            app = Path(temp)
            task_id = objective(app, None, request, runner=self.fail, connection_context="@example/park", savi_writer=writer)
            path, image_prompt = generator.call_args.args
            self.assertEqual(path.name, "savi-reference-1.png")
            self.assertIn("Ink wash", image_prompt)
            self.assertIn("Elevated wide view", image_prompt)
            attempt = get_task(app, task_id).attempts[0]
            self.assertIn("raked gravel", attempt["final_answer"])
            self.assertEqual(json.loads(attempt["savi_references"]), [str(path)])

    def test_savi_drafter_receives_reference_document(self):
        from astral.references import Reference

        def writer(root, prompt, output, timeout, **kwargs):
            self.assertIn("Use two stone lanterns at the entrance", prompt)
            output.write_text(json.dumps({
                "prompts": ["Build the garden with two stone lanterns at the entrance."],
                "image_prompts": [],
            }), encoding="utf-8")
            return ProcessResult(0)

        with tempfile.TemporaryDirectory() as folder:
            task_id = objective(Path(folder), None, "Ask Savi to build a garden using the attached plan",
                                runner=self.fail, savi_writer=writer, connection_context="@example/park",
                                references=(Reference("plan.md", "Use two stone lanterns at the entrance"),))
            attempt = get_task(Path(folder), task_id).attempts[0]
            self.assertIn("plan.md", attempt["reference_context"])
            self.assertIn("two stone lanterns", attempt["final_answer"])

    def test_explicit_savi_prompts_bypass_inspection_despite_reported_filenames(self):
        request = ("This was Savi's response from the last prompt:\n"
                   "The first milestone passed. All numbers are in design.md.\n\n"
                   "I have attached an updated reference file. I need the next set of prompts for Savi, "
                   "no lockins remaining.")
        def writer(root, prompt, output, timeout, **kwargs):
            output.write_text(json.dumps({"prompts": ["Savi, playtest the next encounter in dev."],
                                          "image_prompts": [], "lock_in": {"recommended": False}}))
            return ProcessResult(0)
        with tempfile.TemporaryDirectory() as folder, patch("astral.objectives.open_world", side_effect=AssertionError("Unexpected repo inspection")):
            save_lock_in_balance(Path(folder), "example", 1)
            task_id = objective(Path(folder), None, request, runner=self.fail, savi_writer=writer,
                                connection_context="@example/mutant")
            attempt = get_task(Path(folder), task_id).attempts[-1]
            self.assertEqual(attempt["objective_stage"], "Savi handoff")
            self.assertEqual(attempt["outcome"], "handoff_recommended")
            self.assertFalse(attempt["final_answer"].startswith("/lock-in"))
            self.assertEqual(lock_in_balance(Path(folder), "example").remaining, 0)

    def test_savi_preserves_creator_facing_when_draft_disagrees(self):
        request = "Prepare a brief for Savi and provide a reference image of a dog facing left in side profile."

        def writer(root, prompt, output, timeout, **options):
            output.write_text(json.dumps({
                "prompts": ["Build the decorative dog."],
                "image_prompts": [{"prompt": "A friendly dog facing right in soft afternoon light.",
                                   "viewpoint": "Side profile", "orientation": "Dog facing right",
                                   "prompt_numbers": [1], "purpose": "shape the dog silhouette."}],
                "references": [],
            }), encoding="utf-8")
            return ProcessResult(0)

        with tempfile.TemporaryDirectory() as temp, patch("astral.savi.generate_reference", return_value=True) as generator:
            objective(Path(temp), None, request, runner=self.fail,
                      connection_context="@example/park", savi_writer=writer)
            image_prompt = generator.call_args.args[1]
            self.assertIn("dog facing left in side profile", image_prompt.split("Visual concept:")[0])
            self.assertIn("as seen by the viewer", image_prompt)
            self.assertIn("highest priority", image_prompt)
            self.assertNotIn("dog facing right", image_prompt)
            self.assertIn("Chosen subject orientation: Dog facing left", image_prompt)

    def test_savi_chooses_useful_composition_for_vague_image_request(self):
        def writer(root, prompt, output, timeout, **options):
            self.assertIn("Choose a concrete camera angle", prompt)
            output.write_text(json.dumps({
                "prompts": ["Build a dog sculpture that players can recognize from the path."],
                "image_prompts": [{
                    "prompt": "A dog sculpture on a neutral background, facing left.",
                    "viewpoint": "Eye-level three-quarter view with the whole animal visible",
                    "orientation": "Dog facing right with its nose toward the right edge",
                    "prompt_numbers": [1], "purpose": "shape the full-body dog sculpture.",
                }],
            }), encoding="utf-8")
            return ProcessResult(0)

        with tempfile.TemporaryDirectory() as temp, patch("astral.savi.generate_reference", return_value=True) as generator:
            objective(Path(temp), None, "Ask Savi for a dog sculpture and include a reference image.",
                      runner=self.fail, connection_context="@example/park", savi_writer=writer)
            image_prompt = generator.call_args.args[1]
            self.assertIn("Eye-level three-quarter view with the whole animal visible", image_prompt)
            self.assertIn("nose toward the right edge", image_prompt)
            self.assertNotIn("facing left", image_prompt)

    def test_savi_reports_an_unsupported_reference_request(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            task_id = objective(app, None, "Write a brief for Savi to redesign the HUD and generate a reference image",
                                runner=self.fail, connection_context="@example/park")
            attempt = get_task(app, task_id).attempts[0]
            self.assertIn("No reference image was returned", attempt["diagnostic"])
            self.assertEqual(json.loads(attempt["savi_references"]), [])

    def test_blocked_spawn_inspection_resumes_with_reference_and_bounded_layout(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            world = app / ".astral/worlds/example/park"
            world.mkdir(parents=True)
            (world / "AGENTS.md").write_text("Read https://www.spawn.co/core/_/page before editing.")
            trail = world / "trail.yml"
            trail.write_text("".join(
                f"hop{i}:\n  hop: {{ kind: {5 if i == 4 else 0}, n: {i} }}\n  at: [1, {i}, 2, 0]\n"
                for i in range(7)
            ))
            git(world, "init")
            git(world, "add", ".")
            git(world, "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-m", "Initial")
            with patch("astral.spawn_layout.fetch_reference", side_effect=ValueError("Reference unavailable")):
                task_id = objective(app, world, "Vary the parkour gaps and keep the jump pads", runner=self.fail)
            saved = get_task(app, task_id)
            self.assertEqual(saved.attempts[-1]["outcome"], "blocked")
            self.assertEqual(git(world, "status", "--porcelain"), b"")

            def inspect(root, prompt, output, timeout, *, sandbox, model):
                self.assertEqual(sandbox, "read-only")
                self.assertIn("--- BEGIN SPAWN REFERENCE ---\nReference text\n--- END SPAWN REFERENCE ---", prompt)
                self.assertIn("Do not retrieve it again", prompt)
                self.assertNotIn("spawn-reference.txt", prompt)
                output.write_text(json.dumps(dict(findings="One ordinary block can move.",
                    affected_files=["trail.yml"], remaining_work=[], proposed_checks=["Player Mode"],
                    layout_edits=[dict(block="hop2", field="at", before=[1, 2, 2, 0], after=[1, 2.25, 2, 0])])))
                return ProcessResult(0)

            with patch("astral.spawn_layout.fetch_reference", return_value="Reference text"):
                self.assertEqual(objective(app, None, saved.task["prompt"], task_id=task_id, resume=True,
                                           runner=inspect), task_id)
            attempts = get_task(app, task_id).attempts
            self.assertEqual(len(attempts), 2)
            self.assertEqual(attempts[-1]["outcome"], "needs_review")
            self.assertIn("playtest pending", attempts[-1]["verification"])
            self.assertIn("+  at: [1, 2.25, 2, 0]", attempts[-1]["diff"])

            from astral.spawn_layout import plan_layout

            git(world, "add", "trail.yml")
            git(world, "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-m", "Local edit")
            before = trail.read_bytes()
            with self.assertRaisesRegex(ValueError, "protected block"):
                plan_layout(world, [dict(block="hop5", field="at", before=[1, 5, 2, 0], after=[1, 5.25, 2, 0])])
            self.assertEqual(trail.read_bytes(), before)

    def test_spawn_spacing_uses_local_movement_settings_without_runner(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            world = app / ".astral/worlds/example/park"
            world.mkdir(parents=True)
            (world / "walk.js").write_text("const WALK = 4.3;\nconst FALL = 32;\n")
            (world / "match.yml").write_text("match:\n    jumpHeight: { value: 1.25, min: 0.5 }\n")
            (world / "trail.yml").write_text("".join(
                f"hop{i}:\n  hop: {{ kind: 0, n: {i} }}\n  at: [1, {i * 3}, 2, 0]\n  size: [1.7, 1, 1.7]\n"
                for i in range(8)
            ))
            git(world, "init")
            git(world, "add", ".")
            git(world, "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-m", "Initial")
            task = objective(app, world, "Vary the parkour spacing", runner=self.fail)
            result = get_task(app, task).attempts[-1]
            self.assertEqual(result["objective_stage"], "Trail spacing")
            self.assertIn("playtest pending", result["verification"])
            self.assertIn("trail.yml", result["diff"])
