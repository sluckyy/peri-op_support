"""The order the interviewer walks the Clinical Dataset in, and what it
will ask next -- so it goes topic by topic like a clinician would, and so
the next question's wording can be written while the patient is still
answering the current one.

Order: the dataset's own row order (it is grouped by topic -- heart, then
exercise, then breathing...), with optional (O) questions saved for the
end. A follow-up still waits for its parent screening question
(skip_map.choose_next_target), and a question already answered -- by the
patient, from the booking, or filled in by the "same question" map -- is
never asked.
"""
from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache

from periop_core import equivalence, skip_map
from periop_core.dataset import default_concept_labels, default_requirements
from periop_core.enums import AssertionState, RequirementClass

# How each dataset domain is named out loud when the interview moves on
# to it ("Now a few questions about your sleep.").
TOPIC_NAMES = {
    "Patient, procedure and communication": "you and your operation",
    "Current health and recent change": "how you've been lately",
    "Cardiovascular": "your heart and circulation",
    "Functional capacity and exercise tolerance": "how active you are",
    "Respiratory": "your breathing",
    "Sleep and obstructive sleep apnoea": "your sleep",
    "Neurological and neuromuscular": "your brain, nerves and muscles",
    "Renal and urological": "your kidneys and bladder",
    "Endocrine and metabolic": "diabetes, thyroid and hormones",
    "Gastrointestinal, hepatic and aspiration risk": "your stomach, bowel and liver",
    "Haematology, bleeding, thrombosis and transfusion": "bleeding and blood clots",
    "Previous surgery and anaesthesia": "operations and anaesthetics you've had before",
    "Family anaesthetic history": "your family's experience with anaesthetics",
    "Airway, dental and anatomical history": "your mouth, teeth, jaw and neck",
    "Medications and therapies": "your medicines",
    "Allergy and perioperative hypersensitivity": "allergies",
    "Frailty, cognition, nutrition and functional independence": "memory, eating and getting around",
    "Pain, psychological health and substance use": "pain, mood, alcohol and smoking",
    "Social circumstances, recovery and discharge": "home life and getting home after surgery",
    "Patient priorities, goals, advance care planning and reproductive considerations":
        "what matters to you, and a few personal questions",
}


def topic_name(domain: str) -> str:
    return TOPIC_NAMES.get(domain, domain.lower())


@lru_cache(maxsize=1)
def _order_keys() -> dict[str, tuple[bool, int]]:
    requirements = default_requirements()
    return {
        concept: (requirements[concept].requiredness is RequirementClass.O if concept in requirements else True, row)
        for row, concept in enumerate(default_concept_labels())
    }


def ordered_candidates(open_concepts: Iterable[str], *, exclude: set[str]) -> list[str]:
    """Open concepts with a patient question, in interview order."""
    labels = default_concept_labels()
    keys = _order_keys()
    picked = {c for c in open_concepts if c not in exclude and labels.get(c, {}).get("patient_question")}
    return sorted(picked, key=lambda c: keys.get(c, (True, 10**6)))


def next_target(candidates: list[str], answered: set[str]) -> str | None:
    return skip_map.choose_next_target(candidates, answered, skip_map.approved_skip_rules())


def predicted_next(
    remaining: list[str], answered: set[str], negated: set[str], current: str
) -> list[str]:
    """What will be asked after `current`, for a "yes"-type and a "no"-type
    answer (they differ when "no" makes follow-ups not applicable, or the
    same-question map fills something in). `remaining` excludes `current`."""
    out: list[str] = []
    for state in (AssertionState.AFFIRMED, AssertionState.NEGATED):
        filled = {d.target for d in equivalence.derivations_for(
            equivalence.approved_equivalence_rules(), current, state)}
        removed = filled | {current}
        if state is AssertionState.NEGATED:
            removed |= set(skip_map.skipped_children(skip_map.approved_skip_rules(), negated | {current}))
        target = next_target([c for c in remaining if c not in removed], answered | removed)
        if target is not None and target not in out:
            out.append(target)
    return out
