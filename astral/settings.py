"""Shared execution preference validation, saving and preview."""

from dataclasses import asdict

from .models import MODEL_SETTINGS, edit_model, load_models, model_id, retry_model
from .providers import PROVIDERS, SETTINGS, load_supervisor, validate_supervisor
from .settings_io import SETTINGS_LOCK, save_preferences
from .routing import objective_model


def load_execution(app):
    with SETTINGS_LOCK:
        return load_supervisor(app), load_models(app)


def save_execution(app, provider, supervisor_model, everyday, stronger):
    supervisor = validate_supervisor(provider, supervisor_model.strip())
    models = tuple(model_id(value.strip()) if value.strip() else None for value in (everyday, stronger))
    save_preferences(app, {
        SETTINGS: asdict(supervisor),
        MODEL_SETTINGS: dict(zip(("everyday_model", "stronger_model"), models)),
    })
    return supervisor, models


def execution_preview(supervisor, models, catalog=()):
    def overview(stage, request):
        provider, model, _ = objective_model(stage, request, supervisor, models[0], catalog)
        return f"{PROVIDERS[provider].label} · {model}" if model else "Codex CLI default"

    simple = overview("Edit", 'Replace "Save" with "Publish" in button.py')
    difficult = overview("Inspect", "Inspect a cross-system architecture migration")
    stronger = edit_model(models, complex_edit=True, catalog=catalog)
    retry = retry_model(None, "prior-model", 1)
    delegated = retry_model(None, None, 1)
    return (
        f"Simple Overview edit\n{simple}\n\n"
        f"Difficult Overview inspection\n{difficult}\n\n"
        f"CLI run --complex\n{stronger.model_id or 'Codex CLI default'}\n\n"
        f"Retry of an attempt that requested {retry.model_id}\n"
        f"Reuses {retry.model_id}. A delegated attempt uses {delegated.model_id or 'Codex CLI default'} again.\n\n"
        "Examples use saved preferences and cached model discovery, with no attachments or allowance restriction."
    )
