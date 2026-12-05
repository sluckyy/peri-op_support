from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from periop_core.enums import (
    AssertionState,
    CausalRelationStatus,
    Certainty,
    ContradictionStatus,
    EpistemicLevel,
    Materiality,
    Modality,
    RepairStatus,
    RepairType,
    Salience,
    SessionStatus,
    Speaker,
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
from periop_core.models import (
    Conflict,
    ConflictReview,
    InformationGap,
    OpenTask,
    PatientAgendaItem,
    RequirementState,
    Session,
    WorkingFact,
)
from periop_core.safety import ClosureOutcome


class CreateSessionRequest(BaseModel):
    subject_ref: str
    encounter_ref: str | None = None
    procedure_context: dict[str, Any] = {}

    age_years: int | None = None
    age_source: str = "self_declared"
    is_obstetric_procedure: bool | None = False
    is_obstetric_source: str = "self_declared"
    is_emergency_listing: bool | None = False
    is_emergency_source: str = "self_declared"


class SessionRejectedResponse(BaseModel):
    reasons: list[str]


class AddAssertionRequest(BaseModel):
    """Demo shortcut -- see periop_api/__init__.py docstring. In the real
    system this is never a direct client-facing endpoint; assertions come
    only from validated LLM extraction over a patient Turn."""

    concept_code: str  # Clinical Dataset Concept_ID, e.g. "ALL-003"
    concept_text: str | None = None  # defaults to the dataset's concept label
    value: Any | None = None
    assertion_state: AssertionState
    certainty: Certainty = Certainty.EXPLICIT
    source_type: str  # e.g. "PATIENT", "EMR", "PROXY"
    speaker: Speaker = Speaker.PATIENT
    # Demo-only: lets the form backdate an assertion to exercise
    # reconciliation's freshness assessment (step 3). The real system
    # would derive this from Assertion.event_time / the actual conversation
    # turn timestamp, never a client-supplied field -- see periop_api's
    # module docstring on demo shortcuts.
    assertion_time: datetime | None = None


class AssertionRecordedResponse(BaseModel):
    """Deliberately NOT SessionSummary: add_assertion_endpoint is
    patient-facing and unauthenticated (see periop_core.auth / the
    README's auth row), so its response must never leak the clinical
    summary (gaps, conflicts, Model Layer state) to an unauthenticated
    caller -- that's exactly the access boundary require_auth exists to
    enforce elsewhere. Viewing the resulting summary requires logging in
    and calling GET .../summary."""

    session_id: uuid.UUID
    assertion_id: uuid.UUID
    recorded: bool = True
    # Approved urgent safety text (ESC-001) if this answer newly raised an
    # URGENT escalation -- the one piece of clinical content a patient sees.
    safety_message: str | None = None


class InterviewProgress(BaseModel):
    """How far through the interview the patient is. Estimates assume the
    rest is answered "no" (the shortest route), so they only ever err
    towards "nearly done" by the few follow-ups a "yes" adds."""

    topic: str  # spoken name, e.g. "your breathing"
    topic_number: int
    topic_count: int
    questions_left: int  # turns, counting the current one
    minutes_left: int
    percent: int


class InterviewQuestion(BaseModel):
    """One question for the patient. Patient-facing, so carries only what
    is needed to ask it -- never gaps, facts or other clinical state."""

    action_id: uuid.UUID
    concept_id: str  # the first (or only) concept asked
    concept_ids: list[str] = []  # every concept in a checklist
    question: str
    reask: bool = False
    going_back: bool = False  # re-asking the previous question to change its answer
    progress: InterviewProgress | None = None


class InterviewNextResponse(BaseModel):
    done: bool
    next: InterviewQuestion | None = None
    resumed: bool = False  # the question that was waiting when the patient left


class InterviewBackRequest(BaseModel):
    action_id: uuid.UUID  # the question currently being asked
    modality: Modality = Modality.TEXT


class InterviewAnswerRequest(BaseModel):
    action_id: uuid.UUID
    transcript: str = Field(min_length=1, max_length=2000)
    modality: Modality = Modality.TEXT
    stt_confidence: float | None = Field(default=None, ge=0, le=1)


class InterviewAnswerResponse(BaseModel):
    """Same access rule as AssertionRecordedResponse: says whether the
    answer was recorded, never what the clinical state now is."""

    recorded: bool
    done: bool
    next: InterviewQuestion | None = None
    safety_message: str | None = None


class ResolveTaskRequest(BaseModel):
    note: str = Field(min_length=1, max_length=2000)


class GapWithLabel(BaseModel):
    gap: InformationGap
    requirement_id: str
    domain: str | None = None
    concept: str | None = None


class ClosurePreview(BaseModel):
    outcome: ClosureOutcome
    blocking_reasons: list[str]
    open_action_reasons: list[str]


class SessionSummary(BaseModel):
    session: Session
    working_facts: list[WorkingFact]
    conflicts: list[Conflict]
    conflict_reviews: list[ConflictReview] = []
    requirement_states: list[RequirementState]
    gaps: list[GapWithLabel]
    tasks: list[OpenTask]
    agenda_items: list[PatientAgendaItem]
    closure_preview: ClosurePreview
    # v1.1 Model Layer (§6A) -- see periop_core.model_layer
    hypotheses: list[ConversationalHypothesis] = []
    propositions: list[GroundedProposition] = []
    obligations: list[ProspectiveObligation] = []
    repairs: list[RepairRequirement] = []
    contradictions: list[Contradiction] = []
    uncertainties: list[Uncertainty] = []
    causal_hypotheses: list[CausalHypothesis] = []
    psychological_safety: PsychologicalSafetyState | None = None


class ConceptOption(BaseModel):
    concept_id: str
    domain: str
    concept: str
    patient_question: str
    requirement_class: str


# ============================================================
# v1.1 Model Layer (§6A) request/response schemas
# ============================================================


class CreateHypothesisRequest(BaseModel):
    content: str
    epistemic_level: EpistemicLevel = EpistemicLevel.L2_PRAGMATIC_INTERPRETATION
    supporting_observations: list[str] = []
    confidence: float | None = None


class PromoteHypothesisRequest(BaseModel):
    target_level: EpistemicLevel = EpistemicLevel.L4_PATIENT_GROUNDED
    grounding_evidence: list[str]
    has_clinician_adjudication: bool = False


class PromoteHypothesisResponse(BaseModel):
    hypothesis: ConversationalHypothesis
    proposition: GroundedProposition


class PromotionRejectedResponse(BaseModel):
    reasons: list[str]


class CreateUncertaintyRequest(BaseModel):
    """Table 9: an explicit unresolved ambiguity/missing-value/uncertain
    interpretation -- deliberately not a negative finding. See
    periop_core.model_layer.Uncertainty's docstring."""

    description: str
    kind: str = "AMBIGUITY"  # AMBIGUITY | MISSING_VALUE | UNCERTAIN_INTERPRETATION
    concept_code: str | None = None
    concept_text: str | None = None


class CreateContradictionRequest(BaseModel):
    """Table 9: incompatible assertions/interpretations, distinct from a
    Clinical State Conflict -- see periop_core.model_layer's module
    docstring. `involved_ids` holds the hypothesis/proposition/
    assertion IDs that don't fit together (at least two, enforced by
    Contradiction itself)."""

    description: str
    involved_ids: list[uuid.UUID]
    status: ContradictionStatus = ContradictionStatus.OPEN


class CreateObligationRequest(BaseModel):
    content: str
    source: str
    priority: Salience = Salience.MODERATE
    risk: Salience = Salience.MODERATE
    trigger: str | None = None
    deadline: datetime | None = None


class CreateRepairRequest(BaseModel):
    repair_type: RepairType
    description: str
    materiality: Materiality
    status: RepairStatus = RepairStatus.OPEN
    ai_self_repair: bool = False
    deferred_reason: str | None = None
    obligation_id: uuid.UUID | None = None
    # Convenience: create-and-link an obligation in the same call rather
    # than requiring the client to call the obligations endpoint first,
    # get an id back, then call this one. If both `obligation_id` and
    # `create_obligation` are given, `create_obligation` wins.
    create_obligation: CreateObligationRequest | None = None


class RepairValidationErrorResponse(BaseModel):
    message: str


class CorrectPropositionRequest(BaseModel):
    """6A.4 correction propagation: replace a GroundedProposition's
    content with corrected content, grounded by new evidence. The
    original is marked superseded_by the replacement; anything that
    cited the original as evidence becomes a mandatory RepairRequirement
    -- see periop_core.model_layer_gate."""

    content: str
    grounding_evidence: list[str]


class CorrectPropositionResponse(BaseModel):
    original: GroundedProposition
    replacement: GroundedProposition
    repair: RepairRequirement
    dependents_found: int


class CreateCausalHypothesisRequest(BaseModel):
    """Table 9 / 6A.10: a provisional cause-effect explanation, distinct
    from an established causal assertion -- see
    periop_core.model_layer.CausalHypothesis's docstring."""

    cause: str
    effect: str
    supporting_evidence: list[str] = []
    alternatives: list[str] = []
    confidence: float


class UpdateCausalHypothesisStatusRequest(BaseModel):
    """Moves a CausalHypothesis along CausalRelationStatus. Reaching
    ADJUDICATED without `adjudicated_by` is rejected with 422 by
    CausalHypothesis's own validator, not a hand-written check here --
    'causal hypotheses do not become authoritative causal assertions
    without clinician adjudication' (6A.10)."""

    status: CausalRelationStatus
    adjudicated_by: str | None = None


class ResolveConflictReviewRequest(BaseModel):
    """Moves a ConflictReview out of OPEN. RECONCILED without a
    resolved_value, or either status without a rationale, is rejected
    with 422 by ConflictReview's own validator -- see its docstring on
    why a resolution is never optional once a status transition is
    requested. `resolved_by` is NOT a request field: it's taken from
    the authenticated caller (require_auth), never client-supplied --
    see periop_core.auth."""

    status: ContradictionStatus  # RECONCILED or ESCALATED; enforced in the endpoint
    rationale: str
    resolved_value: Any | None = None


class PsychologicalSafetySignalRequest(BaseModel):
    signal_names: list[str]


class HumourCheckRequest(BaseModel):
    feature_enabled: bool = False
    proposed_target: str = "self"
    high_distress: bool = False
    serious_safety_disclosure_active: bool = False
    conflict_present: bool = False
    bereavement_context: bool = False
    receptivity_known: bool = False
    implies_incompetence: bool = False


class HumourCheckResponse(BaseModel):
    permitted: bool
    reasons: list[str]


class CausalEcdRequest(BaseModel):
    prior: dict[str, float]
    likelihoods: dict[str, dict[str, float]]


class CausalEcdResponse(BaseModel):
    prior_entropy: float
    expected_posterior_entropy: float
    ecd: float


class AttentionFactorsInput(BaseModel):
    """periop_core.attention.AttentionFactors, as request fields -- all
    in [0, 1] (enforced by AttentionFactors itself, not duplicated here).
    `topic_distance` is a cost, subtracted rather than boosting the score."""

    risk: float = 0.0
    uncertainty: float = 0.0
    clinical_value: float = 0.0
    patient_salience: float = 0.0
    emotion: float = 0.0
    goal_relevance: float = 0.0
    deadline_proximity: float = 0.0
    trigger_match: float = 0.0
    topic_distance: float = 0.0
    recency: float = 0.0


class AttentionCandidateInput(BaseModel):
    label: str
    factors: AttentionFactorsInput


class AttentionWorkingSetRequest(BaseModel):
    candidates: list[AttentionCandidateInput]
    max_size: int = 5


class AttentionCandidateResult(BaseModel):
    label: str
    score: float
    in_working_set: bool
    forced_inclusion: bool


class AttentionWorkingSetResponse(BaseModel):
    working_set: list[str]
    forced_inclusions: list[str]
    candidates: list[AttentionCandidateResult]  # all candidates, ranked by score descending


# ============================================================
# Staff authentication -- see periop_core.auth
# ============================================================


class RegisterRequest(BaseModel):
    username: str
    password: str  # hashed server-side (periop_core.auth.hash_password); never stored/returned raw


class LoginRequest(BaseModel):
    username: str
    password: str


class UserPublic(BaseModel):
    """A User, with password_hash deliberately omitted."""

    user_id: uuid.UUID
    username: str
    created_at: datetime


class LoginResponse(BaseModel):
    token: str
    user: UserPublic
    expires_at: datetime


class SessionOverview(BaseModel):
    """One row of the clinician dashboard's session list (staff only)."""

    session_id: uuid.UUID
    subject_ref: str
    status: SessionStatus
    created_at: datetime
    last_activity: datetime
    answers: int
    questions_asked: int
    critical_alerts: int
    urgent_alerts: int
    last_signed_off: datetime | None = None  # latest clinician sign-off of the summary


class TranscriptTurn(BaseModel):
    """What was said, in order (staff only)."""

    speaker: Speaker
    content: str
    modality: Modality
    occurred_at: datetime
    safety_message: bool = False


class ReviewSummaryRequest(BaseModel):
    """Sign off the summary you were shown (its `fingerprint`)."""

    fingerprint: str = Field(min_length=1, max_length=64)
    note: str | None = Field(default=None, max_length=1000)
