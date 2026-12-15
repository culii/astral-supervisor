"""Adapt Astral's existing serial objective, handoff and deployment paths to task plans."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import re

from .edit import git, git_paths, status, target_file
from .planned_edit import syntax_checks
from .plans import Evidence, TaskPlan, read_plan, save_plan
from .plan_recovery import claim
from .presentation import DEV_CONFIRMATION, PLAYTEST
from .routing import WorkRoute
from .spawn import CREDENTIAL
from .storage import connect
from .mission import checkpoint


def _route(plan, route):
    plan.route, plan.routing_reason = route.mode, route.reason[:500]
    plan.direct_scope, plan.savi_scope = route.direct_scope, route.savi_scope
    plan.routing_order, plan.routing_policy = route.order, route.policy
    plan.routing_action = route.action
    plan.following = list(route.following)
    plan.routing_evidence = list(route.evidence)


def _expects_deployment(plan):
    return plan.world and re.search(r"integrat|deploy|implement", plan.direct_scope, re.I)


def _handoff(plan, checks=(), *, already_drafted=False):
    if not already_drafted:
        plan.append("brief", "astral", "Prepare a scoped Savi brief", "Copyable instructions for " + plan.savi_scope)
    plan.append("build", "savi", plan.savi_scope, "Inspect the delivered files against the brief")
    deferred = plan.direct_scope if plan.routing_order == "savi_first" else next(iter(plan.following), "")
    plan.append("verify", "astral", deferred or "Verify the result and integrate applicable changes",
                "Inspect the checkout and check any integration edits")
    if _expects_deployment(plan):
        plan.append("deploy", "astral", "Deploy verified integration to dev", "Confirm the remote revision")
    plan.append("playtest", "creator", "Check the resulting gameplay in Player Mode",
                *dict.fromkeys(checks or ["Playtest the delivered changes"]))


def _start_scope(plan, route, stage, request, checks=()):
    _route(plan, route)
    if stage != "Savi handoff":
        if route.mode in ("mixed", "savi"):
            plan.append("prepare", "astral", _preparation(route), "Check preparation before delegation")
        else:
            check = "Return an answer" if stage == "Answer" or route.mode == "read_only" else "Verify the requested change against the working tree"
            plan.append("work", "astral", request, check)
    if route.savi_scope:
        _handoff(plan, checks)


def begin_phase(db, task_id, number, route, *, feedback=None, guidance=False, returning=False,
                prepared=False, dev_revision=None, mission=None):
    row = db.execute("""SELECT t.prompt,t.workspace,a.request_text,a.objective_stage,a.savi_world,a.user_feedback
                        FROM tasks t JOIN attempts a USING(task_id) WHERE task_id=? AND number=?""",
                     (task_id, number)).fetchone()
    original, workspace, request, stage, world, report = row
    plan = read_plan(db, task_id)
    if plan and plan.hold and not guidance:
        raise ValueError("This task is paused. Use Resume task in feedback first.")
    brief = stage == "Savi handoff"
    if brief and (not route or not route.savi_scope):
        route = WorkRoute("savi", "Prepare the requested Savi handoff.", savi_scope=request)
    if not plan:
        plan = TaskPlan(task_id, original, original, workspace, world, route.mode, route.reason)
        if feedback and not guidance and not returning:
            plan.reason = feedback
            plan.effective_objective += "\nUpdated scope: " + feedback
        if returning:
            # First planned action on a legacy task. Never backfill an earlier attempt.
            plan.route = "mixed"
            plan.savi_scope = original
            _handoff(plan, already_drafted=True)
        else:
            _start_scope(plan, route, stage, request)
    elif mission:
        if not plan.mission or not plan.current or plan.current.status != "ready":
            plan.revise("Continue the full production mission")
            _start_scope(plan, route, stage, mission.focus)
        _route(plan, route)
    elif not guidance and not returning:
        current = plan.current
        if prepared:
            if not current or current.kind != "brief" or current.status != "ready":
                raise ValueError("Preparation must be verified before drafting a handoff.")
        elif brief and current and current.kind == "brief" and current.status == "failed" and not feedback:
            # A manual drafting retry belongs to the same phase and budget.
            pass
        elif feedback or brief or not current or current.kind in ("review", "playtest", "deploy", "brief"):
            checks = [check for p in plan.phases if p.kind == "playtest" and p.status == "pending"
                      for check in p.checks] if brief else []
            plan.revise(feedback or "Manual re-attempt of the saved request")
            if not brief:
                # A separate correction after final review or a changed scope starts its own plan.
                plan.mission = None
            if feedback and not plan.effective_objective.endswith("\nUpdated scope: " + feedback):
                plan.effective_objective += "\nUpdated scope: " + feedback
            if brief and feedback and feedback not in route.savi_scope:
                route = replace(route, savi_scope=route.savi_scope + "\nCorrection: " + feedback)
            _start_scope(plan, route, stage, request, checks)
        elif current.kind == "build":
            raise ValueError("Report Savi's result before continuing integration.")
    if world and plan.world and plan.world.lower() != world.lower():
        raise ValueError("The selected world does not match this task plan.")
    plan.world = plan.world or world
    if mission:
        plan.mission = mission
        plan.current.deliverable = mission.focus
    phase = plan.current or plan.phases[-1]
    if returning and phase.kind == "build" and report:
        phase.evidence.append(Evidence(plan.version, number, "creator_report", report))
    if not guidance:
        plan.transition(phase, "running")
    phase.evidence.append(Evidence(plan.version, number, "question" if guidance else "started", claim(task_id, number)))
    if dev_revision:
        phase.evidence.append(Evidence(plan.version, number, "dev_snapshot", "Clean refreshed checkout", dev_revision))
    save_plan(db, plan)
    return plan


def _preparation(route):
    if route.mode == "savi" or route.order == "savi_first":
        return "Inspect dependencies for the construction brief"
    return route.direct_scope


def refine_scope(plan, route, post_checks):
    """Reconcile only the running inspection and its unstarted dependents."""
    phase = plan.current
    if phase.kind not in ("work", "prepare"):
        return
    _route(plan, route)
    future = {p.kind: p for p in plan.phases if p.status == "pending"}
    if not route.savi_scope:
        phase.kind = "work"
        phase.deliverable = route.direct_scope
        phase.checks = ["Return findings" if route.mode == "read_only" else "Verify the requested change"]
        for dependent in future.values():
            dependent.status = "superseded"
        return
    phase.kind = "prepare"
    phase.deliverable = _preparation(route)
    phase.checks = ["Check preparation before delegation"]
    if "build" not in future:
        _handoff(plan, post_checks)
        return
    future["brief"].checks = ["Copyable instructions for " + route.savi_scope]
    future["build"].deliverable = route.savi_scope
    future["verify"].deliverable = (route.direct_scope if route.order == "savi_first"
                                     else "Verify the result and integrate applicable changes")
    if _expects_deployment(plan) and "deploy" not in future:
        plan.insert_after(future["verify"], "deploy", "astral", "Deploy verified integration to dev",
                          "Confirm the remote revision")
    elif "deploy" in future and not _expects_deployment(plan):
        future["deploy"].status = "superseded"
        future["playtest"].dependencies = [future["verify"].phase_id]
    if post_checks:
        future["playtest"].checks = list(dict.fromkeys(post_checks))


def brief_baseline(app, project, world):
    """A checkout HEAD is useful for comparison, but never proves a dev revision."""
    if world:
        project = Path(app).resolve() / ".astral/worlds" / world[1:]
        if project.resolve() != project:
            return None
    if project and (Path(project) / ".git").exists():
        try:
            return git(Path(project), "rev-parse", "--verify", "HEAD").decode().strip()
        except ValueError:
            pass


def finish_brief(db, task, number, outcome, handoff, baseline):
    plan = read_plan(db, task)
    phase = plan.current
    if outcome == "brief_failed":
        plan.transition(phase, "failed", Evidence(plan.version, number, "draft_failed"))
    else:
        if baseline:
            phase.evidence.append(Evidence(plan.version, number, "local_baseline", baseline))
        plan.transition(phase, "completed", Evidence(plan.version, number, "handoff_prepared",
                                                     "Delivery unconfirmed", handoff.baseline))
        handoff.checks = list(dict.fromkeys([*plan.outstanding_checks,
                                             *(check for p in handoff.prompts for check in p.get("acceptance_checks", []))]))
        if not handoff.baseline:
            handoff.message = ("Share the brief and report the result manually. "
                               "No verified dev baseline is available for monitoring.")
        from .savi_returns import bind
        plan.current.handoff = handoff
        bind(plan, plan.current)
        if plan.mission:
            plan.mission.routes.append(f"Attempt {number} · Savi brief · " + CREDENTIAL.sub(
                "[redacted]", plan.savi_scope)[:350])
    save_plan(db, plan)


def check_delivery(plan, number, workspace, revision, files, proof=""):
    """Only an inspection of tracked artifacts can release the integration dependency."""
    if plan.current.kind != "build":
        return []
    if plan.world and not revision:
        raise ValueError("Verify the saved world's dev checkout before accepting delivery.")
    if not files or len(files) > 100 or status(workspace):
        raise ValueError("Delivery needs identifiable files in a clean checkout.")
    head = git(workspace, "rev-parse", "HEAD").decode().strip()
    if revision and revision != head:
        raise ValueError("The checkout changed after dev verification.")
    prior = plan.phases[:plan.phases.index(plan.current)]
    handoff = plan.current.handoff
    base = handoff.baseline if handoff else next((p.dev_revision for p in reversed(prior) if p.dev_revision), None)
    if prior and not base:
        base = next((e.detail for e in prior[-1].evidence if e.kind == "local_baseline"), None)
    if base:
        changed = git_paths(git(workspace, "diff", "--name-only", "-z", base, head, "--"))
        if not changed.intersection(files):
            raise ValueError("No inspected delivery changes since the handoff. Check the build before integrating.")
    checked = []
    for name in files:
        path = target_file(workspace, name)
        if not path.is_file() or path.stat().st_size > 512000:
            raise ValueError("The reported delivery files need manual inspection.")
        git(workspace, "--literal-pathspecs", "ls-files", "--error-unmatch", "--", name)
        if path.suffix.lower() in (".py", ".json", ".js", ".mjs", ".cjs"):
            checks, _ = syntax_checks(path, path.read_text(encoding="utf-8"))
            checked.extend(checks)
    detail = "Checked tracked files" + (" changed since the brief" if base else " (no confirmed prior baseline)")
    detail += ": " + ", ".join(files)
    if proof:
        detail += ". " + CREDENTIAL.sub("[redacted]", proof)
    if handoff:
        handoff.next_poll = handoff.review = None
        handoff.checked = revision
        if not handoff.reports and "Astral reconstruction" not in detail:
            detail += ". Astral reconstruction from checked project files (no Savi change report)."
        if handoff.return_id and handoff.return_id not in detail:
            detail += f" Return {handoff.return_id}."
        interfaces = sorted({name for p in handoff.prompts for name in p.get("interfaces", [])})
        if interfaces:
            detail += " Interfaces checked: " + ", ".join(interfaces)[:400]
        handoff.message = "Construction checked" + (f" at {revision[:12]}." if revision else " locally.")
    plan.transition(plan.current, "completed", Evidence(plan.version, number, "delivery_checked", detail, revision))
    if plan.mission:
        plan.mission.routes.append(f"Attempt {number} · Savi delivery · {revision or 'local'} · " + detail[:500])
    plan.transition(plan.current, "running", Evidence(plan.version, number, "inspection_started"))
    return [detail, *checked]


def _complete_local(plan, number, verification):
    phase = plan.current
    if phase.kind == "verify":
        phase.kind = "integrate"
    plan.transition(phase, "completed", Evidence(plan.version, number, "local_checks", verification))


def start_deployment(db, plan, number, diff, verification, outstanding, *, eligible=True):
    """Checkpoint local verification before the external action, even on process loss."""
    if not plan.current or plan.current.kind not in ("work", "prepare", "verify", "integrate"):
        raise ValueError("Deployment requires a verified local phase.")
    index = plan.phases.index(plan.current)
    if index + 1 == len(plan.phases) or plan.phases[index + 1].kind != "deploy":
        plan.insert_after(plan.current, "deploy", "astral", "Deploy verified edits to dev", "Confirm the remote revision")
    _complete_local(plan, number, verification)
    event = "deployment_started" if eligible else "deployment_skipped"
    plan.transition(plan.current, "running", Evidence(plan.version, number, event))
    if outstanding:
        _pending_checks(plan, outstanding)
    with db:
        updated = db.execute("""UPDATE attempts SET diff=?, verification=?
                                WHERE task_id=? AND number=? AND outcome='running'""",
                             (diff, verification, plan.task_id, number)).rowcount
        if not updated:
            raise ValueError("The attempt lost its deployment claim.")
        save_plan(db, plan)


def _pending_checks(plan, outstanding):
    checks = list(dict.fromkeys(outstanding))
    pending = next((p for p in plan.phases if p.kind in ("playtest", "review") and p.status in
                    ("pending", "awaiting_creator_input")), None)
    if pending:
        pending.checks = list(dict.fromkeys([*pending.checks, *checks]))
    else:
        gameplay = any(PLAYTEST.search(item) for item in checks)
        plan.append("playtest" if gameplay else "review", "creator", "Review outstanding checks", *checks)


def finish_phase(db, plan, number, outcome, verification, *, deployment=None, local=False,
                 outstanding=(), followup=None, guidance=False, diagnostic="", next_stage=None, findings=""):
    phase = plan.current
    if guidance:
        # A read-only answer about existing work must not advance or replace it.
        save_plan(db, plan)
        return
    if phase is None or phase.status != "running" or number not in phase.attempts:
        raise ValueError("No matching running phase.")
    if phase.kind == "deploy":
        match = DEV_CONFIRMATION.fullmatch(deployment or "")
        if match and outcome != "dev_push_failed":
            plan.transition(phase, "completed", Evidence(plan.version, number, "dev_deployed",
                                                        deployment, match[1]))
        else:
            plan.transition(phase, "blocked", Evidence(plan.version, number, "deployment_unconfirmed",
                                                       CREDENTIAL.sub("[redacted]", diagnostic)[-500:]))
    elif outcome == "stage_complete":
        plan.transition(phase, "ready", Evidence(plan.version, number, "stage_checked",
                                                f"{next_stage} next. {diagnostic}"))
    elif outcome == "milestone_checked" and phase.kind == "work" and plan.mission:
        plan.transition(phase, "completed", Evidence(plan.version, number, "milestone_checked",
                                                    verification, phase.dev_revision))
    elif outcome == "answered" and phase.kind == "work":
        plan.transition(phase, "completed", Evidence(plan.version, number, "answer"))
    elif outcome == "preparation_complete":
        plan.transition(phase, "completed", Evidence(plan.version, number, "preparation", verification))
    elif local:
        _complete_local(plan, number, verification)
    elif phase.kind == "verify" and verification.startswith("local verification") and outcome == "needs_review":
        # A conditional integration push is unnecessary if the checked delivery
        # already satisfies the objective. Do not invent a deployment result.
        for pending in plan.phases:
            if pending.status == "pending" and pending.kind == "deploy" and phase.phase_id in pending.dependencies:
                pending.status = "superseded"
                for later in plan.phases:
                    if pending.phase_id in later.dependencies:
                        later.dependencies = [phase.phase_id]
        plan.transition(phase, "completed", Evidence(plan.version, number, "inspection", verification))
    else:
        state = ("blocked" if outcome in ("blocked", "dev_push_failed") or phase.kind == "build"
                 else "failed" if verification == "failed" else "awaiting_creator_input")
        plan.transition(phase, state, Evidence(plan.version, number, "review_required",
                                             CREDENTIAL.sub("[redacted]", diagnostic or verification)[-1000:]))
    if plan.mission and phase.status == "completed" and not plan.mission.done:
        mission = plan.mission
        mission.routes.append(f"Attempt {number} · {phase.kind} · {phase.dev_revision or 'local'} · "
                              + CREDENTIAL.sub("[redacted]", findings or verification)[:240])
        if plan.current and plan.current.worker == "creator":
            outstanding = [*plan.current.checks, *outstanding]
            plan.current.status = "superseded"
        if not followup and not plan.current:
            checkpoint(plan, number, outcome, findings, outstanding)
            save_plan(db, plan)
            return
    if followup and phase.status == "completed":
        # Freeze the first pass before adding a further construction dependency.
        save_plan(db, plan)
        outstanding = [*plan.outstanding_checks, *outstanding]
        plan.revise("Integration requires another Savi pass. " + followup.savi_scope)
        _route(plan, followup)
        _handoff(plan, outstanding)
    elif outstanding and phase.kind != "deploy":
        if phase.status == "completed":
            _pending_checks(plan, outstanding)
        else:
            phase.checks = list(dict.fromkeys([*phase.checks, *outstanding]))
    save_plan(db, plan)


def record_checks(app, task_id, phase_id, results, *, expected_attempt, dev_revision=None,
                  confirmation=None, recover_version=None):
    """Explicit creator sign-off. Ordinary feedback and model text cannot complete checks."""
    db = connect(app)
    if db is None:
        raise ValueError("No saved plan.")
    with closing(db), db:
        db.execute("BEGIN IMMEDIATE")
        plan = read_plan(db, task_id)
        phase = plan.current if plan else None
        if recover_version is not None:
            prior = read_plan(db, task_id, recover_version)
            if (not confirmation or not prior or not prior.current or prior.current.phase_id != phase_id
                    or not phase or plan.version != recover_version + 1 or plan.hold
                    or phase.status != "blocked" or phase.kind != "work" or plan.world != prior.world
                    or not dev_revision or phase.dev_revision != dev_revision or prior.playtest_revision != dev_revision):
                raise ValueError("The saved dev revision changed. Reply Continue to recheck the final pass before sign-off.")
            plan.revise("Restore creator checks after a misrouted sign-off")
            plan.mission = prior.mission
            plan.effective_objective = prior.effective_objective
            _route(plan, WorkRoute.from_plan(prior))
            plan.append("playtest", "creator", prior.current.deliverable, *prior.current.checks)
            phase = plan.current
            phase_id = phase.phase_id
        if (not phase or plan.hold or phase.phase_id != phase_id or phase.kind not in ("playtest", "review")
                or phase.status != "awaiting_creator_input"):
            raise ValueError("These checks are not ready for sign-off.")
        latest = db.execute("SELECT number,outcome FROM attempts WHERE task_id=? ORDER BY number DESC LIMIT 1",
                            (task_id,)).fetchone()
        if latest["number"] != expected_attempt or latest["outcome"] == "running":
            raise ValueError("Refresh the latest attempt before signing off.")
        if confirmation is not None:
            from .progression import ALL_CHECKS_PASSED
            if not ALL_CHECKS_PASSED.fullmatch(confirmation) or not phase.checks:
                raise ValueError("Confirm all pending checks or provide individual observations.")
        elif not isinstance(results, dict) or set(results) != set(phase.checks) or not all(
                isinstance(note, str) and note.strip() for note in results.values()):
            raise ValueError("Supply a passing observation for every outstanding check.")
        dependency = next(p for p in plan.phases if p.phase_id in phase.dependencies)
        if plan.world and phase.kind == "playtest":
            revision = plan.playtest_revision
            if not revision or revision != dev_revision or dependency.kind not in ("verify", "deploy", "work"):
                raise ValueError("Playtest evidence must match the confirmed dev revision.")
        elif dev_revision:
            raise ValueError("No dev revision is required for these checks.")
        attempt = dependency.attempts[-1]
        if confirmation:
            from .tasks import utc_now
            detail = f"Creator confirmed all {len(phase.checks)} checks together — {confirmation}"
            attempt = expected_attempt + 1
            now = utc_now()
            db.execute("""INSERT INTO attempts(task_id, number, started_at, finished_at, objective_stage,
                          outcome, user_feedback, final_answer, verification, savi_world, model_calls, prompt_chars)
                          VALUES (?, ?, ?, ?, 'Creator sign-off', 'success', ?, ?, 'Creator confirmed', ?, 0, 0)""",
                       (task_id, attempt, now, now, confirmation, detail, plan.world))
        else:
            detail = "\n".join(f"{check} — {CREDENTIAL.sub('[redacted]', note)}" for check, note in results.items())
        kind = "gameplay_checked" if phase.kind == "playtest" else "checks_reviewed"
        plan.transition(phase, "running")
        plan.transition(phase, "completed", Evidence(plan.version, attempt, kind, detail, dev_revision))
        if plan.mission and plan.mission.done:
            plan.mission.pending.clear()
        save_plan(db, plan)
        return plan
