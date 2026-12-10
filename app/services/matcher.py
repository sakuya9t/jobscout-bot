"""The daily pipeline: scrape companies -> upsert positions -> cheap pre-filter
-> LLM filter+score against the user's resume -> persist MatchResults.

Designed to run headless (scheduler / CLI / MCP) using ``session_scope`` as well
as inside a request with an injected session."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import delete, exists, func, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from ..config import settings
from ..db import session_scope
from ..models import Company, Interest, MatchResult, Position, Resume, Subscription, User
from ..schemas import MatchSubScore, MatchVerdict
from ..timeutil import utcnow
from . import llm, scraper
from .ollama_client import (
    OllamaBudgetError,
    OllamaClient,
    OllamaError,
    OllamaModelUnavailableError,
    OllamaStopError,
)
from .salary import extract_salary

log = logging.getLogger(__name__)

class BatchMatchVerdict(MatchVerdict):
    """One scoring verdict inside a batched response. ``id`` is the 1-based posting
    number from the prompt, used to map each result back to the right row. Defines the
    SHAPE we request (``MATCH_BATCH_SCHEMA``); the response itself is parsed leniently
    (``_parse_score_response`` + ``_loose_verdict``), not validated against this class,
    so a model that drifts from the schema still yields a usable score."""

    id: int = Field(ge=1)


class MatchBatchResponse(BaseModel):
    results: list[BatchMatchVerdict]


def _force_supplementary_required(verdict_node: dict, subscore_node: dict | None) -> None:
    """Mark the otherwise-optional verdict fields REQUIRED on a JSON-schema verdict node so
    the model-facing grammar forces the model to emit them: the supplementary arrays
    (``strengths``/``gaps``/``score_breakdown``) — else Winning/Risks come back empty — and
    each subscore's ``rationale`` — else the per-aspect description under the breakdown is
    blank. Mutates the nodes in place. Both scoring schemas (single re-score and batch
    drain) run through this so they request the same shape; parsing stays lenient
    (``_loose_verdict``) so a model that still omits a field degrades gracefully."""
    verdict_node["required"] = sorted(
        set(verdict_node.get("required", [])) | {"strengths", "gaps", "score_breakdown"}
    )
    if subscore_node is not None:
        subscore_node["required"] = sorted(
            set(subscore_node.get("required", [])) | {"label", "score", "rationale"}
        )


def _score_one_schema() -> dict:
    """Single-verdict schema for scoring ONE posting (the detail-page re-score). No batch
    wrapper and no per-posting ``id``, so there's nothing for the model to mis-number —
    which is exactly the failure a 1-element batch hits. The supplementary fields are forced
    required via ``_force_supplementary_required`` (else Winning/Risks come back empty)."""
    schema = MatchVerdict.model_json_schema()
    _force_supplementary_required(schema, schema.get("$defs", {}).get("MatchSubScore"))
    return schema


def _score_batch_schema() -> dict:
    """Batch (drain) counterpart to ``_score_one_schema``: the multi-posting ``results``
    wrapper, with the SAME supplementary fields forced required on EACH verdict. Without
    this the raw Pydantic batch schema left ``strengths``/``gaps``/``score_breakdown``
    optional (they default to empty lists), so the bulk drain stored a bare score with empty
    Winning/Risks — only the single re-score forced them. This brings the drain to parity."""
    schema = MatchBatchResponse.model_json_schema()
    defs = schema.get("$defs", {})
    verdict = defs.get("BatchMatchVerdict")
    if verdict is not None:
        _force_supplementary_required(verdict, defs.get("MatchSubScore"))
    return schema


SCORE_ONE_SCHEMA = _score_one_schema()
MATCH_BATCH_SCHEMA = _score_batch_schema()

# Stage 1: a CHEAP model decides relevance (semantic, not substring) so we only
# spend the expensive scoring model on postings that actually fit the interest.
# Batched + free-text JSON, NOT Ollama's structured `format`: cheap models ignore
# the `format` grammar but happily emit a JSON array when asked to in the prompt.
FILTER_SYSTEM_PROMPT = (
    "You are a fast recruiting screener. Given a candidate's role requirements and a "
    "NUMBERED list of job postings, decide for EACH posting whether it is a plausible "
    "match for what they're looking for — the right kind of role, seniority, field, "
    "and location. Judge meaning, not exact keywords (e.g. 'backend' ≈ 'server-side', "
    "'Bay Area' ≈ 'San Francisco'). Be inclusive at the margin: when unsure, use "
    "match=true (the detailed scoring step is stricter). Use match=false only for "
    "clearly wrong roles (wrong discipline/seniority, an excluded keyword, or an "
    "impossible location).\n"
    "For EACH posting also give a short `reason` — one concise phrase (max ~15 words). "
    "When match=false, name the SPECIFIC reason it was screened out and which "
    "requirement it misses, e.g. 'Senior role; you want entry-level', 'On-site NYC; "
    "you want remote', 'Hardware role, outside your software focus'. When match=true, "
    "give the brief reason it fits. Address the candidate ('you').\n"
    "Respond with ONLY a JSON array — one object per posting, using its number as "
    '"id": [{"id": 1, "match": true, "reason": "..."}, '
    '{"id": 2, "match": false, "reason": "..."}]. No prose, no code fences.'
)


def _parse_yes_no(text: str) -> bool:
    """First yes/no token wins; default to YES (inclusive) when unclear, matching
    the prompt's 'when unsure, let it through' instruction."""
    match = re.search(r"\b(yes|no)\b", (text or "").lower())
    return match.group(1) == "yes" if match else True

# Stage 2: the GOOD model does the expensive resume<->role scoring.
SYSTEM_PROMPT = (
    "You are a meticulous technical recruiter. Given a candidate's resume, their "
    "role requirements, and a job posting, decide whether the posting genuinely "
    "matches the requirements, then score the fit. Be strict and realistic — do "
    "not inflate scores.\n"
    "Rubric for match_score (0-100), in rough order of weight:\n"
    "1. VERTICAL EXPERIENCE — weigh this MOST heavily. Has the candidate actually "
    "DONE this kind of work before: the same domain, product area, and problem "
    "space the posting is about (e.g. ads ranking, payments risk, database "
    "internals, LLM infra, autonomous-vehicle perception), not merely an adjacent "
    "or generic background? Many of these roles explicitly want someone who has "
    "done exactly this before. A direct prior match should score well above a "
    "strong-but-generic candidate; little or no relevant vertical experience "
    "should cap match_score in the low-to-mid range even when the raw skills and "
    "seniority line up.\n"
    "2. Must-have skills overlap. 3. Seniority fit. 4. Location & work-eligibility "
    "fit. 5. The candidate's stated requirement notes.\n"
    "win_probability (0-100) is the candidate's realistic chance of receiving an "
    "offer given typical competition, factoring vertical-experience fit, seniority "
    "gaps, and missing skills — a candidate who has done this exact work before is "
    "far likelier to land it than one relying on transferable skills.\n"
    "Set matches_requirements=false if the role violates a hard requirement "
    "(wrong location, excluded keyword, wrong seniority). In `strengths`/`gaps` and "
    "`reasoning`, state explicitly whether the candidate has direct vertical "
    "experience for this role. Keep reasoning to 2-4 sentences addressed to the "
    "candidate. Also fill score_breakdown with these five aspect scores, each 0-100, "
    "using exactly these labels: Vertical experience, Skills overlap, Seniority fit, "
    "Location fit, Preferences. Give each one a short rationale addressed to the "
    "candidate.\n"
    "If — and ONLY if — the posting EXPLICITLY states a pay/salary range, fill "
    "salary_min and salary_max (integers, no symbols or commas), salary_currency (a "
    "code like USD/EUR/GBP) and salary_period (year|hour|month|week). Use the BASE-pay "
    "range, not bonus, equity, or total-comp figures; if several level/geographic "
    "ranges are listed, report the overall lowest min and highest max. If the posting "
    "states no pay, leave all four null — never guess or infer from market norms."
)

_RESUME_CHARS = 6000
_FILTER_DESC_CHARS = 800  # the cheap relevance filter only needs a short blurb per posting
_SCORE_BATCH_DESC_CHARS = 1500  # batch scoring keeps one resume + N postings in context
_SCORE_ONE_DESC_CHARS = 4000  # single re-score has room for far more of the JD than a batch

# Marker stored on the `model` column of a MatchResult when scoring terminally
# failed, so the pair is skipped on re-runs rather than re-billed. Cleared by
# `clear_failed_markers` so a later scan re-scores the pair.
ERROR_MODEL = "error"
# Marker for a pair dropped by an explicit exclude keyword before any LLM call.
# Persisting it (instead of just counting) means the pair leaves the evaluation
# backlog, so the "positions unevaluated" count converges to zero and the
# background drain terminates.
EXCLUDED_MODEL = "excluded"

# Literal a scored verdict used to store as its "reasoning" when the model returned a
# valid score but omitted the reasoning text (cheap models drift even under the forced
# schema). Such a pair settles like any real score, so it was never refilled — the
# placeholder stuck permanently. No longer written (see _loose_verdict / _persist_score_result);
# still recognized so legacy rows carrying it aren't mistaken for a genuine reasoning.
_LEGACY_NO_REASONING = "Re-scored against this posting."


def _has_real_reasoning(text: str | None) -> bool:
    """True when ``text`` is a genuine model reasoning — non-blank and not the legacy
    'no reasoning' placeholder. Decides whether an omitted-reasoning (re)score may keep
    the pair's existing summary instead of blanking it."""
    return bool(text and text.strip() and text.strip() != _LEGACY_NO_REASONING)


_MAX_REPORTED_ERRORS = 5
# Two per-user locks with distinct jobs (see plan): the SCRAPE lock (held briefly)
# stops two concurrent scrapes racing on uq_position_company_extid; the SCORE lock
# (held for a whole drain) ensures only one evaluator works a user at a time. They
# are separate so /api/run can scrape while a background drain is scoring.
_SCRAPE_LOCKS: dict[int, threading.Lock] = {}
_SCORE_LOCKS: dict[int, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(registry: dict[int, threading.Lock], user_id: int) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = registry.get(user_id)
        if lock is None:
            lock = threading.Lock()
            registry[user_id] = lock
        return lock


@dataclass
class RunResult:
    new_positions: int = 0
    scored: int = 0  # postings the good model fully scored (passed the cheap filter)
    filtered: int = 0  # postings the cheap model judged not a match
    # Set when scoring stopped because the Ollama budget/quota was exhausted. The
    # background drainer checks this to avoid re-arming against a dead quota.
    budget_exhausted: bool = False
    # Set when scoring stopped because the per-run wall-clock budget elapsed (a big
    # backlog that didn't fit one run). Unlike budget_exhausted this re-arms normally:
    # progress is committed per batch and finalize leaves the queue row ``pending`` so
    # the next run continues. Prevents the drain being killed mid-run and stranded.
    time_exhausted: bool = False
    # Set when scoring stopped because the provider no longer serves a configured model
    # (retired or misspelled). Handled like budget_exhausted: no error-markers, and the
    # drainer doesn't re-arm until the next reconcile, by which time the user may have
    # picked another model.
    model_unavailable: bool = False
    # False when score_to_completion couldn't acquire the score lock (another drain
    # is already working this user), so the caller can skip recording a snapshot.
    did_run: bool = True
    errors: list[str] = field(default_factory=list)
    match_ids: list[int] = field(default_factory=list)
    # Internal: total error count + de-dup set so one outage doesn't emit 200
    # identical lines. ``errors`` holds at most _MAX_REPORTED_ERRORS unique
    # messages; ``error_count`` is the true total for the "+N more" tail.
    error_count: int = 0
    _seen_errors: set[str] = field(default_factory=set, repr=False)

    def add_error(self, message: str) -> None:
        self.error_count += 1
        if message in self._seen_errors:
            return
        self._seen_errors.add(message)
        if len(self.errors) < _MAX_REPORTED_ERRORS:
            self.errors.append(message)

    def finalize_errors(self) -> None:
        """Append a '+N more' tail if errors were truncated. Idempotent-ish:
        call once at the end of a run."""
        hidden = self.error_count - len(self.errors)
        if hidden > 0:
            self.errors.append(f"… and {hidden} more error(s)")


def _csv(value: str | None) -> list[str]:
    return [t.strip().lower() for t in (value or "").split(",") if t.strip()]


def _passes_prefilter(pos: Position, interest: Interest) -> bool:
    """Cheap *negative-only* gate: drop a posting only when it hits an explicit
    exclude keyword. Positive relevance (title/location/seniority fit) is NOT
    decided here by substring matching — that's the cheap LLM filter's job, which
    judges meaning instead of exact text. So title/location act as hints to the
    models, never as a hard keyword gate that can silently exclude everything."""
    excludes = _csv(interest.exclude_keywords)
    if not excludes:
        return True
    haystack = f"{pos.title} {pos.location or ''} {pos.department or ''}".lower()
    return not any(x in haystack for x in excludes)


def _requirement_lines(interest: Interest) -> str:
    """The interest's requirements as prompt bullet lines — shared by the relevance
    filter and both scoring protocols so they describe the candidate identically."""
    reqs = [f"- {k}: {v}" for k, v in {
        "Desired titles": interest.title_keywords,
        "Locations": interest.locations,
        "Seniority": interest.seniority,
        "Employment type": interest.employment_type,
        "Exclusions": interest.exclude_keywords,
        "Notes": interest.notes,
    }.items() if v]
    return "\n".join(reqs) or "(none specified)"


def _build_filter_batch_prompt(interest: Interest, positions: list[Position]) -> str:
    """Stage-1 prompt: interest requirements vs a NUMBERED batch of postings (no
    resume — relevance doesn't need it, and a short per-posting blurb keeps the
    cheap batch call small)."""
    blocks = [
        f"{i}. {pos.title} | loc: {pos.location or 'n/a'} | dept: {pos.department or 'n/a'}\n"
        f"   {(pos.description or '')[:_FILTER_DESC_CHARS]}"
        for i, pos in enumerate(positions, 1)
    ]
    return (
        "## CANDIDATE REQUIREMENTS\n" + _requirement_lines(interest) + "\n\n"
        "## JOB POSTINGS (decide a match for each, by its number)\n" + "\n".join(blocks) + "\n"
    )


def _posting_block(pos: Position, *, max_desc_chars: int, number: int | None = None) -> str:
    """One posting rendered for a scoring prompt. ``number`` adds the ``### Posting N``
    header the batch protocol keys its response by; the single re-score omits it (one
    posting, one verdict) and passes a larger ``max_desc_chars`` to fit more of the JD."""
    header = f"### Posting {number}\n" if number is not None else ""
    return (
        f"{header}"
        f"Title: {pos.title}\n"
        f"Company position id: {pos.external_id}\n"
        f"Location: {pos.location or 'n/a'}\n"
        f"Department: {pos.department or 'n/a'}\n"
        f"Employment type: {pos.employment_type or 'n/a'}\n"
        f"Description:\n{(pos.description or '(no description scraped)')[:max_desc_chars]}\n"
    )


# The two stage-2 scoring protocols share their resume/requirements assembly and differ
# only in framing + per-posting layout: a NUMBERED batch whose `results` array is keyed
# back to each posting by id, vs ONE bare verdict object (no array/id to mis-number).
_SCORE_BATCH_INTRO = (
    "Score every numbered posting independently against the same resume and "
    "candidate requirements. Return JSON with a top-level `results` array. "
    "Each result must include the posting's 1-based `id` and ALL the verdict fields "
    "requested by the schema. Do not omit postings, and for EACH posting do not leave "
    "these empty:\n"
    "- `strengths`: 2-4 specific reasons this candidate is a strong fit for THAT role, "
    "addressed to the candidate (\"you have…\").\n"
    "- `gaps`: 1-3 specific risks or missing/under-evidenced qualifications for THAT role "
    "(only empty if the candidate genuinely meets every requirement).\n"
    "- `score_breakdown`: the five aspect scores named in the rubric, each with a non-empty "
    "one-sentence `rationale` addressed to the candidate."
)
_SCORE_ONE_INTRO = (
    "Score this single job posting against the candidate's resume and requirements. "
    "Return ONE JSON object with the verdict fields requested by the schema — not an "
    "array, and not wrapped in any other key.\n"
    "Fill EVERY field. In particular, do not leave these empty:\n"
    "- `strengths`: 2-4 specific reasons this candidate is a strong fit for THIS role "
    "(concrete overlaps in experience, domain, or skills), addressed to the candidate "
    "(\"you have…\").\n"
    "- `gaps`: 1-3 specific risks or missing/under-evidenced qualifications for THIS "
    "role, addressed to the candidate — only empty if the candidate genuinely meets "
    "every requirement.\n"
    "- `score_breakdown`: the five aspect scores named in the rubric, and for EACH a "
    "non-empty `rationale` of one short sentence addressed to the candidate explaining "
    "that aspect's score."
)


def _build_score_prompt(
    resume: Resume, interest: Interest, positions: list[Position], *, single: bool
) -> str:
    """Stage-2 scoring prompt for one model call over ``positions``. ``single`` picks the
    protocol: one bare verdict object for the interactive re-score (one posting, with more
    of the JD in context), or a numbered ``results`` batch for the drain. The resume and
    requirements are stated once either way."""
    if single:
        intro, heading = _SCORE_ONE_INTRO, "JOB POSTING"
        blocks = _posting_block(positions[0], max_desc_chars=_SCORE_ONE_DESC_CHARS)
    else:
        intro, heading = _SCORE_BATCH_INTRO, "JOB POSTINGS"
        blocks = "\n".join(
            _posting_block(pos, number=i, max_desc_chars=_SCORE_BATCH_DESC_CHARS)
            for i, pos in enumerate(positions, 1)
        )
    return (
        intro + "\n\n"
        "## CANDIDATE REQUIREMENTS\n" + _requirement_lines(interest) + "\n\n"
        "## RESUME\n" + resume.content_text[:_RESUME_CHARS] + "\n\n"
        f"## {heading}\n" + blocks + "\n"
    )


def _extract_json_array(text: str | None) -> list | None:
    if not text:
        return None
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None


def _parse_filter_batch(text: str, positions: list[Position]) -> dict[int, tuple[bool, str]]:
    """Map the cheap model's batch reply to ``{pos_id: (matches, reason)}``. Robust
    to format drift: prefer a JSON array keyed by 1-based ``id``, fall back to
    ``n: yes/no`` lines, then to a single global YES/NO, and finally fail OPEN
    (keep) for anything still missing so the stricter scoring step still gets a look."""
    verdicts: dict[int, tuple[bool, str]] = {}
    for item in _extract_json_array(text) or []:
        if not isinstance(item, dict):
            continue
        idx = item.get("id", item.get("i", item.get("index")))
        match = item.get("match", item.get("matches"))
        if isinstance(idx, bool) or not isinstance(idx, int):
            continue
        if 1 <= idx <= len(positions) and isinstance(match, bool):
            verdicts[positions[idx - 1].id] = (match, str(item.get("reason") or "")[:500])
    if len(verdicts) < len(positions):  # line fallback "n: yes/no"
        for m in re.finditer(r"(\d+)\s*[:.)\-]\s*(yes|no)\b", text.lower()):
            idx = int(m.group(1))
            if 1 <= idx <= len(positions):
                verdicts.setdefault(positions[idx - 1].id, (m.group(2) == "yes", ""))
    if not verdicts:  # no per-id signal — treat a lone YES/NO as global
        keep = _parse_yes_no(text)
        return {pos.id: (keep, (text or "").strip()[:500]) for pos in positions}
    for pos in positions:  # fail open on anything the model skipped
        verdicts.setdefault(pos.id, (True, ""))
    return verdicts


FilterVerdicts = tuple[dict[int, tuple[bool, str]], str | None]


def _filter_reply(call: Callable[[], str], positions: list[Position]) -> FilterVerdicts:
    """Stage 1 (cheap model), batched: ``call`` makes the one filter request that screens
    ``positions`` and returns the reply text. Returns ``({pos_id: (matches, reason)},
    None)`` or ``({}, message)`` on a terminal error."""
    try:
        text = call()
    except OllamaStopError:
        raise  # recoverable: let the run abort cleanly without poisoning postings
    except OllamaError as exc:
        log.warning("batch filter failed (%d postings): %s", len(positions), exc)
        return {}, f"Filtering failed: {exc}"
    return _parse_filter_batch(text, positions), None


def _filtered_batches(
    client: OllamaClient,
    interest: Interest,
    id_batches: Sequence[list[int]],
    load: Callable[[list[int]], list[Position]],
    lookahead: int,
) -> Iterator[tuple[list[Position], dict[int, tuple[bool, str]], str | None]]:
    """Yield ``(positions, verdicts, error)`` for each batch of position ids, in order,
    running the filter calls of up to ``lookahead`` later batches on one background
    thread while the caller scores the current one. Loading positions and building
    prompts stay on the caller's thread (the only one that touches the session), and the
    single worker sends the calls in batch order, so the model receives exactly the
    requests the sequential loop sends. ``lookahead`` 0 calls inline, with no thread.
    Close the generator to stop: calls not yet started are cancelled, and one already
    in flight finishes in the background with its reply discarded. After a budget
    error (or any other stop error) no later call is sent, exactly as the sequential
    loop stops there."""
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="filter-ahead") if lookahead > 0 else None
    stop = threading.Event()

    def call_ahead(prompt: str) -> str:
        if stop.is_set():  # an earlier call hit a stop error, or the drain stopped
            raise OllamaStopError("filter call skipped: the drain is stopping")
        try:
            return client.chat_text(FILTER_SYSTEM_PROMPT, prompt)
        except OllamaStopError:
            stop.set()
            raise

    queue: deque = deque()
    nxt = 0
    try:
        while queue or nxt < len(id_batches):
            while nxt < len(id_batches) and len(queue) <= lookahead:
                ids = id_batches[nxt]
                positions = load(ids)
                nxt += 1
                prompt = _build_filter_batch_prompt(interest, positions)
                future = pool.submit(call_ahead, prompt) if pool is not None and positions else None
                queue.append((ids, positions, prompt, future))
            ids, positions, prompt, future = queue.popleft()
            if any(sa_inspect(p).expired for p in positions):
                # Loaded ahead, then expired by a commit of an earlier batch: refresh
                # the rows in one query instead of one SELECT each on first use.
                load(ids)
            if not positions:
                yield positions, {}, None
                continue
            call = future.result if future is not None else (
                lambda p=prompt: client.chat_text(FILTER_SYSTEM_PROMPT, p)
            )
            verdicts, error = _filter_reply(call, positions)
            yield positions, verdicts, error
    finally:
        stop.set()
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)


def _flush_match(db: Session, result: MatchResult) -> bool:
    """Flush one new MatchResult inside a SAVEPOINT, tolerating the cross-process
    race where another drain (the periodic scoring cron vs. an on-demand web scan)
    already scored this (user, position, resume, interest) pair. The ``uq_match_unique``
    violation is swallowed and ``False`` returned; the SAVEPOINT rolls back only this
    row, so the rest of the batch (and its LLM spend) is kept rather than re-billed.
    Returns True when the row was inserted."""
    try:
        with db.begin_nested():
            db.add(result)
            db.flush()
        return True
    except IntegrityError:
        log.debug("match row already scored by a concurrent drain — skipping the pair")
        return False


def _settled_clause():
    """WHERE clause: a MatchResult 'settles' its (position, interest) pair — removing
    it from the backlog — UNLESS it's a still-retryable error-marker. Retryable markers
    (model == ERROR_MODEL and attempts < score_max_attempts) stay in the backlog so the
    pair is re-scored on the next run, up to the limit; then the marker is terminal."""
    return ~(
        (MatchResult.model == ERROR_MODEL)
        & (MatchResult.attempts < settings.score_max_attempts)
    )


def _existing_match(db: Session, user, resume, interest, pos) -> MatchResult | None:
    return db.scalar(select(MatchResult).where(
        MatchResult.user_id == user.id, MatchResult.position_id == pos.id,
        MatchResult.resume_id == resume.id, MatchResult.interest_id == interest.id,
    ))


def _upsert_match(db: Session, user, resume, interest, pos, **fields) -> int | None:
    """Insert a MatchResult for the (user, position, resume, interest) pair, or update
    the existing row in place — the in-place update is what lets a retry convert an
    error-marker into a real result (or reject). Returns the row id, or None if a
    concurrent drain holds the pair on insert (see ``_flush_match``)."""
    existing = _existing_match(db, user, resume, interest, pos)
    if existing is not None:
        for key, value in fields.items():
            setattr(existing, key, value)
        db.flush()
        return existing.id
    row = MatchResult(
        user_id=user.id, position_id=pos.id, resume_id=resume.id, interest_id=interest.id,
        **fields,
    )
    return row.id if _flush_match(db, row) else None


def _persist_error_marker(
    db: Session, user: User, resume: Resume, interest: Interest, pos: Position, message: str
) -> None:
    """Record (or re-record) a failed (position, interest) pair, bumping its retry
    counter. While ``attempts < settings.score_max_attempts`` the marker is retryable
    (the pair stays in the backlog and is re-scored next run); at the limit it's
    terminal and skipped until ``clear_failed_markers`` clears it. This bounds
    re-billing without permanently dropping a transient first-try failure."""
    existing = _existing_match(db, user, resume, interest, pos)
    prior = existing.attempts if (existing is not None and existing.model == ERROR_MODEL) else 0
    _upsert_match(
        db, user, resume, interest, pos,
        passed_filter=False, match_score=0, win_probability=0,
        reasoning=message[:1000], strengths=None, gaps=None,
        score_breakdown=None,
        model=ERROR_MODEL, attempts=prior + 1,
    )


def _persist_filter_reject(
    db: Session, user: User, resume: Resume, interest: Interest, pos: Position,
    reason: str, filter_model: str,
) -> None:
    """Record a cheap-filter 'not a match' so it ranks out of the report and the pair
    settles (not re-screened next run). Upserts so it can overwrite a retry marker."""
    _upsert_match(
        db, user, resume, interest, pos,
        passed_filter=False, match_score=0, win_probability=0,
        reasoning=(reason or "Screened out as not a match.")[:1000],
        strengths=json.dumps([]), gaps=json.dumps([]), score_breakdown=json.dumps([]),
        model=filter_model, attempts=0,
    )


def _persist_exclude_reject(
    db: Session, user: User, resume: Resume, interest: Interest, pos: Position
) -> None:
    """Record a keyword-exclusion 'not a match' so the pair leaves the backlog and
    ranks out of the report (passed_filter=False), without spending an LLM call."""
    _upsert_match(
        db, user, resume, interest, pos,
        passed_filter=False, match_score=0, win_probability=0,
        reasoning="Dropped by an interest exclude keyword.",
        strengths=json.dumps([]), gaps=json.dumps([]), score_breakdown=json.dumps([]),
        model=EXCLUDED_MODEL, attempts=0,
    )


def _apply_llm_salary(pos: Position, verdict: MatchVerdict) -> None:
    """Overlay the salary the scoring model read off the posting onto the Position
    (``salary_source = 'llm'`` so a later regex re-scrape won't downgrade it). Tolerates
    a one-sided range and a reversed min/max; ignores values outside a sane band so a
    hallucinated number can't poison the field."""
    lo, hi = verdict.salary_min, verdict.salary_max
    if lo is None and hi is None:
        return
    lo = lo if lo is not None else hi
    hi = hi if hi is not None else lo
    if lo > hi:
        lo, hi = hi, lo
    if not (1 <= lo and hi <= 20_000_000):
        return
    pos.salary_min, pos.salary_max = lo, hi
    pos.salary_currency = (verdict.salary_currency or "USD")[:8]
    pos.salary_period = (verdict.salary_period or "year")[:16]
    pos.salary_source = "llm"


def _persist_score_result(
    db: Session,
    user: User,
    resume: Resume,
    interest: Interest,
    pos: Position,
    verdict: MatchVerdict,
    model: str,
) -> int | None:
    """Persist one scored verdict; returns the row id, or None if a concurrent drain
    already scored this pair. Upserts, so a successful retry converts the pair's error
    marker into this real result (and resets its retry counter)."""
    _apply_llm_salary(pos, verdict)  # position-level pay range, refined from the full JD
    # The model sometimes returns a valid score but no reasoning text (schema drift). Rather
    # than settle the pair with a meaningless placeholder that never gets refilled, keep the
    # prior summary when this pair already had a genuine one; otherwise store "" so the UI
    # honestly shows no summary line. Only the reasoning is preserved — score/strengths/gaps
    # still reflect this fresh verdict.
    reasoning = verdict.reasoning
    if not reasoning:
        prior = _existing_match(db, user, resume, interest, pos)
        if prior is not None and prior.model not in (ERROR_MODEL, EXCLUDED_MODEL) \
                and _has_real_reasoning(prior.reasoning):
            reasoning = prior.reasoning
    return _upsert_match(
        db, user, resume, interest, pos,
        passed_filter=verdict.matches_requirements,
        match_score=verdict.match_score,
        win_probability=verdict.win_probability,
        reasoning=reasoning,
        strengths=json.dumps(verdict.strengths),
        gaps=json.dumps(verdict.gaps),
        score_breakdown=json.dumps([s.model_dump() for s in verdict.score_breakdown]),
        model=model, attempts=0,
    )


def _apply_regex_salary(pos: Position) -> None:
    """Populate a position's ``salary_*`` from its description via the cheap, free,
    deterministic regex (services.salary). No-op when nothing parses. Never clobbers a
    value the LLM scoring pass already produced (``salary_source == 'llm'`` wins), so a
    re-scrape can't downgrade a richer LLM extraction back to the regex guess."""
    if pos.salary_source == "llm":
        return
    sal = extract_salary(pos.description)
    if sal is None:
        return
    for key, value in sal.as_fields().items():
        setattr(pos, key, value)
    pos.salary_source = "regex"


# Max lengths of the bounded string columns on Position (see models.py). A scraped
# value longer than its column makes the batched insert fail and aborts the WHOLE
# company's crawl (Meta's multi-office location strings hit this), so we clamp at the
# single point where every scraper's data becomes a row. ``description`` is Text
# (unbounded) and intentionally absent.
_POSITION_FIELD_LIMITS = {
    "external_id": 255, "title": 512, "location": 512,
    "department": 255, "employment_type": 128, "url": 1024,
}


def _clip(value: str | None, maxlen: int) -> str | None:
    return value[:maxlen] if isinstance(value, str) and len(value) > maxlen else value


def _upsert_positions(db: Session, company: Company) -> tuple[list[Position], list[str]]:
    """Scrape one company and upsert. Returns (new_positions, errors)."""
    errors: list[str] = []
    try:
        result = scraper.scrape_company(company)
    except scraper.ScrapeError as exc:
        return [], [str(exc)]
    except Exception as exc:  # defensive: never let one company kill the run
        return [], [f"{company.name}: unexpected scrape error: {exc}"]

    # Normalize: production returns a ScrapeResult; tests that monkeypatch
    # scrape_company may still return a bare list (no availability signal).
    if isinstance(result, scraper.ScrapeResult):
        scraped, live_ids, coverage = result.positions, result.live_external_ids, result.coverage
    else:
        scraped, live_ids, coverage = result, None, None

    new_positions: list[Position] = []
    # Positions still missing a description that this ATS only exposes on the job
    # detail page (eightfold, uber): (position, detail_url), newest-first. Covers both
    # freshly-inserted rows and previously-stored description-less ones (backfill).
    needs_desc: list[tuple[Position, str]] = []
    detail_desc = company.ats_type in ("eightfold", "uber")
    # Stored rows are only needed for dedupe, removal reconciliation and the heal check
    # below, so leave the (large) description column unloaded; ``described`` carries
    # just whether one exists.
    existing: dict[str, Position] = {}
    undescribed_ids: set[int] = set()
    for p, described in db.execute(
        select(Position, described_clause())
        .where(Position.company_id == company.id)
        .options(defer(Position.description))
    ):
        existing[p.external_id] = p
        if not described:
            undescribed_ids.add(p.id)
    for sp in scraped:
        known = existing.get(sp.external_id)
        if known is not None:
            # Heal a stored row that has no description once the detail fetch can
            # supply one (e.g. the whole eightfold board predates this fix).
            blank = (
                known.id in undescribed_ids if known.id is not None  # stored row
                else not (known.description or "").strip()  # repeated id in this scrape
            )
            if detail_desc and sp.url and blank:
                needs_desc.append((known, sp.url))
            continue
        pos = Position(
            company_id=company.id,
            external_id=_clip(sp.external_id, _POSITION_FIELD_LIMITS["external_id"]),
            title=_clip(sp.title, _POSITION_FIELD_LIMITS["title"]),
            location=_clip(sp.location, _POSITION_FIELD_LIMITS["location"]),
            department=_clip(sp.department, _POSITION_FIELD_LIMITS["department"]),
            employment_type=_clip(sp.employment_type, _POSITION_FIELD_LIMITS["employment_type"]),
            url=_clip(sp.url, _POSITION_FIELD_LIMITS["url"]),
            description=sp.description,
            posted_at=sp.posted_at,
        )
        db.add(pos)
        new_positions.append(pos)
        _apply_regex_salary(pos)  # parse pay range from the description we just stored
        # Guard against a board repeating an id within one scrape — a second
        # row would violate uq_position_company_extid and abort the whole run.
        existing[sp.external_id] = pos
        if detail_desc and sp.url and not (sp.description or "").strip():
            needs_desc.append((pos, sp.url))

    if detail_desc and needs_desc and settings.scrape_eightfold_max_descriptions > 0:
        fetch = (
            scraper.fetch_uber_descriptions
            if company.ats_type == "uber"
            else scraper.fetch_eightfold_descriptions
        )
        descs = fetch(
            [url for _, url in needs_desc], settings.scrape_eightfold_max_descriptions
        )
        for pos, url in needs_desc:
            text = descs.get(url)
            if text:
                pos.description = text
                _apply_regex_salary(pos)  # detail desc arrives now — parse pay range

    _reconcile_removals(db, company, live_ids, coverage, existing)

    company.last_scraped_at = utcnow()
    db.flush()  # assign ids
    return new_positions, errors


def _reconcile_removals(
    db: Session,
    company: Company,
    live_ids: set[str] | None,
    coverage: str | datetime | None,
    existing: dict[str, Position],
) -> None:
    """Mark stored positions removed when they drop off the company's board, and clear
    the flag for any that reappear. ``coverage`` (from the scrape) bounds what may be
    inferred removed:

      * ``"full"`` – the whole board; any stored id that's absent is closed.
      * a ``datetime`` floor – the board is fully covered only for postings listed
        on/after it (a newest-first walk that reached the age cutoff), so a stored
        posting absent *and* newer than the floor is closed, while the older tail —
        outside what the scrape covered — is left untouched.
      * ``None`` – partial/unknown coverage; no removals are inferred.

    An empty ``live_ids`` is treated as a suspect fetch (a flukey-empty response would
    otherwise close the whole company) and skipped — a genuine reappearance heals the
    flag on the next non-empty crawl. ``existing`` is the (already-loaded) map of this
    company's stored positions, reused so we don't re-query."""
    if coverage is None or not live_ids:  # nothing authoritative to act on
        return
    floor = coverage if isinstance(coverage, datetime) else None  # None ⇒ "full"
    now = utcnow()
    for ext_id, pos in existing.items():
        if ext_id in live_ids:
            if pos.removed_at is not None:
                pos.removed_at = None  # relisted → available again
            continue
        if pos.removed_at is not None:
            continue  # absent and already marked removed
        # Absent from the board: only close it if it falls within what we covered.
        if floor is not None and (pos.posted_at is None or pos.posted_at < floor):
            continue  # older than the covered window (or undated) → can't conclude
        pos.removed_at = now


def _parse_score_response(
    data, positions: list[Position], *, single: bool
) -> list[tuple[Position, MatchVerdict | None]]:
    """Map a scoring response onto its postings as an ordered ``(posting, verdict|None)``
    list (None ⇒ the model returned nothing usable for that posting). The single-object
    protocol yields the one verdict directly; the batch protocol keys the ``results``
    array by 1-based id. Both go through ``_loose_verdict``, so a model that drifts from
    the schema degrades to a usable score instead of dropping the posting."""
    if single:
        return [(positions[0], _loose_verdict(data))]
    raw_results = data.get("results") if isinstance(data, dict) else None
    by_id: dict[int, dict] = {}
    for raw in raw_results or []:
        rid = raw.get("id") if isinstance(raw, dict) else None
        if isinstance(rid, int) and not isinstance(rid, bool):
            by_id.setdefault(rid, raw)  # first wins on a duplicate id
    return [(pos, _loose_verdict(by_id.get(idx))) for idx, pos in enumerate(positions, 1)]


def _score_postings(
    client: OllamaClient,
    db: Session,
    user: User,
    resume: Resume,
    interest: Interest,
    positions: list[Position],
    *,
    single: bool,
    write_markers: bool,
) -> tuple[list[int], str | None]:
    """Score ``positions`` against one interest in ONE scoring-model call and persist a
    MatchResult per posting — the single source of truth for both the batched backlog
    drain and the interactive per-posting re-score, which differ only in two flags rather
    than in a parallel code path:

    ``single`` picks the model-facing protocol (see ``_build_score_prompt`` /
    ``_parse_score_response``): a NUMBERED batch whose ``results`` array is keyed back to
    each posting by id (the drain's request-count reducer — N postings, one call), or ONE
    bare verdict object with no array/id to mis-number and more of the JD in context (the
    re-score). Either response is parsed leniently, so schema drift still yields a score.

    ``write_markers`` picks the failure policy: the drain records an error-marker for any
    posting the model omits or garbles (so the pair isn't re-billed every run but is
    retried up to the limit), while the re-score writes nothing and lets its caller roll
    back to keep the user's prior score. Returns ``(persisted match ids, error or None)``;
    raises ``OllamaStopError`` (exhausted budget, unavailable model) so the caller can
    stop cleanly without poisoning rows."""
    if not positions:
        return [], None

    prompt = _build_score_prompt(resume, interest, positions, single=single)
    schema = SCORE_ONE_SCHEMA if single else MATCH_BATCH_SCHEMA
    try:
        # Deterministic sampling (temperature 0 + fixed seed) so the same posting doesn't
        # swing between identical calls; the headline score is further stabilized by
        # deriving it from the rubric sub-scores in _loose_verdict.
        data = client.chat_json(
            SYSTEM_PROMPT, prompt, schema,
            temperature=settings.score_temperature, seed=settings.score_seed,
        )
    except OllamaStopError:
        # Recoverable — don't write error-markers, or these postings would be skipped
        # until clear_failed_markers runs even after the user tops up or switches model.
        # Propagate so the caller stops the run / keeps the prior score and reports it.
        raise
    except OllamaError as exc:
        log.warning("scoring failed for %d posting(s): %s", len(positions), exc)
        message = f"Scoring failed: {exc}"
        if write_markers:
            for pos in positions:
                _persist_error_marker(db, user, resume, interest, pos, message)
        return [], message

    match_ids: list[int] = []
    failed = 0
    for pos, verdict in _parse_score_response(data, positions, single=single):
        if verdict is None:
            failed += 1
            if single:  # the forced single-object schema makes an empty reply worth a look
                snippet = json.dumps(data)[:300] if isinstance(data, (dict, list)) else str(data)[:300]
                log.warning("re-score: unparseable verdict for position %s: %s", pos.id, snippet)
            if write_markers:
                _persist_error_marker(
                    db, user, resume, interest, pos,
                    "Scoring failed: model omitted or invalidated this posting in the batch",
                )
            continue
        if single and isinstance(data, dict):
            # A field the schema forces that still parsed empty: log the RAW value so we
            # can tell "the model omitted it" from "our parser dropped an unrecognized
            # key". Cheap and only fires on the unhappy path.
            if not (verdict.strengths or verdict.gaps):
                log.warning("re-score: position %s scored but no strengths/gaps; raw keys=%s",
                            pos.id, sorted(data.keys()))
            if not verdict.score_breakdown:
                log.warning("re-score: position %s scored but breakdown empty; raw score_breakdown=%s",
                            pos.id, json.dumps(data.get("score_breakdown"))[:400])
        match_id = _persist_score_result(db, user, resume, interest, pos, verdict, client.model)
        if match_id is not None:  # None ⇒ a concurrent drain already scored this pair
            match_ids.append(match_id)

    if failed:
        return match_ids, f"Scoring failed for {failed} posting(s): the model returned an incomplete result"
    return match_ids, None


def clear_failed_markers(
    db: Session, user_id: int | None = None, older_than: datetime | None = None
) -> int:
    """Delete error-marker MatchResults so failed (position, interest) pairs are
    re-scored on the next run. Returns the number cleared. ``user_id`` scopes to one
    user; ``older_than`` keeps only stale markers (the auto-resolve TTL sweep — see
    ``scoring_queue.reconcile``), leaving fresh/still-retrying ones in place."""
    stmt = delete(MatchResult).where(MatchResult.model == ERROR_MODEL)
    if user_id is not None:
        stmt = stmt.where(MatchResult.user_id == user_id)
    if older_than is not None:
        stmt = stmt.where(MatchResult.created_at < older_than)
    return db.execute(stmt).rowcount or 0


def _custom_companies(db: Session, user: User) -> list[Company]:
    """The user's own custom companies (preset rows have a NULL user_id, so a
    ``user_id == me`` filter already excludes them). These are the only companies a
    user *scan* crawls; presets are crawled separately by crawl_presets."""
    return list(
        db.scalars(select(Company).where(Company.user_id == user.id, Company.is_active == True))  # noqa: E712
    )


def _user_companies(db: Session, user: User) -> list[Company]:
    """All active companies whose jobs are matched for this user: their own custom
    companies plus the global preset companies they subscribe to."""
    by_id = {c.id: c for c in _custom_companies(db, user)}
    subscribed = db.scalars(
        select(Company)
        .join(Subscription, Subscription.company_id == Company.id)
        .where(
            Subscription.user_id == user.id,
            Subscription.is_active == True,  # noqa: E712
            Company.is_active == True,  # noqa: E712
        )
    )
    by_id.update({c.id: c for c in subscribed})
    return list(by_id.values())


def _active_inputs(db: Session, user: User) -> tuple[Resume | None, list[Interest], list[Company]]:
    """Load the user's active resume, interests, and matched companies (custom +
    subscribed presets) — the shared inputs scoring needs."""
    resume = db.scalar(
        select(Resume).where(Resume.user_id == user.id, Resume.is_active == True)  # noqa: E712
        .order_by(Resume.created_at.desc())
    )
    interests = list(
        db.scalars(select(Interest).where(Interest.user_id == user.id, Interest.is_active == True))  # noqa: E712
    )
    return resume, interests, _user_companies(db, user)


def described_clause():
    """WHERE clause: the position has a real scraped description. Description-less
    postings (generic HTML-fallback nav links) are never scored — the LLM would only
    read "(no description scraped)" — so they're excluded from the backlog. Matches
    Python's ``(p.description or "").strip()`` exactly because blank descriptions are
    stored as NULL (``Position``'s validator, plus ``db._null_blank_descriptions`` for
    older rows), and ``<> ''`` never has to read the text itself."""
    return Position.description.is_not(None) & (Position.description != "")


def _scoring_pool_clause(company_ids: list[int]):
    """WHERE clause: the positions a user's backlog is drawn from — listed (not removed),
    described postings of their active companies."""
    return (
        Position.company_id.in_(company_ids)
        & Position.removed_at.is_(None)
        & described_clause()
    )


def _pending_postings(
    db: Session, user: User, resume: Resume, interest: Interest, company_ids: list[int]
) -> list:
    """The postings still to be evaluated against ``interest``, newest first: the
    scoring pool minus pairs already settled for this resume. Returns light rows (id +
    the fields the exclude-keyword prefilter reads), not descriptions — those are
    loaded a batch at a time by ``_load_positions``, so a drain's memory is bounded by
    the batch rather than by the catalog."""
    settled = exists().where(
        MatchResult.position_id == Position.id,
        MatchResult.user_id == user.id,
        MatchResult.resume_id == resume.id,
        MatchResult.interest_id == interest.id,
        _settled_clause(),
    )
    return db.execute(
        select(Position.id, Position.title, Position.location, Position.department)
        .where(_scoring_pool_clause(company_ids), ~settled)
        .order_by(Position.first_seen_at.desc(), Position.id)
    ).all()


def _load_positions(db: Session, ids: list[int]) -> list[Position]:
    """Load ``ids`` as full Position rows, in the given order (skipping any deleted
    since they were listed)."""
    by_id = {p.id: p for p in db.scalars(select(Position).where(Position.id.in_(ids)))}
    return [by_id[i] for i in ids if i in by_id]


def scrape_only(db: Session, user: User, res: RunResult | None = None) -> RunResult:
    """Scrape + upsert the user's CUSTOM companies, recording new_positions and any
    per-company scrape errors on ``res``. Preset companies are global and crawled
    once by ``crawler.crawl_presets`` (daily / on-demand), never on a user scan.
    Serialized per user by the scrape lock so two concurrent scrapes can't race on
    uq_position_company_extid. Does NOT score — that's ``score_to_completion``'s."""
    res = res or RunResult()
    companies = _custom_companies(db, user)
    undescribed = 0
    # Commit per company so we never hold a write lock across the whole scrape
    # (SQLite) and a later failure can't discard already-scraped postings.
    with _lock_for(_SCRAPE_LOCKS, user.id):
        for company in companies:
            new_positions, errs = _upsert_positions(db, company)
            for e in errs:
                res.add_error(e)
            res.new_positions += len(new_positions)
            undescribed += sum(1 for p in new_positions if not (p.description or "").strip())
            db.commit()
    if undescribed:
        res.add_error(
            f"{undescribed} posting(s) had no scraped description and were skipped — "
            "set the company's ATS (greenhouse/lever/ashby) for full job text."
        )
    return res


def count_pending(db: Session, user: User) -> int:
    """Size of the evaluation backlog: (described position × active interest) pairs
    of the user's active companies that still lack a MatchResult for the active
    resume. 0 when there's no active resume/interests/companies (nothing to score).
    This is the number the dashboard shows as "positions still being evaluated"."""
    resume, interests, companies = _active_inputs(db, user)
    if not resume or not interests or not companies:
        return 0
    # Two COUNTs in SQL. This runs on every dashboard status poll, so it must not pull
    # the catalog (and its descriptions) into Python.
    pool = _scoring_pool_clause([c.id for c in companies])
    described = db.scalar(select(func.count()).select_from(Position).where(pool)) or 0
    if not described:
        return 0
    interest_ids = [i.id for i in interests]
    # Count only *settled* pairs as filled; a still-retryable error-marker stays in the
    # backlog (it'll be re-scored), so it must NOT be counted here. uq_match_unique
    # makes each settled pair one row.
    filled = db.scalar(
        select(func.count())
        .select_from(MatchResult)
        .join(Position, MatchResult.position_id == Position.id)
        .where(
            MatchResult.user_id == user.id,
            MatchResult.resume_id == resume.id,
            MatchResult.interest_id.in_(interest_ids),
            _settled_clause(),
            pool,
        )
    ) or 0
    return described * len(interest_ids) - filled


def _past_deadline(deadline: float | None) -> bool:
    """True once the run's wall-clock budget (a ``time.monotonic()`` value) is spent."""
    return deadline is not None and time.monotonic() >= deadline


def score_to_completion(
    db: Session,
    user: User,
    res: RunResult | None = None,
    *,
    client: OllamaClient | None = None,
    filter_client: OllamaClient | None = None,
    deadline: float | None = None,
) -> RunResult:
    """Score the user's current evaluation backlog. Two-stage batched scoring: a cheap
    model triages relevance, then the good model scores survivors. Guarded by the
    non-blocking score lock so only one drain runs per user; if another already holds
    it, returns immediately with ``res.did_run = False``.

    Drains to completion by default. ``deadline`` (a ``time.monotonic()`` value) caps
    the run: when it's reached the drain stops between batches and sets
    ``res.time_exhausted`` — committed progress is kept and the backlog finishes on the
    next run. This is what lets the periodic cron split one huge backlog across runs
    instead of being killed mid-drain (see services/evaluator.drain_queue). Filter
    survivors waiting for a full scoring batch are scored before stopping, so the run
    overshoots the deadline by at most one scoring call. Also stops, writing no markers,
    if the Ollama quota runs out (``res.budget_exhausted``) or the provider no longer
    serves a configured model (``res.model_unavailable``), so the postings re-score once
    the cause is fixed."""
    res = res or RunResult()
    lock = _lock_for(_SCORE_LOCKS, user.id)
    if not lock.acquire(blocking=False):
        log.debug("score_to_completion: a drain is already running for user %s — skipping", user.id)
        res.did_run = False
        return res
    try:
        _score_locked(db, user, res, client=client, filter_client=filter_client, deadline=deadline)
    finally:
        lock.release()
    return res


def _score_locked(
    db: Session,
    user: User,
    res: RunResult,
    *,
    client: OllamaClient | None = None,
    filter_client: OllamaClient | None = None,
    deadline: float | None = None,
) -> None:
    # Build the scoring + relevance-filter clients from this user's effective LLM
    # config (their provider/key/models, else the global defaults), unless a caller
    # injected clients (tests, or a future override).
    if client is None or filter_client is None:
        default_score, default_filter = llm.clients_for_user(db, user)
    score_client = client or default_score
    filter_client = filter_client or default_filter

    resume, interests, companies = _active_inputs(db, user)
    if not resume:
        res.add_error("No active resume uploaded — cannot score.")
    if not interests:
        res.add_error("No active interests configured — nothing to match against.")
    if not resume or not interests or not companies:
        return

    company_ids = [c.id for c in companies]
    batch_size = max(1, settings.score_filter_batch_size)
    score_batch_size = max(1, settings.score_batch_size)
    filter_model = filter_client.model  # the model name we tag filter-rejects with
    excluded = 0  # pairs dropped by an explicit exclude keyword (no LLM call)

    def score_ready(interest: Interest, pool: list[Position], *, flush: bool) -> list[Position]:
        """Stage 2 — score ``pool`` (filter survivors, in candidate order) in calls of
        exactly ``score_batch_size`` postings, plus the partial remainder when ``flush``.
        Returns the survivors still waiting for a full batch. Pooling across filter
        batches is what keeps calls full: one filter batch passes ~2 postings."""
        while len(pool) >= score_batch_size or (flush and pool):
            batch, pool = pool[:score_batch_size], pool[score_batch_size:]
            if any(sa_inspect(p).expired for p in batch):
                # Survivors pooled from an already-committed filter batch: refresh them
                # in one query instead of one SELECT each while building the prompt. The
                # ids come from the identity keys: reading ``p.id`` would load each row.
                _load_positions(db, [sa_inspect(p).identity[0] for p in batch])
            match_ids, serr = _score_postings(
                score_client, db, user, resume, interest, batch,
                single=False, write_markers=True,
            )
            res.scored += len(match_ids)
            res.match_ids.extend(match_ids)
            if serr is not None:
                res.add_error(serr)
        return pool

    # Evaluate every active interest against the postings it hasn't been scored for.
    # Both LLM stages are batched. Every processed pair gets *some* MatchResult row
    # (score / filter-reject / exclude / error-marker), so the backlog strictly
    # shrinks and the drain terminates. A survivor waiting in the pool has no row yet;
    # if the run stops on a stop error before scoring it, it stays in the backlog and
    # is filtered again next run.
    try:
        for interest in interests:
            if _past_deadline(deadline):
                res.time_exhausted = True
                return
            # Pairs already settled for this resume are skipped. A still-retryable
            # error-marker is NOT settled, so its pair is re-scored.
            candidate_ids: list[int] = []
            for row in _pending_postings(db, user, resume, interest, company_ids):
                if not _passes_prefilter(row, interest):  # explicit exclude keyword
                    _persist_exclude_reject(db, user, resume, interest, row)
                    excluded += 1
                    continue
                candidate_ids.append(row.id)
            db.commit()  # persist exclude markers (so they leave the backlog)

            id_batches = [
                candidate_ids[i : i + batch_size] for i in range(0, len(candidate_ids), batch_size)
            ]
            pool: list[Position] = []
            # Stage 1 — batched cheap relevance filter, running ahead of stage 2.
            with closing(_filtered_batches(
                filter_client, interest, id_batches,
                lambda ids: _load_positions(db, ids),
                max(0, settings.score_filter_lookahead),
            )) as filtered:
                for _ in id_batches:
                    # Stop cleanly at the run budget — the previous batch is already
                    # committed, so the remaining backlog finishes on the next run. The
                    # pooled survivors are scored first: their filter call is paid for,
                    # and re-filtering them next run could reach a different verdict.
                    if _past_deadline(deadline):
                        score_ready(interest, pool, flush=True)
                        db.commit()
                        res.time_exhausted = True
                        return
                    batch, verdicts, ferr = next(filtered)
                    if ferr is not None:
                        res.add_error(ferr)
                        for pos in batch:  # marker so the batch isn't re-billed every run
                            _persist_error_marker(db, user, resume, interest, pos, ferr)
                        db.commit()
                        continue
                    for pos in batch:
                        matches, reason = verdicts[pos.id]
                        if not matches:
                            _persist_filter_reject(db, user, resume, interest, pos, reason, filter_model)
                            res.filtered += 1
                            continue
                        pool.append(pos)
                    pool = score_ready(interest, pool, flush=False)
                    # Commit per batch so the write lock is released between calls and
                    # partial progress (incl. markers) survives a crash mid-drain.
                    db.commit()
                score_ready(interest, pool, flush=True)
                db.commit()
    except OllamaStopError as exc:
        # Quota ran out or the model is gone. Discard the half-processed batch (no
        # markers written, so the remaining postings re-score automatically once the
        # cause is fixed), then surface one clear message. Earlier committed batches +
        # exclude markers are kept.
        db.rollback()
        if isinstance(exc, OllamaModelUnavailableError):
            res.model_unavailable = True
            res.add_error(
                f"Scoring stopped early: the {exc}. Choose another model on the LLM "
                "provider page. No results were lost — the remaining postings will be "
                "scored on the next run after the model is changed."
            )
        else:
            res.budget_exhausted = True
            res.add_error(
                "Ollama budget/quota appears to be exhausted, so scoring stopped early. "
                "No results were lost — the remaining postings will be scored "
                "automatically on the next run once your Ollama account has quota again. "
                f"(Ollama said: {exc})"
            )

    # Explain a "0 scored" outcome instead of leaving it silent (but not when we
    # stopped early on a budget, a missing model or the deadline — there's simply more
    # to do next run).
    stopped = res.budget_exhausted or res.model_unavailable or res.time_exhausted
    if res.scored == 0 and not stopped:
        if res.filtered:
            res.add_error(
                f"The relevance filter judged none of the {res.filtered} evaluated "
                "posting(s) a match for your interests — broaden an interest "
                "(titles/locations/notes) and run again."
            )
        elif excluded:
            res.add_error(
                f"{excluded} posting(s) were dropped by your interest's exclude "
                "keywords before scoring. Loosen the exclude list if that's too broad."
            )


def _clamp_score(value, default: int | None = 0) -> int | None:
    """A 0-100 int from a loose value ("91", "91%", 91.0); ``default`` when unparseable."""
    if isinstance(value, str):
        m = re.search(r"-?\d+(?:\.\d+)?", value)
        value = m.group(0) if m else None
    try:
        return max(0, min(100, int(float(value))))
    except (TypeError, ValueError):
        return default


def _str_list(value) -> list[str]:
    """Non-empty trimmed strings from a loose list (drops non-strings / blanks)."""
    if not isinstance(value, list):
        return []
    return [s.strip() for s in value if isinstance(s, str) and s.strip()]


# Key-name drift these models show in score_breakdown items (e.g. "aspect"/"name"
# instead of "label"). Accept the common synonyms so a renamed key doesn't drop the
# whole breakdown and fall back to the synthetic "Estimated…" note.
_BREAKDOWN_LABEL_KEYS = ("label", "aspect", "name", "category", "dimension", "criterion", "area")
_BREAKDOWN_SCORE_KEYS = ("score", "value", "rating", "points", "out_of_100")
_BREAKDOWN_RATIONALE_KEYS = (
    "rationale", "reason", "reasoning", "explanation", "note", "notes", "detail", "comment"
)


def _first_key(item: dict, keys: tuple[str, ...]):
    """First present, non-empty value among ``keys`` (tolerates the model's key drift)."""
    for k in keys:
        v = item.get(k)
        if v not in (None, ""):
            return v
    return None


def _loose_breakdown(value) -> list[MatchSubScore]:
    """Sanitize score_breakdown ITEM BY ITEM — keep each well-formed aspect, clamp its
    score, accept synonym keys, and silently drop a malformed one. Crucially this isolates
    a bad subscore so it can't sink the whole verdict (the previous all-or-nothing validate
    dropped strengths/gaps too, leaving Winning/Risks empty). Also normalizes the two
    common non-list shapes these models emit — an object keyed by aspect name
    ({"Vertical experience": {...}} or {"Skills": 80}) — into a list first."""
    if isinstance(value, dict):
        normalized = []
        for key, val in value.items():
            if isinstance(val, dict):
                item = dict(val)
                item.setdefault("label", key)
                normalized.append(item)
            elif isinstance(val, (int, float, str)):
                normalized.append({"label": key, "score": val})
        value = normalized
    out: list[MatchSubScore] = []
    if not isinstance(value, list):
        return out
    for item in value:
        if not isinstance(item, dict):
            continue
        label = str(_first_key(item, _BREAKDOWN_LABEL_KEYS) or "").strip()
        if not label:
            continue
        out.append(MatchSubScore(
            label=label[:80],
            score=_clamp_score(_first_key(item, _BREAKDOWN_SCORE_KEYS), 0),
            rationale=str(_first_key(item, _BREAKDOWN_RATIONALE_KEYS) or "").strip()[:240],
        ))
    return out[:5]


# Headline match_score is computed from the five rubric sub-scores with these fixed
# weights (sum to 1.0), in the rubric's stated order of importance — vertical experience
# weighed most. Deriving the number this way instead of trusting the model's free-form
# match_score is the core stability fix: a narrow per-aspect judgment is far steadier
# call-to-call than a single holistic gestalt, and the weighted aggregation is itself
# deterministic. The model's own match_score is kept only as a fallback (see below).
_ASPECT_WEIGHTS = {
    "vertical": 0.35,
    "skills": 0.25,
    "seniority": 0.20,
    "location": 0.10,
    "preferences": 0.10,
}
# Derive only when the breakdown covers most of the rubric (>= this many of the five
# aspects). A sparse breakdown (one or two aspects) can't carry a trustworthy weighted
# score, so we fall back to the model's holistic number rather than extrapolate from it.
_MIN_DERIVE_ASPECTS = 4
# A hard-requirement violation (wrong location/seniority/excluded keyword → the model set
# matches_requirements=False) caps the headline, so a disqualified role can't show a high
# green score even when its skill/experience aspects rate well.
_HARD_FAIL_CAP = 40


def _aspect_key(label: str) -> str | None:
    """Map a (possibly drifting) breakdown label to one of the five canonical rubric
    aspects, or None if it matches none. Checked most-specific first so 'Vertical
    experience' lands on ``vertical`` rather than a generic bucket."""
    low = label.lower()
    if "vertical" in low:
        return "vertical"
    if "skill" in low:
        return "skills"
    if "senior" in low or "level" in low:
        return "seniority"
    if "location" in low or "geograph" in low or "eligib" in low or "remote" in low:
        return "location"
    if "preference" in low or "note" in low:
        return "preferences"
    return None


def _derive_match_score(
    breakdown: list[MatchSubScore], fallback: int, matches_requirements: bool
) -> int:
    """The headline match_score as a fixed weighted average of the rubric sub-scores —
    the variance-reducer at the heart of this change. Falls back to the model's own
    ``fallback`` score when the breakdown maps fewer than ``_MIN_DERIVE_ASPECTS`` aspects
    (too sparse to trust). A hard-requirement violation caps the result at ``_HARD_FAIL_CAP``
    so a disqualified role never shows a high score. Weights are renormalized over the
    aspects actually present, so one missing aspect doesn't deflate the whole score."""
    by_aspect: dict[str, int] = {}
    for sub in breakdown:
        key = _aspect_key(sub.label)
        if key is not None:
            by_aspect.setdefault(key, sub.score)  # first wins on a duplicate aspect
    if len(by_aspect) < _MIN_DERIVE_ASPECTS:
        score = fallback
    else:
        total_w = sum(_ASPECT_WEIGHTS[k] for k in by_aspect)
        score = round(sum(_ASPECT_WEIGHTS[k] * by_aspect[k] for k in by_aspect) / total_w)
    if not matches_requirements:
        score = min(score, _HARD_FAIL_CAP)
    return max(0, min(100, score))


def _loose_verdict(data) -> MatchVerdict | None:
    """Best-effort MatchVerdict from a loose model response, built FIELD BY FIELD so one
    drifting field never discards a good one. These models drift from the schema even
    under ``format`` (the matcher uses a free-text relevance filter for the same reason —
    see the scoring memory): they skip ``strengths``/``gaps``, return a stray subscore,
    or omit ``matches_requirements``. We sanitize each field independently rather than
    validating the whole object strictly. Returns None only when there's no usable score
    at all, so the caller keeps the prior result instead of persisting a hollow zero."""
    if not isinstance(data, dict):
        return None
    raw_score = _clamp_score(data.get("match_score"), None)
    if raw_score is None:  # no real score -> the model didn't actually score this posting
        return None
    mr = data.get("matches_requirements")
    if not isinstance(mr, bool):
        mr = raw_score > 0  # infer the verdict flag from the score when the model omits it
    reasoning = data.get("reasoning")
    # An omitted/blank reasoning becomes "" here, NOT a placeholder. _persist_score_result
    # then keeps the pair's prior summary rather than overwriting a good one (the failure
    # the user hit: a drifty re-score wiped the reasoning and settled), or leaves it blank
    # so the UI simply shows no summary line — a bare "Re-scored against this posting." was
    # misleading noise that then never got refilled.
    reasoning = reasoning.strip() if isinstance(reasoning, str) else ""
    breakdown = _loose_breakdown(data.get("score_breakdown"))
    # Headline = deterministic weighted average of the rubric aspects when the breakdown is
    # complete enough to trust; otherwise the model's own (volatile) number. This is what
    # keeps the same posting from swinging 30+ points between identical scoring calls.
    score = _derive_match_score(breakdown, raw_score, mr)
    try:
        return MatchVerdict(
            matches_requirements=mr,
            match_score=score,
            win_probability=_clamp_score(data.get("win_probability"), 0),
            reasoning=reasoning,  # already stripped; "" when the model gave none
            strengths=_str_list(data.get("strengths")),
            gaps=_str_list(data.get("gaps")),
            score_breakdown=breakdown,
            # MatchVerdict's own field validators coerce these (or null them), so pass through.
            salary_min=data.get("salary_min"),
            salary_max=data.get("salary_max"),
            salary_currency=data.get("salary_currency"),
            salary_period=data.get("salary_period"),
        )
    except ValidationError:
        return None


def rescore_position(
    db: Session,
    user: User,
    position: Position,
    *,
    client: OllamaClient | None = None,
) -> RunResult:
    """Re-score a SINGLE position on demand (the detail page's "Re-evaluate" button),
    overwriting the stored MatchResult(s) so the score, reasoning, strengths/gaps and
    aspect breakdown all refresh. Scores the posting against every active interest
    (the detail page then surfaces the best), reusing the same batched scoring call and
    upsert as the backlog drain — so a fresh verdict replaces the existing row in place.

    Unlike ``score_to_completion`` this deliberately skips the cheap relevance
    pre-filter: the user is explicitly asking to (re)score THIS posting, so it always
    runs the expensive scoring model, even for a posting a prior filter rejected.

    All-or-nothing: nothing is committed until every interest scores cleanly, and on
    any failure the whole attempt is rolled back. That's the key difference from the
    drain — a transient LLM error here must NOT persist an error-marker over the
    existing good result (which would flip the detail page to "not a match"); the user
    keeps their previous score and simply retries.

    No per-user score lock is taken: the target pair already has a settled MatchResult,
    which a concurrent backlog drain skips (it only scores unsettled pairs), and the
    upsert is an in-place update — so this can't double-score, and needn't stall behind
    a multi-minute full drain."""
    res = RunResult()
    resume, interests, _companies = _active_inputs(db, user)
    if not resume:
        res.add_error("No active resume uploaded — cannot score.")
    if not interests:
        res.add_error("No active interests configured — nothing to match against.")
    if not resume or not interests:
        return res
    if not (position.description or "").strip():
        res.add_error("This posting has no scraped description to evaluate.")
        return res

    score_client = client or llm.clients_for_user(db, user)[0]
    try:
        for interest in interests:
            match_ids, serr = _score_postings(
                score_client, db, user, resume, interest, [position],
                single=True, write_markers=False,
            )
            if serr is not None:
                # Discard rather than persist a partial/failed result over the existing
                # good row — an interactive re-score must leave the prior score intact on
                # failure (nothing was committed yet, so rollback restores it).
                db.rollback()
                res.add_error(serr)
                res.finalize_errors()
                return res
            res.scored += len(match_ids)  # 0 or 1: empty ⇒ a concurrent drain scored the pair
            res.match_ids.extend(match_ids)
        db.commit()
    except OllamaModelUnavailableError as exc:
        db.rollback()
        res.model_unavailable = True
        res.add_error(
            f"The re-evaluation couldn't run: the {exc}. Your previous score is "
            "unchanged. Choose another model on the LLM provider page, then try again."
        )
    except OllamaBudgetError as exc:
        db.rollback()
        res.budget_exhausted = True
        res.add_error(
            "Ollama budget/quota appears to be exhausted, so the re-evaluation couldn't "
            f"finish — your previous score is unchanged. Try again once your account has "
            f"quota. (Ollama said: {exc})"
        )
    res.finalize_errors()
    return res


def run_for_user(
    db: Session,
    user: User,
    client: OllamaClient | None = None,
    filter_client: OllamaClient | None = None,
) -> RunResult:
    """Synchronous full run: scrape, then drain the entire scoring backlog to
    completion. Used by the daily scheduler, CLI, MCP, and tests. (The web path
    scrapes here too but defers scoring to the background evaluator.)"""
    res = RunResult()
    scrape_only(db, user, res)
    score_to_completion(db, user, res, client=client, filter_client=filter_client)
    res.finalize_errors()
    return res


def scrape_for_all_users() -> dict[int, RunResult]:
    """Daily-cron entry point. Crawl the shared preset catalog ONCE, then scrape each
    user's custom companies and persist any new positions — committed independently
    per user. Deliberately does NOT score: matching is expensive per user, so it's
    deferred to an on-demand scan from the job-list view (web ``/api/run`` -> the
    background evaluator in ``services/evaluator``). New positions simply accumulate
    until the user runs a scan, which scores the whole backlog."""
    from . import crawler

    try:
        crawler.crawl_presets()  # shared, once — not per user
    except Exception:
        # Isolate a preset-crawl failure (e.g. the DB is unreachable) so it doesn't skip
        # every user's custom-company scrape below; crawl_presets already logs its own
        # per-company failures, this catches a failure of the crawl as a whole.
        log.exception("daily scrape: preset crawl failed")

    summaries: dict[int, RunResult] = {}
    with session_scope() as db:
        user_ids = list(db.scalars(select(User.id)))
    for uid in user_ids:
        try:
            with session_scope() as db:
                user = db.get(User, uid)
                res = scrape_only(db, user)
                res.finalize_errors()
                summaries[uid] = res
            # Surface per-user warnings (e.g. a scrape/DB problem on one company) — they
            # were previously returned but never logged, so a partial failure was silent.
            if res.errors:
                log.warning("daily scrape: user %s had %d warning(s): %s",
                            uid, res.error_count, "; ".join(res.errors))
        except Exception as exc:  # isolate per-user failures
            log.exception("daily scrape failed for user %s", uid)
            r = RunResult()
            r.errors.append(f"scrape failed: {exc}")
            summaries[uid] = r
    return summaries
