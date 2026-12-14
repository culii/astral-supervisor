"""Local execution intent and readable evidence of the active routing policy."""

import json
import re

from .workers import Need, Resources, WorkRoute, assign
from .planned_edit import implementation_paused

from .models import MODEL_PREFERENCES, edit_model, objective_route, pick_model
from .providers import PROVIDERS
from .preferences import load_behavior


DIRECT_RULE = "An explicit Astral/Codex choice takes priority over Savi's default preference. Explicit assignments to each worker remain split."


def objective_model(stage, request, supervisor, everyday, catalog, *, shared_count=0, images=False,
                    limited=False, local_spacing=False, stronger=None):
    """Select the provider, model and reason for an Overview stage."""
    route = "visual" if images else objective_route(stage, request, shared_count)
    if limited and route in ("standard", "deep") and not (supervisor and supervisor.model):
        route = "focused"
    provider = "codex"
    model = None if local_spacing else everyday or pick_model(catalog, route)
    reason = f" Automatic {route} route." if model and not everyday else ""
    if stronger and not limited and not local_spacing:
        model = stronger
        reason = " Configured stronger worker for a coordinated edit."
    if supervisor and stage in ("Inspect", "Review"):
        if images and not PROVIDERS[supervisor.provider].accepts_images:
            model = pick_model(catalog, "visual")
            reason = " Codex is handling the attached images for this stage."
        else:
            provider = supervisor.provider
            if provider == "codex" and supervisor.model is None and route == "focused":
                model = everyday or pick_model(catalog, "focused") or supervisor.selected_model(catalog)
                reason = " Focused inspection uses the everyday worker to conserve allowance."
            else:
                model = supervisor.selected_model(catalog)
                reason = f" Supervisor: {PROVIDERS[provider].label}."
    if limited:
        reason += " Reported allowance is low; avoid a deeper automatic route."
    return provider, model, reason


_QUOTES = re.compile(r"""\x60{3}[\s\S]*?\x60{3}|"[^"]*"|“[^”]*”|‘[^’]*’|(?<!\w)'[^'\n]*'(?!\w)|\x60[^\x60]*\x60|^>.*$""", re.M)
_CHOICE = re.compile(r"\b(?:decide|choose|pick|determine|select)\b.*?\b(?:who|which|whether|worker|workers|astral|savi|codex|yourself)\b")
_WORKER = r"(?:astral|codex|savi)"
_COMMAND = re.compile(
    rf"^(?:(?:please|now|also|then|can you|could you|i want|i need|i'd like|you to)\s+)*"
    rf"(?:(?:use|ask|have|let|give|assign|delegate to|hand (?:it|this) to|send (?:it|this) to)\s+"
    rf"(?P<target>{_WORKER})\b(?!\x27s\b)|(?P<subject>{_WORKER})\b[,: ]+\s*"
    rf"(?:(?:please|should|must|to|can you|only)\s+)*(?P<verb>\w+))")
_WRITE = set("do handle complete take work fix debug implement edit change update adjust add make build create "
             "construct design generate produce redesign expand integrate inspect verify test check prepare "
             "investigate review optimize develop finish replace refactor remove polish improve".split())
_OWNER = rf"(?:(?:have|let|use|ask)\s+)?{_WORKER}\b"
_CLAUSE = re.compile(
    rf"(?<=[.!?])\s+|[;\n]+|,?\s*\bthen\b\s*|,\s*(?={_OWNER})|"
    rf"\s+(?:and|but|while)\s+(?={_OWNER}|"
    r"(?:build|construct|create|design|add|fix|debug|integrate|implement|inspect|prepare)\b)", re.I)


def _clauses(request):
    # Exclude examples and historical narration from instruction parsing. Always send the original to inspection.
    clean = _QUOTES.sub(lambda m: " " * len(m[0]), request).replace("’", "'")
    start = 0
    for boundary in [*_CLAUSE.finditer(clean), None]:
        end = boundary.start() if boundary else len(request)
        if boundary and boundary[0].strip().lower() in ("and", ",") and _CHOICE.search(clean[start:end].lower()):
            continue
        part = request[start:end].strip(" \t,-")
        text = clean[start:end].strip(" \t,-").lower()
        start = boundary.end() if boundary else end
        if not text or text.startswith(("previously", "last time", "yesterday", "history:", "example:",
                                        "earlier ", "in the past", "the previous ", "the last ", "i asked ", "prefer savi ")):
            continue
        yield part, text


def delegated_split(request):
    return any(_CHOICE.search(text) for _, text in _clauses(request))


def _instruction(text):
    if _CHOICE.search(text):
        return None
    if re.search(r"\b(?:instead of|rather than|without|never|don't|do not|avoid)\s+"
                 r"(?:(?:use|using|ask|asking|give|me|a|prompt|brief|for|to|delegate|send|it|this)\s+)*savi\b"
                 r"|\bnot (?:a )?savi (?:brief|prompt|handoff)\b", text):
        return "direct"
    if re.search(r"\b(?:instead of|rather than|without|don't use|do not use) (?:using )?(?:astral|codex)\b", text):
        return "savi"
    if re.match(r"^(?:savi is (?:unavailable|offline)|i (?:can't|cannot) use savi)\b", text):
        return "direct"
    match = _COMMAND.match(text)
    if match and (match["target"] or match["verb"] in _WRITE or match["verb"] == "for"):
        if text[match.end():].lstrip().startswith(("has ", "was ", "is ", "from ", "had ")):
            return None
        return "savi" if (match["target"] or match["subject"]) == "savi" else "direct"
    if re.match(r"^(?:please |i (?:want|need) (?:you to )?|using |can you )*"
                r"(?:create|write|prepare|make|give|draft|send|hand|delegate|route|provide|generate|the next|supplied reference)", text):
        if re.search(r"\bsavi (?:briefs?|prompts?|handoffs?)\b|\b(?:briefs?|prompts?|handoffs?) for savi\b"
                     r"|^(?:give|send|hand|delegate|route)\b[^.!?]*\bto savi\b", text):
            return "savi"
    if re.match(r"^(?:please )?(?:do|build|construct|make|implement|handle|edit|fix|change|inspect|work on)\b", text):
        if (re.search(r"\byourself(?:[.!? ]*$| and )", text)
                and not re.search(r"\b(?:that|which|where|you|itself|your|sign|named|called)\b", text)):
            return "direct"
        via = re.search(r"\b(?:using|via|with) (astral|codex|savi)[.!? ]*$", text)
        if via:
            return "savi" if via[1] == "savi" else "direct"
    return None


def direct_execution(request):
    return any(_instruction(text) == "direct" for _, text in _clauses(request))


def _assignment(request, clauses):
    parts = []
    for part, text in clauses:
        # A paired assignment can omit the second verb ("assign X to A and Y to B").
        pair = re.match(rf"^(?:please )?assign (.+?) to ({_WORKER}) and (.+?) to ({_WORKER})[.!]?$", text)
        if pair and pair[2] != pair[4]:
            for scope, name in ((1, 2), (3, 4)):
                parts.append((part[slice(*pair.span(scope))], "savi" if pair[name] == "savi" else "direct"))
        else:
            parts.append((part, _instruction(text)))
    assigned = {worker for _, worker in parts if worker}
    if not assigned:
        return None
    if len(assigned) == 2:
        owner = next(worker for _, worker in parts if worker)
        order = "savi_first" if owner == "savi" else "astral_first"
        groups = [[]]
        for part, worker in parts:
            if worker and worker != owner:
                groups.append([])
                owner = worker
            groups[-1].append(part)
        first, second, *later = ("\n".join(group) for group in groups)
        direct, savi = (first, second) if order == "astral_first" else (second, first)
        return WorkRoute("mixed", "Separate assignments requested by the creator.",
                         direct, savi, "explicit", order, following=tuple(later))
    if "direct" in assigned:
        return WorkRoute("direct", "Explicit Astral/Codex choice overrides automatic routing.", request, policy="explicit")
    # An independent prerequisite before a scoped instruction is still part of the objective.
    index = next(i for i, (_, worker) in enumerate(parts) if worker)
    whole_task = re.search(r"\b(?:everything|entire task|whole task|all of it)\b", clauses[index][1])
    if index and not whole_task and re.match(r"^(?:inspect|verify|fix|debug|integrate|prepare)\b", clauses[0][1]):
        return WorkRoute("mixed", "Complete the requested prerequisite before Savi construction.",
                         "\n".join(p for p, _ in parts[:index]), "\n".join(p for p, _ in parts[index:]),
                         policy="prerequisite", order="astral_first")
    return WorkRoute("savi", "You asked for a Savi handoff.", savi_scope=request, policy="explicit")


# Short, unambiguous requests can be resolved locally. These are outcomes, not votes per noun.
_BUILD = set("build construct design create generate redesign overhaul decorate expand place add lay make "
             "rebuild paint model vary sculpt".split())
_CONTENT = set("world game terrain level levels environment garden forest island arena map scenery "
               "landmark art assets props lighting animations textures voxel visuals decorative parkour "
               "quest prototype playable layout buildings character boss npc rooms area".split())
_VISUAL = set("landmark decorative scenery art assets lighting textures voxel".split())
_ENGINEERING = set("debug fix repair refactor optimize optimise profile integrate wire troubleshoot correct "
                   "patch tune adjust increase decrease reduce".split())
_SYSTEM = set("movement enemies bots pursuit physics controls camera waves timer spawns boss combat collision "
              "pathfinding behaviour behavior restart".split())


def _needs(clauses):
    for part, text in clauses:
        words = re.findall(r"[a-z]+", text)
        if not words:
            continue
        terms = set(words)
        # A noun such as "the last build" is background, not a construction request.
        action = next((w for w in words if w in _BUILD | _ENGINEERING), "")
        if action in _BUILD and words[0] in {"the", "this", "our", "current", "existing"}:
            action = ""
        if not action and text.startswith(("i want ", "i need ", "i'd like ")):
            action = "create"
        if action in {"integrate", "wire"}:
            yield Need("integration", part, "Custom behavior needs integration with existing systems")
        elif action in _ENGINEERING or terms & {"typo", "bug", "crash", "performance", "latency", "regression"}:
            yield Need("engineering", part, "Existing behavior needs a focused fix or adjustment")
        elif (terms & {"code", "api", "integration", "multiplier", "cooldown", "function", "script"}
              or (terms & {"custom", "implement"} and terms & {"mechanics", "logic", "systems"})):
            yield Need("engineering", part, "Code or mechanics need implementation")
        elif terms & _SYSTEM and terms & {"across", "between", "either", "wherever", "through", "pursue"}:
            yield Need("integration", part, "Existing gameplay must work across connected spaces")
        elif "polish" in terms and terms & (_VISUAL | _CONTENT):
            yield Need("polish", part, "The request is visual polish")
        elif "prototype" in terms or {"first", "playable"} <= terms:
            yield Need("prototype", part, "A cohesive first playable needs construction")
        elif (action or words[0] == "use") and terms & _VISUAL:
            yield Need("visual", part, "A visual or spatial deliverable needs construction")
        elif action and terms & _CONTENT:
            yield Need("construction", part, "The requested layout or visual content needs building")
        elif re.search(r"\b[\w./-]+\.(?:py|js|ts|tsx|jsx|json|md|txt|css|html|ya?ml)\b", text):
            yield Need("bounded", part, "A named file bounds the change")


def choose_work_route(request, context=None, *, bounded_edit=False, resources=None, automatic=True):
    """Classify the goal first. Only imperative worker instructions bind inspection."""
    resources = resources or Resources()
    clauses = list(_clauses(request))
    # Asking for a choice is not itself the desired outcome.
    actions = [t for _, t in clauses if not _CHOICE.search(t)]
    text = " ".join(actions or [t for _, t in clauses])
    question = re.match(r"^(?:please |(?:can|could|would) you |tell me )*(?:what|why|how|where|when|which|"
                        r"explain|describe|summarize|should i|can i|is there|does|did)\b", text)
    if question and not any(re.match(r"^(?:please )?(?:fix|build|create|change|implement|add|edit)\b", t)
                            for t in actions[1:]):
        return WorkRoute("read_only", "Answer the question without making changes.", request, action="answer")
    restrictions = "\n".join(t for _, t in clauses)
    if re.match(r"^(?:please )?(?:publish|push|deploy|release)\b.{0,60}\blive\b", text):
        return WorkRoute("read_only", "Live publication is reserved for the builder.", request, action="answer")
    if implementation_paused(restrictions):
        return WorkRoute("read_only", "The creator requested a review before edits.", request, action="review")
    if re.search(r"\b(?:without (?:changing|editing|modifying|making (?:any )?changes)|"
                 r"read[- ]only|no (?:edits|changes))\b", restrictions):
        return WorkRoute("read_only", "The creator limited this to investigation.", request, action="inspect")
    explicit = _assignment(request, clauses)
    if explicit:
        return explicit
    if verification_request(text) and re.match(r"^(?:please )?(?:verify|validate|test|check)\b", text):
        return WorkRoute("read_only", "Verify the existing result without edits.", request, action="verify")
    if (re.match(r"^(?:please )?(?:investigate|diagnose|research|analyze|analyse|review|inspect)\b", text)
            and not set(re.findall(r"[a-z]+", text)) & (_WRITE - {"review", "inspect", "investigate", "verify", "check", "test"})):
        return WorkRoute("read_only", "Investigate the current implementation.", request, action="inspect")
    if bounded_edit or re.match(r"^(?:join|play|publish|deploy|push|append|replace|rename)\b", text):
        return WorkRoute("direct", "Existing bounded operation or direct session workflow.", request, policy="bounded")
    if not automatic:
        return WorkRoute("direct", "Automatic worker selection is off. Astral handles the request unless you assign Savi.",
                         request, policy="configured")
    needs = list(_needs(clauses))
    # A change to an existing scene can be wiring, a prefab, or new geometry.
    complex_scope = (len(text.split()) > 60 or
                     bool(set(text.split()) & {"existing", "moving", "working", "interactive"}) or
                     (text.startswith("add ") and any(n.capability == "construction" for n in needs)))
    return assign(request, needs, resources, inspect=complex_scope)


def project_work_route(app, project, request, context=None, *, behavior=None):
    from pathlib import Path
    bounded = bool(project and (Path(project) / "trail.yml").is_file()
                   and Path(project).resolve().is_relative_to(Path(app).resolve() / ".astral/worlds")
                   and re.search(r"\b(?:parkour|sky trail)\b", request, re.I)
                   and re.search(r"\b(?:gaps?|spacing|distance)\b", request, re.I))
    behavior = behavior or load_behavior(app)
    return choose_work_route(request, context, bounded_edit=bounded, automatic=behavior.automatic_workers,
                             resources=Resources(prefer_savi=behavior.prefer_savi))


def work_route_label(raw):
    try:
        value = json.loads(raw or "null")
        if not isinstance(value, dict) or value.get("mode") not in ("direct", "savi", "mixed", "read_only"):
            return "Unreported"
        label = value["mode"].replace("_", "-").title()
        return f"{label} · {value['reason']}"
    except (ValueError, KeyError, TypeError):
        return "Unreported"


def verification_request(request):
    text = request.rsplit("\nUser feedback on attempt ", 1)[-1].lower()
    return bool(re.search(r"\b(?:verify|validate|check|test)\b", text) and
                not re.search(r"\b(?:fix|edit|implement|apply|build|create|modify)\b", text))


def feedback_question(feedback):
    """Recognize questions about a saved result while preserving change requests."""
    text = feedback.lower().replace("’", "'").strip()
    if direct_execution(feedback) or delegated_split(feedback):
        return False
    clauses = re.split(r"(?<=[.!?])\s+|[,\n]\s*|\b(?:and|then)\s+(?=please\b)", text)
    for clause in clauses:
        if re.match(r"^(?:please\s+)?(?:(?:can|could|would) you\s+)?"
                    r"(?:fix|edit|implement|apply|build|create|modify|change|update|push|deploy|revert)\b", clause):
            return False
    return any(re.match(
        r"^(?:please\s+)?(?:(?:can|could|would) you\s+)?(?:(?:tell|show) me\s+)?"
        r"(?:what\b|why\b|how\b|where\b|when\b|which\b|now what\b|next steps?\b|"
        r"explain\b|walk me through\b|(?:ready|on dev|safe to playtest)\s*\?|"
        r"(?:any(?:thing)?|something) (?:else|left|updates?|next)\b|"
        r"(?:can|should|do|could|may) (?:i|we)\b|"
        r"(?:did|has|have|is|are|was|were)\b.*\?)", clause)
        for clause in clauses)


def route_report(app, catalog=()):
    """No discovery or inference. Resolve saved preferences against cached evidence."""
    from .settings import load_configuration

    supervisor, models, behavior = load_configuration(app)
    if behavior.adaptive_execution:
        from .settings import execution_preview
        return (execution_preview(supervisor, models, catalog, behavior)
                + "\n\nExplicit worker assignments, model overrides and approval boundaries still apply. "
                "Savi construction needs a manual handoff. Only Codex uses the subscription forecast.")
    worker = edit_model(models, catalog=catalog)
    cli_strong = edit_model(models, complex_edit=True, catalog=catalog)
    label = lambda model: model or "Codex CLI default"
    rows = [
        "Automatic worker selection is " + ("on." if behavior.automatic_workers else "off. Astral handles unassigned work."),
        DIRECT_RULE,
        ("Astral handles bounded code, debugging and integration. Savi handles substantial construction. "
         "Combined work splits distinct deliverables when the dependency warrants it. Shared work favors "
         + ("Savi." if behavior.prefer_savi else "Astral.")),
        "Inspection can refine provisional ownership using project evidence. Read-only requests stay read-only.",
        "Direct work starts with inspection when scope is uncertain. Focused inspections use the everyday worker unless a supervisor model is explicitly set. Independently verifiable literal edits can run directly.",
        "Inspection is read-only. A validated single-file inspection patch moves to an Edit worker with workspace-write permissions. Explicit review-only requests and real clarification questions wait for Your feedback.",
        f"Supervisor · Inspect / Review\n{PROVIDERS[supervisor.provider].label} · {supervisor.selected_model(catalog)}",
        f"Worker · focused edit\nCodex · {label(worker.model_id)}\n{worker.reason}",
    ]
    for route, example in (("standard", "Long answer"), ("visual", "Answer with images")):
        model = models[0] or pick_model(catalog, route)
        rows.append(f"Worker · {example}\nCodex · {label(model)}")
    rows.extend([
        f"CLI --complex\nCodex · {label(cli_strong.model_id)}",
        "Catalog fallback order\n" + "\n".join(f"{route}: {' → '.join(families)}" for route, families in MODEL_PREFERENCES.items()),
        f"Savi brief drafting\nCodex · {label(models[0])}. Savi implements after you copy the handoff. Local-only briefs use no model.",
        f"Reference-image generation\nCodex · {label(pick_model(catalog, 'visual'))} requests the built-in image tool. Image-call models and usage are recorded separately when reported.",
        "Requested model records Astral's choice. Reported model comes from the run. Unknown means no model evidence was returned; historical choices are never inferred from today's settings.",
        "Shared code dependencies trigger supervisor review. Manual or Player Mode checks remain pending without another model call. Direct work allows inspection, one read-only planning recovery, an edit and review. Mixed work can then prepare one scoped Savi handoff. A prepared handoff is not delivered or verified construction.",
        ("Conservation is on. Low allowance can favor a focused model, lower effort or reduce call limits."
         if behavior.conserve_usage else "Conservation is off. Astral uses standard call limits.")
        + " A reported exhaustion still blocks new Codex calls.",
        "Codex effort is " + ("automatic." if behavior.effort == "auto" else f"set to prefer {behavior.effort}.")
        + " The effective level depends on advertised model support and the saved conservation policy.",
        "Explicit CLI model overrides win. Retry normally reuses the previous CLI selection. "
        "New operations read saved preferences.",
    ])
    return "\n\n".join(rows)
