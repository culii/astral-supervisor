"""Bounded objective workflow. Each worker stage has a durable attempt."""

import ast
from contextlib import closing
import json
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from .edit import DIFF_FLAGS, git, git_paths, prepare_edit, status, target_file, verify_edit
from .models import ModelSelection, objective_route, pick_model
from .runner import run_codex
from .codex_catalog import available_models
from .providers import PROVIDERS
from .settings import load_execution
from .references import reference_context
from .savi import record_handoff
from .spawn import WORLD, saved_worlds
from . import spawn_layout
from .spawn_workspace import dev_world, discover_worlds, open_world, refresh_world, send_to_dev
from .storage import connect
from .tasks import get_task, start_attempt, utc_now
from .routing import WorkRoute, choose_work_route, project_work_route, direct_execution, verification_request
from .planned_edit import PLAN_FORMAT, implementation_paused, prepare_plan, syntax_checks
from .quota import current_quota
from .presentation import task_result
from .multi_edit import prepare_multi_edit, verify_multi_edit, check_multi_syntax


PAIR = re.compile(r"""["']([^"'\r\n]+)["']\s+(?:to|with)\s+["']([^"'\r\n]+)["']""", re.I)
FILE = re.compile(r"[\w./-]+\.(?:md|txt|py|html|css|js|ts|tsx|jsx)\b", re.I)
APPEND = re.compile(r"^append (?:the (?:exact )?line )?(.+?) to ([\w./-]+\.(?:md|txt))\.?$", re.I)
APPROVAL = re.compile(r"^\s*(?:yes[, ]*)?(?:apply(?: that)?(?: fix)?(?: sounds good)?|go ahead|continue|looks good(?: go ahead)?|approved)[.! ]*$", re.I)
IMPLEMENT = re.compile(r"\b(?:implement|apply|edit|fix|change|add|build|update|animate)\b", re.I)
FORMAT = ('Return JSON with user_summary (one plain sentence, under 180 characters, with no code or filenames), '
          'findings (string), affected_files, remaining_work and proposed_checks '
          '(arrays of strings). Put your answer or summary in findings. For standard checks '
          'use "git diff", "exact replacement", or "python syntax". Describe other checks in plain English.')
STAGE_TIMEOUTS = {"Answer": 300, "Edit": 600, "Inspect": 900, "Review": 900}


def objective(app, project, request, runner=run_codex, notify=lambda message: None, task_id=None,
              connection_context=None, *, resume=False, images=(), on_started=None, savi_writer=None, references=(),
              conversation="", documents="", reattempt=False, review_feedback=None, expected_attempt=None):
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
        notify(f"Work route: {work_route.mode.title()} · {work_route.reason}")
        if work_route.mode == "savi":
            return record_handoff(app, project, request, work_route.reason, connection_context, notify, images=images,
                                  writer=savi_writer, references=references, conversation=conversation,
                                  documents=documents, on_started=on_started, work_route=work_route)
    first = 1
    clarification = None
    feedback_is_approval = False
    documents = documents or reference_context(references)
    if task_id:
        history = get_task(app, task_id)
        if review_feedback is not None:
            from .replay import continue_block_reason
            blocked = continue_block_reason(history)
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
        if review_feedback is not None:
            feedback_is_approval = bool(APPROVAL.fullmatch(review_feedback))
            substantive = [row["user_feedback"] for row in history.attempts if row["user_feedback"]
                           and not APPROVAL.fullmatch(row["user_feedback"])]
            latest_scope = review_feedback if not feedback_is_approval else (
                substantive[-1] if substantive else history.task["prompt"])
            request = (history.task["prompt"] +
                       (f"\nUpdated scope: {latest_scope}" if latest_scope != history.task["prompt"] else "") +
                       (f"\nCurrent instruction: {review_feedback}" if feedback_is_approval else ""))
        elif resume or reattempt:
            request = history.task["prompt"]
        else:
            clarification = request
    if review_feedback is not None:
        feedback_route = choose_work_route(review_feedback, connection_context)
        if direct_execution(review_feedback):
            work_route = WorkRoute("direct", "Explicit Astral/Codex choice in task feedback overrides the saved route.", request)
        elif feedback_route.mode == "savi" and feedback_route.reason == "You asked for a Savi handoff.":
            work_route = WorkRoute("savi", "Explicit Savi choice in task feedback overrides the saved route.", savi_scope=review_feedback)
            return record_handoff(app, project, review_feedback, work_route.reason, connection_context, notify,
                                  images=images, writer=savi_writer, task_id=task_id, documents=documents,
                                  conversation=conversation, on_started=on_started, work_route=work_route,
                                  continuation_attempt=expected_attempt, user_feedback=review_feedback)
        elif work_route.mode == "direct":
            work_route = WorkRoute("direct", "Scope updated from your feedback on this task.", request)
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
            work_route = WorkRoute("mixed", "Mixed scope updated from your feedback on this task.",
                                   direct_scope, savi_scope)
    if work_route.mode == "mixed":
        request = work_route.direct_scope + (f"\nCurrent instruction: {review_feedback}" if feedback_is_approval else "")
    answer = bool(re.match(r"^(explain|what|why|how|describe|summarize)\b", request, re.I))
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
    preflight_error = None
    workspace_evidence = None
    if managed_world and dev_world(app, workspace):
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
    if (review_feedback is not None and feedback_is_approval and work_route.mode == "direct"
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
    elif stage != "Edit" and not implementation_paused(request) and (append or (
            relative and pair and request.lower().startswith(("replace ", "rename ", "change "))
            and not re.search(r"\b(?:also|across|investigate|refactor)\b", request, re.I))):
        stage = "Edit"
    reason = {"Answer": "Information request.", "Edit": "Saved inspection supports a coordinated edit." if multi_names else "One named file and a literal replacement.",
              "Inspect": "Inspect the workspace to resolve the scope."}[stage]
    if direct_execution(request):
        reason = "Direct execution requested; Savi handoff bypassed. " + reason
    reason += f" Work route: {work_route.mode}. {work_route.reason}"
    if clarification and work_route.mode != "mixed":
        request = f"{history.task['prompt']}\nClarification: {clarification}"
    deploy_base = git(workspace, "rev-parse", "HEAD").decode().strip() if managed_world and dev_world(app, workspace) else None
    trail_request = managed_world and (workspace / "trail.yml").is_file() and bool(
        re.search(r"\b(?:parkour|sky trail)\b", request, re.I)
    )
    local_spacing = (stage == "Inspect" and trail_request and not implementation_paused(request) and
                     re.search(r"\b(?:gaps?|spacing|distance)\b", request, re.I) and
                     all((workspace / name).is_file() for name in ("walk.js", "match.yml")))
    if local_spacing:
        stage = "Trail spacing"
        reason = "Calculate nearby jumps from the world’s movement settings."
    supervisor = supervisor if not local_spacing else None
    catalog = available_models() if runner is run_codex and not local_spacing and not preflight_error else ()
    quota = current_quota() if runner is run_codex and not local_spacing and not preflight_error else None
    if quota and quota.ordinary_usage_allowed is False:
        preflight_error = "Codex reports that ordinary subscription usage is unavailable. Wait for an allowance reset or choose an available provider."
    reference = None
    last_stage = first + 2 if resume or reattempt or review_feedback is not None else 3
    consumers = set()
    edit_plan = None
    inspection_checks = []
    post_build_checks = []
    with closing(connect(app, create=True)) as db:
        for number in range(first, last_stage + 1):
            route = "visual" if images and number == first else objective_route(stage, request, len(consumers))
            limited = bool(quota and (quota.five_hour.remaining is not None and quota.five_hour.remaining <= 40
                                     or quota.weekly.remaining is not None and quota.weekly.remaining <= 40))
            if limited and route in ("standard", "deep") and not (supervisor and supervisor.model):
                route = "focused"
            configured = everyday
            model = None if local_spacing else configured or pick_model(catalog, route)
            active_provider = PROVIDERS["codex"]
            stage_runner = runner
            route_reason = f" Automatic {route} route." if model and not configured else ""
            if supervisor and stage in ("Inspect", "Review"):
                active_provider = PROVIDERS[supervisor.provider]
                if images and number == first and not active_provider.accepts_images:
                    active_provider = PROVIDERS["codex"]
                    model = pick_model(catalog, "visual")
                    route_reason = " Codex is handling the attached images for this stage."
                else:
                    if (supervisor.provider == "codex" and supervisor.model is None
                            and route == "focused"):
                        model = configured or pick_model(catalog, "focused") or supervisor.selected_model(catalog)
                        route_reason = " Focused inspection uses the everyday worker to conserve allowance."
                    else:
                        model = supervisor.selected_model(catalog)
                        route_reason = f" Supervisor: {active_provider.label}."
                    if supervisor.provider != "codex":
                        stage_runner = active_provider.run
            if limited:
                route_reason += " Reported allowance is low; avoid a deeper automatic route."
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
                    if review_feedback is None and work_route.mode != "mixed":
                        db.execute("UPDATE tasks SET prompt=? WHERE task_id=?", (request, task_id))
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
                world = WORLD.search(request.lower()) or WORLD.search(connection_context or "")
                if world:
                    db.execute("UPDATE attempts SET savi_world=? WHERE task_id=? AND number=?",
                               (world[0], task_id, number))
            if on_started:
                on_started(task_id)
            if preflight_error:
                with db:
                    db.execute("""UPDATE attempts SET finished_at=?, outcome='blocked', diagnostic=?,
                                  verification='not run' WHERE task_id=? AND number=?""",
                               (utc_now(), preflight_error, task_id, number))
                notify(preflight_error)
                return task_id
            if local_spacing:
                notify(f"{stage} · Local calculation\n{reason}")
                finish_spacing(db, app, workspace, task_id, number, notify, deploy_base)
                return task_id
            timeout = STAGE_TIMEOUTS[stage]
            notify(f"{stage} · {selection.label} · up to {timeout // 60} min\n{selection.reason}")
            checks = [workspace_evidence] if workspace_evidence else []
            diff = final = result = next_stage = None
            findings = ""
            outcome = "needs_review"
            verified = "not run"
            deploy_file = None
            try:
                prompt = f"{stage} stage. Objective: {request}\n{FORMAT}{documents}{conversation}"
                if stage == "Inspect":
                    prompt += "\n" + PLAN_FORMAT
                    if work_route.mode == "direct" and verification_request(request):
                        prompt += ("\nThis request is result verification. Inspect the actual result and identify affected files "
                                   "and outstanding acceptance checks. Do not edit files or delegate verification to Savi. "
                                   "A prepared handoff or a creator's report is not evidence that the build passed its checks.")
                    if not direct_execution(original_request) and not re.search(r"\bsavi\b", original_request, re.I):
                        prompt += ("\nUse inspection evidence to refine an ambiguous route without an extra planning call. "
                                   "For genuinely mixed code/integration and substantial game construction, you may return "
                                   "work_split with nonempty direct_scope, savi_scope and reason strings. Keep bounded debugging "
                                   "and verification with Astral. Savi preference is a tie-breaker, never a quota. "
                                   "If preparation is already complete, set preparation_ready:true and list pending post_build_checks. "
                                   "Do not assign unfinished Astral preparation to Savi.")
                    if work_route.mode == "mixed":
                        prompt += ("\nMixed task: your scope is ONLY Astral preparation and verification: " + work_route.direct_scope +
                                   "\nSavi's later scope (do not build this portion): " + work_route.savi_scope +
                                   "\nPerform applicable local preparation/checks. If preparation needs a code change, return edit_plan. "
                                   "If no edit is needed and preparation is finished, return preparation_ready:true and remaining_work:[]. "
                                   "Checks that depend on Savi's future build go in post_build_checks (array of strings), "
                                   "not completed checks. They remain pending after handoff. "
                                   "Remaining_work must describe unfinished Astral work, not the future Savi build. "
                                   "Report actual findings for the brief. Never claim Savi's portion is built or verified.")
                elif stage == "Edit":
                    prompt += "\nThis is the implementation stage with workspace-write permissions. Apply the scoped edit now."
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
                                    sandbox="workspace-write" if stage == "Edit" else "read-only", **attachments)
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
                if (stage == "Inspect" and data.get("work_split") is not None
                        and not direct_execution(original_request) and not re.search(r"\bsavi\b", original_request, re.I)):
                    split = data["work_split"]
                    if not isinstance(split, dict) or any(
                            not isinstance(split.get(key), str) or not split[key].strip() or len(split[key]) > 8000
                            for key in ("direct_scope", "savi_scope", "reason")):
                        raise ValueError("The inspected work split requires two clear scopes and a short reason.")
                    work_route = WorkRoute("mixed", "Inspection refined routing: " + split["reason"],
                                           split["direct_scope"], split["savi_scope"])
                    with db:
                        db.execute("UPDATE attempts SET work_route=? WHERE task_id=? AND number=?",
                                   (work_route.saved(), task_id, number))
                    notify(f"Work route changed to Mixed · {work_route.reason}")
                    request = work_route.direct_scope
                    pair = PAIR.search(request)
                    append = APPEND.fullmatch(request)
                    scoped_files = FILE.findall(request)
                    relative = scoped_files[0] if len(scoped_files) == 1 else None
                if work_route.mode == "mixed" and stage == "Inspect":
                    future_checks = data.get("post_build_checks", [])
                    if not isinstance(future_checks, list) or len(future_checks) > 20 or any(
                            not isinstance(item, str) or len(item) > 2000 for item in future_checks):
                        raise ValueError("Post-build verification checks could not be read.")
                    post_build_checks = future_checks
                if stage == "Answer":
                    outcome = "answered"
                elif stage == "Inspect":
                    if implementation_paused(request):
                        outcome = "needs_clarification"
                        checks.append("Read-only review requested. Use Your feedback to answer or authorize implementation.")
                    elif data.get("clarification_question"):
                        question = data["clarification_question"]
                        if not isinstance(question, str) or len(question) > 1000:
                            raise ValueError("The inspection clarification question could not be read.")
                        outcome = "needs_clarification"
                        checks.append(question)
                    elif trail_request and data.get("layout_edits"):
                        diff = spawn_layout.apply_layout(workspace, data["layout_edits"])
                        verified = "local layout checks passed; playtest pending"
                        checks.append("Applied the bounded horizontal trail edits. Protected pad approaches and landings stayed intact.")
                        deploy_file = "trail.yml"
                    elif pair and len(data["affected_files"]) == 1:
                        candidate = data["affected_files"][0]
                        if relative and candidate != relative:
                            raise ValueError("Inspection identified a different file. Review the scope.")
                        relative = candidate
                        next_stage, reason = "Edit", "Inspection narrowed the objective to one literal change. Using the everyday route."
                    elif work_route.mode == "direct" and verification_request(request):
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
                    elif work_route.mode == "mixed" and data.get("preparation_ready") is True and not data["remaining_work"]:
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
                    elif (work_route.mode == "direct" and not verification_request(request)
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
                        checks.append("Inspection did not supply an executable single-file patch. Use Your feedback to clarify the scope or continue the task.")
                elif stage == "Edit":
                    verified = "failed"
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
                        pending = list(dict.fromkeys([*inspection_checks, *data["proposed_checks"],
                                                      *data["remaining_work"]]))
                        if any(IMPLEMENT.search(item) for item in data["remaining_work"]):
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
                        manual_checks.extend(data["remaining_work"])
                        if consumers:
                            verified = "targeted checks passed"
                            next_stage = "Review"
                            reason = "Shared dependencies or outstanding checks require supervisor review."
                        elif data["remaining_work"] or manual_checks:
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
                try:
                    checks.append(send_to_dev(app, workspace, deploy_file, diff, deploy_base))
                except (ValueError, OSError) as error:
                    outcome = "dev_push_failed"
                    checks.append(str(error))
            diagnostic = " ".join(checks) or selection.reason
            with db:
                db.execute("""UPDATE attempts SET finished_at=?, outcome=?, exit_code=?, final_answer=?,
                           diagnostic=?, verification=?, diff=?, actual_model=?, token_usage=?
                           WHERE task_id=? AND number=?""",
                           (utc_now(), outcome, result.exit_code if result else None, final, diagnostic,
                            verified, diff, result.actual_model if result else None,
                            json.dumps(result.usage) if result and result.usage else None, task_id, number))
            if not next_stage:
                notify(task_result({"outcome": outcome, "objective_stage": stage, "final_answer": final,
                                    "diagnostic": diagnostic, "diff": diff, "verification": verified,
                                    "request_text": request, "savi_references": None}))
                if work_route.mode == "mixed" and outcome in ("success", "preparation_complete"):
                    preparation = (conversation + "\n\nAstral preparation for this mixed task:\n" +
                                   json.dumps({"scope": work_route.direct_scope, "findings": findings,
                                               "checks": checks, "verification": verified,
                                               "post_build_checks": post_build_checks,
                                               "not_completed": "Savi construction and post-build validation remain outstanding."}))
                    return record_handoff(app, workspace, work_route.savi_scope, work_route.reason,
                                          connection_context, notify, images=images, writer=savi_writer, task_id=task_id,
                                          documents=documents, conversation=preparation, on_started=on_started,
                                          work_route=work_route, preparation_attempt=number)
                return task_id
            stage = next_stage


def can_resume_spawn(app, history):
    latest = history.attempts[-1]
    return (latest["outcome"] == "blocked" and latest["objective_stage"] in ("Inspect", "Trail spacing")
            and spawn_layout.is_spawn_workspace(app, Path(history.task["workspace"]).resolve()))


def finish_spacing(db, app, workspace, task_id, number, notify, deploy_base):
    diff = None
    try:
        if spawn_layout.requires_reference(workspace):
            spawn_layout.fetch_reference()
        edits, margin = spawn_layout.vary_gaps(workspace)
        diff = spawn_layout.apply_layout(workspace, edits)
        outcome = "needs_review"
        verification = "local layout checks passed; playtest pending"
        message = (f"Staggered {len(edits)} grass blocks. The revised jumps fit the walking-jump model "
                   f"with a further {margin:.2f} m minimum margin beyond the built-in reserve. "
                   "A normal-speed playtest is pending.")
    except (ValueError, OSError) as error:
        outcome, verification, message = "blocked", "not run", str(error)
    if deploy_base and diff:
        try:
            message += " " + send_to_dev(app, workspace, "trail.yml", diff, deploy_base)
        except (ValueError, OSError) as error:
            outcome = "dev_push_failed"
            message += f" {error}"
    with db:
        db.execute("""UPDATE attempts SET outcome=?, finished_at=?, verification=?, diagnostic=?, diff=?
                   WHERE task_id=? AND number=?""",
                   (outcome, utc_now(), verification, message, diff, task_id, number))
    notify(task_result({"outcome": outcome, "objective_stage": "Trail spacing", "final_answer": None,
                        "diagnostic": message, "diff": diff, "verification": verification,
                        "savi_references": None}))
