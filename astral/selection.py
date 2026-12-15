"""Advisory Codex model/effort selection. No discovery, reservation or dispatch."""

from dataclasses import dataclass, replace

from .allowance import ResourceScenario, WindowPlan
from .budget import ExecutionBudget
from .codex_catalog import CatalogModel
from .completion import MIN_TASKS, MODEL_FAILURES, WINDOWS, Plan, affordability, completion, evaluate
from .effort import LEVELS, select_effort
from .estimation import Operation
from .models import edit_model, pick_model
from .preferences import Behavior
from .providers import Supervisor
from .quota import allowance_state
from .routing import objective_model


@dataclass(frozen=True)
class Policy:
    name: str = "CUSTOM"
    five_hour: WindowPlan = WindowPlan()
    weekly: WindowPlan = WindowPlan()
    ceiling: str = "xhigh"
    automatic_xhigh: bool = False
    max_recoveries: int = 1
    quality_margin: float = .05
    minimum_success: float | None = None
    automatic_escalation: bool = True
    cautious_fallback: bool = True
    automatic_ceiling: str | None = None

    def __post_init__(self):
        if (self.ceiling not in LEVELS or self.automatic_ceiling not in (None, *LEVELS)
                or type(self.automatic_xhigh) is not bool):
            raise ValueError("Invalid reasoning policy")
        if type(self.max_recoveries) is not int or self.max_recoveries not in (0, 1):
            raise ValueError("Plan zero or one targeted recovery")
        if not 0 <= self.quality_margin <= 1 or (
                self.minimum_success is not None and not 0 <= self.minimum_success <= 1):
            raise ValueError("Quality settings must be fractions between zero and one")

    @property
    def measured_floor(self):
        return .5 if self.minimum_success is None else self.minimum_success


BALANCED = Policy("BALANCED")
ECONOMY = Policy("ECONOMY", WindowPlan(reserve=10), WindowPlan(reserve=10), quality_margin=.12)
PERFORMANCE = Policy("PERFORMANCE", quality_margin=0)
CUSTOM = Policy()


@dataclass(frozen=True)
class Task:
    """One operation. Non-null model/effort are pins. Supply remaining slots after holds."""
    operation: Operation
    request: str = ""
    files: int = 0
    dependencies: int = 0
    technical: bool = False
    strict_validation: bool = False
    images: bool = False
    required: tuple[str, ...] = ()
    minimum_effort: str = "minimal"
    calls_left: int = 1
    correction_chars: int | None = None
    previous_failure: str | None = None
    targeted: bool = False
    recoveries_used: int = 0
    manual_retry: bool = False

    def __post_init__(self):
        if self.operation.complexity not in ("simple", "standard", "complex"):
            raise ValueError("Use the execution budget tier")
        if self.minimum_effort not in LEVELS:
            raise ValueError("Unknown minimum effort")
        for value in (self.files, self.dependencies, self.calls_left, self.recoveries_used):
            if type(value) is not int or value < 0:
                raise ValueError("Task counts must be nonnegative integers")
        if self.correction_chars is not None and (type(self.correction_chars) is not int or self.correction_chars < 1):
            raise ValueError("A planned correction needs a positive prompt length")
        if (self.previous_failure or self.targeted or self.recoveries_used) and not self.operation.recovery:
            raise ValueError("Mark a follow-up to a failure as a recovery operation")
        if self.manual_retry and (not self.operation.recovery or self.previous_failure or self.targeted or self.recoveries_used):
            raise ValueError("Keep creator-initiated retries separate from automatic corrections.")

    @property
    def demanding(self):
        return (self.technical or self.strict_validation or self.operation.complexity == "complex"
                or self.files >= 3 or self.dependencies >= 3
                or self.operation.category in ("verification", "savi_verification", "review", "savi_integration"))


@dataclass(frozen=True)
class Route:
    model: str | None
    effort: str | None
    reason: str


@dataclass(frozen=True)
class Preview:
    profile: str
    legacy: Route
    selected: Plan | None
    alternatives: tuple[Plan, ...]
    pressure: dict[str, float | None]
    confidence: str
    rationale: str
    restrictions: tuple[str, ...]


def _legacy(task, catalog, budget):
    """Simulate the current policy using resolved model settings and frozen inputs."""
    op = task.operation
    names = tuple(catalog)
    if op.provider != "codex":
        return Route(op.model, op.effort, f"Keep the {op.provider} provider route.")
    if budget.exhausted:
        return Route(None, None, "Ordinary Codex usage unavailable.")
    if op.category in ("cli_edit", "smoke_check"):
        complex_edit = op.complexity == "complex"
        selection = edit_model((None, None), op.model, complex_edit=complex_edit, catalog=names)
        model = op.model if op.category == "smoke_check" or op.recovery else selection.model_id
        reason = "CLI default or previous selection." if op.category == "smoke_check" or op.recovery else selection.reason
        desired = "high" if complex_edit else "low"
    elif op.category == "savi_reference_image":
        model, desired, reason = op.model or pick_model(names, "visual"), "low", "Visual route."
    elif op.category == "savi_brief":
        from .savi import focused_brief
        focused = focused_brief(task.request)
        route = "focused" if focused or budget.limited else "standard"
        model, reason = op.model or pick_model(names, route), f"Savi {route} route."
        desired = "low" if focused and op.complexity != "complex" else budget.desired_effort("Savi handoff")
    else:
        stage = {"answer": "Answer", "review": "Review", "implementation": "Edit",
                 "savi_integration": "Edit"}.get(op.category, "Inspect")
        _, model, reason = objective_model(stage, task.request, Supervisor(model=op.model), op.model,
                                           names, shared_count=task.dependencies, images=task.images,
                                           limited=budget.limited)
        desired = budget.desired_effort(stage, images=task.images)
    requested = op.effort if op.effort in LEVELS else desired
    supported = catalog[model].efforts if model in catalog else ()
    effort = select_effort(supported, requested, (budget.five_hour, budget.weekly), conserve=budget.conserve and not budget.adaptive)
    return Route(model, effort, reason.strip() or "Configured model.")


def _eligible(task, catalog, policy, restrictions):
    op = task.operation
    required = {"text", *task.required}
    if task.images:
        required.add("image")
    ceiling = (policy.automatic_ceiling or policy.ceiling) if op.effort is None else policy.ceiling
    if op.model is not None and op.model not in catalog:
        restrictions.append(f"Requested model {op.model} is unavailable in this catalogue.")
    for model in catalog.values():
        name = model.identifier
        if op.model is not None and name != op.model:
            continue
        missing = required.difference(model.capabilities)
        if missing:
            restrictions.append(f"{name} lacks confirmed support for {', '.join(sorted(missing))}.")
            continue
        if op.effort is not None and op.effort not in model.efforts:
            restrictions.append(f"{name} does not advertise requested effort {op.effort}.")
            continue
        if not model.efforts:
            restrictions.append(f"{name} reports no supported efforts.")
        for level in dict.fromkeys(model.efforts):
            if op.effort is not None and op.effort != level:
                continue
            if level not in LEVELS:
                restrictions.append(f"{name}/{level} is unsupported by the runner.")
            elif not LEVELS.index(task.minimum_effort) <= LEVELS.index(level) <= LEVELS.index(ceiling):
                restrictions.append(f"{name}/{level} outside required range {task.minimum_effort}–{ceiling}.")
            elif level == "xhigh" and not (policy.automatic_xhigh or op.effort):
                restrictions.append(f"{name}/xhigh requires explicit opt-in.")
            else:
                yield replace(op, model=name, effort=level)


def _recovery_limit(task, policy, budget):
    if task.recoveries_used >= policy.max_recoveries:
        return "Recovery limit reached."
    if budget.tight:
        return "Automatic recovery restricted by low allowance."
    if task.operation.recovery:
        if task.previous_failure not in MODEL_FAILURES or not task.targeted:
            return "Avoid repeating a call without a model-related failure and a targeted correction."
    elif task.correction_chars is None or task.calls_left < 2:
        return "No targeted correction specified or no spare call slot."
    return None


def _plans(first, corrections, limit, retry):
    if retry:
        return [completion(first, affordability_status=affordability(first))]
    fits = set()
    options = []
    for correction in corrections:
        fit = affordability(first, correction)
        fits.add(fit)
        if fit == "affordable" and first.evidence.probability and first.evidence.probability < 1:
            options.append(completion(first, correction, affordability_status=fit))
    status = ("restricted" if limit else "affordable" if "affordable" in fits else
              "insufficient" if fits == {"insufficient"} else "unknown")
    return [completion(first, affordability_status=status), *options]


def _comparable_points(plan, name):
    if plan.points_per_success[name] is None:
        return False
    return all(getattr(c.resources, name).operation_points.samples >= MIN_TASKS
               for c in (plan.first, plan.recovery) if c)


def _rank(task, plans, policy, pressure, legacy, budget):
    """Choose a common unit across comparable paths, never treating a missing cost as zero."""
    measured = [plan for plan in plans if plan.reliability is not None]
    peak = max((p for p in pressure.values() if p is not None), default=0)
    if not measured:
        target = legacy.effort if legacy.effort in LEVELS else "medium"
        if task.demanding or (task.operation.recovery and not task.manual_retry):
            target = "high"
        elif task.images or task.dependencies or task.files > 1:
            target = "medium"
        conserve = policy.cautious_fallback if budget.adaptive else budget.conserve
        if conserve and (budget.limited or None in pressure.values() or peak >= .5):
            target = "low" if budget.tight else LEVELS[min(2, LEVELS.index(target))]

        def distance(plan):
            return (plan.first.model != legacy.model,
                    abs(LEVELS.index(plan.first.effort) - LEVELS.index(target)),
                    LEVELS.index(plan.first.effort))
        reason = ("Insufficient comparable history. Prefer the eligible legacy model and the closest "
                  f"supported effort to {target} for this scope and allowance.")
        return min(plans, key=distance), reason

    # Only compare account points when every competing option has a signal in
    # that window. Minimise the largest pressure-weighted share of headroom.
    best = max(p.reliability for p in measured)
    margin = policy.quality_margin * (0.5 if task.demanding else 1)
    if peak >= .5:
        margin *= 1.5
    competitive = [p for p in measured if p.reliability >= best - margin]
    common = [name for name in WINDOWS if pressure[name] and
              all(_comparable_points(p, name) for p in competitive)]
    comparable_tokens = all(p.tokens_per_success is not None for p in competitive)

    def score(plan):
        burden = max((pressure[name] * plan.points_per_success[name]
                      / getattr(plan.first.resources, name).available_points for name in common), default=0)
        return (burden, plan.tokens_per_success if comparable_tokens else 0, -plan.reliability, plan.recovery is not None,
                plan.first.model != legacy.model, plan.first.effort != legacy.effort)

    if not common and not comparable_tokens:
        return min(competitive, key=score), "Costs are incomplete. Used the strongest supported completion score."
    metric = f"pressure-weighted share of {', '.join(common)} headroom" if common else "observed tokens"
    reason = (f"Lowest {metric} per validated success within {margin * 100:g} percentage points of the best conservative "
              f"completion score ({best:.1%}).")
    return min(competitive, key=score), reason


def preview(task: Task, catalog: tuple[CatalogModel, ...], calls, *, now, quota=None, snapshots=(),
            policy=BALANCED, behavior=Behavior(), legacy=None, scope=None, use_quota_for_calibration=True) -> Preview:
    """Compare a frozen Codex route with a recommendation. No live fallback is invoked."""
    behavior.validated()
    models = {entry.identifier: entry for entry in catalog}
    if len(models) != len(catalog):
        raise ValueError("Duplicate model identifier in snapshot")
    op = task.operation
    if op.effort is None and behavior.effort != "auto":
        op = replace(op, effort=behavior.effort)
        task = replace(task, operation=op)
    scenario = ResourceScenario(calls, now=now, quota=quota, snapshots=snapshots,
                                five_hour=policy.five_hour, weekly=policy.weekly,
                                use_quota_for_calibration=use_quota_for_calibration)
    windows = allowance_state(quota, now=now) if quota and scenario.age >= 0 else (None, None, None)
    budget = ExecutionBudget(op.complexity, *windows, conserve=behavior.conserve_usage,
                             adaptive=behavior.adaptive_execution)
    legacy = legacy or _legacy(task, models, replace(budget, adaptive=False))
    scope = scope or legacy
    if not policy.automatic_escalation and scope.effort in LEVELS:
        policy = replace(policy, automatic_ceiling=min((policy.automatic_ceiling or policy.ceiling, scope.effort),
                                                       key=LEVELS.index))
    pressure = {name: window.pressure for name, window in scenario.windows.items()}
    restrictions = []
    plans = []

    def result(reason, selected=None, confidence="none"):
        return Preview(policy.name, legacy, selected, tuple(p for p in plans if p is not selected),
                       pressure, confidence, reason, tuple(restrictions))

    if op.provider != "codex":
        return result(f"Keep the configured {op.provider} route. Only Codex pairs are evaluated.")
    if budget.exhausted:
        return result("Ordinary Codex usage unavailable. Wait for a fresh allowance report.")
    if not task.calls_left:
        return result("No dispatch slots left after mandatory holds.")
    if op.model is not None:
        restrictions.append(f"Model pinned to {op.model}.")
    if op.effort is not None:
        restrictions.append(f"Effort pinned to {op.effort}.")
    for name, window in scenario.windows.items():
        if budget.adaptive and window.status in ("conflict", "future"):
            return result(f"Refresh the {name} allowance before dispatch ({window.status}).")
        if window.available_points == 0:
            return result(f"No {name} headroom after reserves and pending calls.")
        if window.status != "current":
            restrictions.append(f"{name} allowance {window.status}.")
    automatic = op.recovery and not task.manual_retry
    limit = "Creator-initiated retry." if task.manual_retry else _recovery_limit(task, policy, budget)
    if limit and automatic:
        return result(limit)
    if limit:
        restrictions.append(limit)
    pairs = list(_eligible(task, models, policy, restrictions))
    if not pairs:
        return result("No compatible model and effort in the supplied catalogue.")
    minimum = policy.measured_floor
    corrections = []
    if not op.recovery and not limit:
        for pair in pairs:
            repair = evaluate(replace(pair, recovery=True, prompt_chars=task.correction_chars), scenario)
            # A planned correction must qualify when reconsidered on its own.
            if repair.evidence.probability and repair.evidence.probability >= minimum:
                corrections.append(repair)
        if not corrections:
            restrictions.append("No targeted correction has sufficient success evidence.")
    feasible = []
    for pair in pairs:
        first = evaluate(pair, scenario)
        fit = affordability(first)
        if budget.adaptive:
            for name in WINDOWS:
                window = getattr(first.resources, name)
                if window.available_points is not None and window.available_points < max(
                        1, window.operation_points.high or 1):
                    fit = "insufficient"
        label = f"{pair.model}/{pair.effort}"
        if fit == "insufficient" or (automatic and fit != "affordable"):
            restrictions.append(f"{label} has {fit} allowance headroom.")
            continue
        for plan in _plans(first, corrections, limit, op.recovery):
            plans.append(plan)
            path = label
            if plan.recovery:
                path += f" then {plan.recovery.model}/{plan.recovery.effort}"
            if plan.probability is None and (policy.minimum_success is not None or automatic):
                restrictions.append(f"{path} lacks enough validated outcomes to establish success.")
            elif plan.probability == 0 or (plan.probability is not None and plan.probability < minimum):
                restrictions.append(f"{path} below the minimum measured completion rate of {minimum:.1%}.")
            else:
                feasible.append(plan)
    if not feasible:
        return result("No path meets the resource and quality requirements.")
    selected, reason = _rank(task, feasible, policy, pressure, scope, budget)
    confidence = "medium"
    if (selected.tokens_per_success is None or selected.first_affordability == "unknown"
            or any(getattr(c.resources, name).operation_points.confidence != "medium"
                   for c in (selected.first, selected.recovery) if c for name in WINDOWS)):
        confidence = "low"
    if selected.first_affordability == "unknown":
        reason += " Initial allowance cost or headroom is unconfirmed."
    if selected.recovery:
        reason += " Includes one targeted correction only after a model-related failure."
    return result(reason, selected, confidence)
