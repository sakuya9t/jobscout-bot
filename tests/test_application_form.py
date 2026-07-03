"""Unit tests for the real-application-form question fetchers (Greenhouse/Ashby/Lever).

The HTTP layer (``_fetch_json`` / ``_post_json`` / ``_fetch_text``) is stubbed, so
these never touch the network — they pin each provider's filter (keep genuine essays,
drop contact/resume/EEO fields) and the best-effort ``None`` fallbacks that let kit
generation degrade gracefully.
"""
from __future__ import annotations

import html
import json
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


def test_fetch_form_questions_unsupported_ats_is_none(monkeypatch):
    # Must not fetch at all for an unsupported ATS (eightfold/portals have no public form).
    for name in ("_fetch_json", "_post_json", "_fetch_text"):
        monkeypatch.setattr(application_form, name,
                            lambda *a, **k: pytest.fail("should not fetch for unsupported ATS"))
    assert application_form.fetch_form_questions(_company(ats_type="eightfold"), _position()) is None
    assert application_form.fetch_form_questions(_company(ats_type="google"), _position()) is None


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


# ── Ashby ────────────────────────────────────────────────────────────────────
# Shaped like the non-user-graphql ApplicationForm response (trimmed): system
# contact fields, a Boolean select, one custom essay per section, and a
# hypothetical *system* LongText that must be dropped by the path check.
def _ashby_field(type_, path, title):
    return {"id": path, "path": path, "title": title, "type": type_, "isNullable": False}


ASHBY_PAYLOAD = {
    "data": {
        "jobPosting": {
            "applicationForm": {
                "sections": [
                    {"fieldEntries": [
                        {"isRequired": True, "field": _ashby_field("String", "_systemfield_name", "Name")},
                        {"isRequired": True, "field": _ashby_field("File", "_systemfield_resume", "Resume")},
                        {"isRequired": True, "field": _ashby_field("Boolean", "uuid-1", "Require sponsorship?")},
                        {"isRequired": False,
                         "field": _ashby_field("LongText", "_systemfield_cover_letter", "Cover Letter")},
                    ]},
                    {"fieldEntries": [
                        {"isRequired": True,
                         "field": _ashby_field("LongText", "uuid-2", "  Why do you want to  work here? ")},
                        {"isRequired": False,
                         "field": _ashby_field("LongText", "uuid-3", "Additional Information")},
                        {"isRequired": True, "field": _ashby_field("String", "uuid-4", "LinkedIn Profile")},
                    ]},
                ]
            }
        }
    }
}


def test_ashby_questions_keeps_only_custom_longtext(monkeypatch):
    monkeypatch.setattr(application_form, "_post_json", lambda url, payload: ASHBY_PAYLOAD)
    qs = application_form.ashby_questions("acme", "job-1")
    # System fields (incl. the LongText cover-letter box), Boolean, and short String
    # inputs are dropped; labels are whitespace-collapsed.
    assert [q.label for q in qs] == ["Why do you want to work here?", "Additional Information"]
    assert [q.required for q in qs] == [True, False]


def test_ashby_posts_org_and_id_to_graphql(monkeypatch):
    seen = {}

    def capture(url, payload):
        seen["url"], seen["payload"] = url, payload
        return {}

    monkeypatch.setattr(application_form, "_post_json", capture)
    assert application_form.ashby_questions("acme", "job-9") == []
    assert seen["url"] == "https://jobs.ashbyhq.com/api/non-user-graphql"
    assert seen["payload"]["variables"] == {
        "organizationHostedJobsPageName": "acme", "jobPostingId": "job-9"}
    assert "applicationForm" in seen["payload"]["query"]


def test_fetch_form_questions_dispatches_to_ashby(monkeypatch):
    monkeypatch.setattr(application_form, "_post_json", lambda url, payload: ASHBY_PAYLOAD)
    qs = application_form.fetch_form_questions(_company(ats_type="ashby", token="acme"), _position())
    assert qs is not None and len(qs) == 2


# ── Lever ────────────────────────────────────────────────────────────────────
def _lever_card_input(card: dict) -> str:
    return f'<input type="hidden" value="{html.escape(json.dumps(card))}">'


# Shaped like the hosted apply page (trimmed): each question card's schema is JSON in
# a hidden input under a div[data-qa="additional-cards"] section.
LEVER_HTML = f"""
<html><body>
<div class="section page-centered application-form" data-qa="additional-cards">
  <h4 data-qa="card-name">Work Authorization</h4>
  {_lever_card_input({"text": "Work Authorization", "fields": [
      {"type": "multiple-choice", "text": "Are you legally authorized to work?", "required": True},
      {"type": "text", "text": "Preferred Name", "required": False},
  ]})}
</div>
<div class="section page-centered application-form" data-qa="additional-cards">
  <h4 data-qa="card-name">Additional Questions</h4>
  <input type="hidden" value="not json">
  {_lever_card_input({"text": "Additional Questions", "fields": [
      {"type": "textarea", "text": "  Why do you want to work  at Acme? ", "required": True},
      {"type": "textarea", "text": "Favorite project?", "required": False},
      {"type": "dropdown", "text": "How did you hear about us?", "required": True},
  ]})}
</div>
<div class="section"><input type="hidden" value="{html.escape(json.dumps({"fields": [
    {"type": "textarea", "text": "Outside additional-cards, must be ignored"}]}))}"></div>
</body></html>
"""


def test_lever_questions_keeps_only_card_textareas(monkeypatch):
    monkeypatch.setattr(application_form, "_fetch_text", lambda url: LEVER_HTML)
    qs = application_form.lever_questions("acme", "post-1")
    # Choice/text/dropdown fields, unparsable hidden inputs, and hidden inputs outside
    # the additional-cards sections are all skipped; labels are whitespace-collapsed.
    assert [q.label for q in qs] == ["Why do you want to work at Acme?", "Favorite project?"]
    assert [q.required for q in qs] == [True, False]


def test_lever_url_uses_token_and_id(monkeypatch):
    seen = {}

    def capture(url):
        seen["url"] = url
        return "<html></html>"

    monkeypatch.setattr(application_form, "_fetch_text", capture)
    assert application_form.lever_questions("acme", "post-7") == []
    assert seen["url"] == "https://jobs.lever.co/acme/post-7/apply"


def test_fetch_form_questions_dispatches_to_lever(monkeypatch):
    monkeypatch.setattr(application_form, "_fetch_text", lambda url: LEVER_HTML)
    qs = application_form.fetch_form_questions(_company(ats_type="lever", token="acme"), _position())
    assert qs is not None and len(qs) == 2
