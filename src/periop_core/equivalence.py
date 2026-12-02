"""Clinician-reviewed "same question" map
(docs/clinical/question_equivalence_map.csv): the Clinical Dataset asks a
dozen things twice under different topics (blood pressure, blood
thinners, insulin...), and some of its rows say "do not re-ask". When one
concept of a pair is answered, the other is filled from that answer as a
*derived* assertion -- same patient words and source, provenance naming
the rule and the original assertion -- so the patient is never asked the
same thing twice.

Rules are directional or both-ways, carry only the listed answer states
(e.g. "no reaction at all" implies "no severe reaction", but not the
reverse), and SAME or INVERT the answer (for questions worded in
opposite directions). Only APPROVED rules with a named approver take
effect. Derivations never chain (a derived assertion derives nothing),
and never overwrite a concept that already has an answer.
"""
from __future__ import annotations

import csv
import pathlib
from dataclasses import dataclass
from functools import lru_cache

from periop_core.dataset import REPO_ROOT, default_concept_labels, default_requirements
from periop_core.enums import AssertionState
from periop_core.models import Assertion, Requirement

DEFAULT_EQUIVALENCE_MAP_CSV = REPO_ROOT / "docs" / "clinical" / "question_equivalence_map.csv"
_STATUSES = {"PROPOSED", "APPROVED", "REJECTED"}
_INVERT = {AssertionState.AFFIRMED: AssertionState.NEGATED, AssertionState.NEGATED: AssertionState.AFFIRMED}


@dataclass(frozen=True)
class EquivalenceRule:
    rule_id: str
    concept_a: str
    concept_b: str
    direction: str  # both | a_to_b
    transform: str  # SAME | INVERT
    carry_states: frozenset[AssertionState]
    rationale: str
    status: str
    approved_by: str = ""

    @property
    def approved(self) -> bool:
        return self.status == "APPROVED"


@dataclass(frozen=True)
class Derivation:
    rule: EquivalenceRule
    target: str
    state: AssertionState


def validate_rules(rules: list[EquivalenceRule], requirements: dict[str, Requirement]) -> None:
    labels = default_concept_labels()
    seen: set[str] = set()
    fills: dict[tuple[str, str, AssertionState], str] = {}
    for rule in rules:
        if rule.rule_id in seen:
            raise ValueError(f"{rule.rule_id}: duplicate rule_id")
        seen.add(rule.rule_id)
        if rule.status not in _STATUSES:
            raise ValueError(f"{rule.rule_id}: unknown status {rule.status!r}")
        if rule.approved and not rule.approved_by:
            raise ValueError(f"{rule.rule_id}: APPROVED rules must name who approved them")
        if rule.direction not in ("both", "a_to_b"):
            raise ValueError(f"{rule.rule_id}: direction must be 'both' or 'a_to_b'")
        if rule.transform not in ("SAME", "INVERT"):
            raise ValueError(f"{rule.rule_id}: transform must be SAME or INVERT")
        if rule.concept_a == rule.concept_b:
            raise ValueError(f"{rule.rule_id}: a concept can't be equivalent to itself")
        for concept in (rule.concept_a, rule.concept_b):
            if concept not in requirements:
                raise ValueError(f"{rule.rule_id}: unknown concept {concept!r}")
            if rule.transform == "INVERT" and labels[concept]["response_type"] != "boolean":
                raise ValueError(f"{rule.rule_id}: INVERT only makes sense for yes/no questions ({concept})")
        if not rule.carry_states:
            raise ValueError(f"{rule.rule_id}: needs at least one answer state to carry")
        pairs = [(rule.concept_a, rule.concept_b)]
        if rule.direction == "both":
            pairs.append((rule.concept_b, rule.concept_a))
        for source, target in pairs:
            for state in rule.carry_states:
                key = (source, target, state)
                if key in fills:
                    raise ValueError(f"{rule.rule_id}: {source}->{target} {state.value} already covered by {fills[key]}")
                fills[key] = rule.rule_id


def load_equivalence_rules(
    csv_path: pathlib.Path = DEFAULT_EQUIVALENCE_MAP_CSV,
    requirements: dict[str, Requirement] | None = None,
) -> list[EquivalenceRule]:
    rules = []
    with csv_path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if not row["rule_id"].strip():
                continue
            try:
                states = frozenset(AssertionState(s) for s in row["carry_states"].split())
            except ValueError as exc:
                raise ValueError(f"{row['rule_id']}: {exc}") from None
            rules.append(EquivalenceRule(
                rule_id=row["rule_id"].strip(),
                concept_a=row["concept_a"].strip(),
                concept_b=row["concept_b"].strip(),
                direction=row["direction"].strip(),
                transform=row["transform"].strip().upper(),
                carry_states=states,
                rationale=row["rationale"].strip(),
                status=row["status"].strip().upper(),
                approved_by=row.get("approved_by", "").strip(),
            ))
    validate_rules(rules, requirements if requirements is not None else default_requirements())
    return rules


@lru_cache(maxsize=1)
def approved_equivalence_rules() -> tuple[EquivalenceRule, ...]:
    return tuple(r for r in load_equivalence_rules() if r.approved)


def is_derived(assertion: Assertion) -> bool:
    return bool((assertion.provenance or {}).get("derived_from_assertion_id"))


def derivations(rules, assertion: Assertion) -> list[Derivation]:
    """What the given (non-derived) answer fills in elsewhere."""
    code = assertion.concept.code
    if not code or is_derived(assertion):
        return []
    return derivations_for(rules, code, assertion.assertion_state)


def derivations_for(rules, code: str, answer_state: AssertionState) -> list[Derivation]:
    out = []
    for rule in rules:
        if rule.concept_a == code:
            target = rule.concept_b
        elif rule.concept_b == code and rule.direction == "both":
            target = rule.concept_a
        else:
            continue
        if answer_state not in rule.carry_states:
            continue
        state = answer_state
        if rule.transform == "INVERT":
            state = _INVERT.get(state, state)
        out.append(Derivation(rule, target, state))
    return out


def derived_assertion(source: Assertion, d: Derivation) -> Assertion:
    """The filled-in answer: the patient's same words and source, with
    provenance pointing back at what it was derived from."""
    return Assertion(
        session_id=source.session_id,
        subject_ref=source.subject_ref,
        concept=source.concept.model_copy(update={"code": d.target}),
        value=source.value,
        assertion_state=d.state,
        source=source.source,
        certainty=source.certainty,
        provenance={
            "entered_via": f"derived from {source.concept.code} ({d.rule.rule_id})",
            "derived_from_assertion_id": str(source.assertion_id),
            "rule_id": d.rule.rule_id,
            "transform": d.rule.transform,
        },
    )
