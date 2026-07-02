"""Fetch the *real* open-ended questions a posting's application form asks.

Today's application kit (``services/kits.py``) has the LLM *guess* what a role will
ask. For boards where the form is a public read, we can do better and pull the
**actual** questions — then the kit only has to draft advice + an answer for each,
grounded in the candidate's resume.

Only **Greenhouse** is supported here: its Job Board API serves the full application
schema unauthenticated at ``/jobs/{id}?questions=true``. Ashby's public board API
exposes no form fields (and its per-posting endpoint 401s), Lever's postings JSON
carries only the hosted form's basics, and account-gated portals (Google/Workday/…)
have nothing public — so those keep the LLM-inferred fallback in ``kits``.

This is the read-side seed of the auto-apply design (``ai-working-docs/autoapply``);
a later ``autoapply`` package can grow a full ``FormSchema`` from it. Kept lean and
best-effort: any fetch/parse failure returns ``None`` so kit generation degrades to
the inferred path rather than erroring.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from ..models import Company, Position
from .scraper import _fetch_json  # reuse the scraper's httpx layer (per the design doc)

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


def fetch_form_questions(company: Company, position: Position) -> list[FormQuestion] | None:
    """The posting's real application questions, or ``None`` when unavailable.

    ``None`` (unsupported ATS / missing identifiers / no essay questions / any fetch
    error) tells the caller to fall back to LLM-inferred questions. Never raises."""
    if company is None or (company.ats_type or "").lower() != "greenhouse":
        return None
    token, job_id = company.ats_token, position.external_id
    if not token or not job_id:
        return None
    try:
        questions = greenhouse_questions(token, job_id)
    except Exception:  # noqa: BLE001 — a form fetch must never fail kit generation
        log.warning("form-question fetch failed for greenhouse %s/%s", token, job_id, exc_info=True)
        return None
    return questions or None
