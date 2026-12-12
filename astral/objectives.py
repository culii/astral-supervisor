"""Bounded objective workflow. Each worker stage has a durable attempt."""

import ast
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from .edit import DIFF_FLAGS, git, git_paths, prepare_edit, status, target_file, verify_edit
from .models import ModelSelection, objective_route
from .runner import run_codex
from .codex_catalog import available_models
from .providers import PROVIDERS
from .settings import load_execution
from .references import reference_context
from .savi import lock_in_balance, record_handoff
from .workers import Resources, inspected_route, inspection_policy
from .spawn import WORLD, saved_worlds
from . import spawn_layout
from .spawn_workspace import dev_world, discover_worlds, open_world, refresh_world, send_to_dev
from .storage import connect
from .tasks import get_task, start_attempt, utc_now
from .routing import (WorkRoute, choose_work_route, delegated_split, project_work_route, direct_execution,
                      feedback_question, objective_model, verification_request)
from .planned_edit import PLAN_FORMAT, implementation_paused, prepare_plan, syntax_checks
from .quota import current_quota
from .effort import allowance_remaining, codex_effort, effort_reason
from .presentation import DEV_CONFIRMATION, task_result
from .multi_edit import prepare_multi_edit, verify_multi_edit, check_multi_syntax
from .plan_workflow import begin_phase, check_delivery, finish_phase, refine_scope, start_deployment
from .plan_recovery import guarded_work


PAIR = re.compile(r"""["']([^"'\r\n]+)["']\s+(?:to|with)\s+["']([^"'\r\n]+)["']""", re.I)
FILE = re.compile(r"[\w./-]+\.(?:md|txt|py|html|css|js|ts|tsx|jsx)\b", re.I)
APPEND = re.compile(r"^append (?:the (?:exact )?line )?(.+?) to ([\w./-]+\.(?:md|txt))\.?$", re.I)
APPROVAL = re.compile(r"^\s*(?:(?:yes|sounds good)[, ]*)?(?:apply(?: that)?(?: fix)?(?: sounds good)?|go ahead|continue|looks good(?: go ahead)?|approved)[.! ]*$", re.I)
IMPLEMENT = re.compile(r"\b(?:implement|apply|edit|fix|change|add|build|update|animate)\b", re.I)
SAVI_FOLLOWUP = re.compile(r"^\s*Savi\s+(?:handoff(?:\s+\d+)?|follow.?up|pass)\s*[:–—-]\s*", re.I)
MANUAL_CHECK = re.compile(r"^\s*(?:Player Mode\b|playtest\b|(?:manually\s+)?(?:test|verify|check|confirm)\b)", re.I)
FORMAT = ('Return JSON with user_summary (one plain sentence, under 180 characters, with no code or filenames), '
          'findings (string), affected_files, remaining_work and proposed_checks '
          '(arrays of strings). Put your answer or summary in findings. For standard checks '
          'use "git diff", "exact replacement", or "python syntax". Describe other checks in plain English.')
STAGE_TIMEOUTS = {"Answer": 300, "Edit": 600, "Inspect": 900, "Review": 900}


@guarded_work
def objective(app, project, request, runner=run_codex, notify=lambda message: None, task_id=None,
              connection_context=None, *, resume=False, images=(), on_started=None, savi_writer=None, references=(),
              conversation="", documents="", reattempt=False, review_feedback=None, expected_attempt=None,
              handoff_return=False):
    request = request.strip()
    if not request:
        raise ValueError("What would you like to build?")
    original_request = request
    work_route = project_work_route(app, project, request, connection_context)
    if work_route.mode == "mixed" and not connection_context:
        target_world = WORLD.search(original_request.lower())
        if target_world:
            connection_context = target_world[0]
    if not task_id:
        notify(f"Work route: {work_route.label} · {work_route.reason}")
        inspectable = project or connection_context or WORLD.search(request)
        if ((work_route.mode == "savi" and (work_route.policy != "inspect" or not inspectable))
                or (work_route.policy == "explicit" and work_route.order == "savi_first")):
            return record_handoff(app, project, work_route.savi_scope, work_route.reason, connection_context, notify,
                                  images=images, original_request=original_request,
                                  writer=savi_writer, references=references, conversation=conversation,
                                  documents=documents, on_started=on_started, work_route=work_route)
    first = 1
    clarification = None
    feedback_is_approval = False
    verify_handoff_only = False
    after_build = False
    prior_deployment = ""
    documents = documents or reference_context(references)
    if task_id:
        history = get_task(app, task_id)
        if review_feedback is not None:
            from .replay import continue_block_reason
            blocked = None if reattempt and history else continue_block_reason(history)
            if blocked:
                raise ValueError(blocked)
            if history.attempts[-1]["number"] != expected_attempt:
                raise ValueError("This task has a newer attempt. Refresh it before continuing.")
        if reattempt and history and history.attempts[-1]["outcome"] == "running":
            raise ValueError("Another attempt for this task is already running.")
        prior_outcome = "blocked" if resume else "needs_clarification"
        if (reattempt or review_feedback is not None) and history:
            prior_outcome = history.attempts[-1]["outcome"]
        if not history or history.attempts[-1]["outcome"] != prior_outcome:
            raise ValueError("This objective is no longer waiting for clarification.")
        if resume and not can_resume_spawn(app, history):
            raise ValueError("This objective cannot be resumed as a Spawn inspection.")
        first = history.attempts[-1]["number"] + 1
        if not documents:
            documents = history.attempts[-1]["reference_context"] or ""
        project = history.task["workspace"]
        original_request = history.task["prompt"]
        try:
            saved_route = json.loads(history.attempts[-1]["work_route"] or "null")
            if isinstance(saved_route, dict):
                work_route = WorkRoute(**saved_route)
        except (ValueError, TypeError):
            pass
        plan = history.plan
        if plan and plan.current:
            work_route = WorkRoute.from_plan(plan)
            connection_context = plan.world or connection_context
            if plan.current.kind == "build" and (reattempt or resume) and review_feedback is None:
                handoff_return = True
            after_build = (plan.current.kind in ("verify", "integrate", "review", "playtest", "deploy")
                           and any(p.kind == "build" and p.status == "completed" for p in plan.phases))
            if after_build:
                work_route = WorkRoute("direct", "Continue after inspected delivery without repeating construction.",
                                       plan.direct_scope)
        if review_feedback is not None:
            feedback_is_approval = bool(APPROVAL.fullmatch(review_feedback))
            scope = plan.effective_objective if plan else original_request
            if not plan and feedback_is_approval:
                prior = next((r["user_feedback"] for r in reversed(history.attempts) if r["user_feedback"]
                              and not APPROVAL.fullmatch(r["user_feedback"])), None)
                if prior:
                    scope += f"\nUpdated scope: {prior}"
            request = scope + (f"\nCurrent instruction: {review_feedback}" if feedback_is_approval else
                               f"\nUpdated scope: {review_feedback}")
            if after_build:
                request = ("Inspect the delivered result. Do not repeat completed construction. "
                           f"Address only the latest instruction.\n{request}")
        elif resume or reattempt:
            request = plan.effective_objective if plan else history.task["prompt"]
            if after_build:
                request = history.attempts[-1]["request_text"] or request
        else:
            clarification = request
    if review_feedback is not None or handoff_return:
        feedback_route = choose_work_route(review_feedback or "", connection_context)
        guidance = feedback_question(review_feedback or "")
        if guidance:
            request = "Explain the answer to the creator's question using the saved results. Creator feedback: " + review_feedback
            work_route = WorkRoute("read_only", "Answer a question about the saved task.", request, action="answer")
            for row in reversed(history.attempts):
                if row["objective_stage"] == "Savi handoff":
                    break
                if row["diff"]:
                    match = DEV_CONFIRMATION.search(row["diagnostic"] or "")
                    if match and row["outcome"] in ("success", "needs_review"):
                        prior_deployment = f"Spawn dev deployment was confirmed in attempt {row['number']} at {match[1]}."
                    break
        elif handoff_return:
            deferred = work_route.direct_scope
            verify_handoff_only = not deferred.strip()
            request = ("Inspect the latest Spawn dev result after the creator reports running the Savi handoff. "
                       "Verify its prerequisites against the current checkout, then continue only the applicable "
                       "Astral integration below. If nothing needs editing, report the verification and remaining "
                       "Player Mode checks. Do not repeat the Savi construction.\n"
                       f"Saved Astral scope: {deferred}\nSavi scope: {work_route.savi_scope}\n"
                       f"Creator feedback: {review_feedback or 'Reinspection requested'}")
            work_route = WorkRoute("direct", "Creator reported a Savi result. Verify dev before integrating.", request)
            if Path(project).resolve() == Path(app).resolve():
                if not connection_context or not WORLD.search(connection_context):
                    raise ValueError("Select a target world for result verification first.")
                project, connection_context = open_world(app, WORLD.search(connection_context)[0])
        elif feedback_route.mode == "read_only":
            # Questions and investigations must not supersede an outstanding delivery.
            guidance = bool(plan and plan.current and plan.current.kind == "build")
            work_route = replace(feedback_route, direct_scope=request)
        elif feedback_route.mode == "mixed" and (feedback_route.policy == "explicit" or work_route.mode != "mixed"):
            work_route = feedback_route
        elif feedback_route.policy == "explicit" and feedback_route.mode == "direct":
            work_route = replace(feedback_route, direct_scope=request)
        elif feedback_route.policy == "explicit" and feedback_route.mode == "savi":
            work_route = feedback_route
            return record_handoff(app, project, review_feedback, work_route.reason, connection_context, notify,
                                  images=images, writer=savi_writer, task_id=task_id, documents=documents,
                                  conversation=conversation, on_started=on_started, work_route=work_route,
                                  continuation_attempt=expected_attempt, user_feedback=review_feedback)
        elif delegated_split(review_feedback):
            work_route = WorkRoute("direct", "Reassess ownership using the latest scope.", request, policy="inspect")
        elif work_route.mode == "read_only" and not feedback_is_approval:
            work_route = WorkRoute("direct", "Inspect the revised objective.", request)
        elif work_route.mode == "direct":
            work_route = replace(work_route, direct_scope=request)
        elif work_route.mode == "mixed" and not feedback_is_approval:
            replace_scope = bool(re.search(r"\b(?:instead|replace|drop the previous|forget the previous)\b",
                                           review_feedback, re.I))
            direct_scope, savi_scope = work_route.direct_scope, work_route.savi_scope
            if feedback_route.mode in ("direct", "mixed"):
                addition = feedback_route.direct_scope or review_feedback
                direct_scope = addition if replace_scope else direct_scope + "\nAdditional scope: " + addition
            if feedback_route.mode in ("savi", "mixed"):
                addition = feedback_route.savi_scope or review_feedback
                savi_scope = addition if replace_scope else savi_scope + "\nAdditional scope: " + addition
            work_route = replace(work_route, direct_scope=direct_scope, savi_scope=savi_scope)
    else:
        guidance = False
    full_scope = request
    if work_route.mode == "mixed":
        request = work_route.direct_scope + (f"\nCurrent instruction: {review_feedback}" if feedback_is_approval else "")
    answer = work_route.action == "answer"
    pair = PAIR.search(request)
    append = APPEND.fullmatch(request)
    files = FILE.findall(request)
    relative = files[0] if len(files) == 1 else None
    needs_workspace = not answer or relative or re.search(r"\b(this|our|repo|project|codebase)\b", request, re.I)
    if (reattempt or review_feedback is not None) and not needs_workspace and Path(project or app).resolve() == Path(app).resolve():
        project = None
    if not project and needs_workspace:
        worlds = (set(WORLD.findall(request.lower())) or
                  set(WORLD.findall(connection_context or "")) or saved_worlds() or discover_worlds())
        if len(worlds) > 1:
            raise ValueError("Which linked Spawn world should Astral use? Enter its @owner/world address.")
        if worlds:
            world = next(iter(worlds))
            notify(f"Opening the working copy for {world}…")
            project, connection_context = open_world(app, world)
    if not project and needs_workspace:
        raise ValueError("Which project folder should Astral use for this objective?")
    workspace = Path(project or app).resolve()
    if project:
        workspace = Path(git(workspace, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    managed_world = spawn_layout.is_spawn_workspace(app, workspace)
    linked_world = dev_world(app, workspace) if managed_world else None
    preflight_error = None
    workspace_evidence = None
    if linked_world and not guidance and work_route.mode != "read_only":
        notify("Checking editor access and refreshing the selected Spawn dev working copy…")
        try:
            workspace_evidence = refresh_world(app, workspace)
            notify(workspace_evidence)
        except (ValueError, OSError) as error:
            preflight_error = str(error)
    supervisor, (everyday, _) = load_execution(app)
    task_id = task_id or uuid4().hex
    stage = "Inspect"
    multi_names = None
    multi_target = None
    if (not handoff_return and review_feedback is not None and feedback_is_approval and work_route.mode == "direct"
            and not implementation_paused(request)):
        try:
            prior = json.loads(history.attempts[-1]["final_answer"] or "null")
        except (ValueError, TypeError):
            prior = None
        if (isinstance(prior, dict) and isinstance(prior.get("affected_files"), list)
                and 2 <= len(prior["affected_files"]) <= 4
                and isinstance(prior.get("remaining_work"), list)
                and any(isinstance(item, str) and IMPLEMENT.search(item)
                        for item in prior["remaining_work"])):
            multi_names = prior["affected_files"]
            stage = "Edit"
    if answer:
        stage = "Answer"
    elif stage != "Edit" and work_route.mode == "direct" and not implementation_paused(request) and (append or (
            relative and pair and request.lower().startswith(("replace ", "rename ", "change "))
            and not re.search(r"\b(?:also|across|investigate|refactor)\b", request, re.I))):
        stage = "Edit"
    reason = {"Answer": "Information request.", "Edit": "Saved inspection supports a coordinated edit." if multi_names else "One named file and a literal replacement.",
              "Inspect": "Inspect the workspace to resolve the scope."}[stage]
    if direct_execution(request):
        reason = "Direct execution requested; Savi handoff bypassed. " + reason
    reason += f" Work route: {work_route.mode}. {work_route.reason}"
    if clarification and work_route.mode != "mixed":
        scope = history.plan.effective_objective if history.plan else history.task["prompt"]
        request = f"{scope}\nClarification: {clarification}"
    deploy_base = git(workspace, "rev-parse", "HEAD").decode().strip() if workspace_evidence else None
    trail_request = managed_world and (workspace / "trail.yml").is_file() and bool(
        re.search(r"\b(?:parkour|sky trail)\b", request, re.I)
    )
    local_spacing = (stage == "Inspect" and work_route.mode == "direct" and not handoff_return
                     and trail_request and not implementation_paused(request) and
                     re.search(r"\b(?:gaps?|spacing|distance)\b", request, re.I) and
                     all((workspace / name).is_file() for name in ("walk.js", "match.yml")))
    if local_spacing:
        stage = "Trail spacing"
        reason = "Calculate nearby jumps from the world’s movement settings."
    supervisor = supervisor if not local_spacing else None
    catalog = available_models() if runner is run_codex and not local_spacing and not preflight_error else ()
    quota = current_quota() if runner is run_codex and not local_spacing and not preflight_error else None
    target = WORLD.search(linked_world or "") or WORLD.search(original_request) or WORLD.search(connection_context or "")
    balance = lock_in_balance(app, target[0][1:].split("/")[0].lower()) if target and stage == "Inspect" else None
    resources = Resources(allowance=allowance_remaining(quota), lock_ins=balance.remaining if balance else None)
    if stage == "Inspect":
        facts = [*work_route.evidence, *resources.describe()]
        if conversation:
            facts.append("Scoped project context supplied for inspection")
        work_route = replace(work_route, evidence=tuple(dict.fromkeys(facts)))
    can_refine = (not handoff_return and not after_build and work_route.mode != "read_only"
                  and work_route.policy not in ("explicit", "bounded"))
    reference = None
    last_stage = first + 2 if resume or reattempt or review_feedback is not None else 3
    consumers = set()
    edit_plan = None
    inspection_checks = []
    post_build_checks = []
    next_savi_scope = ""
    with closing(connect(app, create=True)) as db:
        for number in range(first, last_stage + 1):
            remaining = allowance_remaining(quota)
            limited = remaining is not None and remaining <= 40
            provider, model, route_reason = objective_model(
                stage, request, supervisor, everyday, catalog, shared_count=len(consumers),
                images=bool(images and number == first), limited=limited, local_spacing=local_spacing,
            )
            active_provider = PROVIDERS[provider]
            if provider == "codex" and quota and quota.ordinary_usage_allowed is False:
                preflight_error = ("Codex reports that ordinary subscription usage is unavailable. "
                                   "Wait for an allowance reset or choose an available provider.")
            stage_runner = runner if provider == "codex" else active_provider.run
            effort_options = {}
            if stage_runner is run_codex and not local_spacing and not preflight_error:
                complexity = objective_route(stage, request, len(consumers))
                desired = {"focused": "low", "standard": "medium", "visual": "medium", "deep": "high"}[complexity]
                if complexity == "deep" and len(consumers) >= 3 and remaining is not None and remaining > 60:
                    desired = "xhigh"
                if stage == "Edit" and multi_names:
                    desired = "high" if len(multi_names) >= 3 else "medium"
                effort = codex_effort(model, desired, quota)
                if effort:
                    effort_options["effort"] = effort
                route_reason += effort_reason(effort)
            selection = ModelSelection(model, f"{stage}: {reason}{route_reason}")
            with db:
                if number == 1:
                    db.execute("INSERT INTO tasks(task_id, workspace, prompt) VALUES (?, ?, ?)",
                               (task_id, str(workspace), original_request))
                elif (clarification or resume or reattempt or review_feedback is not None) and number == first:
                    db.execute("BEGIN IMMEDIATE")
                    latest = db.execute("SELECT number, outcome FROM attempts WHERE task_id=? ORDER BY number DESC LIMIT 1",
                                        (task_id,)).fetchone()
                    if latest["number"] != first - 1 or latest["outcome"] != prior_outcome:
                        raise ValueError("This objective has already been resumed.")
                start_attempt(db, task_id, number, selection)
                db.execute("UPDATE attempts SET work_route=? WHERE task_id=? AND number=?",
                           (work_route.saved(), task_id, number))
                db.execute("UPDATE attempts SET objective_stage=?, model_provider=? WHERE task_id=? AND number=?",
                           (stage, None if local_spacing else active_provider.label, task_id, number))
                db.execute("UPDATE attempts SET reference_context=? WHERE task_id=? AND number=?",
                           (documents or None, task_id, number))
                db.execute("UPDATE attempts SET request_text=?, conversation_context=? WHERE task_id=? AND number=?",
                           (request, conversation or None, task_id, number))
                if review_feedback is not None and number == first:
                    db.execute("UPDATE attempts SET user_feedback=? WHERE task_id=? AND number=?",
                               (review_feedback, task_id, number))
                if images:
                    db.execute("UPDATE attempts SET savi_references=? WHERE task_id=? AND number=?",
                               (json.dumps(list(map(str, images))), task_id, number))
                world = (WORLD.search(linked_world or "") or WORLD.search(request.lower())
                         or WORLD.search(connection_context or ""))
                if world:
                    db.execute("UPDATE attempts SET savi_world=? WHERE task_id=? AND number=?",
                               (world[0], task_id, number))
                change = clarification or (review_feedback if not (feedback_is_approval or guidance or handoff_return) else None)
                plan = begin_phase(db, task_id, number, work_route,
                                   feedback=change if number == first else None, guidance=guidance,
                                   returning=handoff_return and number == first,
                                   dev_revision=deploy_base if number == first else None)
            if on_started:
                on_started(task_id)
            if preflight_error:
                with db:
                    db.execute("""UPDATE attempts SET finished_at=?, outcome='blocked', diagnostic=?,
                                  verification='not run' WHERE task_id=? AND number=?""",
                               (utc_now(), preflight_error, task_id, number))
                    finish_phase(db, plan, number, "blocked", "not run", guidance=guidance)
                notify(preflight_error)
                return task_id
            if local_spacing:
                notify(f"{stage} · Local calculation\n{reason}")
                finish_spacing(db, app, workspace, task_id, number, notify, deploy_base, plan)
                return task_id
            timeout = STAGE_TIMEOUTS[stage]
            notify(f"{stage} · {selection.label} · up to {timeout // 60} min\n{selection.reason}")
            checks = [workspace_evidence] if workspace_evidence else []
            diff = final = result = next_stage = None
            findings = ""
            outcome = "needs_review"
            verified = "not run"
            deploy_file = None
            deployment = None
            outstanding = []
            try:
                prompt = f"{stage} stage. Objective: {request}\n{FORMAT}{documents}{conversation}"
                if managed_world or world:
                    prompt += ("\nSpawn Player Mode runs on the remote dev build. The local checkout cannot be playtested. "
                               "Local edits, syntax checks, a refreshed checkout, and prepared Savi prompts do not prove "
                               "the relevant changes reached dev. List Player Mode checks as pending until the relevant "
                               "dev deployment is confirmed. If deployment is unconfirmed, tell the creator to verify dev first.")
                if guidance:
                    prompt += ("\nUse the saved evidence and read-only local inspection if helpful. The checkout may contain "
                               "unpublished changes. Do not edit, synchronize or deploy. Explain what is confirmed and the "
                               "next action when relevant. Answer the question the creator actually asked. "
                               "Treat creator playtest feedback as reported evidence.")
                    if prior_deployment:
                        prompt += "\n" + prior_deployment
                if stage == "Inspect":
                    if work_route.mode != "read_only" or work_route.action == "review":
                        prompt += "\n" + PLAN_FORMAT
                    if handoff_return:
                        prompt += ("\nList delivered tracked paths in delivery_files and integration targets in affected_files. "
                                   "Check the brief against the checkout before proposing integration. Return "
                                   "delivery_ready:false if any construction prerequisite is missing. "
                                   "Outstanding plan checks: " + json.dumps(plan.outstanding_checks))
                    if verify_handoff_only or work_route.action == "verify":
                        prompt += ("\nThis request is result verification. Inspect the actual result and identify affected files "
                                   "and outstanding acceptance checks. Do not edit files or delegate verification to Savi. "
                                   "A prepared handoff or a creator's report is not evidence that the build passed its checks.")
                    if work_route.mode == "read_only":
                        prompt += "\nRead-only objective. Report findings only. Do not propose edits or a handoff."
                    if can_refine:
                        prompt += inspection_policy(work_route, resources)
                        if work_route.mode == "mixed":
                            prompt += "\nFull creator objective for choosing responsibilities: " + full_scope
                    if work_route.order == "savi_first":
                        prompt += ("\nSavi scope: " + work_route.savi_scope +
                                   "\nSavi construction is required before Astral can act. Inspect dependencies only. "
                                   "Defer all integration edits until delivery. Report preparation_ready:true if ready.")
                    if work_route.mode == "mixed" and work_route.order != "savi_first":
                        prompt += ("\nIf the split remains appropriate, your scope is ONLY Astral preparation and verification: " + work_route.direct_scope +
                                   "\nSavi's later scope (do not build this portion): " + work_route.savi_scope +
                                   "\nPerform applicable local preparation/checks. If preparation needs a code change, return edit_plan. "
                                   "If no edit is needed and preparation is finished, return preparation_ready:true and remaining_work:[]. "
                                   "Checks that depend on Savi's future build go in post_build_checks (array of strings), "
                                   "not completed checks. They remain pending after handoff. "
                                   "Remaining_work must describe unfinished Astral work, not the future Savi build. "
                                   "Report actual findings for the brief. Never claim Savi's portion is built or verified.")
                elif stage == "Edit":
                    prompt += "\nThis is the implementation stage with workspace-write permissions. Apply the scoped edit now."
                    prompt += (" In remaining_work, list only unfinished implementation assigned to Astral. "
                               "Put manual and Player Mode checks in proposed_checks. If the agreed mixed workflow "
                               "needs a subsequent Savi build, use savi_followup as a concise string describing "
                               "that scope. Keep it out of remaining_work. Preserve visual references the creator "
                               "asked Astral to generate as assets for the handoff. Describe the work Savi should "
                               "implement with those assets.")
                if connection_context:
                    prompt += f"\nVerified Spawn connection context: {connection_context}"
                if connection_context or managed_world:
                    prompt += "\nLeave edits in the working copy for Astral to verify and deploy."
                if workspace_evidence:
                    prompt += ("\nSupervisor workspace check: " + workspace_evidence +
                               "\nAstral handles Spawn authentication, remote checks, synchronization and dev deployment. "
                               "Use this checked-out revision. Do not fetch, pull, push, contact Spawn, read credentials, "
                               "or request approval for network access. "
                               "Report missing prerequisites in findings rather than requesting broader permissions.")
                if stage == "Inspect" and trail_request:
                    prompt += "\n" + spawn_layout.PLAN_PROMPT
                if stage == "Edit":
                    if multi_names is not None:
                        multi_target = prepare_multi_edit(workspace, multi_names)
                        prompt += ("\nEdit only these approved existing files: " + json.dumps(multi_target.paths) +
                                   ". Implement the latest user-approved scope. Preserve unrelated behavior. "
                                   "Report every changed file and any checks that still need Player Mode.")
                    elif edit_plan is not None:
                        planned = prepare_plan(workspace, edit_plan)
                        target, path, before, expected = planned.target, planned.path, planned.before, planned.expected
                        relative = target.relative
                        prompt += "\nApply exactly this validated inspection patch:\n" + json.dumps(edit_plan)
                    else:
                        replacement = append[1].strip('"\'') if append else pair[2]
                        target = prepare_edit(workspace, relative, replacement)
                        path = target_file(workspace, relative)
                        before = path.read_text(encoding="utf-8")
                        if append:
                            expected = before + ("\n" if before and not before.endswith("\n") else "") + replacement + "\n"
                        elif before.count(pair[1]) != 1 or pair[1] == replacement:
                            raise ValueError("Review needed: the original text must occur exactly once.")
                        else:
                            expected = before.replace(pair[1], replacement)
                    if multi_names is None:
                        prompt += f"\nEdit only {relative}. Preserve all surrounding text."
                elif stage == "Review":
                    prompt += (f"\nReview the existing diff and its effects on {sorted(consumers)!r}. "
                               f"Previous findings and outstanding checks: {json.dumps(data)}. Leave files untouched.")
                with tempfile.TemporaryDirectory(prefix="astral-") as temp:
                    output = Path(temp) / "result"
                    if managed_world and spawn_layout.requires_reference(workspace):
                        if reference is None:
                            try:
                                reference = spawn_layout.fetch_reference()
                            except ValueError:
                                outcome = "blocked"
                                raise
                        prompt += ("\nComplete required Spawn reference, retrieved by Astral from "
                                   + spawn_layout.REFERENCE + ". Read the entire supplied text below. "
                                   "This supplies the spawn ref prerequisite from AGENTS.md. "
                                   "Do not retrieve it again or request network approval.\n"
                                   "--- BEGIN SPAWN REFERENCE ---\n" + reference +
                                   "\n--- END SPAWN REFERENCE ---")
                        if number == first:
                            checks.append("Spawn reference retrieved by the supervisor and supplied in full to the worker.")
                    attachments = {"images": images} if images and number == first else {}
                    result = stage_runner(workspace, prompt, output, timeout, model=model,
                                    sandbox="workspace-write" if stage == "Edit" else "read-only", **attachments,
                                    **effort_options)
                    final = output.read_text(encoding="utf-8") if output.exists() else None
                if result.tool_failure or result.exit_code or result.timed_out or result.model_rejected:
                    outcome = "blocked"
                    if stage == "Edit":
                        try:
                            diff = (verify_multi_edit(multi_target).diff if multi_target else verify_edit(target).diff)
                        except (ValueError, OSError):
                            checks.append("Could not collect the post-failure diff.")
                    if result.timed_out:
                        message = f"{active_provider.label} reached the {timeout // 60}-minute {stage.lower()} timeout."
                        if result.tool_failure:
                            message += f" {result.tool_failure}"
                        raise ValueError(message)
                    raise ValueError(result.tool_failure or
                                     f"{active_provider.label} did not complete the stage (exit {result.exit_code}).")
                if stage == "Edit":
                    checked = verify_multi_edit(multi_target) if multi_target else verify_edit(target)
                    diff = checked.diff
                if active_provider is PROVIDERS["codex"] and model and result.actual_model and model != result.actual_model:
                    raise ValueError("Codex reported a different model from the requested route.")
                data = json.loads(final or "")
                if not isinstance(data, dict) or not isinstance(data.get("findings"), str) or not data["findings"].strip():
                    raise ValueError("Worker findings require review.")
                for key in ("affected_files", "remaining_work", "proposed_checks"):
                    if not isinstance(data.get(key), list) or not all(isinstance(v, str) for v in data[key]):
                        raise ValueError(f"Worker field {key} requires review.")
                findings = data["findings"]
                if stage == "Inspect" and not handoff_return and not data.get("clarification_question"):
                    proposed = inspected_route(work_route, data, full_scope, resources) if can_refine else work_route
                    future_checks = data.get("post_build_checks", [])
                    if not isinstance(future_checks, list) or len(future_checks) > 20 or any(
                            not isinstance(item, str) or len(item) > 2000 for item in future_checks):
                        raise ValueError("Post-build verification checks could not be read.")
                    post_build_checks = future_checks
                    if proposed != work_route:
                        work_route = proposed
                        notify(f"Inspection chose {work_route.label} · {work_route.reason}")
                        request = work_route.direct_scope if work_route.mode == "mixed" else full_scope
                        pair = PAIR.search(request)
                        append = APPEND.fullmatch(request)
                        scoped_files = FILE.findall(request)
                        relative = scoped_files[0] if len(scoped_files) == 1 else None
                    if not guidance and (work_route.savi_scope or proposed.policy == "inspected"):
                        refine_scope(plan, work_route, post_build_checks)
                if stage == "Inspect":
                    outstanding = data["proposed_checks"] + data["remaining_work"]
                if handoff_return and stage == "Inspect" and not data.get("clarification_question"):
                    delivered = data.get("delivery_files", data["affected_files"])
                    if (data.get("delivery_ready", True) is not True or not isinstance(delivered, list)
                            or not all(isinstance(name, str) for name in delivered)):
                        raise ValueError("Savi delivery prerequisites still need verification.")
                    checks.extend(check_delivery(plan, number, workspace, deploy_base, delivered))
                if stage == "Answer":
                    outcome = "answered"
                elif stage == "Inspect":
                    if work_route.action == "review" or implementation_paused(request) or (
                            not review_feedback and implementation_paused(original_request)):
                        outcome = "needs_clarification"
                        checks.append("Read-only review requested. Use Your feedback to answer or authorize implementation.")
                    elif data.get("clarification_question"):
                        question = data["clarification_question"]
                        if not isinstance(question, str) or len(question) > 1000:
                            raise ValueError("The inspection clarification question could not be read.")
                        outcome = "needs_clarification"
                        checks.append(question)
                    elif work_route.mode == "read_only" and work_route.action != "verify":
                        outcome = "answered"
                        outstanding = []
                    elif work_route.mode == "savi" or work_route.order == "savi_first":
                        if (data.get("preparation_ready") is False or data["remaining_work"] or status(workspace)
                                or data.get("edit_plan") or data.get("layout_edits")):
                            raise ValueError("Resolve outstanding prerequisites before drafting the construction brief.")
                        outcome = "preparation_complete"
                        verified = "Inspected prerequisites only. Construction and integration are pending."
                    elif work_route.action != "verify" and not verify_handoff_only and trail_request and data.get("layout_edits"):
                        diff = spawn_layout.apply_layout(workspace, data["layout_edits"])
                        verified = "local layout checks passed; playtest pending"
                        checks.append("Applied the bounded horizontal trail edits. Protected pad approaches and landings stayed intact.")
                        deploy_file = "trail.yml"
                    elif work_route.action != "verify" and not verify_handoff_only and pair and len(data["affected_files"]) == 1:
                        candidate = data["affected_files"][0]
                        if relative and candidate != relative:
                            raise ValueError("Inspection identified a different file. Review the scope.")
                        relative = candidate
                        next_stage, reason = "Edit", "Inspection narrowed the objective to one literal change. Using the everyday route."
                    elif (work_route.action == "verify" or verify_handoff_only or
                          (handoff_return and not data.get("edit_plan") and not data["remaining_work"])):
                        for name in data["affected_files"]:
                            candidate = target_file(workspace, name)
                            if candidate.is_file() and candidate.stat().st_size <= 512000:
                                syntax, _ = syntax_checks(candidate, candidate.read_text(encoding="utf-8"))
                                checks.extend(syntax)
                        diff = git(workspace, "diff", *DIFF_FLAGS, "--binary", "HEAD", "--").decode("utf-8", "replace")
                        verified = "local verification recorded; end-to-end acceptance not confirmed"
                        outcome = "needs_review"
                        checks.append("Passed: current Git diff collected. Handoff preparation and reported delivery alone do not confirm completion.")
                        if data["proposed_checks"] or data["remaining_work"]:
                            checks.append("Acceptance checks requiring review: " + "; ".join(data["proposed_checks"] + data["remaining_work"]))
                    elif data.get("edit_plan") is not None:
                        prepared = prepare_plan(workspace, data["edit_plan"])
                        if relative and relative != prepared.target.relative:
                            raise ValueError("The inspection patch targets a different file from the requested scope.")
                        edit_plan = data["edit_plan"]
                        relative = prepared.target.relative
                        inspection_checks = data["proposed_checks"]
                        next_stage = "Edit"
                        reason = "Inspection supplied a validated single-file patch. Continuing with the writable everyday worker."
                        checks.append(f"Validated inspection patch for {relative}; implementation is the next stage.")
                    elif (work_route.mode == "mixed" and work_route.savi_scope
                          and data.get("preparation_ready") is True and not data["remaining_work"]):
                        if status(workspace):
                            raise ValueError("The inspection changed the working tree. Review the preserved files before handoff.")
                        for name in data["affected_files"]:
                            candidate = target_file(workspace, name)
                            if candidate.is_file():
                                syntax, _ = syntax_checks(candidate, candidate.read_text(encoding="utf-8"))
                                checks.extend(syntax)
                        outcome = "preparation_complete"
                        verified = "read-only preparation checked; Savi build not performed or verified"
                        checks.append("Passed: preparation completed with a clean working tree. Only the construction scope will be handed to Savi.")
                    elif ((handoff_return or not verification_request(request))
                          and 2 <= len(data["affected_files"]) <= 4
                          and any(IMPLEMENT.search(item) for item in data["remaining_work"])):
                        multi_target = prepare_multi_edit(workspace, data["affected_files"])
                        multi_names = list(multi_target.paths)
                        inspection_checks = data["proposed_checks"]
                        next_stage = "Edit"
                        reason = "Inspection named a bounded coordinated edit. Continuing with the writable worker."
                        checks.append("Validated the named tracked files for the coordinated edit.")
                    else:
                        if number == 1:
                            outcome = "needs_clarification"
                        checks.append("Inspection found no verified handoff or bounded edit to run. Review the findings for the next action."
                                      if work_route.mode == "mixed" else
                                      "Inspection found no executable edit. Use Your feedback to clarify the scope or ask for next steps.")
                elif stage == "Edit":
                    verified = "failed"
                    remaining_work = data["remaining_work"]
                    if ((work_route.mode == "mixed" or handoff_return)
                            and plan.routing_policy != "explicit"):
                        followup = data.get("savi_followup") or "\n".join(
                            SAVI_FOLLOWUP.sub("", item) for item in remaining_work if SAVI_FOLLOWUP.match(item))
                        if not isinstance(followup, str) or len(followup) > 8000:
                            raise ValueError("The follow-up Savi scope could not be read.")
                        remaining_work = [item for item in remaining_work if not SAVI_FOLLOWUP.match(item)]
                        if followup.strip():
                            next_savi_scope = followup.strip()
                    if multi_target is not None:
                        if checked.outcome != "success":
                            raise ValueError("Verification failed: " + checked.diagnostic)
                        changed = status(workspace)
                        if not changed.issubset(set(multi_target.paths)) or not changed:
                            raise ValueError("Verification failed: changes exceeded the approved file set.")
                        if data["affected_files"] and not set(data["affected_files"]).issubset(set(multi_target.paths)):
                            raise ValueError("The worker reported a file outside the approved scope.")
                        checks.append("Passed: changes confined to the approved files and Git diff saved.")
                        checks.extend(check_multi_syntax(multi_target, changed))
                        pending = list(dict.fromkeys([*inspection_checks, *data["proposed_checks"], *remaining_work]))
                        outstanding = pending
                        if any(IMPLEMENT.search(item) and not MANUAL_CHECK.match(item) for item in remaining_work):
                            outcome, verified = "needs_review", "implementation incomplete; local checks passed"
                            checks.append("The worker reported unfinished implementation. Review the preserved edit before deployment.")
                        elif pending:
                            outcome, verified = "needs_review", "local checks passed; outstanding checks need review"
                            checks.append("Checks requiring review: " + "; ".join(pending))
                            deploy_file = tuple(sorted(changed))
                        else:
                            outcome, verified = "success", "passed"
                            deploy_file = tuple(sorted(changed))
                    else:
                        if not diff or target_file(workspace, relative).read_text(encoding="utf-8") != expected:
                            raise ValueError("Verification failed: the exact replacement was not observed.")
                        if status(workspace) != {relative} or checked.outcome == "unexpected_changes":
                            raise ValueError("Verification failed: the Git changes exceeded the expected file.")
                        checks.append("Passed: exact replacement and single-file Git diff.")
                        consumers = set(data["affected_files"]) - {relative}
                        performed = {"git diff", "exact replacement"}
                        if edit_plan is not None:
                            syntax, performed_syntax = syntax_checks(path, expected)
                            checks.extend(syntax)
                            performed.update(performed_syntax)
                        if path.suffix == ".py" and edit_plan is None:
                            ast.parse(expected)
                            checks.append(f"Passed: Python syntax in {relative}.")
                            performed.update(("syntax", "python syntax"))
                        if path.suffix in {".py", ".js", ".jsx", ".ts", ".tsx", ".css"}:
                            matches = git(workspace, "grep", "-l", "-z", "-w", "-F", "-e", path.stem,
                                          "--", "*.py", "*.js", "*.jsx", "*.ts", "*.tsx", "*.html", allowed=(0, 1))
                            consumers.update(git_paths(matches) - {relative})
                        manual_checks = [check for check in dict.fromkeys([*inspection_checks, *data["proposed_checks"]])
                                         if check.lower() not in performed]
                        manual_checks.extend(remaining_work)
                        outstanding = manual_checks
                        if consumers:
                            verified = "targeted checks passed"
                            next_stage = "Review"
                            reason = "Shared dependencies or outstanding checks require supervisor review."
                        elif remaining_work or manual_checks:
                            verified, outcome = "targeted checks passed; outstanding checks need review", "needs_review"
                            checks.append("Outstanding Player Mode or manual checks are listed without an extra model review.")
                            deploy_file = relative
                        else:
                            verified, outcome = "passed", "success"
                            deploy_file = relative
                else:
                    checked = verify_edit(target)
                    diff = checked.diff
                    if (checked.outcome == "unexpected_changes" or status(workspace) != {relative}
                            or target_file(workspace, relative).read_text(encoding="utf-8") != expected):
                        raise ValueError("Review needed: the working tree changed during validation.")
                    checks.append("Passed: preserved edit and single-file Git diff.")
                    for name in sorted(consumers):
                        dependency = target_file(workspace, name)
                        if dependency.suffix == ".py":
                            ast.parse(dependency.read_text(encoding="utf-8"))
                            checks.append(f"Passed: Python syntax in {name}.")
                    if manual_checks:
                        checks.append("Checks requiring review: " + ", ".join(manual_checks))
                    outstanding = [*manual_checks, *data["remaining_work"], *data["proposed_checks"]]
                    if consumers:
                        outstanding.append("Review shared behavior before accepting the change.")
                    if data["remaining_work"] or consumers or manual_checks:
                        verified = "needs review"
                        checks.append("Review shared behavior before accepting the change.")
                    else:
                        verified, outcome = "passed", "success"
                    deploy_file = relative
            except (ValueError, OSError, SyntaxError, RuntimeError) as error:
                checks.append(str(error))
                next_stage = None
            if next_stage and number == last_stage:
                next_stage = None
                outcome = "needs_review"
                checks.append("Stage limit reached. Review the outstanding work.")
            if next_stage:
                outcome = "stage_complete"
            elif deploy_base and deploy_file:
                start_deployment(db, plan, number, diff, verified, outstanding)
                try:
                    deployment = send_to_dev(app, workspace, deploy_file, diff, deploy_base)
                    checks.append(deployment)
                except (ValueError, OSError) as error:
                    outcome = "dev_push_failed"
                    checks.append(str(error))
            if prior_deployment and outcome == "answered":
                checks.append(prior_deployment)
            diagnostic = " ".join(checks) or selection.reason
            handoff_ready = (not next_stage and
                             (outcome in ("success", "preparation_complete") or
                              (outcome == "needs_review" and deploy_file and diff)))
            if handoff_ready and next_savi_scope:
                work_route = WorkRoute("mixed", "Astral integrates the build and Savi handles the remaining construction.",
                                       "", next_savi_scope)
            with db:
                db.execute("""UPDATE attempts SET finished_at=?, outcome=?, exit_code=?, final_answer=?,
                           diagnostic=?, verification=?, diff=?, actual_model=?, token_usage=?
                           WHERE task_id=? AND number=?""",
                           (utc_now(), outcome, result.exit_code if result else None, final, diagnostic,
                            verified, diff, result.actual_model if result else None,
                            json.dumps(result.usage) if result and result.usage else None, task_id, number))
                if stage == "Inspect" or (handoff_ready and next_savi_scope):
                    db.execute("UPDATE attempts SET work_route=? WHERE task_id=? AND number=?",
                               (work_route.saved(), task_id, number))
                finish_phase(db, plan, number, outcome, verified, deployment=deployment,
                             local=bool(deploy_file and diff), outstanding=() if next_stage else outstanding,
                             followup=work_route if handoff_ready and next_savi_scope else None, guidance=guidance)
            if not next_stage:
                notify(task_result({"outcome": outcome, "objective_stage": stage, "final_answer": final,
                                    "diagnostic": diagnostic, "diff": diff, "verification": verified,
                                    "request_text": request, "savi_references": None,
                                    "workspace": workspace, "savi_world": world[0] if world else None}))
                if (handoff_ready and work_route.mode in ("mixed", "savi") and work_route.savi_scope
                        and plan.current and plan.current.kind == "brief" and plan.current.status == "ready"):
                    preparation = (conversation + "\n\nAstral inspection before handoff:\n" +
                                   json.dumps({"creator_objective": plan.effective_objective,
                                               "astral_scope": work_route.direct_scope, "findings": findings,
                                               "checks": checks, "verification": verified,
                                               "post_build_checks": post_build_checks,
                                               "not_completed": "Savi construction and post-build validation remain outstanding."}))
                    return record_handoff(app, workspace, work_route.savi_scope, work_route.reason,
                                          plan.world or connection_context, notify, images=images, writer=savi_writer, task_id=task_id,
                                          documents=documents, conversation=preparation, on_started=on_started,
                                          work_route=work_route, preparation_attempt=number)
                return task_id
            stage = next_stage


def can_resume_spawn(app, history):
    latest = history.attempts[-1]
    return (latest["outcome"] == "blocked" and latest["objective_stage"] in ("Inspect", "Trail spacing")
            and spawn_layout.is_spawn_workspace(app, Path(history.task["workspace"]).resolve()))


def finish_spacing(db, app, workspace, task_id, number, notify, deploy_base, plan):
    diff = None
    deployment = None
    try:
        if spawn_layout.requires_reference(workspace):
            spawn_layout.fetch_reference()
        edits, margin = spawn_layout.vary_gaps(workspace)
        diff = spawn_layout.apply_layout(workspace, edits)
        outcome = "needs_review"
        verification = "local layout checks passed; playtest pending"
        message = (f"Staggered {len(edits)} grass blocks. The revised jumps fit the walking-jump model "
                   f"with a further {margin:.2f} m minimum margin beyond the built-in reserve. "
                   "A normal-speed Player Mode playtest requires a confirmed Spawn dev deployment.")
    except (ValueError, OSError) as error:
        outcome, verification, message = "blocked", "not run", str(error)
    if deploy_base and diff:
        start_deployment(db, plan, number, diff, verification, ["Playtest the revised jumps in Player Mode"])
        try:
            deployment = send_to_dev(app, workspace, "trail.yml", diff, deploy_base)
            message += " " + deployment
        except (ValueError, OSError) as error:
            outcome = "dev_push_failed"
            message += f" {error}"
    with db:
        db.execute("""UPDATE attempts SET outcome=?, finished_at=?, verification=?, diagnostic=?, diff=?
                   WHERE task_id=? AND number=?""",
                   (outcome, utc_now(), verification, message, diff, task_id, number))
        finish_phase(db, plan, number, outcome, verification, deployment=deployment, local=bool(diff),
                     outstanding=["Playtest the revised jumps in Player Mode"] if diff else [])
    notify(task_result({"outcome": outcome, "objective_stage": "Trail spacing", "final_answer": None,
                        "diagnostic": message, "diff": diff, "verification": verification,
                        "savi_references": None}))
