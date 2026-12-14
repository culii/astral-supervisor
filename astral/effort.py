"""Choose a supported reasoning effort without making an inference call."""

from .codex_catalog import supported_efforts
from .quota import allowance_state


LEVELS = ("minimal", "low", "medium", "high", "xhigh")
LABELS = {"minimal": "Minimal", "low": "Light", "medium": "Medium",
          "high": "High", "xhigh": "Extra high"}


def allowance_remaining(quota):
    known = [remaining for remaining in allowance_state(quota)[:2] if remaining is not None]
    return min(known, default=None)


def codex_effort(model, requested, quota, *, conserve=True):
    """Clamp effort to the allowance and to settings the model advertises."""
    return select_effort(supported_efforts(model), requested, allowance_state(quota)[:2], conserve=conserve)


def select_effort(supported, requested, windows, *, conserve=True):
    """The existing effort policy, also usable with frozen discovery and quota."""
    remaining = min((window for window in windows if window is not None), default=None)
    target = LEVELS.index(requested)
    if conserve and (None in windows or remaining <= 40):
        target = min(target, LEVELS.index("medium"))
    if conserve and remaining is not None and remaining <= 15:
        target = min(target, LEVELS.index("low"))
    for level in reversed(LEVELS[:target + 1]):
        if level in supported:
            return level
    # Some models only offer effort above the target. Use their lowest
    # advertised setting in that case.
    return next((level for level in LEVELS if level in supported), None)


def effort_reason(effort, *, preference="auto"):
    mode = "automatic" if preference == "auto" else f"fixed preference {LABELS[preference]}"
    return (f" Reasoning effort: {LABELS[effort]} ({mode})." if effort
            else f" Reasoning effort delegated to Codex ({mode}; supported levels unreported).")


def configured_effort(model, desired, quota, behavior):
    requested = desired if behavior.effort == "auto" else behavior.effort
    return codex_effort(model, requested, quota, conserve=behavior.conserve_usage)
