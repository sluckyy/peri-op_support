from __future__ import annotations

import logging
import os
import pathlib
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import psycopg
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from periop_core import (
    audit_db,
    auth_db,
    conflict_review_db,
    db,
    equivalence,
    escalation,
    interview_plan,
    migrations,
    model_layer_db,
    reconciliation,
    skip_map,
)
from periop_core.attention import AttentionCandidate, AttentionFactors, select_working_set
from periop_core.auth import User, hash_password, new_session, verify_password
from periop_core.causal_reasoning import entropy, expected_clinical_discrimination
from periop_core.clinical_summary import ClinicalSummary, SummaryReview, build_clinical_summary, with_review
from periop_core.summary_llm import SummaryDraft, draft_summary
from periop_core.dataset import default_concept_labels, default_requirements
from periop_core.eligibility import EligibilityContext, evaluate_eligibility
from periop_core.enums import (
    ActionType,
    AssertionState,
    AuditEventType,
    Certainty,
    ContradictionStatus,
    EligibilityResult,
    GapType,
    InterviewActionStatus,
    Modality,
    RepairStatus,
    SessionStatus,
    Speaker,
    TaskStatus,
)
from periop_core.epistemic import PromotionNotPermitted, promote_to_grounded_proposition
from periop_core.gap_engine import compute_gaps, evaluate_requirements, negated_concepts
from periop_core.humour_policy import HumourContext, is_humour_permitted
from periop_core.interview_llm import (
    PROMPT_VERSION,
    ChecklistItem,
    InterviewerUnavailable,
    extract_answer,
    extract_checklist,
    llm_model,
    realise_checklist,
    realise_question,
    template_checklist,
    validate_candidate,
)
from periop_core.model_layer import (
    CausalHypothesis,
    Contradiction,
    ConversationalHypothesis,
    GroundedProposition,
    ProspectiveObligation,
    PsychologicalSafetyState,
    RepairRequirement,
    Uncertainty,
)
from periop_core.model_layer_gate import (
    find_dependents,
    reference_string,
    required_repair_for_correction,
)
from periop_core.models import (
    Assertion,
    AuditEvent,
    ConceptReference,
    ConflictReview,
    ConflictReviewSide,
    InterviewAction,
    OpenTask,
    Session,
    SourceReference,
    Turn,
)
from periop_core.psychological_safety import initial_state as initial_ps_state
from periop_core.psychological_safety import update as update_ps_state
from periop_core.reconciliation import reconcile
from periop_core.safety import evaluate_closure

from periop_api.deps import database_url, get_conn, get_demo_manifest, get_llm_client
from periop_api.schemas import (
    AddAssertionRequest,
    AssertionRecordedResponse,
    AttentionCandidateResult,
    AttentionWorkingSetRequest,
    AttentionWorkingSetResponse,
    CausalEcdRequest,
    CausalEcdResponse,
    ClosurePreview,
    ConceptOption,
    CorrectPropositionRequest,
    CorrectPropositionResponse,
    CreateCausalHypothesisRequest,
    CreateContradictionRequest,
    CreateHypothesisRequest,
    CreateObligationRequest,
    CreateRepairRequest,
    CreateSessionRequest,
    CreateUncertaintyRequest,
    GapWithLabel,
    HumourCheckRequest,
    HumourCheckResponse,
    InterviewAnswerRequest,
    InterviewBackRequest,
    InterviewAnswerResponse,
    InterviewNextResponse,
    InterviewProgress,
    InterviewQuestion,
    ReviewSummaryRequest,
    SessionOverview,
    TranscriptTurn,
    LoginRequest,
    LoginResponse,
    PromoteHypothesisRequest,
    PromoteHypothesisResponse,
    PsychologicalSafetySignalRequest,
    RegisterRequest,
    ResolveConflictReviewRequest,
    ResolveTaskRequest,
    SessionSummary,
    UpdateCausalHypothesisStatusRequest,
    UserPublic,
)

log = logging.getLogger(__name__)

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Apply pending database migrations before serving (periop_core.
    migrations). A failure is logged, not fatal: the app still serves, and
    GET /api/health reports the pending migrations so a deploy can fail
    loudly instead. PERIOP_AUTO_MIGRATE=0 turns this off."""
    if os.environ.get("PERIOP_AUTO_MIGRATE", "1") != "0":
        try:
            applied = migrations.migrate(database_url())
            if applied:
                log.warning("applied database migrations: %s", ", ".join(applied))
        except Exception:  # noqa: BLE001 -- startup must not crash on a DB hiccup
            log.exception("could not apply database migrations at startup")
    yield


app = FastAPI(
    lifespan=_lifespan,
    title="Perioperative Conversational AI -- demo API",
    description=(
        "Demo API over the Phase 1 deterministic core. See "
        "src/periop_api/__init__.py for what is a real code path versus a "
        "documented demo shortcut (notably: POST .../assertions)."
    ),
    version="0.1.0-demo",
)

# Permissive CORS for local/demo use only -- this is not a production
# security posture and is called out here so it isn't mistaken for one.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def require_auth(
    authorization: str | None = Header(default=None),
    conn: psycopg.Connection = Depends(get_conn),
) -> User:
    """Gates every endpoint that views session data or takes a clinical/
    Model-Layer action -- see periop_core.auth's module docstring for
    the access-boundary rationale and README for which endpoints this
    is and isn't applied to. Expects `Authorization: Bearer <token>`;
    an invalid, missing or expired token is 401, deliberately with no
    distinction in the error message (never reveal *why* a token
    failed to an unauthenticated caller)."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or malformed Authorization header")
    token = authorization.removeprefix("Bearer ").strip()
    session = auth_db.get_session(conn, token)
    if session is None or session.is_expired():
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    user = auth_db.get_user_by_id(conn, session.user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    return user


def _user_public(user: User) -> UserPublic:
    return UserPublic(user_id=user.user_id, username=user.username, created_at=user.created_at)


@app.post("/api/auth/register", response_model=UserPublic, status_code=201)
def register_endpoint(body: RegisterRequest, conn: psycopg.Connection = Depends(get_conn)):
    """Staff/clinician account creation -- see periop_core.auth. Demo
    scope: open registration, no email verification or invite flow (a
    real deployment would gate this behind an admin/invite step rather
    than letting anyone create an account)."""
    if auth_db.get_user_by_username(conn, body.username) is not None:
        raise HTTPException(status_code=409, detail=f"Username {body.username!r} is already taken")
    try:
        password_hash = hash_password(body.password)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    user = User(username=body.username, password_hash=password_hash)
    auth_db.insert_user(conn, user)
    return _user_public(user)


@app.post("/api/auth/login", response_model=LoginResponse)
def login_endpoint(body: LoginRequest, conn: psycopg.Connection = Depends(get_conn)):
    user = auth_db.get_user_by_username(conn, body.username)
    # Same generic failure whether the username doesn't exist or the
    # password is wrong -- never let a caller enumerate valid usernames.
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    session = new_session(user.user_id)
    auth_db.insert_session(conn, session)
    return LoginResponse(token=session.token, user=_user_public(user), expires_at=session.expires_at)


@app.post("/api/auth/logout", status_code=204)
def logout_endpoint(
    current_user: User = Depends(require_auth),
    authorization: str = Header(),
    conn: psycopg.Connection = Depends(get_conn),
):
    # require_auth already validated this header; re-parsing it here
    # just recovers the raw token to delete (it returns the User, not
    # the token itself).
    token = authorization.removeprefix("Bearer ").strip()
    auth_db.delete_session(conn, token)


@app.get("/api/health")
def health_endpoint():
    """For deploys and uptime checks: the database is reachable and has
    no pending migrations (503 otherwise). No patient data."""
    try:
        state = migrations.status(database_url())
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="database unreachable") from None
    if state["pending"]:
        raise HTTPException(status_code=503, detail={"pending_migrations": state["pending"]})
    return {"status": "ok", "schema": state["latest_applied"]}


@app.get("/api/concepts", response_model=list[ConceptOption])
def list_concepts():
    requirements = default_requirements()
    labels = default_concept_labels()
    return [
        ConceptOption(
            concept_id=concept_id,
            domain=labels.get(concept_id, {}).get("domain", ""),
            concept=labels.get(concept_id, {}).get("concept", ""),
            patient_question=labels.get(concept_id, {}).get("patient_question", ""),
            requirement_class=requirement.requiredness.value,
        )
        for concept_id, requirement in requirements.items()
    ]


@app.post("/api/sessions", response_model=Session, status_code=201)
def create_session_endpoint(
    body: CreateSessionRequest, conn: psycopg.Connection = Depends(get_conn)
):
    manifest = get_demo_manifest(conn)
    eligibility_ctx = EligibilityContext(
        age_years=body.age_years,
        age_source=body.age_source,
        is_obstetric_procedure=body.is_obstetric_procedure,
        is_obstetric_source=body.is_obstetric_source,
        is_emergency_listing=body.is_emergency_listing,
        is_emergency_source=body.is_emergency_source,
    )
    decision = evaluate_eligibility(eligibility_ctx)
    if decision.result is EligibilityResult.INELIGIBLE:
        raise HTTPException(status_code=422, detail={"reasons": decision.reasons})

    session = Session(
        subject_ref=body.subject_ref,
        encounter_ref=body.encounter_ref,
        procedure_context=body.procedure_context,
        manifest_id=manifest.manifest_id,
        eligibility_result=decision.result,
    )
    db.insert_session(conn, session)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session.session_id,
            event_type=AuditEventType.SESSION_CREATED,
            entity_type="session",
            entity_id=session.session_id,
            payload={"subject_ref": session.subject_ref, "eligibility_result": decision.result.value},
        ),
    )
    if body.age_years is not None:
        # OSA-009 (age): the dataset says derive it and "do not ask again if
        # known" -- the eligibility check already has it, with its source.
        self_declared = body.age_source == "self_declared"
        _record_assertion(conn, Assertion(
            session_id=session.session_id,
            subject_ref=session.subject_ref,
            concept=ConceptReference(original_text=f"Age {body.age_years} ({body.age_source})", code="OSA-009"),
            value=body.age_years,
            assertion_state=AssertionState.AFFIRMED,
            source=SourceReference(source_type="PATIENT" if self_declared else "EMR",
                                   speaker=Speaker.PATIENT if self_declared else Speaker.SYSTEM),
            certainty=Certainty.EXPLICIT,
            provenance={"entered_via": "session intake (eligibility check)", "age_source": body.age_source},
        ))
    return session


@app.get("/api/sessions", response_model=list[SessionOverview])
def list_sessions_endpoint(
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """Clinician dashboard: recent sessions, most recently active first."""
    return db.list_session_overviews(conn)


@app.get("/api/sessions/{session_id}/transcript", response_model=list[TranscriptTurn])
def get_transcript_endpoint(
    session_id: uuid.UUID,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """The conversation as the patient had it, in order -- including the
    approved safety messages they were shown."""
    _get_session_or_404(conn, session_id)
    safety = {r[0] for r in conn.execute(
        "SELECT action_id FROM interview_action WHERE session_id = %s AND action_type = 'INTERRUPT_FOR_SAFETY'",
        (session_id,),
    ).fetchall()}
    return [TranscriptTurn(speaker=t.speaker, content=t.content, modality=t.modality, occurred_at=t.occurred_at,
                           safety_message=t.action_id in safety)
            for t in db.list_turns(conn, session_id)]


@app.get("/api/sessions/{session_id}", response_model=Session)
def get_session_endpoint(session_id: uuid.UUID, conn: psycopg.Connection = Depends(get_conn)):
    """Patient-facing, like POST /api/sessions (which returns the same
    object): lets a reopened page carry on with its session."""
    return _get_session_or_404(conn, session_id)


@app.post("/api/sessions/{session_id}/notice", response_model=Session)
def acknowledge_notice_endpoint(
    session_id: uuid.UUID, conn: psycopg.Connection = Depends(get_conn)
):
    from datetime import datetime

    session = _get_session_or_404(conn, session_id)
    session = session.model_copy(update={"notice_acknowledged_at": datetime.utcnow()})
    db.update_session(conn, session)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.NOTICE_ACKNOWLEDGED,
            entity_type="session",
            entity_id=session_id,
            payload={"notice_acknowledged_at": session.notice_acknowledged_at.isoformat()},
        ),
    )
    return session


@app.post("/api/sessions/{session_id}/activate", response_model=Session)
def activate_session_endpoint(session_id: uuid.UUID, conn: psycopg.Connection = Depends(get_conn)):
    session = _get_session_or_404(conn, session_id)
    if not session.has_ai_notice():
        raise HTTPException(
            status_code=409,
            detail="INV-017 violation: acknowledge the AI-role notice before activating",
        )
    if session.status is not SessionStatus.INITIALISE:
        raise HTTPException(status_code=409, detail=f"Cannot activate from status {session.status}")
    session = session.model_copy(update={"status": SessionStatus.ACTIVE})
    db.update_session(conn, session)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.SESSION_ACTIVATED,
            entity_type="session",
            entity_id=session_id,
            payload={},
        ),
    )
    return session


@app.post("/api/sessions/{session_id}/assertions", response_model=AssertionRecordedResponse)
def add_assertion_endpoint(
    session_id: uuid.UUID,
    body: AddAssertionRequest,
    conn: psycopg.Connection = Depends(get_conn),
):
    """Patient-facing and deliberately unauthenticated (see
    periop_core.auth) -- but that means its response must never leak
    the clinical summary (gaps, conflicts, Model Layer state) the way
    it used to. Still recomputes and persists that state internally
    (so it's ready the moment staff log in and look), just doesn't
    return it here. See AssertionRecordedResponse's docstring."""
    session = _get_session_or_404(conn, session_id)
    labels = default_concept_labels()
    concept_label = labels.get(body.concept_code, {}).get("concept", body.concept_code)

    assertion_kwargs = dict(
        session_id=session_id,
        subject_ref=session.subject_ref,
        concept=ConceptReference(
            original_text=body.concept_text or concept_label, code=body.concept_code
        ),
        value=body.value,
        assertion_state=body.assertion_state,
        source=SourceReference(source_type=body.source_type, speaker=body.speaker),
        certainty=body.certainty,
        provenance={"entered_via": "demo API -- see periop_api/__init__.py"},
    )
    if body.assertion_time is not None:
        # Demo-only backdating -- see AddAssertionRequest.assertion_time.
        assertion_kwargs["assertion_time"] = body.assertion_time
    assertion = Assertion(**assertion_kwargs)
    _, urgent = _record_assertion(conn, assertion)
    return AssertionRecordedResponse(
        session_id=session_id,
        assertion_id=assertion.assertion_id,
        safety_message=" ".join(msg for _, msg in urgent) or None,
    )


def _record_assertion(
    conn: psycopg.Connection, assertion: Assertion
) -> tuple[SessionSummary, list[tuple[str, str]]]:
    """The single write path for assertions, shared by the manual form and
    the interviewer: insert, audit, fill in any approved "same question"
    duplicates, raise any red-flag escalations, then recompute derived
    state. Also returns (concept_id, approved patient message) for every
    URGENT escalation this assertion newly raised."""
    return _record_assertions(conn, assertion.session_id, [assertion])


def _record_assertions(
    conn: psycopg.Connection, session_id: uuid.UUID, assertions: list[Assertion]
) -> tuple[SessionSummary, list[tuple[str, str]]]:
    """_record_assertion for several answers at once (a checklist): one
    escalation pass and one recompute for the lot."""
    for assertion in assertions:
        _insert_and_audit(conn, assertion)
    # After inserting: a changed answer retires what was derived from the
    # old one, so the duplicate is filled again from the new answer.
    answered = {a.concept.code for a in reconciliation.current(db.list_assertions(conn, session_id))}
    for assertion in assertions:
        for d in equivalence.derivations(equivalence.approved_equivalence_rules(), assertion):
            if d.target not in answered:
                _insert_and_audit(conn, equivalence.derived_assertion(assertion, d))
                answered.add(d.target)
    urgent = _raise_escalations(conn, session_id)
    return _recompute_and_summarise(conn, session_id), urgent


def _insert_and_audit(conn: psycopg.Connection, assertion: Assertion) -> None:
    db.insert_assertion(conn, assertion)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=assertion.session_id,
            event_type=AuditEventType.ASSERTION_ADDED,
            entity_type="assertion",
            entity_id=assertion.assertion_id,
            payload={
                "concept_code": assertion.concept.code,
                "assertion_state": assertion.assertion_state.value,
                "source_type": assertion.source.source_type,
                "speaker": assertion.source.speaker.value,
                "entered_via": assertion.provenance.get("entered_via"),
                "supersedes_assertion_id": str(assertion.supersedes_assertion_id)
                if assertion.supersedes_assertion_id else None,
            },
        ),
    )


def _raise_escalations(conn: psycopg.Connection, session_id: uuid.UUID) -> list[tuple[str, str]]:
    """Raise one task per newly triggered, approved escalation rule and
    concept (deterministic task ids make this idempotent), audited with
    the assertions that triggered it. See periop_core.escalation."""
    urgent: list[tuple[str, str]] = []
    triggered = escalation.evaluate(escalation.approved_escalation_rules(),
                                    reconciliation.current(db.list_assertions(conn, session_id)))
    for esc in triggered:
        task = escalation.task_for(session_id, esc)
        if not db.insert_task_if_absent(conn, task):
            continue
        audit_db.append_event(
            conn,
            AuditEvent(
                session_id=session_id,
                event_type=AuditEventType.ESCALATION_RAISED,
                entity_type="task",
                entity_id=task.task_id,
                payload={
                    "rule_id": esc.rule.rule_id,
                    "tier": esc.rule.tier,
                    "escalation_class": esc.rule.escalation_class or None,
                    "concept_id": esc.concept_id,
                    "trigger_assertion_ids": [str(a) for a in esc.assertion_ids],
                    "patient_message_shown": esc.rule.patient_message or None,
                },
            ),
        )
        if esc.rule.patient_message:
            urgent.append((esc.concept_id, esc.rule.patient_message))
    return urgent


# ------------------------------------------------- conversational interview
#
# Patient-facing and unauthenticated, like /assertions above, and bound by
# the same rule: responses carry the next question only, never clinical
# state. The LLM's role is bounded per spec §10.2 -- see
# periop_core.interview_llm.

_INTERVIEW_UNAVAILABLE = "AI interviewer unavailable -- please use the form instead"
_MAX_PATIENT_ATTEMPTS_PER_QUESTION = 2


def _require_active(session: Session) -> None:
    if session.status is not SessionStatus.ACTIVE:
        raise HTTPException(
            status_code=409, detail=f"Interview requires an ACTIVE session (status {session.status})"
        )


def _deliver_safety_interrupts(
    conn: psycopg.Connection, session_id: uuid.UUID, urgent: list[tuple[str, str]], modality: Modality
) -> str | None:
    """ESC-001: record each approved safety message as a delivered agent
    Turn under its own INTERRUPT_FOR_SAFETY action (INV-007/INV-008),
    before the next question is asked so that question stays the current
    one. The text is the approved rule text, verbatim (spec §8.3)."""
    for concept_id, message in urgent:
        action = InterviewAction(
            session_id=session_id, action_type=ActionType.INTERRUPT_FOR_SAFETY, targets=[concept_id],
            purpose="Approved urgent safety message (ESC-001)", permitted_content=[message],
            fallback=message, status=InterviewActionStatus.DELIVERED,
        )
        db.insert_interview_action(conn, action)
        db.insert_turn(conn, Turn(session_id=session_id, action_id=action.action_id,
                                  speaker=Speaker.AGENT, modality=modality, content=message))
    return " ".join(msg for _, msg in urgent) or None


def _realise_kwargs(action: InterviewAction, previous_action: InterviewAction | None,
                    previous_text: str | None, recent: list[str]) -> dict:
    """Everything LLM-003 needs to word `action`, given what was asked
    before it -- computable before the patient answers, so it can be done
    in the background."""
    labels = default_concept_labels()
    domain = labels.get(action.targets[0], {}).get("domain", "")
    previous_domain = labels.get(previous_action.targets[0], {}).get("domain") if previous_action else None
    return {
        "targets": list(action.targets),
        "fallback": action.fallback,
        "domain": domain,
        "new_topic": interview_plan.topic_name(domain) if domain and domain != previous_domain else None,
        "previous_question": previous_text,
        "recent_utterances": recent,
    }


def _checklist_items(targets: list[str]) -> list[ChecklistItem]:
    labels = default_concept_labels()
    return [ChecklistItem(concept_code=t, question=labels[t]["patient_question"],
                          concept_label=labels[t].get("concept", t),
                          clinical_definition=labels[t].get("clinical_definition", ""))
            for t in targets]


def _word(client, kwargs: dict, *, previous_recorded: bool | None, reask: bool = False) -> str:
    """LLM-003 for one question or a checklist (template fallback)."""
    kwargs = dict(kwargs)
    targets, fallback = kwargs.pop("targets"), kwargs.pop("fallback")
    if len(targets) > 1:
        text, _ = realise_checklist(client, _checklist_items(targets), previous_recorded=previous_recorded,
                                    reask=reask, **kwargs)
        return text
    label = default_concept_labels().get(targets[0], {})
    text, _ = realise_question(client, patient_question=fallback or label.get("patient_question", ""),
                               concept_label=label.get("concept", targets[0]),
                               previous_recorded=previous_recorded, reask=reask, **kwargs)
    return text


def _recent_agent_utterances(conn: psycopg.Connection, session_id: uuid.UUID) -> list[str]:
    return [t.content for t in db.list_turns(conn, session_id) if t.speaker is Speaker.AGENT][-3:]


_PREPARED_WAIT_SECONDS = 12.0


def _await_prepared(conn: psycopg.Connection, action_id: uuid.UUID) -> str | None:
    """The background wording for this action is still being written
    (the patient answered quickly): wait for it rather than start a
    second, slower call. None if it doesn't arrive in time."""
    deadline = time.monotonic() + _PREPARED_WAIT_SECONDS
    while time.monotonic() < deadline:
        text = db.get_prepared_utterance(conn, action_id)
        if text:
            return text
        time.sleep(0.1)
    return None


def _turns_done(conn: psycopg.Connection, session_id: uuid.UUID) -> int:
    """Questions and checklists delivered so far (not safety messages)."""
    return conn.execute(
        "SELECT count(*) FROM interview_action WHERE session_id = %s AND status = 'DELIVERED' "
        "AND action_type <> 'INTERRUPT_FOR_SAFETY'",
        (session_id,),
    ).fetchone()[0]


def _progress(conn: psycopg.Connection, session_id: uuid.UUID, gaps: list[GapWithLabel],
              step: list[str]) -> InterviewProgress:
    asked = db.asked_targets(conn, session_id)
    in_checklist = db.checklist_targets(conn, session_id)
    has_answer = {a.concept.code for a in reconciliation.current(db.list_assertions(conn, session_id))}
    remaining = [c for c in interview_plan.ordered_candidates(
        [g.requirement_id for g in gaps], exclude=asked | has_answer) if c not in step]
    not_yet_answered = {g.requirement_id for g in gaps if g.gap.gap_type is GapType.MISSING} - asked - has_answer
    answered = set(default_requirements()) - not_yet_answered
    done = max(0, _turns_done(conn, session_id) - 1)  # the current step is already delivered
    return InterviewProgress(**interview_plan.progress(step, remaining, answered, done, no_regroup=in_checklist))


def _ask(
    conn: psycopg.Connection,
    action: InterviewAction,
    client,
    modality: Modality,
    *,
    previous_action: InterviewAction | None,
    previous_recorded: bool | None,
    reask: bool = False,
) -> InterviewQuestion:
    """Word the action's question -- wording prepared in the background if
    there is some, else LLM-003 now (template fallback) -- and record the
    delivered agent Turn against it (INV-008)."""
    text = None
    if previous_recorded and not reask and action.prepared_for is not None:
        text = action.prepared_utterance or _await_prepared(conn, action.action_id)
    if text is None:
        recent = _recent_agent_utterances(conn, action.session_id)
        kwargs = _realise_kwargs(action, previous_action, recent[-1] if recent else None, recent)
        text = _word(client, kwargs, previous_recorded=previous_recorded, reask=reask)
    db.insert_turn(conn, Turn(session_id=action.session_id, action_id=action.action_id,
                              speaker=Speaker.AGENT, modality=modality, content=text))
    db.set_interview_action_status(conn, action.action_id, InterviewActionStatus.DELIVERED)
    return InterviewQuestion(action_id=action.action_id, concept_id=action.targets[0],
                             concept_ids=list(action.targets), question=text, reask=reask)


def _new_action(session_id: uuid.UUID, targets: list[str], prepared_for: uuid.UUID | None = None) -> InterviewAction:
    labels = default_concept_labels()
    questions = [labels[t]["patient_question"] for t in targets]
    single = len(targets) == 1
    return InterviewAction(
        session_id=session_id,
        action_type=ActionType.CLOSED_SCREEN if not single or labels[targets[0]].get("response_type") == "boolean"
        else ActionType.FOCUSED_PROBE,
        targets=list(targets),
        purpose=(f"Ask about: {labels[targets[0]].get('concept', targets[0])}" if single
                 else "Checklist: " + "; ".join(labels[t].get("concept", t) for t in targets)),
        permitted_content=questions,
        prohibited_content=["diagnosis", "medical advice", "reassurance about fitness for surgery",
                            "facts about the patient not in the question"],
        max_questions=len(targets),
        fallback=questions[0] if single else None,
        prepared_for=prepared_for,
    )


def _prepare_wording(client, jobs: list[tuple[uuid.UUID, dict]]) -> None:
    """Background task: write the wording of the likely next question(s)
    while the patient is still answering. Best effort -- a miss just means
    the wording is written when the answer arrives, as before."""
    def one(job: tuple[uuid.UUID, dict]) -> None:
        action_id, kwargs = job
        # Stored even when it fell back to the template, so a waiting
        # request isn't left waiting for wording that will never come.
        text = _word(client, kwargs, previous_recorded=True)
        try:
            with psycopg.connect(database_url()) as c:
                db.set_prepared_utterance(c, action_id, text)
        except psycopg.Error as exc:
            log.info("could not store prepared wording: %s", exc)

    with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
        list(pool.map(one, jobs))


def _next_question(
    conn: psycopg.Connection,
    session_id: uuid.UUID,
    gaps: list[GapWithLabel],
    client,
    modality: Modality,
    *,
    previous_action: InterviewAction | None,
    previous_recorded: bool | None,
    background: BackgroundTasks | None = None,
) -> InterviewQuestion | None:
    """Next open question or checklist in interview order (interview_plan:
    topic by topic, follow-ups after their parent, never anything already
    answered or asked; a checklist item left unclear is asked on its own).
    Uses the action selected ahead of time for this step if there is one,
    and selects the likely next ones for background wording. Every
    InterviewAction is persisted before any LLM generation (INV-007)."""
    asked = db.asked_targets(conn, session_id)
    in_checklist = db.checklist_targets(conn, session_id)
    assertions = reconciliation.current(db.list_assertions(conn, session_id))
    has_answer = {a.concept.code for a in assertions if a.concept.code}
    candidates = interview_plan.ordered_candidates([g.requirement_id for g in gaps], exclude=asked | has_answer)
    not_yet_answered = {g.requirement_id for g in gaps if g.gap.gap_type is GapType.MISSING} - asked - has_answer
    answered = set(default_requirements()) - not_yet_answered
    step = interview_plan.next_step(candidates, answered, no_regroup=in_checklist)

    action = None
    for selected in db.list_selected_actions(conn, session_id):
        if (action is None and step and selected.targets == step
                and previous_action is not None and selected.prepared_for == previous_action.action_id):
            action = selected
        else:
            db.set_interview_action_status(conn, selected.action_id, InterviewActionStatus.CANCELLED)
    if not step:
        return None
    if action is None:
        action = _new_action(session_id, step)
        db.insert_interview_action(conn, action)
    question = _ask(conn, action, client, modality,
                    previous_action=previous_action, previous_recorded=previous_recorded)
    question.progress = _progress(conn, session_id, gaps, step)

    if background is not None and client is not None:
        negated = {a.concept.code for a in assertions if a.assertion_state is AssertionState.NEGATED}
        remaining = [c for c in candidates if c not in step]
        recent = _recent_agent_utterances(conn, session_id)
        jobs = []
        for upcoming in interview_plan.predicted_next(remaining, answered, negated, step,
                                                      no_regroup=in_checklist):
            prepared = _new_action(session_id, upcoming, prepared_for=action.action_id)
            db.insert_interview_action(conn, prepared)
            jobs.append((prepared.action_id, _realise_kwargs(prepared, action, question.question, recent)))
        if jobs:
            background.add_task(_prepare_wording, client, jobs)
    return question


@app.post("/api/sessions/{session_id}/interview/next", response_model=InterviewNextResponse)
def interview_next_endpoint(
    session_id: uuid.UUID,
    background: BackgroundTasks,
    modality: Modality = Modality.TEXT,
    conn: psycopg.Connection = Depends(get_conn),
    client=Depends(get_llm_client),
):
    session = _get_session_or_404(conn, session_id)
    _require_active(session)
    if client is None:
        raise HTTPException(status_code=503, detail=_INTERVIEW_UNAVAILABLE)
    summary = _recompute_and_summarise(conn, session_id)
    waiting = _waiting_question(conn, session_id)
    if waiting is not None:
        # The patient left (closed the page, lost signal) with a question
        # unanswered: pick up exactly where they were.
        action, text = waiting
        question = InterviewQuestion(action_id=action.action_id, concept_id=action.targets[0],
                                     concept_ids=list(action.targets), question=text,
                                     going_back=action.corrects is not None,
                                     progress=_progress(conn, session_id, summary.gaps, list(action.targets)))
        return InterviewNextResponse(done=False, next=question, resumed=True)
    question = _next_question(conn, session_id, summary.gaps, client, modality,
                              previous_action=None, previous_recorded=None, background=background)
    conn.commit()  # the background wording task writes to rows created here
    return InterviewNextResponse(done=question is None, next=question)


def _waiting_question(conn: psycopg.Connection, session_id: uuid.UUID) -> tuple[InterviewAction, str] | None:
    """The question asked last, if the patient hasn't answered it yet."""
    turns = db.list_turns(conn, session_id)
    if not turns or turns[-1].speaker is not Speaker.AGENT or turns[-1].action_id is None:
        return None
    action = db.get_interview_action(conn, turns[-1].action_id)
    if action.action_type is ActionType.INTERRUPT_FOR_SAFETY or action.status is not InterviewActionStatus.DELIVERED:
        return None
    return action, turns[-1].content


def _question_actions_in_order(conn: psycopg.Connection, session_id: uuid.UUID) -> list[InterviewAction]:
    """Delivered questions/checklists, in the order first asked."""
    seen: dict[uuid.UUID, InterviewAction] = {}
    for turn in db.list_turns(conn, session_id):
        if turn.speaker is Speaker.AGENT and turn.action_id and turn.action_id not in seen:
            action = db.get_interview_action(conn, turn.action_id)
            if action.action_type is not ActionType.INTERRUPT_FOR_SAFETY:
                seen[turn.action_id] = action
    return list(seen.values())


@app.post("/api/sessions/{session_id}/interview/back", response_model=InterviewNextResponse)
def interview_back_endpoint(
    session_id: uuid.UUID,
    body: InterviewBackRequest,
    conn: psycopg.Connection = Depends(get_conn),
):
    """"Change my last answer": re-ask the previous question (the plain
    dataset wording) as a new action that corrects it. The current question is set aside
    (CANCELLED) and comes back afterwards. Nothing is erased: answers to
    the re-asked question supersede the earlier ones, which stay on record."""
    session = _get_session_or_404(conn, session_id)
    _require_active(session)
    waiting = _waiting_question(conn, session_id)
    if waiting is None or waiting[0].action_id != body.action_id:
        raise HTTPException(status_code=409, detail="That is not the question currently being asked")
    current = waiting[0]
    actions = _question_actions_in_order(conn, session_id)
    # Going back from a re-asked question goes back past the one it re-asks.
    ids = [a.action_id for a in actions]
    anchor = ids.index(current.corrects) if current.corrects in ids else ids.index(current.action_id)
    corrected = {a.corrects for a in actions if a.corrects}
    earlier = [a for a in actions[:anchor]
               if a.status is InterviewActionStatus.DELIVERED and a.action_id not in corrected]
    if not earlier:
        raise HTTPException(status_code=409, detail="There is no earlier question to go back to")
    previous = earlier[-1]
    db.set_interview_action_status(conn, current.action_id, InterviewActionStatus.CANCELLED)
    for selected in db.list_selected_actions(conn, session_id):
        db.set_interview_action_status(conn, selected.action_id, InterviewActionStatus.CANCELLED)
    redo = previous.model_copy(update={
        "action_id": uuid.uuid4(), "status": InterviewActionStatus.SELECTED, "corrects": previous.action_id,
        "prepared_for": None, "prepared_utterance": None,
        "purpose": f"Patient asked to change their answer to: {previous.purpose}",
    })
    db.insert_interview_action(conn, redo)
    # The plain question (no greeting or topic signpost this time).
    plain = (template_checklist(_checklist_items(list(previous.targets))) if len(previous.targets) > 1
             else previous.fallback or default_concept_labels()[previous.targets[0]]["patient_question"])
    text = "No problem, let's go back to that one. " + plain
    db.insert_turn(conn, Turn(session_id=session_id, action_id=redo.action_id, speaker=Speaker.AGENT,
                              modality=body.modality, content=text))
    db.set_interview_action_status(conn, redo.action_id, InterviewActionStatus.DELIVERED)
    summary = _recompute_and_summarise(conn, session_id)
    return InterviewNextResponse(done=False, next=InterviewQuestion(
        action_id=redo.action_id, concept_id=redo.targets[0], concept_ids=list(redo.targets), question=text,
        going_back=True, progress=_progress(conn, session_id, summary.gaps, list(redo.targets))))


@app.post("/api/sessions/{session_id}/interview/answer", response_model=InterviewAnswerResponse)
def interview_answer_endpoint(
    session_id: uuid.UUID,
    body: InterviewAnswerRequest,
    background: BackgroundTasks,
    conn: psycopg.Connection = Depends(get_conn),
    client=Depends(get_llm_client),
):
    session = _get_session_or_404(conn, session_id)
    _require_active(session)
    try:
        action = db.get_interview_action(conn, body.action_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown interview question") from None
    if action.session_id != session_id:
        raise HTTPException(status_code=404, detail="Unknown interview question")
    turns = db.list_turns(conn, session_id)
    if not turns or turns[-1].speaker is not Speaker.AGENT or turns[-1].action_id != action.action_id:
        raise HTTPException(status_code=409, detail="That is not the question currently being asked")

    patient_turn = Turn(session_id=session_id, action_id=action.action_id, speaker=Speaker.PATIENT,
                        modality=body.modality, content=body.transcript, confidence=body.stt_confidence)
    db.insert_turn(conn, patient_turn)

    action_turns = [t for t in turns if t.action_id == action.action_id]
    recent = [(t.speaker.value.lower(), t.content) for t in action_turns[:-1]]
    checklist = len(action.targets) > 1
    try:
        if checklist:
            # One candidate per item; anything the reply doesn't clearly
            # answer gets none and is asked again on its own later.
            found = extract_checklist(client, _checklist_items(action.targets), asked=turns[-1].content,
                                      transcript=body.transcript, recent_turns=recent)
            answers = [a for c in action.targets
                       if c in found and (a := validate_candidate(found[c], c)) is not None]
        else:
            concept_id = action.targets[0]
            label = default_concept_labels().get(concept_id, {})
            candidate = extract_answer(
                client,
                concept_label=label.get("concept", concept_id),
                clinical_definition=label.get("clinical_definition", ""),
                question=action.fallback or label.get("patient_question", ""),
                response_type=label.get("response_type", ""),
                transcript=body.transcript,
                recent_turns=recent,
            )
            answers = [a for a in [validate_candidate(candidate, concept_id)] if a is not None]
    except InterviewerUnavailable:
        raise HTTPException(status_code=503, detail=_INTERVIEW_UNAVAILABLE) from None

    if answers:
        assertions = [
            Assertion(
                session_id=session_id,
                subject_ref=session.subject_ref,
                # TERM-001: the patient's own words are the concept's original text.
                concept=ConceptReference(original_text=body.transcript, code=answer.concept_code),
                value=answer.value,
                assertion_state=answer.assertion_state,
                source=SourceReference(source_type="PATIENT", speaker=Speaker.PATIENT,
                                       turn_id=patient_turn.turn_id),
                certainty=answer.certainty,
                provenance={
                    "entered_via": "LLM-001 turn extraction" + (" (checklist)" if checklist else ""),
                    "model": llm_model(),
                    "prompt_version": PROMPT_VERSION,
                    "turn_id": str(patient_turn.turn_id),
                    "action_id": str(action.action_id),
                    "modality": body.modality.value,
                    **({"asked_as": turns[-1].content} if checklist else {}),
                },
            )
            for answer in answers
        ]
        if action.corrects is not None:
            # A changed answer replaces the one given to the corrected
            # question (per concept); an item not re-answered keeps its
            # earlier answer.
            earlier = {a.concept.code: a for a in reconciliation.current(db.list_assertions(conn, session_id))
                       if (a.provenance or {}).get("action_id") == str(action.corrects)}
            assertions = [
                a.model_copy(update={
                    "supersedes_assertion_id": earlier[a.concept.code].assertion_id,
                    "provenance": {**a.provenance, "entered_via": a.provenance["entered_via"] + " (changed answer)",
                                   "corrects_action_id": str(action.corrects)},
                }) if a.concept.code in earlier else a
                for a in assertions
            ]
        summary, urgent = _record_assertions(conn, session_id, assertions)
        safety_message = _deliver_safety_interrupts(conn, session_id, urgent, body.modality)
        question = _next_question(conn, session_id, summary.gaps, client, body.modality,
                                  previous_action=action, previous_recorded=True, background=background)
        conn.commit()
        return InterviewAnswerResponse(recorded=True, done=question is None, next=question,
                                       safety_message=safety_message)

    patient_attempts = sum(1 for t in action_turns if t.speaker is Speaker.PATIENT) + 1
    if patient_attempts < _MAX_PATIENT_ATTEMPTS_PER_QUESTION:
        question = _ask(conn, action, client, body.modality, previous_action=action,
                        previous_recorded=False, reask=True)
        return InterviewAnswerResponse(recorded=False, done=False, next=question)

    # Still unclear after a re-ask: move on and leave the gap open --
    # never fabricate an answer.
    summary = _recompute_and_summarise(conn, session_id)
    question = _next_question(conn, session_id, summary.gaps, client, body.modality,
                              previous_action=action, previous_recorded=False, background=background)
    conn.commit()
    return InterviewAnswerResponse(recorded=False, done=question is None, next=question)


@app.get("/api/sessions/{session_id}/summary", response_model=SessionSummary)
def get_summary_endpoint(
    session_id: uuid.UUID,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    _get_session_or_404(conn, session_id)
    return _recompute_and_summarise(conn, session_id)


def _clinical_summary(conn: psycopg.Connection, session_id: uuid.UUID) -> ClinicalSummary:
    summary = _recompute_and_summarise(conn, session_id)
    return with_review(build_clinical_summary(
        session=summary.session,
        facts=summary.working_facts,
        conflicts=summary.conflicts,
        conflict_reviews=summary.conflict_reviews,
        requirement_states=summary.requirement_states,
        tasks=summary.tasks,
        repairs=summary.repairs,
        closure_outcome=summary.closure_preview.outcome.value,
        blocking_reasons=summary.closure_preview.blocking_reasons,
        assertions=db.list_assertions(conn, session_id),
        requirements=default_requirements(),
        labels=default_concept_labels(),
    ), _latest_review(conn, session_id))


def _latest_review(conn: psycopg.Connection, session_id: uuid.UUID) -> SummaryReview | None:
    reviews = [e for e in audit_db.get_lineage(conn, session_id) if e.event_type is AuditEventType.SUMMARY_REVIEWED]
    if not reviews:
        return None
    last = reviews[-1]
    return SummaryReview(reviewed_by=last.payload["reviewed_by"], reviewed_at=last.occurred_at,
                         note=last.payload.get("note"), fingerprint=last.payload["fingerprint"])


@app.post("/api/sessions/{session_id}/clinical-summary/review", response_model=ClinicalSummary)
def review_clinical_summary_endpoint(
    session_id: uuid.UUID,
    body: ReviewSummaryRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """Clinician sign-off of the summary exactly as they saw it: `body.
    fingerprint` must match the current summary, so nothing that arrived
    after they loaded it is signed off unseen (409 -- refresh and review
    again). Recorded in the audit trail under their name."""
    _get_session_or_404(conn, session_id)
    current = _clinical_summary(conn, session_id)
    if body.fingerprint != current.fingerprint:
        raise HTTPException(status_code=409, detail="The summary has changed since you loaded it. "
                                                    "Please look at the latest version and sign off again.")
    audit_db.append_event(conn, AuditEvent(
        session_id=session_id, event_type=AuditEventType.SUMMARY_REVIEWED, entity_type="clinical_summary",
        payload={"reviewed_by": current_user.username, "note": (body.note or "").strip() or None,
                 "fingerprint": current.fingerprint, "counts": current.counts.model_dump()},
    ))
    return _clinical_summary(conn, session_id)


@app.get("/api/sessions/{session_id}/clinical-summary", response_model=ClinicalSummary)
def get_clinical_summary_endpoint(
    session_id: uuid.UUID,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """Clinician-readable pre-op summary built deterministically from the
    governed state -- see periop_core.clinical_summary. Staff-only, like
    the raw summary it is derived from."""
    _get_session_or_404(conn, session_id)
    return _clinical_summary(conn, session_id)


@app.post("/api/sessions/{session_id}/clinical-summary/draft", response_model=SummaryDraft)
def draft_clinical_summary_endpoint(
    session_id: uuid.UUID,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
    client=Depends(get_llm_client),
):
    """LLM-005: an AI-drafted handover narrative from the structured
    summary only. Draft-only and not persisted; when unavailable or
    rejected by the validator, `available` is false with the reason and
    the structured summary remains the record -- see periop_core.summary_llm."""
    _get_session_or_404(conn, session_id)
    return draft_summary(client, _clinical_summary(conn, session_id))


def _get_task_or_404(conn: psycopg.Connection, session_id: uuid.UUID, task_id: uuid.UUID) -> OpenTask:
    try:
        task = db.get_task(conn, task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Task not found") from None
    if task.session_id != session_id:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status in (TaskStatus.RESOLVED, TaskStatus.CANCELLED):
        raise HTTPException(status_code=409, detail=f"Task is already {task.status.value}")
    return task


@app.post("/api/sessions/{session_id}/tasks/{task_id}/acknowledge", response_model=OpenTask)
def acknowledge_task_endpoint(
    session_id: uuid.UUID,
    task_id: uuid.UUID,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """Take ownership of a task (e.g. a red-flag escalation). The owner is
    the authenticated caller, never a client-supplied name. An owned
    critical task no longer blocks closure (INV-010) but stays open."""
    task = _get_task_or_404(conn, session_id, task_id)
    task = task.model_copy(update={"owner_ref": current_user.username, "status": TaskStatus.ACKNOWLEDGED})
    db.update_task(conn, task)
    audit_db.append_event(conn, AuditEvent(
        session_id=session_id, event_type=AuditEventType.TASK_ACKNOWLEDGED, entity_type="task",
        entity_id=task_id, payload={"owner": current_user.username},
    ))
    return task


@app.post("/api/sessions/{session_id}/tasks/{task_id}/resolve", response_model=OpenTask)
def resolve_task_endpoint(
    session_id: uuid.UUID,
    task_id: uuid.UUID,
    body: ResolveTaskRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """Resolve a task with a required note; resolver is the authenticated caller."""
    from datetime import datetime, timezone

    task = _get_task_or_404(conn, session_id, task_id)
    reason = {**task.reason, "resolution": {
        "by": current_user.username, "note": body.note, "at": datetime.now(timezone.utc).isoformat(),
    }}
    task = task.model_copy(update={
        "owner_ref": task.owner_ref or current_user.username, "status": TaskStatus.RESOLVED, "reason": reason,
    })
    db.update_task(conn, task)
    audit_db.append_event(conn, AuditEvent(
        session_id=session_id, event_type=AuditEventType.TASK_RESOLVED, entity_type="task",
        entity_id=task_id, payload={"by": current_user.username, "note": body.note},
    ))
    return task


@app.post("/api/sessions/{session_id}/close", response_model=SessionSummary)
def close_session_endpoint(
    session_id: uuid.UUID,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    session = _get_session_or_404(conn, session_id)
    summary = _recompute_and_summarise(conn, session_id)

    if summary.closure_preview.outcome.value == "BLOCKED":
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Cannot close: blocking conditions present",
                "blocking_reasons": summary.closure_preview.blocking_reasons,
            },
        )

    session = session.model_copy(update={"status": SessionStatus.COMPLETE})
    db.update_session(conn, session)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.SESSION_CLOSED,
            entity_type="session",
            entity_id=session_id,
            payload={"closure_outcome": summary.closure_preview.outcome.value},
        ),
    )
    summary.session = session
    return summary


@app.get("/api/sessions/{session_id}/audit", response_model=list[AuditEvent])
def get_audit_lineage_endpoint(
    session_id: uuid.UUID,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """SVC-014's `getLineage`. Covers the Phase 1 core lifecycle plus the
    v1.1 Model Layer mutations listed in periop_core.enums.AuditEventType
    -- see README."""
    _get_session_or_404(conn, session_id)
    return audit_db.get_lineage(conn, session_id)


@app.post(
    "/api/sessions/{session_id}/conflict-reviews/{review_id}/resolve",
    response_model=ConflictReview,
)
def resolve_conflict_review_endpoint(
    session_id: uuid.UUID,
    review_id: uuid.UUID,
    body: ResolveConflictReviewRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """A ConflictReview is logged automatically (see
    _log_new_conflict_reviews) the first time reconciliation detects a
    real patient-vs-record disagreement -- this is how a clinician
    records the decision. RECONCILED means they picked which side is
    correct (`resolved_value` required); ESCALATED means neither side
    is trusted as-is, but who escalated it and why are still required.
    Both are enforced by ConflictReview's own validator, not a
    hand-written check here -- a status transition without a recorded
    decision fails with 422. `resolved_by` is the authenticated
    caller's username, never client-supplied (see
    ResolveConflictReviewRequest's docstring)."""
    _get_session_or_404(conn, session_id)
    if body.status not in (ContradictionStatus.RECONCILED, ContradictionStatus.ESCALATED):
        raise HTTPException(
            status_code=422, detail="status must be RECONCILED or ESCALATED"
        )
    try:
        review = conflict_review_db.get_conflict_review(conn, review_id)
    except KeyError:
        raise HTTPException(
            status_code=404, detail=f"ConflictReview {review_id} not found"
        ) from None
    if review.status != ContradictionStatus.OPEN:
        raise HTTPException(
            status_code=409,
            detail=f"ConflictReview {review_id} is already {review.status.value}",
        )

    try:
        updated = ConflictReview(
            **{
                **review.model_dump(),
                "status": body.status,
                "resolution": {
                    "resolved_by": current_user.username,
                    "rationale": body.rationale,
                    "resolved_value": body.resolved_value,
                },
            }
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    conflict_review_db.update_conflict_review_resolution(conn, updated)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.CONFLICT_REVIEW_RESOLVED,
            entity_type="conflict_review",
            entity_id=review_id,
            payload={"status": updated.status.value, "resolved_by": current_user.username},
        ),
    )
    return updated


@app.post("/api/sessions/{session_id}/hypotheses", response_model=ConversationalHypothesis)
def create_hypothesis_endpoint(
    session_id: uuid.UUID,
    body: CreateHypothesisRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """v1.1 §6A -- a conversational hypothesis at L1/L2/L3, not yet
    clinically grounded. See periop_core.model_layer.ConversationalHypothesis."""
    _get_session_or_404(conn, session_id)
    try:
        hypothesis = ConversationalHypothesis(
            session_id=session_id,
            content=body.content,
            epistemic_level=body.epistemic_level,
            supporting_observations=body.supporting_observations,
            confidence=body.confidence,
        )
    except ValueError as exc:
        # e.g. epistemic_level of L4+ (Table 9: "cannot be projected as fact")
        raise HTTPException(status_code=422, detail=str(exc)) from None
    model_layer_db.insert_conversational_hypothesis(conn, hypothesis)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.HYPOTHESIS_CREATED,
            entity_type="hypothesis",
            entity_id=hypothesis.hypothesis_id,
            payload={"content": hypothesis.content, "epistemic_level": hypothesis.epistemic_level.value},
        ),
    )
    return hypothesis


@app.post(
    "/api/sessions/{session_id}/hypotheses/{hypothesis_id}/promote",
    response_model=PromoteHypothesisResponse,
)
def promote_hypothesis_endpoint(
    session_id: uuid.UUID,
    hypothesis_id: uuid.UUID,
    body: PromoteHypothesisRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """v1.1 §6A.3 -- enforces the epistemic ladder's promotion gates for
    real (periop_core.epistemic.can_promote): crossing into L4+ requires
    grounding_evidence; crossing into L6 requires
    has_clinician_adjudication. Returns 409 with the specific reasons on
    failure rather than silently doing nothing."""
    _get_session_or_404(conn, session_id)
    try:
        hypothesis = model_layer_db.get_conversational_hypothesis(conn, hypothesis_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Hypothesis {hypothesis_id} not found") from None

    try:
        updated_hypothesis, proposition = promote_to_grounded_proposition(
            hypothesis,
            target_level=body.target_level,
            grounding_evidence=body.grounding_evidence,
            has_clinician_adjudication=body.has_clinician_adjudication,
        )
    except PromotionNotPermitted as exc:
        raise HTTPException(status_code=409, detail={"reasons": exc.reasons}) from None

    model_layer_db.insert_grounded_proposition(conn, proposition)
    model_layer_db.update_conversational_hypothesis(conn, updated_hypothesis)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.HYPOTHESIS_PROMOTED,
            entity_type="hypothesis",
            entity_id=hypothesis_id,
            payload={"target_level": body.target_level.value, "proposition_id": str(proposition.proposition_id)},
        ),
    )
    return PromoteHypothesisResponse(hypothesis=updated_hypothesis, proposition=proposition)


@app.post(
    "/api/sessions/{session_id}/propositions/{proposition_id}/correct",
    response_model=CorrectPropositionResponse,
)
def correct_proposition_endpoint(
    session_id: uuid.UUID,
    proposition_id: uuid.UUID,
    body: CorrectPropositionRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """v1.1 §6A.4 ('a repaired fact must propagate through the assertion
    graph and invalidate stale downstream inference') / §6A.15 ('repair
    is mandatory when material misunderstanding is detected'). Replaces
    a GroundedProposition's content, marks the original superseded_by
    the replacement, and -- real exact-match graph traversal, not an
    LLM judgement call, see periop_core.model_layer_gate's docstring --
    finds every hypothesis/proposition/causal hypothesis that cited the
    original as evidence and logs a RepairRequirement for the
    correction. The repair is created even when nothing depended on the
    original: a correction is never silent."""
    _get_session_or_404(conn, session_id)
    try:
        original = model_layer_db.get_grounded_proposition(conn, proposition_id)
    except KeyError:
        raise HTTPException(
            status_code=404, detail=f"Proposition {proposition_id} not found"
        ) from None
    if original.superseded_by is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Proposition {proposition_id} is already superseded by {original.superseded_by}",
        )

    try:
        replacement = GroundedProposition(
            session_id=session_id,
            content=body.content,
            concept=original.concept,
            epistemic_level=original.epistemic_level,
            grounding_evidence=body.grounding_evidence,
            source_assertion_ids=original.source_assertion_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    ref = reference_string("proposition", original.proposition_id)
    dependents = find_dependents(
        ref,
        hypotheses=model_layer_db.list_conversational_hypotheses(conn, session_id),
        propositions=model_layer_db.list_grounded_propositions(conn, session_id),
        causal_hypotheses=model_layer_db.list_causal_hypotheses(conn, session_id),
    )
    repair = required_repair_for_correction(ref, dependents, session_id=session_id)

    model_layer_db.insert_grounded_proposition(conn, replacement)
    model_layer_db.update_grounded_proposition_superseded(
        conn, original.proposition_id, replacement.proposition_id
    )
    model_layer_db.insert_repair_requirement(conn, repair)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.PROPOSITION_CORRECTED,
            entity_type="proposition",
            entity_id=proposition_id,
            payload={
                "replacement_id": str(replacement.proposition_id),
                "repair_id": str(repair.repair_id),
                "dependents_found": dependents.total_count(),
            },
        ),
    )

    updated_original = original.model_copy(update={"superseded_by": replacement.proposition_id})
    return CorrectPropositionResponse(
        original=updated_original,
        replacement=replacement,
        repair=repair,
        dependents_found=dependents.total_count(),
    )


@app.post("/api/sessions/{session_id}/obligations", response_model=ProspectiveObligation)
def create_obligation_endpoint(
    session_id: uuid.UUID,
    body: CreateObligationRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    _get_session_or_404(conn, session_id)
    obligation = ProspectiveObligation(
        session_id=session_id,
        content=body.content,
        source=body.source,
        priority=body.priority,
        risk=body.risk,
        trigger=body.trigger,
        deadline=body.deadline,
    )
    model_layer_db.insert_prospective_obligation(conn, obligation)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.OBLIGATION_CREATED,
            entity_type="obligation",
            entity_id=obligation.obligation_id,
            payload={"content": obligation.content, "source": obligation.source},
        ),
    )
    return obligation


@app.post("/api/sessions/{session_id}/contradictions", response_model=Contradiction)
def create_contradiction_endpoint(
    session_id: uuid.UUID,
    body: CreateContradictionRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """Table 9 -- a conversation-level incompatibility, distinct from a
    Clinical State Conflict. **Not implemented**: promoting a
    Contradiction into a formal `periop_core.models.Conflict`
    (`promoted_conflict_id`) -- see periop_core.model_layer's module
    docstring; WorkingFact/Conflict are recomputed wholesale each
    reconciliation pass (periop_core.db), so a standalone Conflict
    inserted here would be silently wiped out by the next assertion,
    which would be a real correctness bug, not a documented
    simplification. This endpoint only logs the Contradiction itself."""
    _get_session_or_404(conn, session_id)
    try:
        contradiction = Contradiction(
            session_id=session_id,
            description=body.description,
            involved_ids=body.involved_ids,
            status=body.status,
        )
    except ValueError as exc:
        # e.g. fewer than two involved_ids (Table 9 invariant).
        raise HTTPException(status_code=422, detail=str(exc)) from None
    model_layer_db.insert_contradiction(conn, contradiction)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.CONTRADICTION_LOGGED,
            entity_type="contradiction",
            entity_id=contradiction.contradiction_id,
            payload={"description": contradiction.description, "involved_ids": [str(i) for i in contradiction.involved_ids]},
        ),
    )
    return contradiction


@app.post("/api/sessions/{session_id}/uncertainties", response_model=Uncertainty)
def create_uncertainty_endpoint(
    session_id: uuid.UUID,
    body: CreateUncertaintyRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """Table 9 -- an explicit unresolved ambiguity/missing-value/
    uncertain interpretation, deliberately distinct from a negative
    finding. See periop_core.model_layer.Uncertainty's docstring."""
    _get_session_or_404(conn, session_id)
    concept = None
    if body.concept_code:
        labels = default_concept_labels()
        concept_label = labels.get(body.concept_code, {}).get("concept", body.concept_code)
        concept = ConceptReference(
            original_text=body.concept_text or concept_label, code=body.concept_code
        )
    uncertainty = Uncertainty(
        session_id=session_id,
        concept=concept,
        description=body.description,
        kind=body.kind,
    )
    model_layer_db.insert_uncertainty(conn, uncertainty)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.UNCERTAINTY_LOGGED,
            entity_type="uncertainty",
            entity_id=uncertainty.uncertainty_id,
            payload={"description": uncertainty.description, "kind": uncertainty.kind},
        ),
    )
    return uncertainty


@app.post("/api/sessions/{session_id}/causal-hypotheses", response_model=CausalHypothesis)
def create_causal_hypothesis_endpoint(
    session_id: uuid.UUID,
    body: CreateCausalHypothesisRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """Table 9 / 6A.10 -- a provisional cause-effect explanation. Kept
    distinct from the standalone causal-ECD calculator
    (POST /api/tools/causal-ecd): this persists an actual session-scoped
    CausalHypothesis row; the calculator is just Shannon-entropy maths
    over a prior/likelihoods the caller supplies."""
    _get_session_or_404(conn, session_id)
    try:
        causal = CausalHypothesis(
            session_id=session_id,
            cause=body.cause,
            effect=body.effect,
            supporting_evidence=body.supporting_evidence,
            alternatives=body.alternatives,
            confidence=body.confidence,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    model_layer_db.insert_causal_hypothesis(conn, causal)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.CAUSAL_HYPOTHESIS_CREATED,
            entity_type="causal_hypothesis",
            entity_id=causal.causal_id,
            payload={"cause": causal.cause, "effect": causal.effect, "confidence": causal.confidence},
        ),
    )
    return causal


@app.post(
    "/api/sessions/{session_id}/causal-hypotheses/{causal_id}/status",
    response_model=CausalHypothesis,
)
def update_causal_hypothesis_status_endpoint(
    session_id: uuid.UUID,
    causal_id: uuid.UUID,
    body: UpdateCausalHypothesisStatusRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """6A.10 -- moves a CausalHypothesis along CausalRelationStatus (e.g.
    DISCRIMINATED once a discriminating question has been asked, or
    ADJUDICATED once a clinician has reached a judgement). Reaching
    ADJUDICATED without `adjudicated_by` fails with 422 -- the object's
    own validator, not a hand-written check here: 'causal hypotheses do
    not become authoritative causal assertions without clinician
    adjudication'."""
    _get_session_or_404(conn, session_id)
    try:
        causal = model_layer_db.get_causal_hypothesis(conn, causal_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"CausalHypothesis {causal_id} not found") from None

    try:
        updated = CausalHypothesis(
            **{
                **causal.model_dump(),
                "status": body.status,
                "adjudicated_by": body.adjudicated_by,
            }
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    model_layer_db.update_causal_hypothesis_status(conn, updated)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.CAUSAL_HYPOTHESIS_STATUS_CHANGED,
            entity_type="causal_hypothesis",
            entity_id=causal_id,
            payload={"status": updated.status.value, "adjudicated_by": updated.adjudicated_by},
        ),
    )
    return updated


@app.post("/api/sessions/{session_id}/repairs", response_model=RepairRequirement)
def create_repair_endpoint(
    session_id: uuid.UUID,
    body: CreateRepairRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """v1.1 §6A.15 -- 'repair is mandatory when material misunderstanding
    is detected' and 'deferral creates an obligation when the issue
    remains relevant'. Constructing a DEFERRED RepairRequirement without
    a reason and a linked obligation fails with 422 (the pydantic
    validator on RepairRequirement itself, not a hand-written check
    here) -- `create_obligation` lets the caller supply that obligation's
    fields in the same request rather than needing two round-trips."""
    _get_session_or_404(conn, session_id)

    obligation_id = body.obligation_id
    if body.create_obligation is not None:
        obligation = ProspectiveObligation(
            session_id=session_id,
            content=body.create_obligation.content,
            source=body.create_obligation.source,
            priority=body.create_obligation.priority,
            risk=body.create_obligation.risk,
            trigger=body.create_obligation.trigger,
            deadline=body.create_obligation.deadline,
        )
        model_layer_db.insert_prospective_obligation(conn, obligation)
        obligation_id = obligation.obligation_id

    try:
        repair = RepairRequirement(
            session_id=session_id,
            repair_type=body.repair_type,
            description=body.description,
            materiality=body.materiality,
            status=body.status,
            ai_self_repair=body.ai_self_repair,
            deferred_reason=body.deferred_reason,
            obligation_id=obligation_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    model_layer_db.insert_repair_requirement(conn, repair)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.REPAIR_CREATED,
            entity_type="repair",
            entity_id=repair.repair_id,
            payload={"repair_type": repair.repair_type.value, "materiality": repair.materiality.value},
        ),
    )
    return repair


@app.post("/api/sessions/{session_id}/repairs/{repair_id}/resolve", response_model=RepairRequirement)
def resolve_repair_endpoint(
    session_id: uuid.UUID,
    repair_id: uuid.UUID,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    _get_session_or_404(conn, session_id)
    try:
        repair = model_layer_db.get_repair_requirement(conn, repair_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Repair {repair_id} not found") from None

    resolved = repair.model_copy(update={"status": RepairStatus.REPAIRED})
    model_layer_db.update_repair_requirement(conn, resolved)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.REPAIR_RESOLVED,
            entity_type="repair",
            entity_id=repair_id,
            payload={},
        ),
    )
    return resolved


@app.post(
    "/api/sessions/{session_id}/psychological-safety/signal",
    response_model=PsychologicalSafetyState,
)
def apply_psychological_safety_signal_endpoint(
    session_id: uuid.UUID,
    body: PsychologicalSafetySignalRequest,
    conn: psycopg.Connection = Depends(get_conn),
    current_user: User = Depends(require_auth),
):
    """v1.1 §6A.7. See periop_core.psychological_safety's module
    docstring before treating the result as anything more than a bounded,
    inspectable heuristic."""
    _get_session_or_404(conn, session_id)
    current = model_layer_db.get_psychological_safety_state(conn, session_id)
    if current is None:
        current = initial_ps_state(session_id)
    try:
        updated = update_ps_state(current, body.signal_names)
    except KeyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    model_layer_db.upsert_psychological_safety_state(conn, updated)
    audit_db.append_event(
        conn,
        AuditEvent(
            session_id=session_id,
            event_type=AuditEventType.PSYCHOLOGICAL_SAFETY_SIGNAL_APPLIED,
            entity_type="psychological_safety",
            entity_id=session_id,
            payload={"signal_names": body.signal_names, "estimate": updated.estimate},
        ),
    )
    return updated


@app.post("/api/sessions/{session_id}/humour/check", response_model=HumourCheckResponse)
def check_humour_endpoint(session_id: uuid.UUID, body: HumourCheckRequest):
    """v1.1 §6A.8. Stateless -- nothing is persisted; this just runs the
    permission gate against the supplied context. `feature_enabled`
    defaults to False (Table 13: off by default until evaluated)."""
    permitted, reasons = is_humour_permitted(HumourContext(**body.model_dump()))
    return HumourCheckResponse(permitted=permitted, reasons=reasons)


@app.post("/api/tools/causal-ecd", response_model=CausalEcdResponse)
def causal_ecd_endpoint(body: CausalEcdRequest):
    """v1.1 §6A.10 -- a standalone calculator over the real
    Shannon-entropy machinery in periop_core.causal_reasoning, not tied
    to any session's stored CausalHypothesis rows. Useful for exploring
    what makes a question discriminating without needing a full
    likelihood model wired up to real clinical data."""
    try:
        prior_entropy = entropy(body.prior)
        ecd = expected_clinical_discrimination(body.prior, body.likelihoods)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return CausalEcdResponse(
        prior_entropy=prior_entropy,
        expected_posterior_entropy=prior_entropy - ecd,
        ecd=ecd,
    )


@app.post("/api/tools/attention-working-set", response_model=AttentionWorkingSetResponse)
def attention_working_set_endpoint(body: AttentionWorkingSetRequest):
    """v1.1 §6A.5 -- a standalone calculator over the real deterministic
    scoring in periop_core.attention, not tied to any session's stored
    objects. Deliberately NOT derived from real hypotheses/propositions/
    obligations: that would mean inventing a risk/clinical-value scoring
    function the spec doesn't define for arbitrary conversational
    objects (the same kind of judgement call reconciliation's
    fitness-based tie-breaking was declined for -- see README).
    Useful for exploring how the weighted-sum ranking and the
    risk-based forced-inclusion rule (6A.5: 'high-risk unresolved
    obligations remain persistent until resolved or handed off') behave
    on a caller-supplied candidate set."""
    if body.max_size < 0:
        raise HTTPException(status_code=422, detail="max_size must be >= 0")
    try:
        candidates = [
            AttentionCandidate(item=c.label, factors=AttentionFactors(**c.factors.model_dump()))
            for c in body.candidates
        ]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    result = select_working_set(candidates, max_size=body.max_size)
    ranked = sorted(
        ((c, result.scores[id(c.item)]) for c in candidates),
        key=lambda pair: pair[1],
        reverse=True,
    )
    return AttentionWorkingSetResponse(
        working_set=result.working_set,
        forced_inclusions=result.forced_inclusions,
        candidates=[
            AttentionCandidateResult(
                label=c.item,
                score=score,
                in_working_set=c.item in result.working_set,
                forced_inclusion=c.item in result.forced_inclusions,
            )
            for c, score in ranked
        ],
    )


def _get_session_or_404(conn: psycopg.Connection, session_id: uuid.UUID) -> Session:
    try:
        return db.get_session(conn, session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found") from None


# Fixed namespace for deterministic ConflictReview ids -- see
# _conflict_review_id below and ConflictReview's docstring on why the id
# must be stable across recomputes rather than minted fresh each time.
_CONFLICT_REVIEW_NAMESPACE = uuid.UUID("5b6e4f0a-5e8b-4f1a-9b3a-4c7b1f6d2a10")


def _conflict_review_id(session_id: uuid.UUID, assertion_ids: list[uuid.UUID]) -> uuid.UUID:
    key = str(session_id) + ":" + ",".join(sorted(str(a) for a in assertion_ids))
    return uuid.uuid5(_CONFLICT_REVIEW_NAMESPACE, key)


def _log_new_conflict_reviews(
    conn: psycopg.Connection,
    session_id: uuid.UUID,
    conflicts: list,
    assertions: list[Assertion],
) -> None:
    """For every Conflict this reconciliation pass produced, log a durable
    ConflictReview the first time this exact disagreeing-assertion-set is
    seen -- never touching one that already exists, so a clinician's
    resolution is never overwritten by the next recompute. See
    ConflictReview's docstring for why this can't just be a field on
    Conflict itself."""
    assertions_by_id = {a.assertion_id: a for a in assertions}
    for conflict in conflicts:
        review_id = _conflict_review_id(session_id, conflict.assertion_ids)
        try:
            conflict_review_db.get_conflict_review(conn, review_id)
            continue
        except KeyError:
            pass

        sides = []
        concept = None
        for assertion_id in conflict.assertion_ids:
            assertion = assertions_by_id.get(assertion_id)
            if assertion is None:
                continue
            concept = concept or assertion.concept
            sides.append(
                ConflictReviewSide(
                    assertion_id=assertion.assertion_id,
                    source_type=assertion.source.source_type,
                    speaker=assertion.source.speaker,
                    value=assertion.value,
                    original_text=assertion.concept.original_text,
                    recorded_at=assertion.assertion_time,
                )
            )
        if concept is None or len(sides) < 2:
            continue

        review = ConflictReview(
            review_id=review_id,
            session_id=session_id,
            conflict_id=conflict.conflict_id,
            concept=concept,
            sides=sides,
        )
        conflict_review_db.insert_conflict_review(conn, review)
        audit_db.append_event(
            conn,
            AuditEvent(
                session_id=session_id,
                event_type=AuditEventType.CONFLICT_REVIEW_CREATED,
                entity_type="conflict_review",
                entity_id=review.review_id,
                payload={"concept_code": concept.code, "sides": len(sides)},
            ),
        )


def _recompute_and_summarise(conn: psycopg.Connection, session_id: uuid.UUID) -> SessionSummary:
    """Re-run reconciliation and gap evaluation over the session's full
    assertion history and persist the (recomputed, not accumulated --
    see periop_core.db module docstring) derived state."""
    # The recompute deletes and re-inserts the session's derived rows, so
    # two concurrent requests for one session would trample each other
    # (FK violations). Serialise per session until this transaction ends.
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(session_id),))
    session = db.get_session(conn, session_id)
    requirements = default_requirements()
    labels = default_concept_labels()

    assertions = db.list_assertions(conn, session_id)
    facts, conflicts = reconcile(assertions)
    db.replace_reconciliation_state(conn, session_id, facts, conflicts)
    _log_new_conflict_reviews(conn, session_id, conflicts, assertions)

    working_facts_by_requirement = {
        fact.concept.code: fact for fact in facts if fact.concept.code in requirements
    }
    not_applicable = {
        child: [a for p in sorted(parents) for a in working_facts_by_requirement[p].supporting_assertion_ids]
        for child, parents in skip_map.skipped_children(
            skip_map.approved_skip_rules(), negated_concepts(facts, assertions)
        ).items()
    }
    states = evaluate_requirements(session_id, requirements, working_facts_by_requirement, not_applicable)
    gaps = compute_gaps(states, requirements)
    gaps_by_state: dict[uuid.UUID, list] = {}
    for gap in gaps:
        gaps_by_state.setdefault(gap.requirement_state_id, []).append(gap)
    db.replace_requirement_states_and_gaps(conn, session_id, states, gaps_by_state)

    state_by_id = {s.requirement_state_id: s for s in states}
    gaps_with_labels = []
    for gap in sorted(gaps, key=lambda g: g.priority_score, reverse=True):
        req_state = state_by_id[gap.requirement_state_id]
        label = labels.get(req_state.requirement_id, {})
        gaps_with_labels.append(
            GapWithLabel(
                gap=gap,
                requirement_id=req_state.requirement_id,
                domain=label.get("domain"),
                concept=label.get("concept"),
            )
        )

    tasks = db.list_tasks(conn, session_id)
    agenda_items = db.list_agenda_items(conn, session_id)

    # v1.1 Model Layer state -- see periop_core.model_layer_db. Not
    # recomputed like facts/gaps above (nothing derives these from
    # assertions yet; there's no Orchestrator), just read back as-is.
    hypotheses = model_layer_db.list_conversational_hypotheses(conn, session_id)
    propositions = model_layer_db.list_grounded_propositions(conn, session_id)
    obligations = model_layer_db.list_prospective_obligations(conn, session_id)
    repairs = model_layer_db.list_repair_requirements(conn, session_id)
    contradictions = model_layer_db.list_contradictions(conn, session_id)
    uncertainties = model_layer_db.list_uncertainties(conn, session_id)
    causal_hypotheses = model_layer_db.list_causal_hypotheses(conn, session_id)
    psychological_safety = model_layer_db.get_psychological_safety_state(conn, session_id)
    conflict_reviews = conflict_review_db.list_conflict_reviews(conn, session_id)

    closure = evaluate_closure(
        open_tasks=tasks,
        agenda_items=agenda_items,
        conflicts=conflicts,
        repair_requirements=repairs,
        conflict_reviews=conflict_reviews,
    )

    return SessionSummary(
        session=session,
        working_facts=facts,
        conflicts=conflicts,
        conflict_reviews=conflict_reviews,
        requirement_states=states,
        gaps=gaps_with_labels,
        tasks=tasks,
        agenda_items=agenda_items,
        closure_preview=ClosurePreview(
            outcome=closure.outcome,
            blocking_reasons=closure.blocking_reasons,
            open_action_reasons=closure.open_action_reasons,
        ),
        hypotheses=hypotheses,
        propositions=propositions,
        obligations=obligations,
        repairs=repairs,
        contradictions=contradictions,
        uncertainties=uncertainties,
        causal_hypotheses=causal_hypotheses,
        psychological_safety=psychological_safety,
    )


# Serve the built frontend (see Dockerfile) if present. Mounted last so it
# never shadows the /api/* routes registered above -- Starlette matches
# routes in registration order. Absent in plain local API-only dev (Vite's
# own dev server + proxy serves the frontend instead), so this is guarded
# rather than assumed.
_frontend_dist = os.environ.get(
    "PERIOP_FRONTEND_DIST",
    str(pathlib.Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"),
)


class _FrontendFiles(StaticFiles):
    """The built UI. index.html must never be cached, or browsers keep
    showing the old version after a deploy; the files it loads have a
    content hash in their names (Vite), so they can be cached for good."""

    async def get_response(self, path, scope):
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            # /patient, /staff, /engine are screens of the one-page app.
            if exc.status_code != 404 or path.startswith(("assets/", "api/")) or "." in path.rsplit("/", 1)[-1]:
                raise
            response = await super().get_response("index.html", scope)
        if path.startswith("assets/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response


if os.path.isdir(_frontend_dist):
    app.mount("/", _FrontendFiles(directory=_frontend_dist, html=True), name="frontend")
