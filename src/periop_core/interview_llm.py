"""The two bounded LLM calls behind the conversational interviewer
(Full Spec §10.2), each wrapped in a deterministic validator:

- LLM-001 turn extraction: patient words -> a *candidate* answer for the
  one concept that was asked. Clinical authority: none. The concept is
  pinned by the caller, never chosen by the model, and nothing reaches
  the assertion store without passing `validate_candidate`.
- LLM-003 question realisation: an InterviewAction's patient question ->
  natural spoken phrasing. Input is the action contract only (no clinical
  facts). Any validator failure or API error falls back to the dataset's
  question verbatim, so this path never blocks the interview.

Extraction failures fail closed (InterviewerUnavailable) -> the API
returns 503 and the UI drops to the manual form, per the addendum's
"single provider, fail-closed to human handoff".
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Protocol

import anthropic
from pydantic import BaseModel, ValidationError

from periop_core.enums import AssertionState, Certainty

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
PROMPT_VERSION = "interview-0.2.0"
MAX_QUESTION_CHARS = 300

# Models that accept server-side refusal fallback in its "default" form.
_FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-fable-5-1", "claude-sonnet-5-5"}
_FALLBACK_BETA = "server-side-fallback-2026-07-01"

# LLM-003 must never stray into clinician-owned territory (spec §1: the
# system never declares a patient fit/cleared/safe, never diagnoses).
PROHIBITED_PHRASES = (
    "diagnos",
    "fit for surgery",
    "safe for surgery",
    "safe to proceed",
    "cleared for",
    "you should stop",
    "you should start",
    "don't worry",
    "nothing to worry",
)


def llm_model() -> str:
    return os.environ.get("PERIOP_LLM_MODEL", DEFAULT_MODEL)


class InterviewerUnavailable(RuntimeError):
    """The extraction call could not produce a valid candidate after one
    schema retry (or the API is unreachable / refused). Fail closed."""


class _MessagesAPI(Protocol):
    def create(self, **kwargs: Any) -> Any: ...


class _BetaAPI(Protocol):
    messages: _MessagesAPI


class LLMClient(Protocol):
    beta: _BetaAPI


# ---------------------------------------------------------------- LLM-001

class ExtractionCandidate(BaseModel):
    answered: bool
    assertion_state: AssertionState
    value: str
    explicit: bool
    needs_clarification: bool


_EXTRACTION_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "answered": {"type": "boolean"},
        "assertion_state": {"type": "string", "enum": [s.value for s in AssertionState]},
        "value": {"type": "string"},
        "explicit": {"type": "boolean"},
        "needs_clarification": {"type": "boolean"},
    },
    "required": ["answered", "assertion_state", "value", "explicit", "needs_clarification"],
    "additionalProperties": False,
}

_EXTRACTION_SYSTEM = """\
You interpret one spoken answer from a patient during a pre-operative \
health questionnaire. You are given the single question that was asked, \
what it means clinically, and a transcript of the patient's reply (speech \
recognition may contain small errors). Return a candidate answer for that \
question only. You are not making clinical decisions; a clinician reviews \
everything.

Fields:
- answered: true if the reply actually addresses the question (including \
"I don't know" or "I'd rather not say"); false if it is off-topic, a \
question back, or unintelligible.
- assertion_state: AFFIRMED (yes / the thing is present / a concrete \
answer was given), NEGATED (clearly no / absent), UNCERTAIN (patient is \
unsure or hedging), UNKNOWN (patient says they don't know), DECLINED \
(patient chooses not to answer), CONDITIONAL (only under some \
circumstances, e.g. "only when I climb stairs").
- value: a short, faithful paraphrase of the substance of the answer in \
plain clinical English (for free-text questions this is the answer \
itself, e.g. "left knee replacement"; for yes/no questions add any \
detail given, or empty string if none). Never add facts the patient did \
not say.
- explicit: true if the patient stated it directly; false if you had to \
infer it.
- needs_clarification: true if the reply is too ambiguous to record and \
the question should be asked again.

Hard rules: uncertainty is never converted into a negative. If the \
patient is unsure, use UNCERTAIN or UNKNOWN, not NEGATED. If answered is \
false, set needs_clarification to true."""


@dataclass(frozen=True)
class ValidatedAnswer:
    concept_code: str
    assertion_state: AssertionState
    value: str | None
    certainty: Certainty


def structured_call(client: LLMClient, *, system: str, user: str, schema: dict[str, object],
                    max_tokens: int, effort: str = "low") -> dict[str, Any]:
    """One structured-output call. Raises InterviewerUnavailable on API
    errors or refusal; raises ValueError on unparseable output (so the
    caller can apply its own retry/fallback policy)."""
    model = llm_model()
    kwargs: dict[str, Any] = dict(
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
    )
    if model in _FALLBACK_MODELS:
        kwargs["betas"] = [_FALLBACK_BETA]
        kwargs["fallbacks"] = "default"
    try:
        response = client.beta.messages.create(**kwargs)
    except anthropic.APIStatusError as exc:
        log.warning("interviewer LLM call failed: HTTP %s (request %s)", exc.status_code,
                    getattr(exc, "request_id", None))
        raise InterviewerUnavailable(f"LLM API error {exc.status_code}") from exc
    except anthropic.APIConnectionError as exc:
        log.warning("interviewer LLM unreachable: %s", exc)
        raise InterviewerUnavailable("LLM API unreachable") from exc

    if response.stop_reason == "refusal":
        raise InterviewerUnavailable("LLM declined the request")
    if response.stop_reason == "max_tokens":
        raise ValueError("output truncated at max_tokens")
    text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), None)
    if text is None:
        raise ValueError("no text block in response")
    return json.loads(text)


def extract_answer(
    client: LLMClient | None,
    *,
    concept_label: str,
    clinical_definition: str,
    question: str,
    response_type: str,
    transcript: str,
    recent_turns: list[tuple[str, str]] | None = None,
) -> ExtractionCandidate:
    """LLM-001. `recent_turns` is bounded context as (speaker, text) pairs
    -- the caller limits it to this question's own exchange."""
    if client is None:
        raise InterviewerUnavailable("no LLM client configured (ANTHROPIC_API_KEY unset)")

    context = ""
    if recent_turns:
        context = "Earlier in this exchange:\n" + "\n".join(
            f"{speaker}: {text}" for speaker, text in recent_turns
        ) + "\n\n"
    user = (
        f"Question asked: {question}\n"
        f"Concept: {concept_label}\n"
        f"Clinical meaning: {clinical_definition or concept_label}\n"
        f"Expected response type: {response_type or 'text'}\n\n"
        f"{context}"
        f"Patient's reply (transcript): {transcript}"
    )

    last_error: Exception | None = None
    for _attempt in range(2):  # spec LLM-001 fallback: schema retry, then human/modality fallback
        try:
            raw = structured_call(client, system=_EXTRACTION_SYSTEM, user=user,
                        schema=_EXTRACTION_SCHEMA, max_tokens=4096)
            return ExtractionCandidate.model_validate(raw)
        except (ValueError, ValidationError) as exc:
            last_error = exc
            log.warning("LLM-001 output failed schema validation: %s", exc)
    raise InterviewerUnavailable("extraction output failed validation twice") from last_error


def validate_candidate(candidate: ExtractionCandidate, concept_code: str) -> ValidatedAnswer | None:
    """Deterministic gate between LLM-001 and the assertion store. Returns
    None when nothing should be recorded (unanswered / needs clarification).
    The concept is always the one the caller asked about -- the model's
    output has no field that could redirect it."""
    if not candidate.answered or candidate.needs_clarification:
        return None
    state = candidate.assertion_state
    if state in (AssertionState.UNCERTAIN, AssertionState.UNKNOWN):
        certainty = Certainty.INFERRED_LOW
    elif candidate.explicit:
        certainty = Certainty.EXPLICIT
    else:
        certainty = Certainty.INFERRED_MODERATE
    value = candidate.value.strip() or None
    return ValidatedAnswer(concept_code=concept_code, assertion_state=state,
                           value=value, certainty=certainty)


# ---------------------------------------------------------------- LLM-003

_REALISATION_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"utterance": {"type": "string"}},
    "required": ["utterance"],
    "additionalProperties": False,
}

_REALISATION_SYSTEM = """\
You are the voice of a warm, unhurried pre-operative nurse running a \
health questionnaire with a patient, out loud. Rephrase the given question \
so it sounds like natural speech. Keep its exact meaning and ask exactly \
one question, ending with a question mark. Keep it under 40 words.

The app has already said a short acknowledgement ("Okay.") after the \
patient's last answer, so do NOT start with "Thanks", "Thank you", "Great", \
"Okay" or any other acknowledgement, and never comment on what the patient \
said. If you are told the topic is changing, open with one short signpost \
for the new topic (e.g. "Now a few questions about your sleep."). \
Otherwise flow straight on from the previous question, as a person would \
("And do you...", "What about...", "Have you ever..."), and don't open the \
same way as the recent questions you are shown.

Never give medical advice, reassurance, opinions about fitness for \
surgery, or diagnoses, and never mention anything about the patient that \
is not in the question itself."""


def template_question(patient_question: str, *, reask: bool = False, new_topic: str | None = None) -> str:
    if reask:
        return f"Sorry, I didn't quite catch that. {patient_question}"
    if new_topic:
        return f"Now some questions about {new_topic}. {patient_question}"
    return patient_question


def validate_utterance(text: str) -> bool:
    stripped = text.strip()
    if not stripped or len(stripped) > MAX_QUESTION_CHARS:
        return False
    if not stripped.endswith("?") or stripped.count("?") != 1:
        return False
    lowered = stripped.lower()
    return not any(p in lowered for p in PROHIBITED_PHRASES)


def realise_question(
    client: LLMClient | None,
    *,
    patient_question: str,
    concept_label: str,
    domain: str,
    previous_recorded: bool | None,
    reask: bool = False,
    new_topic: str | None = None,
    previous_question: str | None = None,
    recent_utterances: list[str] | None = None,
) -> tuple[str, bool]:
    """LLM-003. Returns (utterance, realised_by_llm). Falls back to the
    dataset question (with a topic signpost when the topic changes) on any
    error or validator rejection. `previous_recorded` None means this is
    the opening question; False that the patient couldn't answer the last
    one and the interview is moving on."""
    fallback = template_question(patient_question, reask=reask, new_topic=new_topic)
    # A re-ask must unmistakably say the answer wasn't understood, so it
    # is always the fixed template rather than model phrasing.
    if client is None or reask:
        return fallback, False
    lines = []
    if previous_recorded is None:
        lines.append("This is the first question of the interview; open with a brief, friendly greeting.")
    elif previous_recorded is False:
        lines.append("The patient couldn't answer the previous question; move on gently without dwelling on it.")
    if previous_question:
        lines.append(f"Previous question: {previous_question}")
    if recent_utterances:
        lines.append("Recent questions (vary from these): " + " | ".join(recent_utterances[-3:]))
    if new_topic:
        lines.append(f"The topic is changing to: {new_topic}")
    else:
        lines.append(f"Same topic as before: {domain}")
    lines += [f"Concept: {concept_label}", f"Question to ask: {patient_question}"]
    try:
        raw = structured_call(client, system=_REALISATION_SYSTEM, user="\n".join(lines),
                              schema=_REALISATION_SCHEMA, max_tokens=2048)
        utterance = str(raw.get("utterance", "")).strip() if isinstance(raw, dict) else ""
    except (InterviewerUnavailable, ValueError) as exc:
        log.info("LLM-003 fell back to template: %s", exc)
        return fallback, False
    if not validate_utterance(utterance):
        log.info("LLM-003 output rejected by validator: %r", utterance)
        return fallback, False
    return utterance, True


# ------------------------------------------------- checklists (grouped yes/no)

@dataclass(frozen=True)
class ChecklistItem:
    concept_code: str
    question: str  # the dataset's patient question
    concept_label: str
    clinical_definition: str = ""


MAX_CHECKLIST_CHARS = 450
_STOPWORDS = {
    "have", "ever", "been", "told", "your", "with", "does", "do", "you", "any", "the", "are", "for",
    "had", "has", "that", "this", "from", "when", "what", "about", "currently", "anyone", "into",
}


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", text.lower()) if len(w) > 3 and w not in _STOPWORDS}


def checklist_utterance(intro: str, phrases: list[str]) -> str:
    phrases = [p.strip().rstrip("?.;,").strip() for p in phrases]
    if len(phrases) == 1:
        listed = phrases[0]
    else:
        listed = "; ".join(phrases[:-1]) + "; or " + phrases[-1]
    return f"{intro.strip().rstrip(':').strip()}: {listed}?"


def template_checklist(items: list[ChecklistItem], *, reask: bool = False, new_topic: str | None = None) -> str:
    intro = "Please tell me if any of these apply to you"
    if new_topic:
        intro = f"Now some questions about {new_topic}. {intro}"
    if reask:
        intro = f"Sorry, I didn't quite catch that. {intro}"
    return checklist_utterance(intro, [i.question[0].lower() + i.question[1:] for i in items])


_CHECKLIST_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "intro": {"type": "string"},
        "items": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["intro", "items"],
    "additionalProperties": False,
}

_CHECKLIST_SYSTEM = """\
You are the voice of a warm, unhurried pre-operative nurse running a \
health questionnaire out loud. To save the patient time, several yes/no \
questions are read as one short checklist: an intro, then the items.

Return:
- intro: one short sentence inviting the patient to say which items apply \
(e.g. "Do you have, or have you ever had, any of these"). No question \
mark. If told the topic is changing, start with a short signpost for the \
new topic (e.g. "Now a few questions about your heart."). Don't start with \
"Thanks", "Okay" or any acknowledgement; the app has already said one.
- items: exactly one short spoken phrase per question, in the same order, \
each keeping that question's exact meaning, including its timeframe \
("now", "recently", "ever") and anything it gives as an example. Plain \
words, no question marks, under 15 words each.

Never give medical advice, reassurance or diagnoses, and never add \
anything about the patient that is not in the questions."""


def validate_checklist(intro: str, phrases: list[str], items: list[ChecklistItem]) -> bool:
    if len(phrases) != len(items) or not intro.strip() or "?" in intro:
        return False
    for phrase, item in zip(phrases, items):
        if not phrase.strip() or "?" in phrase or len(phrase) > 120:
            return False
        # Each phrase must visibly be about its own question (guards
        # against a dropped, merged or reordered item).
        if not (_content_words(phrase) & (_content_words(item.question) | _content_words(item.concept_label))):
            return False
    text = checklist_utterance(intro, phrases)
    lowered = text.lower()
    return len(text) <= MAX_CHECKLIST_CHARS and not any(p in lowered for p in PROHIBITED_PHRASES)


def realise_checklist(
    client: LLMClient | None,
    items: list[ChecklistItem],
    *,
    domain: str,
    previous_recorded: bool | None,
    reask: bool = False,
    new_topic: str | None = None,
    previous_question: str | None = None,
    recent_utterances: list[str] | None = None,
) -> tuple[str, bool]:
    """LLM-003 for a checklist. Returns (utterance, realised_by_llm); falls
    back to the dataset questions read as a list."""
    fallback = template_checklist(items, reask=reask, new_topic=new_topic)
    if client is None or reask:
        return fallback, False
    lines = []
    if previous_recorded is None:
        lines.append("This is the first question of the interview; open the intro with a brief, friendly greeting.")
    elif previous_recorded is False:
        lines.append("The patient couldn't answer the previous question; move on gently without dwelling on it.")
    if previous_question:
        lines.append(f"Previous question: {previous_question}")
    if recent_utterances:
        lines.append("Recent questions (vary from these): " + " | ".join(recent_utterances[-3:]))
    lines.append(f"The topic is changing to: {new_topic}" if new_topic else f"Same topic as before: {domain}")
    lines += [f"Question {n}: {item.question}" for n, item in enumerate(items, 1)]
    try:
        raw = structured_call(client, system=_CHECKLIST_SYSTEM, user="\n".join(lines),
                              schema=_CHECKLIST_SCHEMA, max_tokens=2048)
        intro = str(raw.get("intro", "")) if isinstance(raw, dict) else ""
        phrases = [str(p) for p in raw.get("items", [])] if isinstance(raw, dict) else []
    except (InterviewerUnavailable, ValueError) as exc:
        log.info("checklist realisation fell back to template: %s", exc)
        return fallback, False
    if not validate_checklist(intro, phrases, items):
        log.info("checklist output rejected by validator: %r %r", intro, phrases)
        return fallback, False
    return checklist_utterance(intro, phrases), True


_CHECKLIST_EXTRACTION_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"item": {"type": "integer"}, **_EXTRACTION_SCHEMA["properties"]},  # type: ignore[dict-item]
                "required": ["item", *_EXTRACTION_SCHEMA["required"]],  # type: ignore[misc]
                "additionalProperties": False,
            },
        },
    },
    "required": ["items"],
    "additionalProperties": False,
}

_CHECKLIST_EXTRACTION_SYSTEM = """\
You interpret one spoken answer from a patient during a pre-operative \
health questionnaire. Several yes/no questions were read to the patient \
as one checklist. You are given each numbered question, what it means \
clinically, and a transcript of the patient's reply (speech recognition \
may contain small errors). You are not making clinical decisions; a \
clinician reviews everything.

""" + _EXTRACTION_SYSTEM[_EXTRACTION_SYSTEM.index("Fields:"):] + """

This was a checklist: return exactly one entry per numbered question \
("item" is its number), each with the fields above, judged for that item \
alone.
- "No" / "none of those" / "no to all" for the whole list: every item is \
NEGATED, explicit.
- Names some items with "only" / "just" ("just the asthma"): those are \
AFFIRMED and the rest NEGATED, explicit.
- Names some items without saying the rest don't apply ("I had a heart \
attack"): those are AFFIRMED; for every other item set answered false \
and needs_clarification true, so it is asked again on its own.
- Anything unclear about an item: answered false for that item."""


def extract_checklist(
    client: LLMClient | None,
    items: list[ChecklistItem],
    *,
    asked: str,
    transcript: str,
    recent_turns: list[tuple[str, str]] | None = None,
) -> dict[str, ExtractionCandidate]:
    """LLM-001 for a checklist: one candidate per item, keyed by the
    caller's concept codes (the model only numbers items, so it can't
    answer anything that wasn't asked). Items it leaves out, or numbers
    twice, get no candidate."""
    if client is None:
        raise InterviewerUnavailable("no LLM client configured (ANTHROPIC_API_KEY unset)")
    context = ""
    if recent_turns:
        context = "Earlier in this exchange:\n" + "\n".join(f"{s}: {t}" for s, t in recent_turns) + "\n\n"
    numbered = "\n".join(
        f"{n}. {item.question} (concept: {item.concept_label}; clinical meaning: "
        f"{item.clinical_definition or item.concept_label})"
        for n, item in enumerate(items, 1)
    )
    user = (f"What the patient heard: {asked}\n\nQuestions:\n{numbered}\n\n{context}"
            f"Patient's reply (transcript): {transcript}")
    last_error: Exception | None = None
    for _attempt in range(2):
        try:
            raw = structured_call(client, system=_CHECKLIST_EXTRACTION_SYSTEM, user=user,
                                  schema=_CHECKLIST_EXTRACTION_SCHEMA, max_tokens=4096)
            entries = raw["items"] if isinstance(raw, dict) else None
            if not isinstance(entries, list):
                raise ValueError("no items array")
            by_number: dict[int, list[ExtractionCandidate]] = {}
            for entry in entries:
                number = entry.get("item") if isinstance(entry, dict) else None
                candidate = ExtractionCandidate.model_validate(
                    {k: v for k, v in entry.items() if k != "item"})
                by_number.setdefault(number, []).append(candidate)
            return {
                item.concept_code: found[0]
                for n, item in enumerate(items, 1)
                if len(found := by_number.get(n, [])) == 1
            }
        except (ValueError, ValidationError, KeyError, AttributeError) as exc:
            last_error = exc
            log.warning("LLM-001 checklist output failed validation: %s", exc)
    raise InterviewerUnavailable("checklist extraction output failed validation twice") from last_error
