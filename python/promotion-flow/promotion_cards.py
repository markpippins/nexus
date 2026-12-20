"""Operator choices shared by the shortlist, deferred cards and execution."""
import json

from promotion_common import NEBULA, get


def open_question_count(candidate_id):
    """None means unknown. Only a verified empty array clears this check."""
    status, data = get(f"{NEBULA}/api/harvest-candidates/{candidate_id}")
    if status != 200 or not isinstance(data, dict) or data.get("id") != candidate_id:
        return None
    questions = data.get("open_questions", data.get("openQuestions"))
    if isinstance(questions, str):
        try:
            questions = json.loads(questions)
        except ValueError:
            return None
    return len(questions) if isinstance(questions, list) else None


def render_card(item):
    """Accept both CPF rows and saved manifests. Names alone confer no mapping."""
    cid = str(item["id"])
    short = cid[:8]
    count = open_question_count(cid)
    mapped = bool(item.get("system_id") or item.get("systemId"))
    mapping = "(unmapped)"
    choices = []
    if mapped:
        mapping = f"{item.get('system_name')} :: {item.get('subsystem_name')}"
        choices.append(f"{short}: Requirement")
    if count == 0:
        choices.append(f"{short}: Sandbox")
    choices.extend([f"{short}: Strike", f'Other for {short} — remap as "System :: Subsystem"'])
    if mapped:
        destination = "requirements"
    elif count == 0:
        destination = "sandbox"
    else:
        destination = "pending"
    questions = "unknown" if count is None else str(count)
    readiness = item.get("compilation_readiness", item.get("readiness", 0))
    title = " ".join((item.get("title") or "").split())[:70]
    header = (
        f"**Card `{short}`** — {title} "
        f"(CPF {readiness:.2f} | mapping: {mapping} | dest: {destination} | open questions: {questions})"
    )
    if not mapped and item.get("proposed_target"):
        header += " — suggested: " + " ".join(item["proposed_target"].split())
    return header + "\n" + "".join(f"- ( ) {choice}\n" for choice in choices)


def render_decision_cards(candidates):
    return "\n".join(render_card(c) for c in candidates if not c.get("promoted") and not c.get("struck"))


LEGEND = (
    "**Legend** — Requirement needs an existing mapping. Sandbox needs zero open questions "
    "and separate dependency and decision clearance. Strike removes an item from this batch. "
    "Other requires an existing System :: Subsystem. Unknown question status blocks Sandbox."
)
