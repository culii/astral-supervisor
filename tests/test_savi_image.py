import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.runner import ProcessResult
from astral.savi_image import generate_reference, write_flower_reference


class NativeImageTests(unittest.TestCase):
    def test_signed_in_runner_image_is_copied_to_task_storage(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "task" / "reference.png"
            screenshot = Path(folder) / "game.png"
            write_flower_reference(screenshot)
            def runner(workspace, prompt, answer, timeout, **kwargs):
                self.assertIn("built-in image_gen", prompt)
                self.assertIn("attached creator screenshots", prompt)
                self.assertEqual(kwargs["sandbox"], "read-only")
                self.assertEqual(kwargs["images"], (screenshot,))
                source = workspace / "native.png"
                write_flower_reference(source)
                answer.write_text(json.dumps({"image_path": str(source)}))
                return ProcessResult(0, usage={"output_tokens": 10})
            with patch("astral.savi_image.os.environ", {}):
                result = generate_reference(destination, "A Zen garden in ink wash", images=(screenshot,), runner=runner)
            self.assertTrue(result)
            self.assertTrue(destination.read_bytes().startswith(b"\x89PNG"))
            self.assertEqual(result.usage, {"output_tokens": 10})

    def test_missing_native_tool_and_untrusted_path_are_explicit_failures(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "task" / "reference.png"
            def unavailable(workspace, prompt, answer, timeout, **kwargs):
                answer.write_text('{"error":"image_gen unavailable"}')
                return ProcessResult(0)
            result = generate_reference(path, "A dog", runner=unavailable)
            self.assertFalse(result)
            self.assertIn("did not return", result.diagnostic)
            self.assertFalse(path.exists())
            def bad_path(workspace, prompt, answer, timeout, **kwargs):
                answer.write_text('{"image_path":"C:/untrusted.png"}')
                return ProcessResult(0)
            self.assertIn("outside", generate_reference(path, "A dog", runner=bad_path).diagnostic)
