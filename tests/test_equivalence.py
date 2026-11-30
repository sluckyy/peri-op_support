"""The clinician-reviewed "same question" map
(docs/clinical/question_equivalence_map.csv): one answer fills in the
duplicate question elsewhere in the dataset, with provenance, so the
patient is never asked the same thing twice."""
import uuid

import pytest
from fastapi.testclient import TestClient

from periop_core import db, equivalence
from periop_core.dataset import default_requirements
from periop_core.enums import AssertionState, Certainty, Speaker
from periop_core.equivalence import EquivalenceRule, derivations, derived_assertion, load_equivalence_rules
from periop_core.models import Assertion, ConceptReference, SourceReference

A, N, U = AssertionState.AFFIRMED, AssertionState.NEGATED, AssertionState.UNKNOWN


def _rule(rule_id="EQ-T", a="CARD-001", b="OSA-007", direction="both", transform="SAME",
          states=(A, N, U), status="APPROVED", approved_by="tester"):
    return EquivalenceRule(rule_id, a, b, direction, transform, frozenset(states), "test", status, approved_by)


def _answer(code, state, value="yes", provenance=None):
    return Assertion(
        session_id=uuid.uuid4(), subject_ref="pt", concept=ConceptReference(original_text="my words", code=code),
        value=value, assertion_state=state, source=SourceReference(source_type="PATIENT", speaker=Speaker.PATIENT),
        certainty=Certainty.EXPLICIT, provenance=provenance or {"entered_via": "test"},
    )


def test_shipped_map_loads_and_nothing_is_live_until_signed_off():
    rules = load_equivalence_rules()
    assert len(rules) == 12
    # Shipped PROPOSED: no rule changes what the interviewer asks until a
    # clinician approves it.
    assert all(r.status == "PROPOSED" and not r.approved for r in rules)


@pytest.mark.parametrize("bad, message", [
    (_rule(a="CARD-001", b="CARD-001"), "itself"),
    (_rule(b="NOPE-999"), "unknown concept"),
    (_rule(approved_by=""), "name who approved"),
    (_rule(direction="sideways"), "direction"),
    (_rule(transform="MAYBE"), "transform"),
    (_rule(states=()), "at least one answer state"),
    (_rule(a="CTX-001", b="CTX-003", transform="INVERT"), "yes/no"),
])
def test_validator_rejects_bad_rules(bad, message):
    with pytest.raises(ValueError, match=message):
        equivalence.validate_rules([bad], default_requirements())


def test_validator_rejects_two_rules_filling_the_same_answer():
    with pytest.raises(ValueError, match="already covered"):
        equivalence.validate_rules([_rule("EQ-1"), _rule("EQ-2", a="OSA-007", b="CARD-001")],
                                   default_requirements())


def test_same_rule_fills_both_ways_with_provenance():
    rule = _rule()
    source = _answer("CARD-001", A, value="yes, on tablets")
    [d] = derivations([rule], source)
    filled = derived_assertion(source, d)
    assert (filled.concept.code, filled.assertion_state, filled.value) == ("OSA-007", A, "yes, on tablets")
    assert filled.concept.original_text == "my words"
    assert filled.provenance["derived_from_assertion_id"] == str(source.assertion_id)
    assert filled.provenance["rule_id"] == "EQ-T"
    assert [d.target for d in derivations([rule], _answer("OSA-007", N))] == ["CARD-001"]


def test_one_way_rule_only_carries_its_listed_states():
    # "No reaction to any anaesthetic" implies "no severe reaction", not
    # the other way round.
    rule = _rule(a="ALL-011", b="ANAES-014", direction="a_to_b", states=(N,))
    assert [d.target for d in derivations([rule], _answer("ALL-011", N))] == ["ANAES-014"]
    assert derivations([rule], _answer("ALL-011", A)) == []
    assert derivations([rule], _answer("ANAES-014", N)) == []


def test_invert_flips_yes_and_no_but_not_unsure():
    rule = _rule(a="FUNC-001", b="RES-003", transform="INVERT")
    assert derivations([rule], _answer("FUNC-001", A))[0].state is N
    assert derivations([rule], _answer("FUNC-001", N))[0].state is A
    assert derivations([rule], _answer("FUNC-001", U))[0].state is U


def test_derived_answers_never_chain():
    rule = _rule()
    derived = _answer("OSA-007", A, provenance={"derived_from_assertion_id": str(uuid.uuid4())})
    assert derivations([rule], derived) == []


@pytest.fixture()
def client(db_conninfo, monkeypatch):
    monkeypatch.setenv("PERIOP_DATABASE_URL", db_conninfo)
    import periop_api.deps as deps_module

    deps_module._DEMO_MANIFEST_ID = None
    from periop_api.app import app

    with TestClient(app) as c:
        yield c


def _session(client):
    sid = client.post("/api/sessions", json={"subject_ref": "pt-eq", "age_years": 70,
                                              "age_source": "booking_feed"}).json()["session_id"]
    client.post(f"/api/sessions/{sid}/notice")
    client.post(f"/api/sessions/{sid}/activate")
    return sid


def test_an_approved_rule_fills_the_duplicate_and_audits_it(client, db_conninfo, monkeypatch):
    import psycopg

    monkeypatch.setattr(equivalence, "approved_equivalence_rules", lambda: (_rule(),))
    sid = _session(client)
    resp = client.post(f"/api/sessions/{sid}/assertions", json={
        "concept_code": "CARD-001", "value": "yes, on tablets", "assertion_state": "AFFIRMED",
        "source_type": "PATIENT"})
    assert resp.status_code == 200, resp.text

    with psycopg.connect(db_conninfo) as conn:
        by_code = {a.concept.code: a for a in db.list_assertions(conn, uuid.UUID(sid))}
    assert by_code["OSA-007"].assertion_state is A
    assert by_code["OSA-007"].provenance["derived_from_assertion_id"] == str(by_code["CARD-001"].assertion_id)

    username = f"staff-{uuid.uuid4().hex[:12]}"
    client.post("/api/auth/register", json={"username": username, "password": "a-fine-password"})
    token = client.post("/api/auth/login", json={"username": username, "password": "a-fine-password"}).json()["token"]
    events = client.get(f"/api/sessions/{sid}/audit", headers={"Authorization": f"Bearer {token}"}).json()
    added = [e["payload"] for e in events if e["event_type"] == "ASSERTION_ADDED"]
    assert [p["concept_code"] for p in added] == ["OSA-009", "CARD-001", "OSA-007"]
    assert "EQ-T" in added[-1]["entered_via"]

    # Answering the other one later doesn't overwrite or re-derive.
    client.post(f"/api/sessions/{sid}/assertions", json={
        "concept_code": "OSA-007", "assertion_state": "NEGATED", "source_type": "PATIENT"})
    with psycopg.connect(db_conninfo) as conn:
        codes = [a.concept.code for a in db.list_assertions(conn, uuid.UUID(sid))]
    assert codes.count("CARD-001") == 1


def test_age_from_the_booking_is_recorded_once_at_intake(client, db_conninfo):
    import psycopg

    sid = _session(client)
    with psycopg.connect(db_conninfo) as conn:
        [age] = db.list_assertions(conn, uuid.UUID(sid))
    assert (age.concept.code, age.value, age.source.source_type) == ("OSA-009", 70, "EMR")
    assert age.source.speaker is Speaker.SYSTEM
