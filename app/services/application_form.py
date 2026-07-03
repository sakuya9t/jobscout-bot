"""Fetch the *real* open-ended questions a posting's application form asks.

Today's application kit (``services/kits.py``) has the LLM *guess* what a role will
ask. For boards where the form is a public read, we can do better and pull the
**actual** questions — then the kit only has to draft advice + an answer for each,
grounded in the candidate's resume.

Three boards are supported, each via a different public surface (verified 2026-07):

- **Greenhouse** — the Job Board API serves the full application schema
  unauthenticated at ``/jobs/{id}?questions=true``.
- **Ashby** — the *documented* posting API exposes no form fields (and its
  per-posting endpoint 401s), but the hosted board loads the form from an
  unauthenticated GraphQL endpoint (``jobs.ashbyhq.com/api/non-user-graphql``);
  custom essay boxes come back as ``LongText`` fields with UUID paths (system
  fields use ``_systemfield_*`` paths).
- **Lever** — the postings JSON carries only the hosted form's basics, but the
  hosted apply page server-renders each custom question card's full schema into a
  hidden input as JSON (``fields`` with ``type``/``text``/``required``), so we
  parse that rather than the rendered markup.

The Ashby and Lever surfaces are their hosted frontends' own data feeds, not
documented APIs, so they may drift without notice; account-gated portals
(Google/Workday/…) have nothing public — all such failures keep the LLM-inferred
fallback in ``kits``.

This is the read-side seed of the auto-apply design (``ai-working-docs/autoapply``);
a later ``autoapply`` package can grow a full ``FormSchema`` from it. Kept lean and
best-effort: any fetch/parse failure returns ``None`` so kit generation degrades to
the inferred path rather than erroring.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from ..models import Company, Position

# Reuse the scraper's httpx layer (per the design doc): SSRF-guarded, size-capped,
# retried on transient errors.
from .scraper import _client, _fetch_json, _fetch_text, _send

log = logging.getLogger(__name__)

# Greenhouse's standard (non-custom) field names. Everything a specific posting adds
# is named ``question_<id>``; the built-in resume/cover-letter paste boxes and the
# contact fields carry these stable names, so we drop them and keep only the essays.
_STANDARD_FIELDS = frozenset(
    {"first_name", "last_name", "email", "phone", "resume", "resume_text",
     "cover_letter", "cover_letter_text"}
)


@dataclass(frozen=True)
class FormQuestion:
    """One free-response question the application form actually asks."""

    label: str
    required: bool = False


def _clean_label(label: str) -> str:
    """Normalize a form label to a clean single-line question string."""
    return re.sub(r"\s+", " ", label or "").strip()


def _post_json(url: str, payload: dict) -> dict | list:
    """SSRF-guarded POST returning parsed JSON (the scraper only wraps GETs)."""
    with _client() as c:
        body, _ = _send(c, "POST", url, json_body=payload)
    return json.loads(body)


def greenhouse_questions(token: str, job_id: str) -> list[FormQuestion]:
    """Real free-response questions for one Greenhouse posting.

    Keeps a question only when it has a ``textarea`` field that isn't one of the
    standard resume/cover-letter boxes — i.e. a genuine custom essay prompt (e.g.
    "Why <company>?"). Drops contact fields, the resume upload, and the EEO/visa
    single-selects, which the applicant doesn't need to "prepare" for."""
    data = _fetch_json(
        f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{job_id}?questions=true"
    )
    questions = data.get("questions", []) if isinstance(data, dict) else []
    out: list[FormQuestion] = []
    for q in questions:
        fields = q.get("fields") or []
        is_essay = any(
            f.get("type") == "textarea" and f.get("name") not in _STANDARD_FIELDS
            for f in fields
        )
        label = _clean_label(q.get("label", ""))
        if is_essay and label:
            out.append(FormQuestion(label=label, required=bool(q.get("required"))))
    return out


_ASHBY_GRAPHQL_URL = "https://jobs.ashbyhq.com/api/non-user-graphql"
# The hosted board's own form query, trimmed to what we read. ``field`` is a JSON
# scalar in this schema, so the field object arrives whole with no sub-selection.
_ASHBY_FORM_QUERY = (
    "query ApplicationForm($organizationHostedJobsPageName: String!, $jobPostingId: String!) {"
    " jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName,"
    " jobPostingId: $jobPostingId)"
    " { applicationForm { sections { fieldEntries { isRequired field } } } } }"
)


def ashby_questions(org: str, job_id: str) -> list[FormQuestion]:
    """Real free-response questions for one Ashby posting.

    Keeps only custom ``LongText`` fields — the essay boxes. System fields
    (``_systemfield_*`` paths, e.g. the name/resume/cover-letter built-ins) and the
    short/select/file inputs are dropped, mirroring the Greenhouse filter."""
    data = _post_json(
        _ASHBY_GRAPHQL_URL,
        {
            "query": _ASHBY_FORM_QUERY,
            "variables": {"organizationHostedJobsPageName": org, "jobPostingId": job_id},
        },
    )
    posting = (data.get("data") or {}).get("jobPosting") if isinstance(data, dict) else None
    sections = ((posting or {}).get("applicationForm") or {}).get("sections") or []
    out: list[FormQuestion] = []
    for section in sections:
        for entry in section.get("fieldEntries") or []:
            field = entry.get("field") or {}
            if field.get("type") != "LongText":
                continue
            if str(field.get("path") or "").startswith("_systemfield_"):
                continue
            label = _clean_label(field.get("title", ""))
            if label:
                out.append(FormQuestion(label=label, required=bool(entry.get("isRequired"))))
    return out


def lever_questions(token: str, posting_id: str) -> list[FormQuestion]:
    """Real free-response questions for one Lever posting.

    The hosted apply page embeds each custom question card's schema as JSON in a
    hidden input under the ``additional-cards`` sections. Keep only ``textarea``
    fields — the essay prompts — dropping the short-text/choice/dropdown fields
    (name pronunciation, visa selects, referral sources, …)."""
    page = _fetch_text(f"https://jobs.lever.co/{token}/{posting_id}/apply")
    from bs4 import BeautifulSoup  # deferred import, same pattern as the scraper

    soup = BeautifulSoup(page, "lxml")
    out: list[FormQuestion] = []
    for node in soup.select('div[data-qa="additional-cards"] input[type=hidden]'):
        try:
            card = json.loads(node.get("value") or "")
        except json.JSONDecodeError:
            continue
        fields = card.get("fields") if isinstance(card, dict) else None
        for f in fields or []:
            if f.get("type") != "textarea":
                continue
            label = _clean_label(f.get("text", ""))
            if label:
                out.append(FormQuestion(label=label, required=bool(f.get("required"))))
    return out


_FETCHERS = {
    "greenhouse": greenhouse_questions,
    "ashby": ashby_questions,
    "lever": lever_questions,
}


def fetch_form_questions(company: Company, position: Position) -> list[FormQuestion] | None:
    """The posting's real application questions, or ``None`` when unavailable.

    ``None`` (unsupported ATS / missing identifiers / no essay questions / any fetch
    error) tells the caller to fall back to LLM-inferred questions. Never raises."""
    ats = (company.ats_type or "").lower() if company is not None else ""
    fetcher = _FETCHERS.get(ats)
    if fetcher is None:
        return None
    token, job_id = company.ats_token, position.external_id
    if not token or not job_id:
        return None
    try:
        questions = fetcher(token, job_id)
    except Exception:  # noqa: BLE001 — a form fetch must never fail kit generation
        log.warning("form-question fetch failed for %s %s/%s", ats, token, job_id, exc_info=True)
        return None
    return questions or None
