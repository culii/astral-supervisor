"""Versioned objective plans. All writes share the transaction of the related attempt."""

from contextlib import closing
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
import json
from uuid import uuid4

from .storage import connect
from .mission import Mission


TERMINAL = {"completed", "superseded"}
TRANSITIONS = {
    "pending": {"ready"},
    "ready": {"running", "awaiting_savi", "awaiting_creator_input", "blocked"},
    "running": {"completed", "blocked", "failed", "awaiting_creator_input", "ready"},
    "awaiting_savi": {"running"},
    "awaiting_creator_input": {"running"},
    "blocked": {"running"},
    "failed": {"running"},
}
# Only the supervisor can supply these results. A claim, report or draft cannot pass a build.
ACCEPTANCE = {
    "work": {"local_checks", "answer", "milestone_checked"},
    "prepare": {"preparation", "local_checks"},
    "brief": {"handoff_prepared"},
    "build": {"delivery_checked"},
    "verify": {"inspection"},
    "integrate": {"local_checks"},
    "deploy": {"dev_deployed"},
    "playtest": {"gameplay_checked"},
    "review": {"checks_reviewed"},
}


@dataclass(frozen=True)
class Evidence:
    version: int
    attempt: int
    kind: str
    detail: str = ""
    dev_revision: str | None = None


@dataclass
class Handoff:
    """The owning build phase supplies task, version, phase ID and deliverable."""
    attempt: int
    world: str | None
    provider: str | None
    handle: str | None
    baseline: str | None
    prompts: list[dict]
    checks: list[str]
    message: str = ""
    started: float | None = None
    next_poll: float | None = None
    deadline: float | None = None
    failures: int = 0
    candidate: str | None = None
    since: float | None = None
    checked: str | None = None
    review: str | None = None
    inspections: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    state_revision: str | None = None
    last_check: float | None = None
    return_id: str = ""
    template_version: int = 1
    reports: list[dict] = field(default_factory=list)
    repairs: list[dict] = field(default_factory=list)


@dataclass
class Phase:
    kind: str
    worker: str
    deliverable: str
    checks: list[str]
    dependencies: list[str] = field(default_factory=list)
    phase_id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "pending"
    evidence: list[Evidence] = field(default_factory=list)
    handoff: Handoff | None = None

    @property
    def attempts(self):
        return sorted({item.attempt for item in self.evidence})

    @property
    def handoffs(self):
        return [item.attempt for item in self.evidence if item.kind == "handoff_prepared"]

    @property
    def dev_revision(self):
        return next((e.dev_revision for e in reversed(self.evidence) if e.dev_revision), None)


@dataclass
class TaskPlan:
    task_id: str
    original_objective: str
    effective_objective: str
    workspace: str
    world: str | None
    route: str
    routing_reason: str
    direct_scope: str = ""
    savi_scope: str = ""
    version: int = 1
    reason: str = "Initial objective"
    phases: list[Phase] = field(default_factory=list)
    routing_evidence: list[str] = field(default_factory=list)
    routing_order: str = ""
    routing_policy: str = "auto"
    routing_action: str = ""
    following: list[str] = field(default_factory=list)
    hold: str = ""
    mission: Mission | None = None

    @property
    def current(self):
        return next((p for p in self.phases if p.status not in TERMINAL), None)

    @property
    def outstanding_checks(self):
        return list(dict.fromkeys(c for p in self.phases if p.status not in TERMINAL for c in p.checks))

    @property
    def signed_off(self):
        return bool(not self.current and self.phases and self.phases[-1].status == "completed"
                    and self.phases[-1].kind in ("playtest", "review"))

    @property
    def dev_revision(self):
        return next((p.dev_revision for p in reversed(self.phases) if p.dev_revision), None)

    @property
    def playtest_revision(self):
        # A checkout snapshot, a prior deployment and a prepared brief are
        # all insufficient proof for a subsequent change.
        for phase in reversed(self.phases):
            if phase.status == "superseded":
                continue
            if self.mission and phase.kind == "work":
                return next((e.dev_revision for e in reversed(phase.evidence)
                             if e.kind == "milestone_checked"), None)
            if phase.kind in ("deploy", "build"):
                return next((e.dev_revision for e in reversed(phase.evidence)
                             if e.kind in ("dev_deployed", "delivery_checked")), None)
            if phase.kind not in ("playtest", "review", "verify"):
                return None

    @property
    def retry_production_inspection(self):
        phase = self.current
        return bool(self.mission and not self.hold and phase and phase.kind == "work"
                    and phase.status == "blocked" and not any(e.kind == "interrupted" for e in phase.evidence)
                    and any(e.kind == "review_required" and (
                        "Planning stopped after one recovery attempt." in e.detail
                        or "Production inspection inconclusive." in e.detail) for e in phase.evidence))

    @property
    def next_action(self):
        phase = self.current
        if self.hold:
            return "creator", "Paused. Reply with Resume task when ready."
        if not phase:
            return None, "Plan complete"
        if phase.kind == "brief" and phase.status == "ready":
            return "creator", "Reply Continue to draft the saved Savi brief."
        if phase.kind == "deploy" and phase.status == "blocked":
            return "creator", "Local checks passed. Reconcile the unconfirmed Spawn dev deployment before testing."
        if phase.handoff and phase.handoff.repairs:
            repair = phase.handoff.repairs[-1]
            if repair["revision"] == phase.handoff.candidate and not repair.get("finished"):
                return "creator", phase.handoff.message
        if phase.handoff and phase.handoff.message and phase.status in ("awaiting_savi", "blocked"):
            if not any(e.kind == "interrupted" for e in phase.evidence):
                return ("astral" if phase.handoff.next_poll else "creator"), phase.handoff.message
        if self.retry_production_inspection:
            return "creator", "Reply Continue to retry the saved production inspection."
        if phase.status in ("blocked", "failed"):
            return "creator", "Review the last attempt and reconcile any changes before retrying."
        if phase.status == "awaiting_savi":
            return "creator", "Share the brief with Savi, then choose Savi has started in Your feedback."
        if phase.status == "awaiting_creator_input" and phase.worker != "creator":
            for event in reversed(phase.evidence):
                if event.kind in ("decision", "restriction"):
                    return "creator", event.detail
            return "creator", "Review the saved result and provide feedback."
        if phase.kind == "playtest" and self.world and not self.playtest_revision:
            return "creator", "Confirm the changes on Spawn dev before Player Mode testing."
        if phase.status == "running":
            return "astral", "Await the running attempt. Check its effects if interrupted."
        if self.mission and phase.kind == "work" and phase.status == "ready" and not phase.attempts:
            return "creator", "Production checkpoint saved. Reply Continue to resume."
        return phase.worker, phase.deliverable

    def validate(self):
        # A topological order is required, so this rejects cycles as well as missing edges.
        earlier = {}
        for phase in self.phases:
            if not phase.phase_id or phase.phase_id in earlier or phase.kind not in ACCEPTANCE:
                raise ValueError("Invalid or duplicate phase.")
            if phase.status not in TRANSITIONS and phase.status not in TERMINAL:
                raise ValueError("Unknown phase status.")
            for dep in phase.dependencies:
                if dep not in earlier:
                    raise ValueError("Missing, forward or circular phase dependency.")
                if phase.status not in ("pending", "superseded") and earlier[dep] != "completed":
                    raise ValueError("Phase dependencies have not completed.")
            if phase.status == "completed" and not any(
                    e.kind in ACCEPTANCE[phase.kind] for e in phase.evidence):
                raise ValueError("Completion requires phase-specific evidence.")
            earlier[phase.phase_id] = phase.status
        if sum(p.status == "running" for p in self.phases) > 1:
            raise ValueError("Only one phase can run at a time.")

    def transition(self, phase, status, evidence=None):
        if phase is not self.current or status not in TRANSITIONS.get(phase.status, ()):
            raise ValueError("Invalid phase transition or unmet dependency.")
        completed = {p.phase_id for p in self.phases if p.status == "completed"}
        if not completed.issuperset(phase.dependencies):
            raise ValueError("Phase dependencies have not completed.")
        if status == "completed" and (not evidence or evidence.kind not in ACCEPTANCE[phase.kind]):
            raise ValueError("Completion requires phase-specific evidence.")
        if evidence:
            phase.evidence.append(evidence)
        phase.status = status
        if status == "completed":
            self.activate()

    def activate(self):
        phase = self.current
        if phase and phase.status == "pending":
            self.transition(phase, "ready")
            if phase.kind == "build":
                self.transition(phase, "awaiting_savi")
            elif phase.worker == "creator":
                self.transition(phase, "awaiting_creator_input")

    def append(self, kind, worker, deliverable, *checks):
        previous = next((p for p in reversed(self.phases) if p.status != "superseded"), None)
        dependencies = [previous.phase_id] if previous else []
        self.phases.append(Phase(kind, worker, deliverable, list(checks), dependencies))
        self.activate()

    def insert_after(self, current, kind, worker, deliverable, *checks):
        """Insert a newly discovered prerequisite into the serial workflow."""
        phase = Phase(kind, worker, deliverable, list(checks), [current.phase_id])
        pos = self.phases.index(current) + 1
        for later in self.phases[pos:]:
            if later.status == "pending":
                later.dependencies = [phase.phase_id if d == current.phase_id else d for d in later.dependencies]
        self.phases.insert(pos, phase)

    def revise(self, reason):
        if not reason.strip():
            raise ValueError("A plan revision needs a reason.")
        for phase in self.phases:
            if phase.status not in TERMINAL:
                if phase.status == "running":
                    raise ValueError("Cannot replace running work.")
                phase.status = "superseded"
        self.version += 1
        self.reason = reason


def _json_fields(obj, *exclude):
    return json.dumps({f.name: getattr(obj, f.name) for f in fields(obj) if f.name not in exclude}, default=asdict)


def save_plan(db, plan):
    """Persist the active version only. Events belong to the version that recorded them."""
    if not db.in_transaction:
        raise ValueError("Plan changes require an attempt transaction.")
    plan.validate()
    task, version = plan.task_id, plan.version
    latest = db.execute("SELECT COALESCE(MAX(version),0) FROM task_plans WHERE task_id=?", (task,)).fetchone()[0]
    if version not in (latest, latest + 1):
        raise ValueError("Stale plan version.")
    db.execute("""INSERT INTO task_plans VALUES (?,?,?,?,?)
                  ON CONFLICT(task_id,version) DO UPDATE SET metadata=excluded.metadata""",
               (task, version, datetime.now(timezone.utc).isoformat(), plan.reason,
                _json_fields(plan, "task_id", "version", "reason", "phases")))
    # Index only live monitors. Historical versions retain the original state
    # but cannot queue work after revision, sign-off, a pause or interruption.
    phase = plan.current
    if (phase and phase.handoff and phase.handoff.next_poll is not None and not plan.hold
            and phase.status in ("awaiting_savi", "blocked")
            and not any(e.kind == "interrupted" for e in phase.evidence)):
        db.execute("INSERT OR REPLACE INTO savi_schedule VALUES (?,?,?)",
                   (task, phase.phase_id, phase.handoff.next_poll))
    else:
        db.execute("DELETE FROM savi_schedule WHERE task_id=?", (task,))
    for position, phase in enumerate(plan.phases):
        db.execute("""INSERT INTO plan_phases VALUES (?,?,?,?,?)
                      ON CONFLICT(task_id,version,phase_id) DO UPDATE SET definition=excluded.definition,
                      position=excluded.position""",
                   (task, version, phase.phase_id, position, _json_fields(phase, "phase_id", "evidence")))
        for event in phase.evidence:
            if event.version == version:
                db.execute("""INSERT INTO phase_evidence VALUES (?,?,?,?,?,?,?)
                              ON CONFLICT(task_id,version,phase_id,attempt,kind) DO NOTHING""",
                           (task, version, phase.phase_id, event.attempt, event.kind, event.detail, event.dev_revision))


def read_plan(db, task_id, version=None):
    row = db.execute("""SELECT version,reason,metadata FROM task_plans WHERE task_id=?
                        AND (? IS NULL OR version=?) ORDER BY version DESC LIMIT 1""",
                     (task_id, version, version)).fetchone()
    if not row:
        return None
    version, reason, metadata = row
    plan = TaskPlan(task_id, **json.loads(metadata), version=version, reason=reason)
    if plan.mission:
        plan.mission = Mission(**plan.mission)
    phases = {key: Phase(phase_id=key, **json.loads(body)) for key, body in db.execute(
        "SELECT phase_id,definition FROM plan_phases WHERE task_id=? AND version=? ORDER BY position",
        (task_id, version))}
    for phase in phases.values():
        if phase.handoff:
            phase.handoff = Handoff(**phase.handoff)
    for key, *event in db.execute("""SELECT phase_id,version,attempt,kind,detail,dev_revision
                                    FROM phase_evidence WHERE task_id=? AND version<=? ORDER BY rowid""",
                                 (task_id, version)):
        phases[key].evidence.append(Evidence(*event))
    plan.phases = list(phases.values())
    return plan


def get_plan(app, task_id, version=None):
    db = connect(app)
    if db is not None:
        with closing(db):
            db.execute("BEGIN")
            return read_plan(db, task_id, version)


def describe_plan(plan, attempt):
    mode = plan.route.replace("_", "-")
    lines = [f"Current plan v{plan.version} · {mode} · {plan.routing_reason}",
             plan.effective_objective, plan.reason]
    if plan.mission:
        lines.append(plan.mission.summary())
    if plan.routing_order:
        lines.append("Dependency order · " + plan.routing_order.replace("_", " "))
    lines.extend("Later assignment · " + scope for scope in plan.following)
    if plan.routing_evidence:
        lines.append("Routing evidence")
        lines.extend(plan.routing_evidence)
    for phase in plan.phases:
        link = " · includes selected attempt" if attempt in phase.attempts else ""
        revision = f" · dev {phase.dev_revision}" if phase.dev_revision else ""
        lines.append(f"{phase.worker.title()} · {phase.status} · {phase.deliverable}{revision}{link}")
        if phase.handoff:
            h = phase.handoff
            lines.append(f"Handoff {h.attempt} · {h.world or 'local'} · {h.provider or ''} {h.handle or ''} · "
                         f"dev baseline {h.baseline or 'unconfirmed'}")
            if h.return_id:
                lines.append(f"Return {h.return_id} · template v{h.template_version}")
            for report in h.reports:
                lines.append(f"Unverified {report['source']} report · {report['original']}")
            for repair in h.repairs:
                lines.append(f"Repair {repair['id']} · {repair['text']}")
            if h.state_revision:
                lines.append(f"Game state used for drafting · {h.state_revision}")
            if h.message:
                lines.append(h.message)
            for prompt in h.prompts:
                details = [f"{name.replace('_', ' ')} · {', '.join(values)}"
                           for name, values in prompt.items() if isinstance(values, list) and values]
                if details:
                    lines.append(f"Prompt {prompt['number']} · " + " · ".join(details))
                if reason := prompt.get("stage_reason"):
                    lines.append("Why the brief is staged · " + reason)
                for feature, source in prompt.get("existing_evidence", {}).items():
                    lines.append(f"{feature} · {source['path']}" + (f" · {source['anchor']}" if source.get("anchor") else ""))
            lines.extend("Creator note · " + note for note in h.notes)
        for item in phase.evidence:
            if item.kind in ("creator_report", "creator_confirmation", "delivery_checked", "handoff_started"):
                lines.append(item.kind.replace("_", " ").title() + " · " + item.detail)
            if item.kind in ("gameplay_checked", "checks_reviewed"):
                lines.append("Creator sign-off\n" + item.detail)
    if plan.outstanding_checks:
        lines.append("Outstanding checks")
        lines.extend(plan.outstanding_checks)
    if (plan.current and plan.current.worker == "creator" and not plan.hold
            and (not plan.world or plan.current.kind != "playtest" or plan.playtest_revision)):
        revision = f" at {plan.playtest_revision}" if plan.world and plan.current.kind == "playtest" else ""
        lines.extend(["After all checks pass, reply “all good” using Continue task. For individual observations, "
                      "use this line followed by one observation per check in order.", "Sign off checks" + revision])
    return "\n".join(lines)
