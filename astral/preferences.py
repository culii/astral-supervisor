"""Validated operation preferences shared by the desktop and execution paths."""

from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path

from .effort import LEVELS
from .settings_io import SETTINGS_LOCK


BEHAVIOR_SETTINGS = Path(".astral") / "behavior.json"
MIN_POLL_SECONDS = 30
MAX_POLL_SECONDS = 900
MAX_RESERVE = 50

PROFILE_DESCRIPTIONS = {
    "balanced": "Keeps a 5-point reserve in each window and weighs validated results against usage.",
    "economy": "Keeps a 10-point reserve in each window and favors lower-cost routes with comparable results.",
    "performance": "Keeps the 5-point reserves and prioritizes the strongest validated completion score.",
    "custom": "Set each reserve, the automatic effort ceiling, and how Astral chooses models and corrects results.",
}


@dataclass(frozen=True)
class AdaptiveOptions:
    five_hour_reserve: int = 5
    weekly_reserve: int = 5
    max_effort: str = "high"
    recovery_limit: int = 1
    model_selection: str = "configured"
    automatic_escalation: bool = True

    def validated(self):
        for value in (self.five_hour_reserve, self.weekly_reserve):
            if type(value) is not int or not 0 <= value <= MAX_RESERVE:
                raise ValueError(f"Allowance reserves must be whole percentage points from 0 to {MAX_RESERVE}.")
        if self.max_effort not in LEVELS:
            raise ValueError("Choose a supported maximum automatic reasoning effort.")
        if type(self.recovery_limit) is not int or self.recovery_limit not in (0, 1):
            raise ValueError("Choose zero or one automatic correction per eligible failure.")
        if self.model_selection not in ("configured", "automatic"):
            raise ValueError("Choose configured worker models or automatic model selection.")
        if type(self.automatic_escalation) is not bool:
            raise ValueError("Automatic effort escalation requires an on or off value.")
        return self


PROFILE_OPTIONS = {
    "balanced": AdaptiveOptions(),
    "economy": AdaptiveOptions(10, 10, "medium"),
    "performance": AdaptiveOptions(),
}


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
    adaptive_profile: str | None = None
    adaptive_custom: AdaptiveOptions = AdaptiveOptions()

    @property
    def profile(self):
        if self.adaptive_profile is not None:
            return self.adaptive_profile
        if self.adaptive_execution and (not self.conserve_usage or not self.automatic_recovery):
            return "custom"
        return "balanced"

    @property
    def adaptive_options(self):
        if self.adaptive_profile is None and self.profile == "custom":
            reserve = 5 if self.conserve_usage else 0
            return replace(self.adaptive_custom, five_hour_reserve=reserve, weekly_reserve=reserve,
                           recovery_limit=int(self.automatic_recovery))
        return self.adaptive_custom if self.profile == "custom" else PROFILE_OPTIONS[self.profile]

    def validated(self):
        for key, value in asdict(self).items():
            if key not in ("effort", "monitor_seconds", "adaptive_profile", "adaptive_custom") and type(value) is not bool:
                raise ValueError(f"{key.replace('_', ' ').capitalize()} requires an on or off value.")
        if self.effort not in ("auto", *LEVELS):
            raise ValueError("Choose Automatic or a supported reasoning effort.")
        if self.monitor_seconds is not None and (type(self.monitor_seconds) is not int
                or not MIN_POLL_SECONDS <= self.monitor_seconds <= MAX_POLL_SECONDS):
            raise ValueError(f"Monitoring frequency must be {MIN_POLL_SECONDS}–{MAX_POLL_SECONDS} seconds or blank.")
        if self.adaptive_profile is not None and self.adaptive_profile not in tuple(PROFILE_DESCRIPTIONS):
            raise ValueError("Choose Balanced, Economy, Performance or Custom.")
        if not isinstance(self.adaptive_custom, AdaptiveOptions):
            raise ValueError("Custom adaptive settings must contain an object.")
        self.adaptive_custom.validated()
        return self


def load_behavior(app):
    return load_behavior_status(app)[0]


def load_behavior_status(app):
    """Keep readable legacy fields and disable adaptive execution on invalid saved values."""
    with SETTINGS_LOCK:
        try:
            data = json.loads((Path(app) / BEHAVIOR_SETTINGS).read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return Behavior(), ""
        except (OSError, ValueError, RecursionError) as error:
            return Behavior(), f"Could not read execution preferences. Using Legacy defaults. {error}"
    if not isinstance(data, dict):
        return Behavior(), "Execution preferences must contain a JSON object. Using Legacy defaults."
    behavior = Behavior()
    invalid = []
    for key in asdict(behavior).keys() & data.keys():
        value = data[key]
        try:
            if key == "adaptive_custom":
                if not isinstance(value, dict):
                    raise ValueError("Custom settings must contain an object.")
                value = AdaptiveOptions(**{name: value[name] for name in asdict(AdaptiveOptions()) if name in value})
            behavior = replace(behavior, **{key: value}).validated()
        except ValueError:
            invalid.append(key.replace("_", " "))
    if invalid:
        return (replace(behavior, adaptive_execution=False),
                f"Using Legacy until invalid preferences are corrected ({', '.join(sorted(invalid))}).")
    return behavior, ""
