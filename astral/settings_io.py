"""Serialize settings snapshots and replace validated JSON preferences."""

import json
from pathlib import Path
import tempfile
from threading import RLock


SETTINGS_LOCK = RLock()


def save_preferences(app, changes):
    with SETTINGS_LOCK:
        directory = Path(app) / ".astral"
        directory.mkdir(parents=True, exist_ok=True)
        originals = {}
        with tempfile.TemporaryDirectory(dir=directory) as temporary:
            staged = []
            for relative, values in changes.items():
                path = Path(app) / relative
                original = path.read_bytes() if path.exists() else None
                data = json.loads(original.decode("utf-8-sig")) if original else {}
                if not isinstance(data, dict):
                    raise ValueError(f"{path.name} must contain a JSON object.")
                if isinstance(data.get("adaptive_custom"), dict) and "adaptive_custom" in values:
                    values = {**values, "adaptive_custom": {**data["adaptive_custom"], **values["adaptive_custom"]}}
                data.update(values)
                originals[path] = original
                stage = Path(temporary) / path.name
                stage.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                staged.append((stage, path))
            replaced = []
            try:
                for stage, path in staged:
                    stage.replace(path)
                    replaced.append(path)
            except OSError:
                for path in reversed(replaced):
                    original = originals[path]
                    if original is None:
                        path.unlink()
                    else:
                        path.write_bytes(original)
                raise
