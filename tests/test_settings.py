import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from dataclasses import replace

from astral.models import load_models
from astral.preferences import Behavior, load_behavior
from astral.providers import load_supervisor
from astral.settings import execution_preview, load_configuration, save_execution


class SettingsTests(unittest.TestCase):
    def test_defaults_and_full_validation_before_any_write(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            self.assertEqual(load_behavior(app), Behavior())
            behavior = Behavior(False, False, "high", False, False, False, 45)
            save_execution(app, "codex", "supervisor", "daily", "strong", behavior=behavior)
            settings = app / ".astral"
            behavior_path = settings / "behavior.json"
            data = json.loads(behavior_path.read_text())
            behavior_path.write_text(json.dumps({**data, "other": {"keep": True}}))
            before = {path.name: path.read_bytes() for path in settings.iterdir()}
            for invalid in (replace(behavior, monitor_seconds=29), replace(behavior, effort="unsupported"),
                            replace(behavior, monitor_savi="yes")):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    save_execution(app, "claude", "sonnet", "other", "", behavior=invalid)
                self.assertEqual({path.name: path.read_bytes() for path in settings.iterdir()}, before)
            save_execution(app, "claude", "sonnet", "", "", behavior=replace(behavior, monitor_seconds=None))
            supervisor, workers, saved = load_configuration(app)
            self.assertEqual((supervisor.provider, workers, saved.monitor_seconds), ("claude", (None, None), None))
            self.assertEqual(json.loads(behavior_path.read_text())["other"], {"keep": True})

    def test_previews_use_local_routing_and_allowance(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            supervisor, models = save_execution(app, "codex", "", "daily", "")
            with patch("astral.effort.supported_efforts", return_value=("low", "medium", "high")):
                preview = execution_preview(supervisor, models, ("daily",))
            for expected in ("Savi · The requested layout", "Mixed ·", "Read-Only ·", "Answer using the saved attempt",
                             "Reuses prior-model", "5-hour 12% · Weekly 78%", "Light (automatic)"):
                self.assertIn(expected, preview)
            self.assertNotIn("Savi · The requested layout", execution_preview(
                supervisor, models, behavior=Behavior(automatic_workers=False)))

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
