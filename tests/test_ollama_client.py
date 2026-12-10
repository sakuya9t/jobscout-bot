"""Ollama client error classification and reply parsing. No network: ``httpx.post`` or
the retrying ``_post`` wrapper is replaced per test."""
from __future__ import annotations

import json

import httpx
import pytest

import app.services.ollama_client as oc
from app.routers.llm_config import _probe_model
from app.llm_providers import DEFAULT_PROVIDER_OBJ


def _reply_status(monkeypatch, status: int, body: str) -> list[dict]:
    """Make every POST answer ``status`` with ``body``; return the bodies sent."""
    sent: list[dict] = []

    def post(url, json=None, headers=None, timeout=None):
        sent.append(json)
        return httpx.Response(status, text=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(oc.httpx, "post", post)
    return sent


@pytest.mark.parametrize("status,body", [
    (410, '{"error":"model \\"deepseek-v4-flash\\" has been retired"}'),
    (410, ""),
    (404, '{"error":"model \\"deepseek-v4-flash\\" not found, try pulling it first"}'),
])
def test_missing_model_is_a_stop_error_naming_the_model(monkeypatch, status, body):
    sent = _reply_status(monkeypatch, status, body)
    with pytest.raises(oc.OllamaModelUnavailableError) as ei:
        oc.OllamaClient(model="deepseek-v4-flash").chat_text("s", "u")
    assert isinstance(ei.value, oc.OllamaStopError) and not isinstance(ei.value, oc.OllamaBudgetError)
    assert "deepseek-v4-flash" in str(ei.value) and f"HTTP {status}" in str(ei.value)
    assert len(sent) == 1  # permanent: not retried


def test_404_without_a_model_in_the_body_stays_an_ordinary_error(monkeypatch):
    _reply_status(monkeypatch, 404, "404 page not found")  # e.g. a wrong base URL
    with pytest.raises(oc.OllamaError) as ei:
        oc.OllamaClient().chat_text("s", "u")
    assert not isinstance(ei.value, oc.OllamaStopError)


def test_budget_error_is_a_stop_error(monkeypatch):
    _reply_status(monkeypatch, 402, "Payment Required")
    with pytest.raises(oc.OllamaBudgetError) as ei:
        oc.OllamaClient().chat_text("s", "u")
    assert isinstance(ei.value, oc.OllamaStopError)


def _reply_content(monkeypatch, content: str) -> None:
    class Resp:
        def json(self):
            return {"message": {"content": content}, "done_reason": "stop"}

    monkeypatch.setattr(oc, "_post", lambda url, body, headers, timeout: Resp())


@pytest.mark.parametrize("content,expected", [
    ('{"a": 1}', {"a": 1}),
    ('```json\n{"a": 1}\n```', {"a": 1}),
    ('```\n[1, 2]\n```\n', [1, 2]),
    ('  ```JSON\r\n{"results": []}\r\n```  ', {"results": []}),
    ('```json\n{"code": "```"}\n```', {"code": "```"}),
])
def test_chat_json_accepts_a_reply_wrapped_in_one_code_fence(monkeypatch, content, expected):
    _reply_content(monkeypatch, content)
    assert oc.OllamaClient().chat_json("s", "u", {}) == expected


@pytest.mark.parametrize("content", [
    '```json\n{"a": \n```',                          # fenced, but not valid JSON inside
    'Sure, here it is:\n```json\n{"a": 1}\n```',     # prose around the fence
    '```json\n{"a": 1}\n```\n```json\n{"b": 2}\n```',  # two fenced blocks
    '',
])
def test_chat_json_still_rejects_anything_else(monkeypatch, content):
    _reply_content(monkeypatch, content)
    with pytest.raises(oc.OllamaError, match="valid JSON"):
        oc.OllamaClient().chat_json("s", "u", {})


def test_plain_replies_parse_exactly_as_before(monkeypatch):
    """The fence fallback runs only after a plain parse fails, so any reply that parsed
    before gives the same value."""
    for value in ({"results": [{"id": 1, "reasoning": "```code``` inside"}]}, [], "x", 3):
        _reply_content(monkeypatch, json.dumps(value))
        assert oc.OllamaClient().chat_json("s", "u", {}) == value


def test_connection_test_says_the_model_is_unavailable(monkeypatch):
    _reply_status(monkeypatch, 410, '{"error":"gone"}')
    result = _probe_model(DEFAULT_PROVIDER_OBJ, "key", "light", "deepseek-v4-flash")
    assert not result.ok and "retired or misspelled" in result.detail
