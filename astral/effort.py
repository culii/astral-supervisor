"""Choose a supported reasoning effort without making an inference call."""

from .codex_catalog import supported_efforts


LEVELS = ("minimal", "low", "medium", "high", "xhigh")
LABELS = {"minimal": "Minimal", "low": "Light", "medium": "Medium",
          "high": "High", "xhigh": "Extra high"}


def allowance_remaining(quota):
    if quota is None:
        return None
    known = [window.remaining for window in (quota.five_hour, quota.weekly)
             if window.remaining is not None]
    return min(known, default=None)


def codex_effort(model, requested, quota):
    """Clamp effort to the allowance and to settings the model advertises."""
    remaining = allowance_remaining(quota)
    target = LEVELS.index(requested)
    if remaining is None or remaining <= 40:
        target = min(target, LEVELS.index("medium"))
    if remaining is not None and remaining <= 15:
        target = min(target, LEVELS.index("low"))
    supported = supported_efforts(model)
    for level in reversed(LEVELS[:target + 1]):
        if level in supported:
            return level
    # Some models only offer effort above the target. Use their lowest
    # advertised setting in that case.
    return next((level for level in LEVELS if level in supported), None)


def effort_reason(effort):
    return f" Reasoning effort: {LABELS[effort]}." if effort else " Reasoning effort delegated to Codex."
