"""Read-only data for adaptive simulation and the usage dashboard."""

from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

from .adaptive import policy_for, routing_history
from .allowance import ResourceScenario, WindowPlan
from .budget import ExecutionBudget
from .completion import WINDOWS
from .decision_view import WINDOW_LABELS, decision_record, decision_text, pressure_label
from .effort import select_effort
from .estimation import Operation
from .models import edit_model, objective_route, pick_model
from .quota import Allowance, Quota, quota_text
from .routing import objective_model
from .selection import Route, Task, preview
from .storage import connect_readonly


PREVIEW_STAGES = {
    "Inspect": "inspection", "Answer": "answer", "Edit": "implementation",
    "Review": "review", "Savi handoff": "savi_brief", "CLI work": "cli_edit",
}
QUOTA_SCENARIOS = ("Cached allowance", "Healthy allowance", "Low weekly allowance", "Stale allowance")


def preview_decision(app, configuration, catalog, quota, *, request, stage="Inspect",
                     scenario=QUOTA_SCENARIOS[0], complex_cli=False, override=None, now=None):
    """Preview initial selection using the same policy and recent ledger as dispatch."""
    now = now or datetime.now(timezone.utc)
    supervisor, models, behavior = configuration
    if scenario != QUOTA_SCENARIOS[0]:
        quota = Quota(Allowance(78, int(now.timestamp()) + 3 * 3600),
                      Allowance(8 if scenario == QUOTA_SCENARIOS[2] else 72, int(now.timestamp()) + 72 * 3600),
                      now, stale=scenario == QUOTA_SCENARIOS[3])
    names = tuple(entry.identifier for entry in catalog)
    legacy_budget = ExecutionBudget.for_scope("Edit" if stage == "CLI work" else stage, request, quota,
                                               files=3 if complex_cli else 0, conserve=behavior.conserve_usage)
    budget = replace(legacy_budget, adaptive=True)
    configured = behavior.adaptive_options.model_selection == "configured"
    provider, pin = "codex", override
    desired = budget.desired_effort(stage)
    if stage == "CLI work":
        selection = edit_model(models, override, complex_edit=complex_cli, catalog=names)
        old_model, reason = selection.model_id, selection.reason
        model = old_model
        pin = pin or (edit_model(models, complex_edit=complex_cli).model_id if configured else None)
        desired = "high" if complex_cli else "low"
    elif stage == "Savi handoff":
        from .savi import SUBSTANTIAL_BUILD, build_scope, focused_brief

        scope, _ = build_scope(request)
        legacy_budget = ExecutionBudget.for_scope(stage, request, quota,
                                                  files=3 if SUBSTANTIAL_BUILD.search(scope) else 0,
                                                  conserve=behavior.conserve_usage)
        budget = replace(legacy_budget, adaptive=True)
        focused = focused_brief(request)
        old_model = models[0] or pick_model(names, "focused" if focused or legacy_budget.limited else "standard")
        model = models[0] or pick_model(names, "focused" if focused else "standard")
        pin = models[0] if configured else None
        reason = "Savi brief drafting."
        desired = "low" if focused and budget.tier != "complex" else budget.desired_effort(stage)
    else:
        provider, old_model, reason = objective_model(stage, request, supervisor, models[0], names,
                                                      limited=legacy_budget.limited)
        _, model, _ = objective_model(stage, request, supervisor, models[0], names)
        if stage in ("Inspect", "Review"):
            pin = supervisor.model if supervisor.provider == "codex" else None
            if configured and not pin and objective_route(stage, request) == "focused":
                pin = models[0]
        elif configured:
            pin = models[0]
    fixed = None if behavior.effort == "auto" else behavior.effort
    supported = next((entry.efforts for entry in catalog if entry.identifier == old_model), ())
    legacy_effort = select_effort(supported, fixed or desired, (budget.five_hour, budget.weekly),
                                  conserve=behavior.conserve_usage) if provider == "codex" else None
    if provider == "codex" and legacy_budget.exhausted:
        old_model, legacy_effort, reason = None, None, "Ordinary Codex usage unavailable."
    baseline = Route(old_model, legacy_effort, reason.strip())
    scope = Route(model, desired, "Scope-based route.")
    operation = Operation(pin, fixed, PREVIEW_STAGES[stage], budget.tier, len(request), provider=provider)
    task = Task(operation, request=request, strict_validation=stage == "Review")
    db = connect_readonly(app)
    rows = []
    if db is not None:
        with closing(db):
            rows = routing_history(db, now)
    # Simulated reports do not extend the calibration series of the real account.
    policy, blocked = policy_for(rows if scenario == QUOTA_SCENARIOS[0] else (), quota, now, behavior)
    result = preview(task, catalog, rows, now=now, quota=quota, behavior=replace(behavior, adaptive_execution=True),
                     policy=policy, legacy=baseline, scope=scope, use_quota_for_calibration=scenario == QUOTA_SCENARIOS[0])
    selected = result.selected.first if result.selected and not blocked else None
    route = f"{selected.model} / {selected.effort}" if selected else "No Codex selection"
    if provider != "codex":
        route = f"Keep {provider} / {old_model or 'provider default'}"
    details = decision_record(result, task, policy)
    if blocked and provider == "codex":
        details.update(model=None, rationale=blocked, windows={}, confidence="none")
    if not catalog and provider == "codex":
        details["restrictions"].append("Refresh model discovery in Settings or supply a hypothetical CLI catalogue.")
    freshness = quota_text(quota, now=now).splitlines()
    old_route = (f"{baseline.model or 'Provider default'} / {baseline.effort or 'Provider default'}"
                 if not legacy_budget.exhausted or provider != "codex" else "Blocked")
    return (f"Adaptive proposal · {route}\n"
            f"Legacy comparison · {old_route} · {baseline.reason}\n"
            f"{scenario} · {' · '.join(freshness[:2])}\n"
            + (freshness[2] + "\n" if scenario == QUOTA_SCENARIOS[0] else "") +
            "Planning preview · Request length only. Execution rechecks the full prompt, capabilities and call limits.\n\n"
            + decision_text(details))


def recent_call_details(app, task, attempt):
    db = connect_readonly(app)
    if db is None:
        return []
    with closing(db):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='model_calls'").fetchone():
            return []
        return db.execute("""SELECT * FROM model_calls WHERE task_id=? AND attempt_number=? ORDER BY call_id""",
                          (task, attempt)).fetchall()


def dashboard_text(app, behavior, quota, *, now=None):
    now = now or datetime.now(timezone.utc)
    db = connect_readonly(app)
    history = []
    recent = []
    if db is not None:
        with closing(db):
            history = routing_history(db, now)
            cutoff = (now - timedelta(days=7)).isoformat()
            recent = [row for row in history if cutoff <= row["started_at"] <= now.isoformat()]
    policy, blocked = policy_for(history, quota, now, behavior)
    if not behavior.adaptive_execution:
        policy = replace(policy, five_hour=WindowPlan(reserve=0), weekly=WindowPlan(reserve=0))
        blocked = ""
    estimate = ResourceScenario(history, now=now, quota=quota, five_hour=policy.five_hour, weekly=policy.weekly)
    title = f"Active profile · {behavior.profile.title()}" if behavior.adaptive_execution else "Active mode · Legacy"
    lines = [title]
    for name in WINDOWS:
        window = estimate.windows[name]
        lines.append(f"{WINDOW_LABELS[name]} · {pressure_label(window.pressure)} estimated pressure "
                     f"({window.confidence if window.pressure is not None else window.status.replace('_', ' ')})")
    if blocked:
        lines.append(blocked)
    if not recent:
        return "\n".join([*lines, "", "No recorded model calls in the last 7 days."])
    passed = sum(row["validation_outcome"] == "passed" and row["execution_outcome"] == "succeeded" for row in recent)
    failed = sum(row["validation_outcome"] == "failed" for row in recent)
    recovery = sum(row["is_recovery"] for row in recent)
    daily = Counter(row["started_at"][:10] for row in recent)
    models = Counter(row["actual_model"] or "Unreported" for row in recent)
    efforts = Counter(row["actual_effort"] or "Unreported" for row in recent)

    def distribution(counts):
        common = counts.most_common(6)
        remaining = sum(counts.values()) - sum(count for _, count in common)
        return " · ".join(f"{name} {count}" for name, count in common + ([("Other", remaining)] if remaining else []))

    lines.extend([
        "", f"Last 7 days · {len(recent):,} recorded calls",
        "Calls by UTC date · " + " · ".join(f"{day[5:]} {count}" for day, count in sorted(daily.items())),
        f"Provider-reported models · {distribution(models)}",
        f"Provider-reported effort · {distribution(efforts)}",
        f"Recovery calls · {recovery} of {len(recent)} (includes manual retries)",
        (f"Validated calls · {passed}/{passed + failed} passed ({passed / (passed + failed):.0%})"
         if passed + failed else "Validated calls · No resolved validation"),
        f"Calls outside the validation rate · {len(recent) - passed - failed}",
    ])
    for row in reversed(recent):
        if "decision_json" in row.keys() and row["decision_json"]:
            try:
                confidence = json.loads(row["decision_json"]).get("confidence")
            except (ValueError, AttributeError):
                continue
            if confidence:
                lines.append(f"Latest adaptive decision · {confidence} estimate confidence")
                break
    return "\n".join(lines)
