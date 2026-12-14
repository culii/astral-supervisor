"""Validated operation preferences shared by the desktop and execution paths."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path

from .effort import LEVELS
from .settings_io import SETTINGS_LOCK


BEHAVIOR_SETTINGS = Path(".astral") / "behavior.json"
MIN_POLL_SECONDS = 30
MAX_POLL_SECONDS = 900


@dataclass(frozen=True)
class Behavior:
    automatic_workers: bool = True
    prefer_savi: bool = True
    effort: str = "auto"
    conserve_usage: bool = True
    advance_phases: bool = True
    monitor_savi: bool = True
    monitor_seconds: int | None = None
    adaptive_execution: bool = False
    automatic_recovery: bool = True

    def validated(self):
        for key, value in asdict(self).items():
            if key not in ("effort", "monitor_seconds") and type(value) is not bool:
                raise ValueError(f"{key.replace('_', ' ').capitalize()} requires an on or off value.")
        if self.effort not in ("auto", *LEVELS):
            raise ValueError("Choose Automatic or a supported reasoning effort.")
        if self.monitor_seconds is not None and (type(self.monitor_seconds) is not int
                or not MIN_POLL_SECONDS <= self.monitor_seconds <= MAX_POLL_SECONDS):
            raise ValueError(f"Monitoring frequency must be {MIN_POLL_SECONDS}–{MAX_POLL_SECONDS} seconds or blank.")
        return self


def load_behavior(app):
    with SETTINGS_LOCK:
        try:
            data = json.loads((Path(app) / BEHAVIOR_SETTINGS).read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return Behavior()
    if not isinstance(data, dict):
        raise ValueError("Execution behavior settings must contain a JSON object.")
    return Behavior(**{key: data[key] for key in asdict(Behavior()) if key in data}).validated()
