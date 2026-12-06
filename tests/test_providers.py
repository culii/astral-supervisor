import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from astral.providers import run_claude


class ProviderTests(unittest.TestCase):
    def test_claude_adapter_is_tool_free_and_reads_result(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.json"
            with patch("astral.providers.shutil.which", return_value="claude"), patch(
                "astral.providers.claude_context", return_value=""
            ), patch("astral.providers.subprocess.run") as invoke:
                invoke.return_value = subprocess.CompletedProcess([], 0, json.dumps({
                    "result": '{"findings":"checked"}', "usage": {"input_tokens": 12},
                    "modelUsage": {"claude-sonnet-test": {}},
                }), "")
                result = run_claude(Path.cwd(), "Inspect. sbk_fake_invite", output, 30,
                                    sandbox="read-only", model="sonnet")
            command = invoke.call_args.args[0]
            self.assertIn("--restricted", command)
            self.assertEqual(command[command.index("--tools") + 1], "")
            self.assertNotIn("sbk_fake_invite", invoke.call_args.kwargs["input"])
            self.assertEqual(result.actual_model, "claude-sonnet-test")
            self.assertEqual(result.usage, {"input_tokens": 12})
            self.assertEqual(output.read_text(), '{"findings":"checked"}')
