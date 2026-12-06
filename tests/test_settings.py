import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.models import load_models
from astral.providers import load_supervisor
from astral.settings import save_execution


class SettingsTests(unittest.TestCase):
    def test_preserves_unrelated_values_and_rolls_back_partial_save(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            save_execution(app, "codex", "old-supervisor", "old-worker", "")
            paths = [app / ".astral" / name for name in ("supervisor.json", "models.json")]
            for path in paths:
                data = json.loads(path.read_text())
                data["future_preference"] = {"keep": True}
                path.write_text(json.dumps(data), encoding="utf-8")
            save_execution(app, "claude", "new-supervisor", "new-worker", "strong")
            for path in paths:
                self.assertEqual(json.loads(path.read_text())["future_preference"], {"keep": True})
            replace = Path.replace

            def fail_second(path, target):
                if target.name == "models.json":
                    raise OSError("Failed to replace worker settings")
                return replace(path, target)

            with patch.object(Path, "replace", fail_second), self.assertRaises(OSError):
                save_execution(app, "codex", "partial", "partial", "")
            self.assertEqual(load_supervisor(app).model, "new-supervisor")
            self.assertEqual(load_models(app), ("new-worker", "strong"))
