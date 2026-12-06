"""Shared execution preference validation, saving and preview."""

from dataclasses import asdict

from .models import MODEL_SETTINGS, edit_model, load_models, model_id
from .providers import PROVIDERS, SETTINGS, load_supervisor, validate_supervisor
from .settings_io import SETTINGS_LOCK, save_preferences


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
    selected = supervisor.selected_model(catalog)
    everyday = edit_model(models, catalog=catalog)
    stronger = edit_model(models, complex_edit=True, catalog=catalog)
    label = lambda selection: selection.model_id or "Codex CLI default"
    return (
        f"Inspection and review use {PROVIDERS[supervisor.provider].label} · {selected}.\n\n"
        f"A focused edit uses {label(everyday)}. {everyday.reason}\n\n"
        f"CLI --complex uses {label(stronger)}. {stronger.reason}\n\n"
        "Retry normally reuses the prior attempt's selection, including delegation to the CLI default.\n\n"
        "Saved changes apply to the next task or retry. A running objective keeps its settings "
        "through its remaining stages."
    )
