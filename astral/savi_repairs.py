"""Local, bounded revisions of a delivery. Original assignments and baseline stay intact."""

from hashlib import sha256


def record_repair(handoff, delivery):
    if not handoff.return_id or not delivery.missing or not delivery.files:
        return
    if len(handoff.repairs) >= 3:
        handoff.message += " Repair limit reached. Use Revise handoff to review the remaining scope."
        return
    if any(r["fingerprint"] == delivery.fingerprint for r in handoff.repairs):
        return
    handoff.message += " Copy the repair in Spawn & Savi and report Finished."
    revision = delivery.ref.revision
    missing = delivery.missing
    numbers = [i for i, p in enumerate(handoff.prompts, 1)
               if any(v in missing.split(", ") for k in ("object_names", "interfaces", "provides")
                      for v in p.get(k, []))]
    key = sha256(f"{handoff.return_id}:{revision}:{missing}".encode()).hexdigest()[:16]
    handoff.repairs.append(dict(
        id=handoff.return_id + "-r" + key, revision=revision, fingerprint=delivery.fingerprint,
        files=list(delivery.files), prompts=numbers,
        text=(f"At dev {revision[:12]}, preserve existing work. Complete only the missing parts "
              f"of the original handoff {handoff.return_id}: {missing}. "
              "Recheck the original acceptance criteria. Do not repeat completed changes.")))


def pending_repair(handoff):
    if handoff and handoff.repairs and handoff.repairs[-1]["revision"] == handoff.candidate:
        return handoff.repairs[-1]
