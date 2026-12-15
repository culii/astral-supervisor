"""Small, local decision summaries shared by the preview and call history."""

from dataclasses import asdict
import json

from .completion import WINDOWS


WINDOW_LABELS = {"five_hour": "5-hour", "weekly": "Weekly"}


def decision_record(result, task, policy):
    plan = result.selected
    choice = plan.first if plan else None
    record = {
        "profile": result.profile,
        "complexity": task.operation.complexity,
        "pinned_model": task.operation.model,
        "pinned_effort": task.operation.effort,
        "rationale": result.rationale,
        "confidence": result.confidence,
        "restrictions": list(dict.fromkeys(result.restrictions))[:12],
        "recovery": task.previous_failure or ("Manual retry" if task.manual_retry else None),
        "windows": {},
    }
    if choice:
        record.update(model=choice.model, effort=choice.effort,
                      passes=choice.evidence.passes, failures=choice.evidence.failures,
                      excluded=sum(choice.evidence.excluded.values()))
        for name in WINDOWS:
            quota = getattr(choice.resources, name)
            rules = getattr(policy, name)
            record["windows"][name] = {
                "status": quota.status, "pressure": quota.pressure, "headroom": quota.available_points,
                "reserve": rules.reserve, "pending": rules.committed_points,
                "cost": asdict(quota.operation_points),
            }
        for field in ("input_tokens", "output_tokens"):
            estimate = getattr(choice.resources.usage.overall, field)
            if estimate:
                record[field] = asdict(estimate)
    return record


def pressure_label(pressure):
    if pressure is None:
        return "Unknown"
    if pressure >= .75:
        return "High"
    return "Elevated" if pressure >= .5 else "Low"


def decision_text(record):
    lines = [
        f"{record['profile']} · {record['complexity'].capitalize()} task · {record['confidence']} estimate confidence",
        record["rationale"],
    ]
    if record.get("pinned_model") or record.get("pinned_effort"):
        lines.append(f"Fixed inputs · Model: {record.get('pinned_model') or 'automatic'} · "
                     f"Effort: {record.get('pinned_effort') or 'automatic'}")
    if record.get("model"):
        lines.append(f"Comparable validated evidence · {record['passes']} passed, {record['failures']} failed "
                     f"({record['excluded']} excluded)")
    for name, window in record["windows"].items():
        headroom = window["headroom"]
        cost = window["cost"]
        estimated_cost = (f"estimated cost {cost['low']:g}–{cost['high']:g} points ({cost['samples']} observations)"
                          if cost["typical"] is not None else "per-call cost unconfirmed")
        lines.append(f"{WINDOW_LABELS[name]} · {pressure_label(window['pressure'])} estimated pressure · "
                     + (f"about {headroom:g} points of headroom · " if headroom is not None else
                        f"{window['status'].replace('_', ' ')} allowance · ")
                     + f"{window['reserve']:g} reserve · {window['pending']:g} pending · {estimated_cost}")
    for field, label in (("input_tokens", "Input"), ("output_tokens", "Output")):
        estimate = record.get(field)
        if estimate:
            lines.append(f"{label} planning range · {estimate['low']:,}–{estimate['high']:,} tokens "
                         f"({estimate['confidence']}, {estimate['samples']} reported samples)")
    if record["recovery"]:
        lines.append(f"Recovery · {record['recovery'].replace('_', ' ')}")
    if record["restrictions"]:
        lines.append("Restrictions and eligibility")
        lines.extend(f"• {line}" for line in record["restrictions"])
    return "\n".join(lines)


def call_decision_text(rows):
    sections = []
    for index, row in enumerate(rows, 1):
        lines = [
            f"Call {index} · {row['operation_category'].replace('_', ' ')} · {row['provider']}",
            f"Requested · {row['requested_model'] or 'Provider default'} / {row['requested_effort'] or 'Provider default'}",
            f"Provider reported · {row['actual_model'] or 'Unknown'} / {row['actual_effort'] or 'Unknown'}",
            f"Execution · {row['execution_outcome']} · Validation · {row['validation_outcome'] or 'Unknown'}",
        ]
        if row["failure_class"]:
            lines.append(f"Outcome detail · {row['failure_class'].replace('_', ' ')}")
        if row["requested_effort"] and row["actual_effort"] and row["requested_effort"] != row["actual_effort"]:
            lines.append("Provider reported a different effort from the requested setting.")
        if row["is_recovery"]:
            lines.append("Recovery call")
        if "decision_json" in row.keys() and row["decision_json"]:
            try:
                lines.append(decision_text(json.loads(row["decision_json"])))
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                lines.append("Detailed selection record is unavailable.")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)
