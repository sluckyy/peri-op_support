"""HTTP tests for the conversational interviewer (POST .../interview/next
and .../interview/answer) against a real Postgres, with the Claude client
replaced by tests/fake_llm.py via FastAPI dependency_overrides -- no
network. The LLM-side logic itself is unit-tested in test_interview_llm.py.
"""
import re
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from periop_core import db
from periop_core.enums import Speaker
from tests.fake_llm import FakeLLM, is_extraction_call

UNCLEAR = "mumble mumble"
GARBAGE = "garbage-output"


def _checklist_questions(content):
    return re.findall(r"^Question \d+: (.*)$", content, re.M)


def _responder(kwargs):
    content = kwargs["messages"][0]["content"]
    if not is_extraction_call(kwargs):
        if "Question to ask: " not in content:  # a checklist
            return {"intro": "Do you have any of these",
                    "items": [q.rstrip("?") for q in _checklist_questions(content)]}
        return {"utterance": "Okay, next one. " + content.rsplit("Question to ask: ", 1)[1]}
    transcript = content.rsplit("Patient's reply (transcript): ", 1)[1]
    if transcript == GARBAGE:
        return "not json"
    if transcript == UNCLEAR:
        answer = {"answered": False, "assertion_state": "UNKNOWN", "value": "",
                  "explicit": False, "needs_clarification": True}
    else:
        answer = {"answered": True, "assertion_state": "AFFIRMED", "value": transcript,
                  "explicit": True, "needs_clarification": False}
    if "\nQuestions:\n" in content:  # a checklist
        count = len(re.findall(r"^\d+\. ", content.split("\nQuestions:\n", 1)[1], re.M))
        return {"items": [{"item": n, **answer} for n in range(1, count + 1)]}
    return answer


@pytest.fixture()
def fake_llm():
    return FakeLLM(responder=_responder)


@pytest.fixture()
def client(db_conninfo, monkeypatch, fake_llm):
    monkeypatch.setenv("PERIOP_DATABASE_URL", db_conninfo)
    import periop_api.deps as deps_module

    deps_module._DEMO_MANIFEST_ID = None
    from periop_api.app import app
    from periop_api.deps import get_llm_client

    app.dependency_overrides[get_llm_client] = lambda: fake_llm
    try:
        with TestClient(app) as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_llm_client, None)


def _patient_answers(conn, session_id):
    """Assertions from the interview -- not the age recorded at intake."""
    return [a for a in db.list_assertions(conn, uuid.UUID(session_id))
            if a.provenance.get("entered_via") != "session intake (eligibility check)"]


def _staff_headers(client):
    username = f"staff-{uuid.uuid4().hex[:12]}"
    client.post("/api/auth/register", json={"username": username, "password": "a-fine-password"})
    token = client.post("/api/auth/login", json={"username": username, "password": "a-fine-password"}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _active_session(client, activate=True):
    resp = client.post("/api/sessions", json={"subject_ref": "pt-voice", "age_years": 60, "age_source": "booking_feed"})
    session_id = resp.json()["session_id"]
    client.post(f"/api/sessions/{session_id}/notice")
    if activate:
        client.post(f"/api/sessions/{session_id}/activate")
    return session_id


def test_interview_asks_top_gap_and_records_patient_words(client, db_conninfo):
    session_id = _active_session(client)
    resp = client.post(f"/api/sessions/{session_id}/interview/next", params={"modality": "VOICE"})
    assert resp.status_code == 200, resp.text
    first = resp.json()["next"]
    assert first["concept_id"] == "CTX-001"
    assert first["question"].endswith("?")

    resp = client.post(
        f"/api/sessions/{session_id}/interview/answer",
        json={"action_id": first["action_id"], "transcript": "Jane Citizen, first of Feb 1970",
              "modality": "VOICE", "stt_confidence": 0.91},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["recorded"] is True
    assert body["next"]["concept_id"] != "CTX-001"
    # Patient-facing response: no clinical state leaks.
    for key in ("gaps", "working_facts", "conflicts", "summary"):
        assert key not in body

    summary = client.get(f"/api/sessions/{session_id}/summary", headers=_staff_headers(client)).json()
    facts = [f for f in summary["working_facts"] if f["concept"]["code"] == "CTX-001"]
    assert len(facts) == 1
    assert facts[0]["concept"]["original_text"] == "Jane Citizen, first of Feb 1970"

    with psycopg.connect(db_conninfo) as conn:
        assertion = _patient_answers(conn, session_id)[0]
        assert assertion.provenance["entered_via"] == "LLM-001 turn extraction"
        assert assertion.source.turn_id is not None
        turns = db.list_turns(conn, uuid.UUID(session_id))
    assert [t.speaker for t in turns] == [Speaker.AGENT, Speaker.PATIENT, Speaker.AGENT]
    assert turns[1].confidence == pytest.approx(0.91)
    assert str(turns[0].action_id) == first["action_id"]


def test_unclear_answer_is_reasked_once_then_left_open_and_never_reasked(client, db_conninfo):
    session_id = _active_session(client)
    first = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]

    resp = client.post(f"/api/sessions/{session_id}/interview/answer",
                       json={"action_id": first["action_id"], "transcript": UNCLEAR}).json()
    assert resp["recorded"] is False
    assert resp["next"]["reask"] is True
    assert resp["next"]["action_id"] == first["action_id"]
    assert resp["next"]["question"].startswith("Sorry, I didn't quite catch that.")

    resp = client.post(f"/api/sessions/{session_id}/interview/answer",
                       json={"action_id": first["action_id"], "transcript": UNCLEAR}).json()
    assert resp["recorded"] is False
    second = resp["next"]
    assert second["concept_id"] != first["concept_id"]
    assert second["reask"] is False

    resp = client.post(f"/api/sessions/{session_id}/interview/answer",
                       json={"action_id": second["action_id"], "transcript": "yes"}).json()
    assert resp["next"]["concept_id"] not in (first["concept_id"], second["concept_id"])

    with psycopg.connect(db_conninfo) as conn:
        answers = _patient_answers(conn, session_id)
        assert [a.concept.code for a in answers] == [second["concept_id"]]


def test_answering_a_stale_question_is_rejected(client):
    session_id = _active_session(client)
    first = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]
    client.post(f"/api/sessions/{session_id}/interview/answer",
                json={"action_id": first["action_id"], "transcript": "Jane Citizen"})
    resp = client.post(f"/api/sessions/{session_id}/interview/answer",
                       json={"action_id": first["action_id"], "transcript": "again"})
    assert resp.status_code == 409


def test_unknown_or_foreign_action_is_404(client):
    session_a = _active_session(client)
    session_b = _active_session(client)
    action_a = client.post(f"/api/sessions/{session_a}/interview/next").json()["next"]["action_id"]
    resp = client.post(f"/api/sessions/{session_b}/interview/answer",
                       json={"action_id": action_a, "transcript": "hello"})
    assert resp.status_code == 404
    resp = client.post(f"/api/sessions/{session_b}/interview/answer",
                       json={"action_id": str(uuid.uuid4()), "transcript": "hello"})
    assert resp.status_code == 404


def test_interview_requires_active_session(client):
    session_id = _active_session(client, activate=False)
    assert client.post(f"/api/sessions/{session_id}/interview/next").status_code == 409


def test_extraction_failure_fails_closed_without_recording(client, db_conninfo):
    session_id = _active_session(client)
    first = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]
    resp = client.post(f"/api/sessions/{session_id}/interview/answer",
                       json={"action_id": first["action_id"], "transcript": GARBAGE})
    assert resp.status_code == 503
    with psycopg.connect(db_conninfo) as conn:
        assert _patient_answers(conn, session_id) == []


def test_no_api_key_fails_closed_at_start(client):
    from periop_api.app import app
    from periop_api.deps import get_llm_client

    app.dependency_overrides[get_llm_client] = lambda: None
    session_id = _active_session(client)
    resp = client.post(f"/api/sessions/{session_id}/interview/next")
    assert resp.status_code == 503
    assert "form" in resp.json()["detail"]


def test_new_sessions_pin_a_manifest_naming_the_interview_models(client, db_conninfo):
    session_id = _active_session(client)
    with psycopg.connect(db_conninfo) as conn:
        session = db.get_session(conn, uuid.UUID(session_id))
        manifest = db.get_release_manifest(conn, session.manifest_id)
    assert "LLM-001" in manifest.extractor_model_id
    assert "LLM-003" in manifest.language_model_id


def _realisation_calls(llm):
    return [c for c in llm.calls if not is_extraction_call(c)]


def test_next_question_is_written_while_the_patient_answers(client, db_conninfo, fake_llm):
    session_id = _active_session(client)
    first = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]

    # The likely next question was selected and worded in the background
    # (TestClient runs background tasks before returning).
    with psycopg.connect(db_conninfo) as conn:
        [prepared] = db.list_selected_actions(conn, uuid.UUID(session_id))
    assert prepared.prepared_for == uuid.UUID(first["action_id"])
    assert prepared.prepared_utterance

    before = len(_realisation_calls(fake_llm))
    resp = client.post(f"/api/sessions/{session_id}/interview/answer",
                       json={"action_id": first["action_id"], "transcript": "Jane Citizen"}).json()
    # Delivered straight from the prepared wording: no new LLM-003 call on
    # the answer path (only the one for the question after it, in the
    # background).
    assert resp["next"]["action_id"] == str(prepared.action_id)
    assert resp["next"]["question"] == prepared.prepared_utterance
    assert len(_realisation_calls(fake_llm)) == before + 1

    with psycopg.connect(db_conninfo) as conn:
        assert db.get_interview_action(conn, prepared.action_id).status.value == "DELIVERED"
        [upcoming] = db.list_selected_actions(conn, uuid.UUID(session_id))
        assert upcoming.prepared_for == prepared.action_id


def test_after_an_unclear_answer_the_next_question_is_worded_afresh(client, db_conninfo, fake_llm):
    session_id = _active_session(client)
    first = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]
    with psycopg.connect(db_conninfo) as conn:
        [prepared] = db.list_selected_actions(conn, uuid.UUID(session_id))
    # Unclear twice: the interview moves on, but the prepared wording
    # assumed an answer was given, so it's written again for this case.
    for _ in range(2):
        resp = client.post(f"/api/sessions/{session_id}/interview/answer",
                           json={"action_id": first["action_id"], "transcript": UNCLEAR}).json()
    assert resp["next"]["concept_id"] == prepared.targets[0]
    worded_for = [c["messages"][0]["content"] for c in _realisation_calls(fake_llm)
                  if c["messages"][0]["content"].endswith(f"Question to ask: {prepared.fallback}")]
    assert len(worded_for) == 2 and "couldn't answer the previous question" in worded_for[-1]


def test_the_prepared_question_for_the_other_answer_is_cancelled(client, db_conninfo, monkeypatch):
    from periop_core import skip_map
    from periop_core.skip_map import SkipRule

    rule = SkipRule("SK-T", ("CTX-001",), ("CTX-003",), "test", "APPROVED", "tester")
    monkeypatch.setattr(skip_map, "approved_skip_rules", lambda: (rule,))
    session_id = _active_session(client)
    first = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]
    with psycopg.connect(db_conninfo) as conn:
        prepared = {a.targets[0]: a for a in db.list_selected_actions(conn, uuid.UUID(session_id))}
    assert set(prepared) == {"CTX-003", "CTX-004"}  # after a "yes" / after a "no"

    resp = client.post(f"/api/sessions/{session_id}/interview/answer",
                       json={"action_id": first["action_id"], "transcript": "yes"}).json()
    assert resp["next"]["action_id"] == str(prepared["CTX-003"].action_id)
    with psycopg.connect(db_conninfo) as conn:
        assert db.get_interview_action(conn, prepared["CTX-004"].action_id).status.value == "CANCELLED"
        # A cancelled question doesn't count as asked.
        assert "CTX-004" not in db.asked_targets(conn, uuid.UUID(session_id))


def test_interview_goes_in_topic_order_and_never_asks_the_booked_age(client, fake_llm):
    session_id = _active_session(client)
    asked = []
    question = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]
    for _ in range(40):
        asked.append(question["concept_id"])
        question = client.post(f"/api/sessions/{session_id}/interview/answer",
                               json={"action_id": question["action_id"], "transcript": "yes"}).json()["next"]
    assert "OSA-009" not in asked
    assert asked[:3] == ["CTX-001", "CTX-003", "CTX-004"]
    assert len(set(asked)) == len(asked)

    # The wording call is told when the topic changes, and never to open
    # with a thank-you.
    prompts = [c["messages"][0]["content"] for c in _realisation_calls(fake_llm)]
    assert sum("The topic is changing to: how you've been lately" in p for p in prompts) == 1
    assert "Thanks" not in fake_llm.calls[0]["system"].split("do NOT start with")[0]


def test_template_wording_signposts_a_new_topic():
    from periop_core.interview_llm import realise_question

    text, by_llm = realise_question(None, patient_question="Do you snore?", concept_label="Snoring",
                                    domain="Sleep and obstructive sleep apnoea", previous_recorded=True,
                                    new_topic="your sleep")
    assert (text, by_llm) == ("Now some questions about your sleep. Do you snore?", False)


def _answer(client, session_id, question, transcript):
    return client.post(f"/api/sessions/{session_id}/interview/answer",
                       json={"action_id": question["action_id"], "transcript": transcript}).json()


def _reach_first_checklist(client, session_id):
    question = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]
    while len(question["concept_ids"]) == 1:
        question = _answer(client, session_id, question, "yes")["next"]
    return question


def test_a_checklist_answer_records_each_item_separately(client, db_conninfo):
    session_id = _active_session(client)
    checklist = _reach_first_checklist(client, session_id)
    assert len(checklist["concept_ids"]) > 1
    assert checklist["question"].startswith("Do you have any of these: ")

    resp = _answer(client, session_id, checklist, "yes")
    assert resp["recorded"] is True
    with psycopg.connect(db_conninfo) as conn:
        recorded = {a.concept.code: a for a in _patient_answers(conn, session_id)}
    for concept in checklist["concept_ids"]:
        assert recorded[concept].provenance["entered_via"] == "LLM-001 turn extraction (checklist)"
        assert recorded[concept].provenance["asked_as"] == checklist["question"]
    assert not set(checklist["concept_ids"]) & set(resp["next"]["concept_ids"])


def test_a_checklist_item_left_unclear_is_asked_on_its_own_next(client, db_conninfo, fake_llm):
    session_id = _active_session(client)
    checklist = _reach_first_checklist(client, session_id)
    first, *rest = checklist["concept_ids"]
    original = fake_llm.beta.messages.responder

    def partly_clear(kwargs):
        out = original(kwargs)
        if "items" in out and isinstance(out["items"], list) and out["items"] and "item" in out["items"][0]:
            out["items"] = [i for i in out["items"] if i["item"] != 1]  # item 1 not answered
        return out

    fake_llm.beta.messages.responder = partly_clear
    resp = _answer(client, session_id, checklist, "the last ones yes")
    fake_llm.beta.messages.responder = original
    assert resp["recorded"] is True
    assert resp["next"]["concept_ids"] == [first]  # on its own, not in another checklist
    with psycopg.connect(db_conninfo) as conn:
        codes = {a.concept.code for a in _patient_answers(conn, session_id)}
    assert first not in codes and set(rest) <= codes


def test_every_question_says_how_far_through_the_patient_is(client):
    session_id = _active_session(client)
    first = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]
    p1 = first["progress"]
    assert (p1["topic"], p1["topic_number"], p1["topic_count"], p1["percent"]) == ("you and your operation", 1, 20, 0)
    assert p1["questions_left"] > 50 and p1["minutes_left"] >= 1
    second = _answer(client, session_id, first, "Jane Citizen")["next"]
    p2 = second["progress"]
    assert p2["questions_left"] == p1["questions_left"] - 1
    assert p2["percent"] > 0


def test_a_patient_who_leaves_picks_up_the_same_question(client, db_conninfo):
    session_id = _active_session(client)
    first = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]
    second = _answer(client, session_id, first, "Jane Citizen")["next"]
    with psycopg.connect(db_conninfo) as conn:
        turns_before = len(db.list_turns(conn, uuid.UUID(session_id)))

    resp = client.post(f"/api/sessions/{session_id}/interview/next").json()  # page reopened
    assert resp["resumed"] is True
    assert (resp["next"]["action_id"], resp["next"]["question"]) == (second["action_id"], second["question"])
    with psycopg.connect(db_conninfo) as conn:
        assert len(db.list_turns(conn, uuid.UUID(session_id))) == turns_before  # nothing re-asked or lost
    assert _answer(client, session_id, resp["next"], "a knee replacement")["recorded"] is True


def test_changing_the_last_answer_replaces_it_but_keeps_the_original(client, db_conninfo):
    session_id = _active_session(client)
    first = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]
    second = _answer(client, session_id, first, "Jane Citizen")["next"]

    resp = client.post(f"/api/sessions/{session_id}/interview/back", json={"action_id": second["action_id"]})
    assert resp.status_code == 200, resp.text
    redo = resp.json()["next"]
    assert redo["going_back"] is True and redo["concept_ids"] == first["concept_ids"]
    assert redo["question"] == "No problem, let's go back to that one. Can you tell me your full name and date of birth?"

    after = _answer(client, session_id, redo, "Jane Smith")
    assert after["recorded"] is True
    # The question that was set aside comes back next.
    assert after["next"]["concept_ids"] == second["concept_ids"]

    with psycopg.connect(db_conninfo) as conn:
        answers = [a for a in _patient_answers(conn, session_id) if a.concept.code == "CTX-001"]
        facts = [f for f in db.list_working_facts(conn, uuid.UUID(session_id)) if f.concept.code == "CTX-001"]
    old, new = answers
    assert new.supersedes_assertion_id == old.assertion_id  # both kept
    assert "changed answer" in new.provenance["entered_via"]
    [fact] = facts
    assert fact.supporting_assertion_ids == [new.assertion_id]
    assert fact.superseded_assertion_ids == [old.assertion_id]
    assert fact.verification_state.value != "CONFLICTED"  # a correction is not a conflict


def test_there_is_nothing_to_go_back_to_on_the_first_question(client):
    session_id = _active_session(client)
    first = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]
    resp = client.post(f"/api/sessions/{session_id}/interview/back", json={"action_id": first["action_id"]})
    assert resp.status_code == 409


def test_a_reopened_page_can_find_its_session(client):
    session_id = _active_session(client)
    resp = client.get(f"/api/sessions/{session_id}")
    assert resp.status_code == 200 and resp.json()["status"] == "ACTIVE"


def test_going_back_to_a_checklist_replaces_each_item_answer(client, db_conninfo):
    session_id = _active_session(client)
    checklist = _reach_first_checklist(client, session_id)
    after = _answer(client, session_id, checklist, "yes")["next"]
    redo = client.post(f"/api/sessions/{session_id}/interview/back",
                       json={"action_id": after["action_id"]}).json()["next"]
    assert redo["concept_ids"] == checklist["concept_ids"]
    assert redo["question"].startswith("No problem, let's go back to that one. Please tell me if any of these")
    assert _answer(client, session_id, redo, "actually none of those")["recorded"] is True
    with psycopg.connect(db_conninfo) as conn:
        answers = [a for a in _patient_answers(conn, session_id) if a.concept.code in checklist["concept_ids"]]
    replaced = {a.supersedes_assertion_id for a in answers if a.supersedes_assertion_id}
    assert len(answers) == 2 * len(checklist["concept_ids"])
    assert replaced == {a.assertion_id for a in answers if a.concept.original_text == "yes"}


def test_staff_see_sessions_with_activity_and_the_transcript(client):
    session_id = _active_session(client)
    first = client.post(f"/api/sessions/{session_id}/interview/next").json()["next"]
    _answer(client, session_id, first, "Jane Citizen")

    assert client.get("/api/sessions").status_code == 401
    assert client.get(f"/api/sessions/{session_id}/transcript").status_code == 401
    headers = _staff_headers(client)
    rows = {r["session_id"]: r for r in client.get("/api/sessions", headers=headers).json()}
    row = rows[session_id]
    assert row["status"] == "ACTIVE" and row["questions_asked"] == 2 and row["answers"] >= 2  # age + name
    transcript = client.get(f"/api/sessions/{session_id}/transcript", headers=headers).json()
    assert [(t["speaker"], t["content"]) for t in transcript[:3]] == [
        ("AGENT", first["question"]), ("PATIENT", "Jane Citizen"), ("AGENT", transcript[2]["content"])]
