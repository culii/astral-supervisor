"""Authenticated preflight simulated with a local Git server and fake workers."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from astral.edit import git
from astral.objectives import objective
from astral.replay import replay_task
from astral.runner import ProcessResult
from astral.spawn import Identity, SpawnError
from astral.spawn_workspace import refresh_world
from astral.tasks import get_task


class SpawnPreflightTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name).resolve()
        self.server = self.app / "server"
        self.server.mkdir()
        git(self.server, "init", "-b", "main")
        (self.server / "game.js").write_text('const stage = 1;\nconst label = "Old";\n')
        (self.server / "AGENTS.md").write_text("Read `spawn ref` in full before writing.")
        (self.server / ".gitignore").write_text("private.cache\n")
        self.commit(self.server, "Initial dev")
        self.repo = self.app / ".astral/worlds/owner/world"
        self.repo.parent.mkdir(parents=True)
        git(self.app, "clone", str(self.server), str(self.repo))
        self.remote = "https://git.spawn.co/@owner/world.git"
        git(self.repo, "remote", "set-url", "origin", self.remote)
        self.before = git(self.repo, "rev-parse", "HEAD").decode().strip()
        (self.server / "game.js").write_text('const stage = 2;\nconst label = "Old";\n')
        self.commit(self.server, "Stage 2 now on dev")
        self.current = git(self.server, "rev-parse", "HEAD").decode().strip()
        accounts = [("Codex", Identity("@@fixture", {"@owner/world": "editor"}), self.app / "private/token")]
        self.enterContext(patch("astral.spawn_workspace.verified_accounts", return_value=accounts))
        self.transport = self.enterContext(patch("astral.spawn_workspace.spawn_git", side_effect=self.network))

    def commit(self, repo, message):
        git(repo, "add", ".")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", message)

    def network(self, args, token, username):
        self.assertEqual(username, "fixture")
        self.assertNotIn(str(token), args)
        command = ["git", *[str(self.server) if arg == self.remote else arg for arg in args]]
        return subprocess.run(command, capture_output=True)

    def test_refresh_fast_forwards_and_is_repeatable(self):
        note = refresh_world(self.app, self.repo)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").decode().strip(), self.current)
        self.assertEqual(git(self.repo, "rev-parse", "origin/main").decode().strip(), self.current)
        self.assertEqual(git(self.repo, "status", "--porcelain"), b"")
        self.assertIn(self.before[:12], note)
        self.assertIn(self.current[:12], note)
        self.assertIn("already current", refresh_world(self.app, self.repo))

    def test_dirty_work_and_untracked_files_are_preserved_without_fetch(self):
        target = self.repo / "game.js"
        target.write_text("keep my unfinished game\n")
        untracked = self.repo / "notes.txt"
        untracked.write_text("keep this too")
        with self.assertRaisesRegex(SpawnError, "local changes"):
            refresh_world(self.app, self.repo)
        self.transport.assert_not_called()
        self.assertEqual(target.read_text(), "keep my unfinished game\n")
        self.assertEqual(untracked.read_text(), "keep this too")

    def test_review_feedback_is_saved_even_when_dirty_world_blocks_continuation(self):
        from test_feedback import seed_review
        from astral.replay import continue_task
        seed_review(self.app, self.repo)
        target = self.repo / "game.js"
        target.write_text("keep unfinished changes\n")
        continue_task(self.app, "review", "Keep the new HUD label.", expected_attempt=1, runner=self.fail)
        saved = get_task(self.app, "review")
        self.assertEqual(saved.attempts[-1]["outcome"], "blocked")
        self.assertEqual(saved.attempts[-1]["user_feedback"], "Keep the new HUD label.")
        self.assertIn("local changes", saved.attempts[-1]["diagnostic"])
        self.assertEqual(target.read_text(), "keep unfinished changes\n")
        self.transport.assert_not_called()

    def test_divergent_local_commit_is_not_reset(self):
        (self.repo / "local.txt").write_text("keep my commit")
        self.commit(self.repo, "Local work")
        head = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaisesRegex(SpawnError, "local commits differ"):
            refresh_world(self.app, self.repo)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual((self.repo / "local.txt").read_text(), "keep my commit")

    def test_ignored_file_is_not_overwritten_by_remote(self):
        (self.repo / "private.cache").write_text("keep private content")
        (self.server / "private.cache").write_text("remote content")
        git(self.server, "add", "-f", "private.cache")
        self.commit(self.server, "New tracked file")
        with self.assertRaisesRegex(SpawnError, "safely fast-forward"):
            refresh_world(self.app, self.repo)
        self.assertEqual((self.repo / "private.cache").read_text(), "keep private content")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").decode().strip(), self.before)

    def test_refresh_failure_is_saved_without_launching_worker(self):
        self.transport.side_effect = lambda *args: subprocess.CompletedProcess([], 1, b"", b"sak_private_error")
        task = objective(self.app, self.repo, "Astral, inspect this world yourself", runner=self.fail)
        saved = get_task(self.app, task).attempts[0]
        self.assertEqual(saved["outcome"], "blocked")
        self.assertIsNone(saved["exit_code"])
        self.assertIn("could not fetch", saved["diagnostic"])
        self.assertNotIn("sak_", saved["diagnostic"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").decode().strip(), self.before)

    def test_real_tool_blocker_still_stops_after_preflight(self):
        calls = []
        def worker(root, prompt, output, timeout, *, sandbox, model):
            calls.append(sandbox)
            self.assertIn("Complete required Spawn reference", prompt)
            return ProcessResult(1, tool_failure="Codex reported that the approval request failed or was denied.")
        with patch("astral.spawn_layout.fetch_reference", return_value="Complete fixture reference"):
            task = objective(self.app, self.repo, "Astral, inspect this world yourself", runner=worker)
        self.assertEqual(calls, ["read-only"])
        saved = get_task(self.app, task).attempts[-1]
        self.assertEqual(saved["outcome"], "blocked")
        self.assertIn("approval request failed", saved["diagnostic"])
        self.assertEqual(saved["verification"], "not run")
        self.assertEqual(git(self.repo, "status", "--porcelain"), b"")

    def test_reopened_failed_task_retries_with_fresh_dev_and_inline_reference(self):
        request = 'In @owner/world, change "Old" to "New" in game.js yourself.'
        with patch("astral.spawn_layout.fetch_reference", side_effect=ValueError("Reference unavailable")):
            task = objective(self.app, self.repo, request, runner=self.fail)
        first = get_task(self.app, task).attempts[0]
        self.assertEqual(first["outcome"], "blocked")
        self.assertIn("Reference unavailable", first["diagnostic"])
        self.assertIn(self.current[:12], first["diagnostic"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), b"")
        calls = []
        def worker(root, prompt, output, timeout, *, sandbox, model):
            stage = prompt.split()[0]
            calls.append(stage)
            self.assertEqual(root, self.repo)
            self.assertIn("const stage = 2", (root / "game.js").read_text())
            self.assertIn("COMPLETE REFERENCE fixture", prompt)
            self.assertIn("Do not retrieve it again", prompt)
            self.assertIn("Do not fetch, pull, push", prompt)
            self.assertNotIn("spawn-reference.txt", prompt)
            self.assertEqual(sandbox, "read-only" if stage == "Inspect" else "workspace-write")
            if stage == "Edit":
                path = root / "game.js"
                path.write_text(path.read_text().replace('"Old"', '"New"'))
            output.write_text(json.dumps(dict(findings="Checked current Stage 2", affected_files=["game.js"],
                                              remaining_work=[], proposed_checks=[])))
            return ProcessResult(0)
        with patch("astral.spawn_layout.fetch_reference", return_value="COMPLETE REFERENCE fixture") as reference, patch(
            "astral.objectives.send_to_dev", return_value="Spawn dev updated to abcdef123456."
        ) as deploy:
            self.assertEqual(replay_task(Path(self.app), task, objective_runner=worker), task)
        self.assertEqual(calls, ["Inspect", "Edit"])
        self.assertEqual(reference.call_count, 1)
        self.assertEqual(deploy.call_args.args[-1], self.current)
        saved = get_task(Path(self.app), task)
        self.assertEqual([a["number"] for a in saved.attempts], [1, 2, 3])
        self.assertEqual(saved.attempts[-1]["outcome"], "success")
        self.assertIn('+const label = "New";', saved.attempts[-1]["diff"])
        self.assertIn("Spawn reference retrieved", saved.attempts[1]["diagnostic"])
