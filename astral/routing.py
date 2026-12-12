"""Local execution intent and readable evidence of the active routing policy."""

import re
import json
from dataclasses import asdict, dataclass

from .models import MODEL_PREFERENCES, edit_model, load_models, objective_route, pick_model
from .providers import PROVIDERS, load_supervisor


DIRECT_RULE = "An explicit Astral/Codex choice takes priority over Savi's default preference. Explicit assignments to each worker remain split."
SAVI_RULE = "Prefer Savi for substantial game content, art, level design and engine construction. Prefer direct work for bounded code, debugging, integration and verification. Savi preference breaks ties; it is never a quota."


def objective_model(stage, request, supervisor, everyday, catalog, *, shared_count=0, images=False,
                    limited=False, local_spacing=False):
    """Select the provider, model and reason for an Overview stage."""
    route = "visual" if images else objective_route(stage, request, shared_count)
    if limited and route in ("standard", "deep") and not (supervisor and supervisor.model):
        route = "focused"
    provider = "codex"
    model = None if local_spacing else everyday or pick_model(catalog, route)
    reason = f" Automatic {route} route." if model and not everyday else ""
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


@dataclass(frozen=True)
class WorkRoute:
    mode: str
    reason: str
    direct_scope: str = ""
    savi_scope: str = ""

    def saved(self):
        return json.dumps(asdict(self))


def delegated_split(request):
    """Recognize a request to decide ownership before the work starts."""
    opening = request.split("\n\n", 1)[0].lower()
    return bool(re.search(r"\b(?:decide|choose|split|divide|assign)\b", opening)
                and re.search(r"\bsavi\b", opening)
                and re.search(r"\b(?:astral|codex|you|yourself)\b", opening))


def choose_work_route(request, context=None, *, bounded_edit=False):
    """Choose the worker by capability, with explicit choices ahead of heuristics."""
    text = request.lower().replace("’", "'")
    text = re.sub(r'''"[^"]*"|(?<!\w)'[^'\n]*'(?!\w)|`[^`]*`''', "", text)
    # A routing preference is not an instruction to assign every task to Savi.
    text = re.sub(r"\bprefer savi\s+(?:most of the time|when possible|usually)\b", "", text)
    if delegated_split(request):
        return WorkRoute("mixed", "You asked Astral to decide how to split the work with Savi.", request)
    if re.match(r"^\s*(?:(?:can|could|would) you\s+|please\s+)?(?:what|why|how|explain|describe|summarize|should i|which)\b", text):
        return WorkRoute("direct", "Information request uses Astral's answer workflow.", request)
    explicit_savi = bool(re.search(
        r"\b(?:ask|give|send|hand|delegate|route|use)\b.{0,45}\bsavi\b|\b(?:using|with|via)\s+savi\b"
        r"|\bsavi\s+(?:(?:should|must|will|to)\s+)?(?:build|create|design|implement|handle|fix|edit|do)\b"
        r"|\bsavi\s+(?:briefs?|prompts?)\b|\b(?:briefs?|prompts?)(?:\s+\w+){0,3}\s+for\s+savi\b", text))
    explicit_direct = direct_execution(request)
    clauses = re.split(r"\s*(?:;|\n+|\bthen\b|,\s*(?=(?:astral|codex|savi)\b)|\b(?:and|but)\s+(?=(?:(?:have|let)\s+)?(?:astral|codex|savi|build|create|design|add|fix|debug|verify|test|inspect|check|integrate|prepare)\b))\s*", request, flags=re.I)
    engineering = r"\b(?:bugs?|crash\w*|debug\w*|integrat\w*|verif\w*|validat\w*|tests?|inspect\w*|dependency|dependencies|api|refactor\w*|code|syntax|typos?|performance|optimi[sz]\w*|profil\w*|hud (?:label|indicator)|burst overlap)\b"
    # Distinct assignments to both workers are an explicit split, not conflicting global overrides.
    assigned_both = bool(re.search(r"\b(?:astral|codex)\b.{0,30}\b(?:inspect|verify|test|fix|edit|integrate|prepare|check|build|do)\b", text)
                         and re.search(r"\bsavi\b.{0,30}\b(?:build|create|design|implement|handle)\b", text)
                         and not re.search(r"\b(?:don't|do not|never|without|instead of|rather than)\b.{0,35}\bsavi\b", text))
    if explicit_savi and not explicit_direct:
        assigned_both = assigned_both or any(re.search(engineering, clause, re.I) and not re.search(r"\bsavi\b", clause, re.I)
                                             for clause in clauses)
    if explicit_savi and re.search(r"\bsavi\s+(?:for|to do|to handle)\s+(?:everything|all (?:of )?(?:this|the work)|the whole task)\b", text):
        return WorkRoute("savi", "You asked for a Savi handoff.", savi_scope=request)
    if explicit_direct and not assigned_both:
        return WorkRoute("direct", "Explicit Astral/Codex choice overrides automatic routing.", request)
    if explicit_savi and not assigned_both:
        return WorkRoute("savi", "You asked for a Savi handoff.", savi_scope=request)
    if bounded_edit:
        return WorkRoute("direct", "An existing bounded verifier can handle this edit directly and efficiently.", request)
    if re.match(r"^\s*(?:(?:can|could|would) you\s+|please\s+)?(?:what|why|how|explain|describe|summarize|join|play|publish|deploy|push)\b", text):
        return WorkRoute("direct", "Answer, session, or deployment request uses Astral's direct workflow.", request)
    # Split action clauses without splitting dots inside filenames or ordinary noun lists.
    direct, savi, constraints = [], [], []
    content = r"\b(?:game|world|parkour|terrain|level|environment|garden|flower|forest|island|quest|boss|character|props?|art|assets?|music|sprites?|textures?|voxel|engine|npc|lighting|arena|animation|buildings?)\w*\b"
    for clause in filter(None, clauses):
        local = clause.lower()
        if assigned_both and re.search(r"\bsavi\b", local) and re.search(r"\b(?:build|create|design|implement|handle)\b", local):
            savi.append(clause)
        elif re.search(content, local) and re.search(r"\b(?:build|design|create|generate|overhaul|rebuild)\b", local) and not re.search(engineering, local):
            savi.append(clause)
        elif (re.search(engineering, local) or re.search(r"\b[\w./-]+\.(?:py|js|ts|tsx|jsx|json|md|txt|css|html|ya?ml)\b", local)
              or (assigned_both and re.search(r"\b(?:astral|codex)\b", local))):
            direct.append(clause)
        elif re.search(content, local):
            savi.append(clause)
        else:
            constraints.append(clause)
    if direct and savi:
        return WorkRoute("mixed", "Astral handles preparation, code and verification; Savi receives only the construction portion.",
                         "; ".join(direct + constraints), "; ".join(savi + constraints))
    if savi:
        return WorkRoute("savi", "Game content, art or engine construction is a better fit for Savi; no usage quota is applied.", savi_scope=request)
    if not direct:
        return WorkRoute("direct", "No scoped engineering or construction action identified; inspect before choosing a worker.", request)
    return WorkRoute("direct", "Bounded engineering work or uncertain scope is handled directly; inspect first when needed.", request)


def project_work_route(app, project, request, context=None):
    from pathlib import Path
    bounded = bool(project and (Path(project) / "trail.yml").is_file()
                   and Path(project).resolve().is_relative_to(Path(app).resolve() / ".astral/worlds")
                   and re.search(r"\b(?:parkour|sky trail)\b", request, re.I)
                   and re.search(r"\b(?:gaps?|spacing|distance)\b", request, re.I))
    return choose_work_route(request, context, bounded_edit=bounded)


def work_route_label(raw):
    try:
        value = json.loads(raw or "null")
        if not isinstance(value, dict) or value.get("mode") not in ("direct", "savi", "mixed"):
            return "Unreported"
        return f"{value['mode'].title()} · {value['reason']}"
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


def direct_execution(request):
    if delegated_split(request):
        return False
    text = re.sub(r'''"[^"]*"|(?<!\w)'[^'\n]*'(?!\w)|`[^`]*`''', "", request.lower().replace("’", "'"))
    return bool(re.search(
        r"\b(?:use|with|via)\s+codex\b|\buse astral to (?:edit|build|implement|fix|change)\b"
        r"|\b(?:do|build|implement|edit|fix|change|handle|work on|make)\b"
        r"(?![^!?\n]{0,160}\b(?:brief|prompts?|handoff)\b)[^!?\n]{0,160}\b(?:yourself|itself)\b"
        r"|\b(?:astral|codex)[,:\s]+(?:(?:please|should|must|to|can|will)\s+)*(?:do|build|implement|edit|fix|change|handle)\b"
        r"|\b(?:want|need|ask(?:ing)?)\s+(?:astral|codex)\s+to\s+(?:do|build|implement|edit|fix|change|handle)\b"
        r"|\b(?:instead of|rather than|without)\s+(?:using\s+)?savi\b"
        r"|\b(?:don't|do not|never|avoid|stop)\s+(?:\w+\s+){0,6}savi\b"
        r"|\bnot\s+(?:a\s+)?savi\s+(?:brief|prompt|handoff)\b", text))


def route_report(app, catalog=()):
    """No discovery or inference. Resolve saved preferences against cached evidence."""
    supervisor = load_supervisor(app)
    models = load_models(app)
    worker = edit_model(models, catalog=catalog)
    cli_strong = edit_model(models, complex_edit=True, catalog=catalog)
    label = lambda model: model or "Codex CLI default"
    rows = [
        "ACTIVE ROUTING · local rules",
        DIRECT_RULE, SAVI_RULE,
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
        "Shared code dependencies trigger supervisor review. Manual or Player Mode checks remain pending without another model call. Direct work is bounded to three stages per submission; mixed work can then prepare one scoped Savi handoff. A prepared handoff is not delivered or verified construction.",
        "Signed-in Codex allowance is checked separately from tokens. At 40% or less in either reported window, automatic standard/deep routes use a focused model unless the supervisor model was explicitly set. If Codex reports ordinary usage unavailable, a new stage is blocked. Unknown allowance is never estimated.",
        "Explicit CLI model overrides win. Retry normally reuses its previous selection. Preferences apply to the next task/retry; running tasks keep their snapshot.",
        "No automatic Claude worker fallback or independent-review queue is enabled. A configured Claude supervisor handles inspection/review only.",
    ])
    return "\n\n".join(rows)
