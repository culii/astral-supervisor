from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from astral.edit import DIFF_FLAGS, git
from astral.spawn import Identity, SpawnError
from astral.spawn_workspace import CREDENTIAL_HELPER, clone_world, open_world, send_to_dev


class SpawnWorkspaceTests(unittest.TestCase):
    def test_dev_push_accepts_only_the_verified_multi_file_set(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp).resolve()
            checkout = app / ".astral/worlds/owner/world"
            checkout.mkdir(parents=True)
            for name in ("game.js", "warn.js"):
                (checkout / name).write_text("before\n")
            git(checkout, "init")
            git(checkout, "remote", "add", "origin", "https://git.spawn.co/@owner/world.git")
            git(checkout, "add", ".")
            git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-m", "Initial")
            base = git(checkout, "rev-parse", "HEAD").decode().strip()
            for name in ("game.js", "warn.js"):
                (checkout / name).write_text("after\n")
            patch_text = git(checkout, "diff", *DIFF_FLAGS, "--binary", base, "--").decode()
            remote_head = base

            def transport(args, token, username):
                nonlocal remote_head
                if "push" in args:
                    remote_head = args[-1].split(":")[0]
                    for name in ("game.js", "warn.js"):
                        self.assertEqual(git(checkout, "show", f"{remote_head}:{name}"), b"after\n")
                return subprocess.CompletedProcess(args, 0, f"{remote_head}\trefs/heads/main\n".encode(), b"")

            accounts = [("Codex", Identity("@@builder", {"@owner/world": "editor"}), app / "token")]
            with patch("astral.spawn_workspace.verified_accounts", return_value=accounts), patch(
                    "astral.spawn_workspace.spawn_git", side_effect=transport):
                self.assertIn("Spawn dev updated", send_to_dev(
                    app, checkout, ("game.js", "warn.js"), patch_text, base))

    def test_dev_push_sends_only_the_verified_commit_to_main(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp).resolve()
            checkout = app / ".astral/worlds/owner/world"
            checkout.mkdir(parents=True)
            path = checkout / "trail.yml"
            path.write_text("original\n")
            git(checkout, "init")
            git(checkout, "remote", "add", "origin", "https://git.spawn.co/@owner/world.git")
            git(checkout, "add", "--", "trail.yml")
            git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-m", "Initial")
            base = git(checkout, "rev-parse", "HEAD").decode().strip()
            path.write_text("verified\n")
            diff = git(checkout, "diff", *DIFF_FLAGS, "--binary", base, "--").decode()
            remote_head = base

            def transport(args, token, username):
                nonlocal remote_head
                if "push" in args:
                    remote_head, ref = args[-1].split(":")
                    self.assertEqual(ref, "refs/heads/main")
                    self.assertNotIn("--force", args)
                    self.assertEqual(git(checkout, "show", f"{remote_head}:trail.yml"), b"verified\n")
                return subprocess.CompletedProcess(args, 0, f"{remote_head}\trefs/heads/main\n".encode(), b"")

            accounts = [("Codex", Identity("@@builder", {"@owner/world": "editor"}), app / "token")]
            with patch("astral.spawn_workspace.verified_accounts", return_value=accounts), patch(
                "astral.spawn_workspace.spawn_git", side_effect=transport
            ) as network:
                with self.assertRaisesRegex(SpawnError, "diff differs"):
                    send_to_dev(app, checkout, "trail.yml", "different patch", base)
                network.assert_not_called()
                self.assertIn("Spawn dev updated", send_to_dev(app, checkout, "trail.yml", diff, base))
            self.assertNotEqual(remote_head, base)

    def test_opens_and_reuses_verified_world_checkout(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp).resolve()
            client = Mock()
            client.identity.return_value = Identity("@@builder", {"@owner/world": "editor"})

            def checkout(remote, path, token_file, username):
                path.mkdir()
                git(path, "init")
                git(path, "remote", "add", "origin", remote)
                self.assertEqual(token_file, app / "credentials" / "codex" / "token")
                self.assertEqual(username, "builder")

            with patch("astral.spawn_workspace.clone_world", side_effect=checkout) as clone:
                first, context = open_world(app, "@owner/world", client=client, directory=app / "credentials")
                (first / "work-in-progress.txt").write_text("keep this")
                second, _ = open_world(app, "@owner/world", client=client, directory=app / "credentials")
            self.assertEqual(first, second)
            self.assertEqual((second / "work-in-progress.txt").read_text(), "keep this")
            self.assertIn("@@builder", context)
            self.assertEqual(clone.call_count, 1)

    def test_clone_arguments_and_errors_contain_no_token(self):
        with patch("astral.spawn_workspace.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, b"", b"sak_fake_secret")
            with self.assertRaisesRegex(SpawnError, "^Git could not clone the linked Spawn world with the saved account.$"):
                clone_world("https://git.spawn.co/@owner/world.git", Path("checkout"), Path("private/token"), "builder")
            self.assertNotIn("sak_fake_secret", str(run.call_args))
            self.assertIn("http.followRedirects=false", run.call_args.args[0])

    def test_git_helper_only_services_the_spawn_host(self):
        import os

        with tempfile.TemporaryDirectory() as temp:
            token = Path(temp) / "token"
            token.write_bytes(b"sak_synthetic_test\n")
            env = dict(os.environ, ASTRAL_SPAWN_TOKEN_FILE=str(token), ASTRAL_SPAWN_USERNAME="builder",
                       GIT_TERMINAL_PROMPT="0")
            command = ["git", "-c", "credential.helper=", "-c", f"credential.helper={CREDENTIAL_HELPER}",
                       "credential", "fill"]
            spawn = subprocess.run(command, input="protocol=https\nhost=git.spawn.co\n\n",
                                   capture_output=True, text=True, env=env)
            other = subprocess.run(command, input="protocol=https\nhost=example.com\n\n",
                                   capture_output=True, text=True, env=env)
            self.assertEqual(spawn.returncode, 0)
            self.assertIn("password=sak_synthetic_test", spawn.stdout)
            self.assertNotIn("sak_synthetic_test", other.stdout + other.stderr)
