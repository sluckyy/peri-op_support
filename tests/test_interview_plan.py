"""Interview order (topic by topic, optional last, follow-ups after their
parent) and the prediction of what comes next, used to write the next
question's wording while the patient is still answering."""
from periop_core import interview_plan, skip_map
from periop_core.dataset import default_concept_labels, default_requirements
from periop_core.enums import RequirementClass
from periop_core.skip_map import SkipRule

ALL = list(default_requirements())


def test_questions_go_topic_by_topic_with_optional_ones_last():
    order = interview_plan.ordered_candidates(ALL, exclude=set())
    labels = default_concept_labels()
    requirements = default_requirements()
    required = [c for c in order if requirements[c].requiredness is not RequirementClass.O]
    optional = order[len(required):]
    assert all(requirements[c].requiredness is RequirementClass.O for c in optional)
    # Each topic is one unbroken run -- no hopping back to a finished topic.
    domains = [labels[c]["domain"] for c in required]
    runs = [d for i, d in enumerate(domains) if i == 0 or domains[i - 1] != d]
    assert len(runs) == len(set(runs)) == len(interview_plan.TOPIC_NAMES)
    assert order[0] == "CTX-001"


def test_excluded_and_unaskable_concepts_are_left_out():
    order = interview_plan.ordered_candidates(["CARD-002", "CARD-001", "OSA-009"], exclude={"OSA-009"})
    assert order == ["CARD-001", "CARD-002"]


def test_every_topic_has_a_spoken_name():
    domains = {label["domain"] for label in default_concept_labels().values()}
    assert domains == set(interview_plan.TOPIC_NAMES)


def test_prediction_covers_both_a_yes_and_a_no(monkeypatch):
    rule = SkipRule("SK-T", ("NEURO-004",), ("NEURO-005",), "test", "APPROVED", "tester")
    monkeypatch.setattr(skip_map, "approved_skip_rules", lambda: (rule,))
    remaining = ["NEURO-005", "NEURO-006"]
    # "Yes" -> its follow-up next; "no" -> the follow-up no longer applies.
    assert interview_plan.predicted_next(remaining, set(), set(), ["NEURO-004"]) == [["NEURO-005"], ["NEURO-006"]]
    # Without a skip rule both answers lead to the same question.
    assert interview_plan.predicted_next(["CARD-002"], set(), set(), ["CARD-001"]) == [["CARD-002"]]


def test_standalone_yes_no_questions_from_one_topic_become_a_checklist():
    order = interview_plan.ordered_candidates(ALL, exclude=set())
    start = order.index("CARD-001")
    step = interview_plan.next_step(order[start:], set(order[:start]))
    assert len(step) == interview_plan.MAX_GROUP
    labels = default_concept_labels()
    assert {labels[c]["domain"] for c in step} == {"Cardiovascular"}
    assert all(labels[c]["response_type"] == "boolean" for c in step)


def test_questions_that_point_back_are_never_in_a_checklist():
    # "Were you admitted to hospital because of the reaction?"
    assert not interview_plan.groupable("ALL-007")
    assert interview_plan.groupable("RESP-001")  # "Do you have asthma?"
    assert not interview_plan.groupable("CTX-003")  # free text
    # Abilities: in a list, "no" could mean "no problems" or "I can't".
    assert not interview_plan.groupable("FUNC-005")  # "Can you climb two flights of stairs...?"


def test_an_item_left_unclear_is_asked_on_its_own():
    order = interview_plan.ordered_candidates(ALL, exclude=set())
    start = order.index("CARD-001")
    step = interview_plan.next_step(order[start:], set(order[:start]), no_regroup={"CARD-001"})
    assert step == ["CARD-001"]


def test_a_follow_up_never_shares_a_checklist_with_its_parent(monkeypatch):
    rule = SkipRule("SK-T", ("RESP-001",), ("RESP-002",), "test", "APPROVED", "tester")
    monkeypatch.setattr(skip_map, "approved_skip_rules", lambda: (rule,))
    step = interview_plan.next_step(["RESP-001", "RESP-002", "RESP-003"], set())
    assert "RESP-002" not in step and step[:2] == ["RESP-001", "RESP-003"]


def test_a_healthy_patient_answers_far_fewer_turns():
    """A patient who says "no" to everything: with checklists the interview
    is well under half the questions it would be one at a time."""
    rules = skip_map.approved_skip_rules()
    remaining = interview_plan.ordered_candidates(ALL, exclude={"OSA-009"})
    total, negated, turns = len(remaining), set(), 0
    while True:
        remaining = [c for c in remaining if c not in skip_map.skipped_children(rules, negated)]
        step = interview_plan.next_step(remaining, negated)
        if not step:
            break
        turns += 1
        negated |= set(step)
        remaining = [c for c in remaining if c not in step]
    assert turns < total * 0.4
