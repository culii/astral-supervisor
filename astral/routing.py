"""Local execution intent and readable evidence of the active routing policy."""

import re

from .models import MODEL_PREFERENCES, edit_model, load_models, pick_model
from .providers import PROVIDERS, load_supervisor


DIRECT_RULE = "An explicit request for Astral/Codex to do the work takes priority over Savi."
SAVI_RULE = "Explicit Savi briefs and other linked Spawn build requests prepare a Savi handoff."


def direct_execution(request):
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
        "Direct work starts with inspection when scope is uncertain. Independently verifiable literal edits can run directly.",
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
        "Shared dependencies widen checks and trigger supervisor review. Automatic stages are bounded to three per submission.",
        "Explicit CLI model overrides win. Retry normally reuses its previous selection. Preferences apply to the next task/retry; running tasks keep their snapshot.",
        "No automatic Claude worker fallback or independent-review queue is enabled. A configured Claude supervisor handles inspection/review only.",
    ])
    return "\n\n".join(rows)
