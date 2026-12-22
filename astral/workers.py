"""Worker capabilities and inspection decisions. No model selection or provider calls."""

from dataclasses import asdict, dataclass
import json

from .spawn import CREDENTIAL


@dataclass(frozen=True)
class Worker:
    name: str
    capabilities: frozenset[str]
    available: bool = True


ASTRAL = Worker("Astral", frozenset({"investigation", "engineering", "integration", "verification", "polish", "bounded"}))
SAVI = Worker("Savi", frozenset({"construction", "visual", "prototype", "polish", "verification"}))


@dataclass(frozen=True)
class Resources:
    astral: Worker = ASTRAL
    savi: Worker = SAVI
    allowance: int | None = None
    lock_ins: int | None = None
    prefer_savi: bool = True
    conserve_usage: bool = True

    def describe(self):
        facts = []
        for worker in (self.astral, self.savi):
            if not worker.available:
                facts.append(f"{worker.name} unavailable")
        if self.allowance is not None:
            facts.append(f"Model allowance remaining {self.allowance}%")
        if self.lock_ins is not None:
            facts.append(f"Reported Savi Lock-ins {self.lock_ins}" +
                         (" (ordinary prompts available)" if not self.lock_ins else ""))
        return facts


@dataclass(frozen=True)
class WorkRoute:
    mode: str
    reason: str
    direct_scope: str = ""
    savi_scope: str = ""
    policy: str = "auto"
    order: str = ""
    evidence: tuple[str, ...] = ()
    action: str = ""
    # Explicit assignments after the first pair, alternating in creator order.
    following: tuple[str, ...] = ()

    @property
    def label(self):
        return self.mode.replace("_", "-").title()

    def saved(self):
        return json.dumps(asdict(self))

    @classmethod
    def from_plan(cls, plan):
        return cls(plan.route, plan.routing_reason, plan.direct_scope, plan.savi_scope,
                   plan.routing_policy, plan.routing_order, tuple(plan.routing_evidence), plan.routing_action,
                   tuple(plan.following))


@dataclass(frozen=True)
class Need:
    capability: str
    scope: str
    evidence: str


def assign(request, needs, resources, *, inspect=False):
    """An independent deliverable justifies coordination. Routine checks stay with its owner."""
    # A shared capability travels with the specialist, avoiding a second owner.
    a, b = resources.astral.capabilities, resources.savi.capabilities
    direct = [n for n in needs if n.capability in a - b]
    build = [n for n in needs if n.capability in b - a]
    shared = [n for n in needs if n.capability in a & b]
    if build or (not direct and resources.savi.available and (resources.prefer_savi or not resources.astral.available)):
        build.extend(shared)
    else:
        direct.extend(shared)
    evidence = tuple(dict.fromkeys(n.evidence for n in needs))[:6]
    if needs and all(n.capability in ("investigation", "verification") for n in needs):
        return WorkRoute("read_only", "Inspect the existing result without changes.", request, evidence=evidence)
    if build and not resources.savi.available:
        return WorkRoute("direct", "Savi unavailable. Inspect feasibility before editing.", request,
                         evidence=evidence, policy="inspect")
    if direct and not resources.astral.available:
        return WorkRoute("direct", "Required engineering is unavailable. Check access before acting.", request,
                         evidence=evidence, policy="blocked")
    if build and direct:
        return WorkRoute("mixed", f"{direct[0].evidence}. {build[0].evidence}. Inspect dependencies before splitting.",
                         "\n".join(n.scope for n in direct), "\n".join(n.scope for n in build),
                         evidence=evidence, policy="inspect")
    if build:
        if inspect and resources.astral.available:
            return WorkRoute("savi", "Check existing mechanics before committing to construction.",
                             savi_scope=request, policy="inspect", evidence=evidence)
        return WorkRoute("savi", build[0].evidence + ". One construction handoff covers the objective.",
                         savi_scope=request, evidence=evidence)
    if direct:
        return WorkRoute("direct", direct[0].evidence + ". Check the existing implementation.", request,
                         evidence=evidence)
    return WorkRoute("direct", "Inspect the project to identify the required capabilities.", request,
                     policy="uncertain")


def inspection_policy(route, resources):
    workers = {w.name: sorted(w.capabilities) for w in (resources.astral, resources.savi) if w.available}
    return (
        "\nResolve worker selection during this inspection. Available specialties: " + json.dumps(workers) +
        ". Resources: " + json.dumps(resources.describe()) +
        ". Unknown balances are not zero. " +
        ("Conserve low allowance by avoiding optional stages. " if resources.conserve_usage else "") +
        "Zero Lock-ins "
        "still allows ordinary Savi prompts. Use the current checkout, existing mechanics, scoped project "
        "memory and task dependencies. Check existing implementations before assuming construction is needed. "
        "Treat saved plans, quotes and earlier worker mentions as context only. Preserve current behavior. "
        "Choose the simplest complete route. " +
        ("Savi wins comparable shared work. " if resources.prefer_savi
         else "Astral wins comparable shared work. ") +
        "Avoid a split for "
        "routine checks, tweaking a value, or a single cohesive prototype. Only split substantial distinct "
        "deliverables when integration risk or dependencies justify coordination. "
        "Return work_route with reason (short), evidence (1-6 concrete observations), and requirements "
        "(1-6 objects with capability from the specialties above and scope describing a distinct deliverable). "
        "Group routine testing and minor supporting work with the main deliverable. Use bounded for an "
        "existing parameter, polish for minor visual styling, construction for new geometry, integration "
        "for changes to existing systems. "
        "For investigation alone return mode read_only instead of requirements. "
        "For mixed include order (astral_first for verified preparation or savi_first if integration depends "
        "on delivery). Separate deferred integration from preparation. For savi or savi_first, omit edits, "
        "set preparation_ready:true and remaining_work:[] when ready. List post_build_checks separately. "
        "For read_only answer in findings. For direct give a validated plan if implementation is appropriate. "
        "Never expand the creator's permission. Provisional choice: " + route.mode + "."
    )


def inspected_route(current, data, request, resources):
    """Accept a typed decision, including the previous inspector's two-scope format."""
    proposal = data.get("work_route", data.get("work_split"))
    if proposal is None or current.policy in ("explicit", "bounded") or current.mode == "read_only":
        return current
    if not isinstance(proposal, dict):
        raise ValueError("Invalid inspection routing decision.")
    if "requirements" in proposal:
        items = proposal["requirements"]
        valid = resources.astral.capabilities | resources.savi.capabilities
        if not isinstance(items, list) or not 1 <= len(items) <= 6 or any(
                not isinstance(item, dict) or not isinstance(item.get("capability"), str)
                or item["capability"] not in valid or not isinstance(item.get("scope"), str)
                or not item["scope"].strip() or len(item["scope"]) > 4000 for item in items):
            raise ValueError("Invalid capability requirements from inspection.")
        needs = [Need(i["capability"], i["scope"].strip(), i["capability"]) for i in items]
        if len({n.scope.casefold() for n in needs}) != len(needs):
            raise ValueError("Inspection duplicated a deliverable.")
        selected = assign(request, needs, resources)
        if selected.policy in ("inspect", "blocked") and selected.mode == "direct":
            raise ValueError("Required worker unavailable. Review the assignment.")
        if proposal.get("mode", selected.mode) != selected.mode:
            raise ValueError("Inspected worker choice conflicts with its requirements.")
        # Keep precisely the inspected deliverables in the plan, even with one owner.
        scope = "\n".join(n.scope for n in needs)
        proposal = dict(proposal, mode=selected.mode,
                        direct_scope=scope if selected.mode in ("direct", "read_only") else selected.direct_scope,
                        savi_scope=scope if selected.mode == "savi" else selected.savi_scope)
    mode = proposal.get("mode", "mixed" if "work_route" not in data else None)
    if mode not in ("direct", "savi", "mixed", "read_only"):
        raise ValueError("Invalid inspected worker choice.")
    if current.policy == "prerequisite" and mode != "mixed":
        return current
    if mode in ("mixed", "savi") and not resources.savi.available:
        raise ValueError("Inspection requested an unavailable builder.")

    def field(key, default="", limit=8000):
        value = proposal.get(key, default)
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError("Invalid inspected " + key)
        return CREDENTIAL.sub("[redacted]", value.strip())

    reason = field("reason", limit=450)
    direct = field("direct_scope", request if mode in ("direct", "read_only") else "")
    savi = field("savi_scope", request if mode == "savi" else "")
    order = field("order", "astral_first" if mode == "mixed" else "")
    if current.policy == "prerequisite" and order != current.order:
        return current
    facts = proposal.get("evidence", [data["findings"][:400]])
    if (not reason or not isinstance(facts, list) or not 1 <= len(facts) <= 6 or
            any(not isinstance(s, str) or not s.strip() or len(s) > 500 for s in facts) or
            bool(direct) != (mode != "savi") or bool(savi) != (mode in ("mixed", "savi")) or
            (mode == "mixed" and (direct.casefold() == savi.casefold() or order not in ("astral_first", "savi_first"))) or
            (mode != "mixed" and order)):
        raise ValueError("Inspection needs distinct responsible scopes, dependency order and supporting evidence.")
    policy = "prerequisite" if current.policy == "prerequisite" else "inspected"
    return WorkRoute(mode, "Inspection refined routing: " + reason, direct, savi, policy, order,
                     tuple(CREDENTIAL.sub("[redacted]", s) for s in facts) + tuple(resources.describe()))
