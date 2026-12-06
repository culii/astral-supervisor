"""Select a Codex model from explicit choices, history, or local settings."""

from dataclasses import dataclass
import json
from pathlib import Path


MODEL_SETTINGS = Path(".astral") / "models.json"


class ModelSettingsError(ValueError):
    """The local model settings could not be used."""


@dataclass(frozen=True)
class ModelSelection:
    model_id: str | None
    reason: str

    @property
    def label(self) -> str:
        return self.model_id or "CLI default"


CLI_DEFAULT = ModelSelection(None, "Model selection delegated to the Codex CLI.")


def model_id(value: object) -> str:
    if (
        not isinstance(value, str) or not value or value.startswith("-")
        or not value.isprintable() or any(char.isspace() for char in value)
    ):
        raise ValueError("A model ID must be a single nonempty value.")
    return value


def load_models(app_root: Path) -> tuple[str | None, str | None]:
    path = app_root / MODEL_SETTINGS
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, RecursionError) as error:
        raise ModelSettingsError(f"Could not read {path} as a JSON object.") from error
    keys = ("everyday_model", "stronger_model")
    if not isinstance(settings, dict) or (settings.keys() - keys):
        raise ModelSettingsError(f"{path} supports only everyday_model and stronger_model.")
    try:
        everyday, stronger = (
            model_id(settings[key]) if settings.get(key) is not None else None
            for key in keys
        )
    except ValueError as error:
        raise ModelSettingsError(f"{path} contains an invalid model ID. {error}") from error
    return everyday, stronger


def new_edit_model(app_root: Path, override: str | None, *, complex_edit: bool) -> ModelSelection:
    if override is not None:
        return ModelSelection(model_id(override), "Explicit run --model override.")
    everyday, stronger = load_models(app_root)
    if complex_edit and stronger is not None:
        return ModelSelection(stronger, "Stronger route requested with --complex.")
    reason = (
        "--complex requested the stronger route, but stronger_model is unset."
        if complex_edit else "Single-file, exact-line edit."
    )
    if everyday is not None:
        return ModelSelection(everyday, f"{reason} Using the configured everyday route.")
    return ModelSelection(None, f"{reason} everyday_model is unset; using the CLI default.")


def retry_model(override: str | None, previous: str | None, number: int) -> ModelSelection:
    if override is not None:
        return ModelSelection(model_id(override), "Explicit retry --model override.")
    if previous is None:
        return ModelSelection(None, f"Attempt {number} used the CLI default; delegating again.")
    return ModelSelection(previous, f"Reusing the requested model from attempt {number}.")
