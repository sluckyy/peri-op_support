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

Checklists: yes/no questions in the same topic are asked together, up to
MAX_GROUP at a time ("Do you have any of these: ..."), which roughly
halves the interview. Each item is still answered and recorded on its
own; one the patient doesn't clearly answer is asked again on its own
later. Only questions that make sense standalone are grouped -- not
"Were you admitted to hospital because of *the reaction*?" -- and a
follow-up still waits for its parent's answer, so it never shares a
checklist with it.
"""
from __future__ import annotations

import re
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


MAX_GROUP = 4
# Wording that points back at something said earlier can't stand alone in
# a list.
_BACK_REFERENCE = re.compile(r"\b(it|its|the reaction|the dose|the medicine|they|them)\b", re.I)


# "Can you climb two flights of stairs?" asks about an ability: in a "do
# you have any of these" list a plain "no" could mean "no problems" or "I
# can't", so ability questions are always asked one at a time.
_ABILITY = re.compile(r"^(can|could|are you able|would you be able)\b", re.I)


@lru_cache(maxsize=None)
def groupable(concept: str) -> bool:
    label = default_concept_labels().get(concept, {})
    question = label.get("patient_question", "")
    return (label.get("response_type") == "boolean" and not _BACK_REFERENCE.search(question)
            and not _ABILITY.match(question))


def _waits_on(concept: str) -> set[str]:
    return {p for rule in skip_map.approved_skip_rules() if concept in rule.children for p in rule.parents}


def next_step(candidates: list[str], answered: set[str], *, no_regroup: set[str] = frozenset()) -> list[str]:
    """The next thing to ask: one question, or a checklist of up to
    MAX_GROUP standalone yes/no questions from the same topic, in
    interview order. `no_regroup`: concepts already offered in a
    checklist without a clear answer -- they're asked on their own."""
    first = next_target(candidates, answered)
    if first is None:
        return []
    step = [first]
    if first in no_regroup or not groupable(first):
        return step
    domain = default_concept_labels()[first]["domain"]
    for concept in candidates:
        if len(step) == MAX_GROUP:
            break
        if (concept not in step and concept not in no_regroup and groupable(concept)
                and default_concept_labels()[concept]["domain"] == domain
                and not (_waits_on(concept) - answered)):
            step.append(concept)
    return step


def predicted_next(
    remaining: list[str], answered: set[str], negated: set[str], current: list[str],
    *, no_regroup: set[str] = frozenset(),
) -> list[list[str]]:
    """What will be asked after the `current` step, for an all-"yes" and an
    all-"no" answer (they differ when "no" makes follow-ups not
    applicable, or the same-question map fills something in). Mixed
    answers to a checklist aren't predicted -- that wording is written
    when the answer arrives. `remaining` excludes `current`."""
    out: list[list[str]] = []
    rules = equivalence.approved_equivalence_rules()
    for state in (AssertionState.AFFIRMED, AssertionState.NEGATED):
        removed = set(current)
        for concept in current:
            removed |= {d.target for d in equivalence.derivations_for(rules, concept, state)}
        if state is AssertionState.NEGATED:
            removed |= set(skip_map.skipped_children(skip_map.approved_skip_rules(), negated | set(current)))
        step = next_step([c for c in remaining if c not in removed], answered | removed, no_regroup=no_regroup)
        if step and step not in out:
            out.append(step)
    return out


def estimate_turns(remaining: list[str], answered: set[str], *, no_regroup: set[str] = frozenset()) -> int:
    """How many more turns (questions or checklists) if everything left is
    answered "no" -- the shortest route through the skip map."""
    remaining, done, turns = list(remaining), set(answered), 0
    rules = skip_map.approved_skip_rules()
    while True:
        skipped = skip_map.skipped_children(rules, done)
        remaining = [c for c in remaining if c not in skipped]
        step = next_step(remaining, done, no_regroup=no_regroup)
        if not step:
            return turns
        turns += 1
        done |= set(step)
        remaining = [c for c in remaining if c not in step]


SECONDS_PER_TURN = 15  # speaking, answering and the gap between: measured in browser runs


def progress(step: list[str], remaining: list[str], answered: set[str], turns_done: int,
             *, no_regroup: set[str] = frozenset()) -> dict:
    """Progress for the step being asked (`remaining` excludes it)."""
    labels = default_concept_labels()
    domains = list(TOPIC_NAMES)
    first = step[0]
    optional = default_requirements()[first].requiredness is RequirementClass.O
    domain = labels[first]["domain"]
    left = 1 + estimate_turns(remaining, answered | set(step), no_regroup=no_regroup)
    return {
        "topic": "a few last, optional questions" if optional else topic_name(domain),
        "topic_number": len(domains) if optional else domains.index(domain) + 1,
        "topic_count": len(domains),
        "questions_left": left,
        "minutes_left": max(1, round(left * SECONDS_PER_TURN / 60)),
        "percent": round(100 * turns_done / (turns_done + left)),
    }
