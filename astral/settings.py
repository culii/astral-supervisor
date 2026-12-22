"""Shared execution preference validation, saving and preview."""

from dataclasses import asdict
from datetime import datetime, timezone

from .budget import ExecutionBudget
from .effort import configured_effort, effort_reason
from .models import MODEL_SETTINGS, edit_model, load_models, model_id, retry_model
from .providers import PROVIDERS, SETTINGS, load_supervisor, validate_supervisor
from .preferences import BEHAVIOR_SETTINGS, Behavior, load_behavior
from .quota import Allowance, Quota
from .settings_io import SETTINGS_LOCK, save_preferences
from .routing import choose_work_route, feedback_question, objective_model
from .workers import Resources


def load_execution(app):
    with SETTINGS_LOCK:
        return load_supervisor(app), load_models(app)


def load_configuration(app):
    with SETTINGS_LOCK:
        supervisor, models = load_execution(app)
        return supervisor, models, load_behavior(app)


def save_execution(app, provider, supervisor_model, everyday, stronger, *, behavior=None):
    supervisor = validate_supervisor(provider, supervisor_model.strip())
    models = tuple(model_id(value.strip()) if value.strip() else None for value in (everyday, stronger))
    changes = {
        SETTINGS: asdict(supervisor),
        MODEL_SETTINGS: dict(zip(("everyday_model", "stronger_model"), models)),
    }
    if behavior is not None:
        changes[BEHAVIOR_SETTINGS] = asdict(behavior.validated())
    save_preferences(app, changes)
    return supervisor, models


def execution_preview(supervisor, models, catalog=(), behavior=None):
    behavior = behavior or Behavior()
    if behavior.adaptive_execution:
        options = behavior.adaptive_options
        return (f"Adaptive Codex management · {behavior.profile.title()}. Model and effort are selected before each call using "
                "the current catalogue, validated outcomes and remaining allowance.\n"
                f"Allowance reserves · 5-hour {options.five_hour_reserve} points · Weekly {options.weekly_reserve} points\n"
                f"Supervisor · {PROVIDERS[supervisor.provider].label} · {supervisor.model or 'automatic'}\n"
                f"Everyday · {models[0] or 'automatic'}\nStronger · {models[1] or 'automatic'}\n"
                f"Effort · {behavior.effort}\nAutomatic correction · "
                + ("one eligible targeted call" if options.recovery_limit else "off"))
    resources = Resources(prefer_savi=behavior.prefer_savi)

    def route(request):
        choice = choose_work_route(request, automatic=behavior.automatic_workers, resources=resources)
        return f"{choice.label} · {choice.reason}"

    def overview(stage, request, quota=None):
        budget = ExecutionBudget.for_scope(stage, request, quota, conserve=behavior.conserve_usage)
        provider, model, reason = objective_model(stage, request, supervisor, models[0], catalog,
                                                  limited=budget.limited)
        label = f"{PROVIDERS[provider].label} · {model}" if model else "Codex CLI default"
        if provider == "codex":
            effort = configured_effort(model, budget.desired_effort(stage), quota, behavior)
            reason += effort_reason(effort, preference=behavior.effort)
        return f"{label}\n{reason.strip()}{budget.allowance_reason}"

    simple = 'Replace "Save" with "Publish" in button.py'
    build = "Build a forest environment with trails and landmarks"
    mixed = "Build an arena and integrate custom combat mechanics"
    difficult = "Inspect a cross-system architecture migration without changing anything"
    feedback = "Why did the previous check fail?"
    feedback_route = ("Answer using the saved attempt and its context" if feedback_question(feedback)
                      else "Continue the saved task")
    low = Quota(Allowance(12), Allowance(78), datetime.now(timezone.utc))
    stronger = edit_model(models, complex_edit=True, catalog=catalog)
    retry = retry_model(None, "prior-model", 1)
    delegated = retry_model(None, None, 1)
    return (
        "These examples use saved preferences and cached model discovery. Initial routing can be refined "
        "by inspection. The preview uses local rules and makes no model calls.\n\n"
        f"Simple Overview edit\n{overview('Edit', simple)}\n{route(simple)}\n"
        "A verified exact-text change can run locally without this model call.\n\n"
        f"Substantial environment build\n{route(build)}\n\n"
        f"Combined construction and gameplay\n{route(mixed)}\n\n"
        f"Difficult Overview inspection\n{overview('Inspect', difficult)}\n{route(difficult)}\n\n"
        f"Continue through feedback\n“{feedback}”\n{feedback_route}.\n"
        f"{overview('Answer', feedback)}\n\n"
        f"CLI run --complex\n{stronger.model_id or 'Codex CLI default'}\n\n"
        f"Eligible CLI edit retry · attempt 1 requested {retry.model_id}\n"
        f"Reuses {retry.model_id}. A delegated attempt uses {delegated.model_id or 'Codex CLI default'} again.\n\n"
        "Simulated low allowance · 5-hour 12% · Weekly 78%\n"
        f"{overview('Inspect', difficult, low)}"
    )
