import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from astral.__main__ import main
from astral.runner import ProcessResult, read_events, run_codex
from astral.storage import DATABASE
from astral.tasks import PROMPT, get_task, smoke


class SmokeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name).resolve()

    def run_smoke(self, process, answer=None):
        def fake_runner(workspace, prompt, last_message, timeout):
            self.assertEqual(workspace, self.workspace)
            self.assertEqual(prompt, PROMPT)
            self.assertEqual(timeout, 15)
            self.assertFalse(last_message.exists())
            self.last_message = last_message
            # A separate connection must already be able to see the record.
            with sqlite3.connect(workspace / DATABASE) as connection:
                running = connection.execute(
                    "SELECT outcome, finished_at FROM attempts WHERE number = 1"
                ).fetchone()
            connection.close()
            self.assertEqual(running, ("running", None))
            if answer is not None:
                last_message.write_text(answer, encoding="utf-8")
            if isinstance(process, OSError):
                raise process
            return process

        task_id, outcome = smoke(self.workspace, 15, fake_runner)
        self.assertFalse(self.last_message.parent.exists())
        task = get_task(self.workspace, task_id).attempts[0]
        self.assertEqual(task["outcome"], outcome)
        self.assertIsNotNone(task["finished_at"])
        return task

    def test_success_and_usage(self):
        usage = {"input_tokens": 12, "output_tokens": 3}
        task = self.run_smoke(ProcessResult(0, usage=usage), "  ASTRAL_OK\n")
        self.assertEqual(task["outcome"], "success")
        self.assertEqual(task["exit_code"], 0)
        self.assertEqual(task["final_answer"], "  ASTRAL_OK\n")
        self.assertEqual(json.loads(task["token_usage"]), usage)

    def test_missing_output_despite_zero_exit(self):
        task = self.run_smoke(ProcessResult(0))
        self.assertEqual(task["outcome"], "missing_result")
        self.assertEqual(task["exit_code"], 0)
        self.assertIsNone(task["final_answer"])

    def test_timeout_takes_precedence_over_exit_and_answer(self):
        task = self.run_smoke(ProcessResult(1, timed_out=True), "ASTRAL_OK")
        self.assertEqual(task["outcome"], "timeout")
        self.assertEqual(task["exit_code"], 1)

    def test_nonzero_exit_with_matching_answer(self):
        task = self.run_smoke(ProcessResult(7), "ASTRAL_OK")
        self.assertEqual(task["outcome"], "nonzero_exit")
        self.assertEqual(task["exit_code"], 7)
        self.assertEqual(task["final_answer"], "ASTRAL_OK")

    def test_launch_failure_keeps_raw_error_out_of_database(self):
        task = self.run_smoke(FileNotFoundError("private launch details"))
        self.assertEqual(task["outcome"], "launch_failure")
        self.assertIsNone(task["exit_code"])
        self.assertNotIn("private launch details", task["diagnostic"])

    def test_unexpected_answer(self):
        task = self.run_smoke(ProcessResult(0), "ASTRAL_OK.")
        self.assertEqual(task["outcome"], "unexpected_answer")

    def test_show_reopens_saved_result_without_running_smoke(self):
        task = self.run_smoke(ProcessResult(0), "ASTRAL_OK")
        output = io.StringIO()
        with (
            patch("sys.argv", ["astral", "show", task["task_id"]]),
            patch("astral.__main__.Path.cwd", return_value=self.workspace),
            patch("astral.__main__.smoke") as new_smoke,
            redirect_stdout(output),
        ):
            self.assertEqual(main(), 0)
        new_smoke.assert_not_called()
        for value in (
            task["task_id"],
            PROMPT,
            "Status: success",
            "Exit code: 0",
            "Final answer:\nASTRAL_OK",
            "Verification: passed",
        ):
            self.assertIn(value, output.getvalue())


class UsageTests(unittest.TestCase):
    def test_reads_only_numeric_token_counts_from_completion_event(self):
        events = io.BytesIO(
            b'non-JSON output\n'
            b'{"type":"item.completed","usage":{"input_tokens":999}}\n'
            b'{"type":"turn.completed","model":"gpt-test","usage":{"input_tokens":18,'
            b'"cached_input_tokens":0,"output_tokens":4,"total_tokens":true,'
            b'"unrecognized":"raw output"}}\n'
        )
        usage, model, rejected, tool_failure = read_events(events)
        self.assertEqual(usage, {"input_tokens": 18, "cached_input_tokens": 0, "output_tokens": 4})
        self.assertEqual(model, "gpt-test")
        self.assertFalse(rejected)
        self.assertIsNone(tool_failure)

    def test_structured_model_rejection(self):
        usage, model, rejected, tool_failure = read_events(io.BytesIO(
            b'{"type":"turn.failed","error":{"message":"The model does not exist or you '
            b'do not have access to it."}}\n'
        ))
        self.assertTrue(rejected)
        self.assertIsNone(model)
        self.assertIsNone(usage)
        self.assertIsNone(tool_failure)

    def test_model_metadata_is_read_from_lifecycle_events_and_matching_session_only(self):
        from astral.runner import session_metadata, session_model
        events = io.BytesIO(b'{"type":"thread.started","model":"gpt-reported"}\n'
                            b'{"type":"item.completed","item":{"model":"invented"}}\n'
                            b'{"type":"turn.completed","usage":{"output_tokens":0}}\n')
        self.assertEqual(read_events(events)[1], "gpt-reported")
        identifier = "01234567-1234-1234-1234-012345678901"
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            session = home / "sessions/2026/12/07" / f"rollout-fixture-{identifier}.jsonl"
            session.parent.mkdir(parents=True)
            session.write_text('{"type":"response_item","payload":{"model":"fake","text":"private"}}\n'
                               '{"type":"turn_context","payload":{"model":"gpt-session","effort":"low"}}\n')
            event = ('{"type":"thread.started","thread_id":"' + identifier + '"}\n').encode()
            self.assertEqual(session_model(io.BytesIO(event), home), "gpt-session")
            self.assertEqual(session_metadata(io.BytesIO(event), home), ("gpt-session", "low"))
            self.assertIsNone(session_model(io.BytesIO(b'{"type":"thread.started","thread_id":"../secret"}\n'), home))
            self.assertIsNone(session_model(io.BytesIO(b'{}\n'), home))
            session.unlink()
            self.assertIsNone(session_model(io.BytesIO(event), home))

    def test_recognizes_tool_error_events_but_not_assistant_text_or_generic_failures(self):
        data = io.BytesIO(
            b'{"type":"item.completed","item":{"type":"agent_message",'
            b'"text":"The Windows sandbox could not start."}}\n'
            b'{"type":"error","message":"Access is denied."}\n'
        )
        self.assertIsNone(read_events(data)[3])
        data = io.BytesIO(
            b'{"type":"item.completed","item":{"type":"command_execution","exit_code":1,'
            b'"aggregated_output":"The Windows sandbox could not start. Private details."}}\n'
            b'{"type":"turn.completed","usage":{}}\n'
        )
        self.assertEqual(read_events(data)[3], "Codex reported a sandbox startup failure.")
        data = io.BytesIO(
            b'{"type":"turn.failed","error":{"code":"approval_denied","message":"Private details."}}\n'
        )
        self.assertEqual(read_events(data)[3], "Codex reported that the approval request failed or was denied.")

    def test_runtime_startup_failure_is_preserved_before_later_approval_failure(self):
        events = io.BytesIO(
            b'{"type":"item.completed","item":{"type":"command_execution","exit_code":-1,'
            b'"status":"failed","aggregated_output":"Failed to create unified exec process: '
            b'app runtime provisioning service is unavailable; refusing helper fallback"}}\n'
            b'{"type":"error","message":"approval request failed"}\n'
            b'{"type":"turn.completed","usage":{"output_tokens":0}}\n')
        self.assertEqual(read_events(events)[3],
                         "Codex reported that its Windows execution runtime provisioning service is unavailable.")

    def test_runner_passes_model_as_separate_argument_and_detects_stderr_rejection(self):
        workspace = Path.cwd()
        last_message = workspace / "last message.txt"
        with (
            patch("astral.runner.resolve_codex", return_value="codex.exe"),
            patch("astral.runner.subprocess.Popen") as popen,
        ):
            process = popen.return_value.__enter__.return_value
            process.returncode = 1

            def launch(command, **streams):
                streams["stderr"].write(
                    b"Error: The 'gpt-test' model is not supported when using Codex with a ChatGPT account.\n"
                )
                return popen.return_value

            popen.side_effect = launch
            result = run_codex(workspace, "-prompt", last_message, 10, model="gpt-test")
            self.assertEqual(
                popen.call_args.args[0],
                ["codex.exe", "exec", "--sandbox", "read-only", "--json",
                 "--output-last-message", str(last_message), "--model", "gpt-test", "--", "-prompt"],
            )
            self.assertTrue(result.model_rejected)
            self.assertIsNone(result.actual_model)
            run_codex(workspace, "prompt", last_message, 10)
            self.assertNotIn("--model", popen.call_args.args[0])
            image_path = workspace / "reference image.png"
            run_codex(workspace, "Look at this", last_message, 10, images=(image_path,), effort="xhigh")
            command = popen.call_args.args[0]
            self.assertEqual(command[command.index("--image") + 1], str(image_path))
            self.assertEqual(command[command.index("--config") + 1], "model_reasoning_effort=xhigh")
            schema = workspace / "inspection schema.json"
            run_codex(workspace, "Inspect", last_message, 10, output_schema=schema)
            command = popen.call_args.args[0]
            self.assertEqual(command[command.index("--output-schema") + 1], str(schema))

    def test_large_prompt_uses_stdin_and_preserves_complete_unicode_context(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder)
            script = workspace / "fake_codex.py"
            script.write_text(
                "import sys\nfrom pathlib import Path\n"
                "assert sys.argv[-1] == '-'\n"
                "prompt = sys.stdin.buffer.read().decode('utf-8')\n"
                "output = Path(sys.argv[sys.argv.index('--output-last-message') + 1])\n"
                "output.write_text(prompt, encoding='utf-8')\n",
                encoding="utf-8",
            )
            original_popen = subprocess.Popen
            captured = []
            def launch(command, **kwargs):
                captured.append(command)
                return original_popen([sys.executable, str(script), *command[1:]], **kwargs)
            prompt = ('Quoted reference "keep all of this"\n' * 2000) + "Complete Unicode context — garden 🌱"
            output = workspace / "answer"
            with patch("astral.runner.resolve_codex", return_value=sys.executable), patch(
                "astral.runner.subprocess.Popen", side_effect=launch,
            ):
                result = run_codex(workspace, prompt, output, 10)
            self.assertEqual(result.exit_code, 0)
            self.assertEqual(output.read_text(encoding="utf-8"), prompt)
            self.assertEqual(captured[0][-1], "-")
            self.assertLess(len(subprocess.list2cmdline(captured[0])), 24000)


if __name__ == "__main__":
    unittest.main()
