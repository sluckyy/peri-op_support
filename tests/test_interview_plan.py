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
    assert interview_plan.predicted_next(remaining, set(), set(), "NEURO-004") == ["NEURO-005", "NEURO-006"]
    # Without a skip rule both answers lead to the same question.
    assert interview_plan.predicted_next(["CARD-002"], set(), set(), "CARD-001") == ["CARD-002"]
