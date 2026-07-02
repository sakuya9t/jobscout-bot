"""Unit tests for the real-application-form question fetcher (Greenhouse).

The HTTP layer (``_fetch_json``) is stubbed, so these never touch the network — they
pin the filter (keep genuine essays, drop contact/resume/EEO fields) and the
best-effort ``None`` fallbacks that let kit generation degrade gracefully.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import application_form

# Shaped like a real Greenhouse ``/jobs/{id}?questions=true`` payload (trimmed): the
# standard contact/resume fields, two custom essays, one custom select, and an
# optional essay with a padded label.
GH_PAYLOAD = {
    "questions": [
        {"label": "First Name", "required": True, "fields": [{"name": "first_name", "type": "input_text"}]},
        {"label": "Resume/CV", "required": True,
         "fields": [{"name": "resume", "type": "input_file"}, {"name": "resume_text", "type": "textarea"}]},
        {"label": "Why Anthropic?", "required": True, "fields": [{"name": "question_1", "type": "textarea"}]},
        {"label": "Do you have experience selling API products?", "required": True,
         "fields": [{"name": "question_2", "type": "textarea"}]},
        {"label": "Visa sponsorship?", "required": True,
         "fields": [{"name": "question_3", "type": "multi_value_single_select", "values": [{"label": "Yes"}]}]},
        {"label": "  Additional   Information ", "required": False,
         "fields": [{"name": "question_4", "type": "textarea"}]},
    ]
}


def _company(ats_type="greenhouse", token="anthropic"):
    return SimpleNamespace(ats_type=ats_type, ats_token=token)


def _position(external_id="123"):
    return SimpleNamespace(external_id=external_id)


def test_greenhouse_questions_keeps_only_essays(monkeypatch):
    monkeypatch.setattr(application_form, "_fetch_json", lambda url: GH_PAYLOAD)
    qs = application_form.greenhouse_questions("anthropic", "123")
    # Contact fields, the resume paste box (standard textarea), and the select are dropped.
    assert [q.label for q in qs] == [
        "Why Anthropic?",
        "Do you have experience selling API products?",
        "Additional Information",  # whitespace collapsed by _clean_label
    ]
    assert [q.required for q in qs] == [True, True, False]


def test_greenhouse_url_uses_token_and_id(monkeypatch):
    seen = {}

    def capture(url):
        seen["url"] = url
        return {}

    monkeypatch.setattr(application_form, "_fetch_json", capture)
    application_form.greenhouse_questions("acme", "999")
    assert seen["url"] == "https://boards-api.greenhouse.io/v1/boards/acme/jobs/999?questions=true"


def test_fetch_form_questions_happy_path(monkeypatch):
    monkeypatch.setattr(application_form, "_fetch_json", lambda url: GH_PAYLOAD)
    qs = application_form.fetch_form_questions(_company(), _position())
    assert qs is not None and len(qs) == 3


def test_fetch_form_questions_non_greenhouse_is_none(monkeypatch):
    # Must not fetch at all for an unsupported ATS.
    monkeypatch.setattr(application_form, "_fetch_json",
                        lambda url: pytest.fail("should not fetch for non-greenhouse"))
    assert application_form.fetch_form_questions(_company(ats_type="ashby"), _position()) is None


def test_fetch_form_questions_missing_identifiers_is_none(monkeypatch):
    monkeypatch.setattr(application_form, "_fetch_json",
                        lambda url: pytest.fail("should not fetch without token/id"))
    assert application_form.fetch_form_questions(_company(token=None), _position()) is None
    assert application_form.fetch_form_questions(_company(), _position(external_id="")) is None


def test_fetch_form_questions_swallows_errors(monkeypatch):
    def boom(url):
        raise RuntimeError("boards-api 404")
    monkeypatch.setattr(application_form, "_fetch_json", boom)
    # A fetch failure must degrade to None, never raise into kit generation.
    assert application_form.fetch_form_questions(_company(), _position()) is None


def test_fetch_form_questions_empty_essays_is_none(monkeypatch):
    # A posting with only standard fields → no essays → None → inferred fallback.
    monkeypatch.setattr(application_form, "_fetch_json", lambda url: {
        "questions": [{"label": "Email", "required": True, "fields": [{"name": "email", "type": "input_text"}]}]
    })
    assert application_form.fetch_form_questions(_company(), _position()) is None
