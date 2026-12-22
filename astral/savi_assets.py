"""Validate and display reference-image assignments for Savi prompts."""

import json
from pathlib import Path

from .spawn import CREDENTIAL


class InvalidAssignment(ValueError):
    def __init__(self, field, position, message):
        super().__init__(message)
        self.field = field
        self.index = position - 1


def validate_assignments(data, prompt_count, input_count, *, faults=None):
    """Normalize unambiguous draft assignments in place and reject ambiguous ones."""
    positions = {str(i): i for i in range(1, prompt_count + 1)}
    for field in ("image_prompts", "references", "input_images"):
        plans = data.get(field) or []
        if not isinstance(plans, list) or len(plans) > (input_count if field == "input_images" else 3):
            raise ValueError(f"{field} must be a bounded list of image assignments.")
        indices = set()
        for position, plan in enumerate(plans, 1):
            if not isinstance(plan, dict):
                raise ValueError(f"Each {field} entry must include prompt_numbers and purpose.")
            numbers = plan.get("prompt_numbers")
            # A single build has only one possible destination for a described image.
            if prompt_count == 1 and isinstance(plan.get("purpose"), str) and plan["purpose"].strip():
                numbers = [1]
            elif type(numbers) is int or isinstance(numbers, str):
                numbers = [numbers]
            if isinstance(numbers, list):
                numbers = [positions.get(n.strip(), n) if isinstance(n, str) else n for n in numbers]
            if (not isinstance(numbers, list) or not numbers or
                    any(type(number) is not int or not 1 <= number <= prompt_count for number in numbers)):
                fault = InvalidAssignment(field, position,
                    f"{field} entry {position} has invalid prompt_numbers {str(numbers)[:100]}. "
                    f"Use a nonempty array of integers from 1 to {prompt_count} for this draft. "
                    "Use positions in prompts, never task phase IDs or previous prompt numbers.")
                if faults is None:
                    raise fault
                faults.append(fault)
            else:
                plan["prompt_numbers"] = numbers
            purpose = plan.get("purpose")
            if not isinstance(purpose, str) or not purpose.strip() or len(purpose) > 600:
                raise ValueError("Every image needs a short purpose explaining its use in the assigned prompt.")
            if field == "image_prompts":
                prompt = plan.get("prompt")
                if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
                    raise ValueError("Every generated image needs a visual prompt.")
            if field == "input_images":
                index = plan.get("image_index")
                if type(index) is not int or not 1 <= index <= input_count:
                    raise ValueError("input_images must identify an available input by its 1-based image_index.")
                if index in indices:
                    raise ValueError("Use one assignment per input image with all applicable prompt numbers.")
                indices.add(index)


def assignment(path, plan):
    return {"path": str(path), "prompt_numbers": sorted(set(plan["prompt_numbers"])),
            "purpose": CREDENTIAL.sub("[redacted]", plan["purpose"].strip())}


def image_bindings(raw, path):
    if raw is None:
        return None
    try:
        bindings = json.loads(raw)
        if not isinstance(bindings, list):
            return None
        return [binding for binding in bindings if isinstance(binding, dict)
                and isinstance(binding.get("path"), str) and Path(binding["path"]) == Path(path)]
    except (ValueError, TypeError):
        return None


def image_prompt_numbers(raw, path):
    matches = image_bindings(raw, path)
    if matches is None:
        return None
    return sorted({number for binding in matches if isinstance(binding.get("prompt_numbers"), list)
                   for number in binding["prompt_numbers"] if type(number) is int and number > 0})


def image_purpose(raw, path):
    matches = image_bindings(raw, path) or []
    return "\n".join(dict.fromkeys(binding["purpose"] for binding in matches if isinstance(binding.get("purpose"), str)))


def image_assignment(raw, path):
    numbers = image_prompt_numbers(raw, path)
    if numbers is None:
        return "Assignment unreported"
    return "Prompt " + ", ".join(map(str, numbers)) if numbers else "Context only"
