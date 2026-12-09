"""Guards for the SQL-side backlog/report paths and the drain's filter look-ahead:
each must give exactly what the straightforward in-Python version gives.
(scripts/measure.py runs the same comparisons against a real database snapshot.)"""
from __future__ import annotations

import json
import re
from datetime import timedelta

from sqlalchemy import select, text

from app import models
from app.config import settings
from app.db import _backfill_snapshot_counts, _null_blank_descriptions, session_scope
from app.services import matcher, reporter
from app.services.ollama_client import OllamaBudgetError, OllamaError
from app.timeutil import utcnow


# ── fixtures ──────────────────────────────────────────────────────────────────
def _seed(db, *, n=23) -> int:
    """One user, two interests, a custom company with ``n`` postings covering every
    backlog edge case, plus a second resume and an unfollowed company."""
    user = models.User(email="perf@x.com", hashed_password="h")
    db.add(user)
    db.flush()
    resume = models.Resume(user_id=user.id, filename="r.txt", content_text="Python", is_active=True)
    old_resume = models.Resume(user_id=user.id, filename="o.txt", content_text="Old", is_active=False)
    mine = models.Company(user_id=user.id, name="Acme", ats_type="greenhouse", ats_token="acme")
    other = models.Company(user_id=None, name="Other", ats_type="greenhouse", ats_token="other")
    db.add_all([resume, old_resume, mine, other])
    db.flush()
    a = models.Interest(user_id=user.id, label="a", title_keywords="backend", min_score=60, is_active=True)
    b = models.Interest(user_id=user.id, label="b", title_keywords="data", exclude_keywords="intern",
                        min_score=80, is_active=True)
    off = models.Interest(user_id=user.id, label="off", title_keywords="x", is_active=False)
    db.add_all([a, b, off])
    db.flush()
    base = utcnow() - timedelta(days=1)
    for i in range(n):
        db.add(models.Position(
            company_id=mine.id, external_id=f"p{i}",
            title=f"{'Intern ' if i % 5 == 0 else ''}Engineer {i}", location="Remote",
            description=None if i == 1 else "  " if i == 2 else f"Job {i} text",
            # pairs of postings share a timestamp, so ties are exercised too
            first_seen_at=base + timedelta(minutes=i // 2),
            removed_at=utcnow() if i == 3 else None,
        ))
        db.add(models.Position(company_id=other.id, external_id=f"o{i}", title="Other",
                               description="Unfollowed company"))
    db.flush()
    pos = {p.external_id: p for p in db.scalars(select(models.Position))}

    def match(p, interest, resume_id=resume.id, **kw):
        db.add(models.MatchResult(user_id=user.id, position_id=pos[p].id, resume_id=resume_id,
                                  interest_id=interest.id, **kw))

    match("p4", a, passed_filter=True, match_score=90, win_probability=40, model="m")
    match("p5", a, model=matcher.ERROR_MODEL, attempts=1)                         # retryable
    match("p6", a, model=matcher.ERROR_MODEL, attempts=settings.score_max_attempts)  # terminal
    match("p7", b, passed_filter=False, model="filter")
    match("p8", a, resume_id=old_resume.id, passed_filter=True, match_score=99, model="m")
    match("p3", a, passed_filter=True, match_score=70, model="m")                 # removed posting
    match("o1", a, passed_filter=True, match_score=95, model="m")                 # unfollowed company
    db.flush()
    return user.id


def _reference_pending(db, user) -> int:
    """The backlog count computed the plain way, in Python."""
    resume, interests, companies = matcher._active_inputs(db, user)
    if not resume or not interests or not companies:
        return 0
    cids = {c.id for c in companies}
    described = {p.id for p in db.scalars(select(models.Position))
                 if p.company_id in cids and p.removed_at is None and (p.description or "").strip()}
    iids = {i.id for i in interests}
    settled = {
        (m.position_id, m.interest_id) for m in db.scalars(select(models.MatchResult))
        if m.user_id == user.id and m.resume_id == resume.id and m.interest_id in iids
        and not (m.model == matcher.ERROR_MODEL and m.attempts < settings.score_max_attempts)
    }
    return sum(1 for p in described for i in iids if (p, i) not in settled)


class RecordingFilter:
    model = "fake-filter"

    def __init__(self, fail_on: int | None = None, exc=OllamaError):
        self.prompts: list[str] = []
        self.fail_on, self.exc = fail_on, exc

    def chat_text(self, system, user, temperature=0.4):
        self.prompts.append(user)
        if self.fail_on is not None and len(self.prompts) == self.fail_on:
            raise self.exc("boom")
        heads = re.findall(r"^(\d+)\. Engineer (\d+)", user, re.M)
        return json.dumps([{"id": int(n), "match": int(k) % 2 == 0} for n, k in heads])


class RecordingScore:
    model = "fake-score"

    def __init__(self):
        self.prompts: list[str] = []

    def chat_json(self, system, user, schema, temperature=0.2, seed=None):
        self.prompts.append(user)
        n = user.count("### Posting ")
        return {"results": [
            {"id": i + 1, "matches_requirements": True, "match_score": 50 + i,
             "win_probability": 20, "reasoning": "ok", "strengths": ["s"], "gaps": ["g"]}
            for i in range(n)
        ]}


def _rows(db) -> list[tuple]:
    return sorted(
        (m.position_id, m.interest_id, m.resume_id, m.passed_filter, m.match_score, m.model, m.attempts)
        for m in db.scalars(select(models.MatchResult))
    )


def _drain(monkeypatch, lookahead: int, **filter_kw):
    monkeypatch.setattr(settings, "score_filter_batch_size", 3)
    monkeypatch.setattr(settings, "score_batch_size", 2)
    monkeypatch.setattr(settings, "score_filter_lookahead", lookahead)
    filt, score = RecordingFilter(**filter_kw), RecordingScore()
    with session_scope() as db:
        uid = _seed(db)
    with session_scope() as db:
        res = matcher.score_to_completion(db, db.get(models.User, uid), client=score, filter_client=filt)
    with session_scope() as db:
        return filt.prompts, score.prompts, res, _rows(db)


# ── backlog count ─────────────────────────────────────────────────────────────
def test_count_pending_matches_python_reference():
    with session_scope() as db:
        user = db.get(models.User, _seed(db))
        expected = _reference_pending(db, user)
        assert expected > 0
        assert matcher.count_pending(db, user) == expected


def test_blank_descriptions_are_stored_as_null_and_legacy_rows_normalized():
    with session_scope() as db:
        user = db.get(models.User, _seed(db))
        p = db.scalar(select(models.Position).where(models.Position.external_id == "p2"))
        assert p.description is None  # the validator turned "  " into NULL
        # Legacy rows written behind the ORM's back, with unicode whitespace too.
        db.execute(text("UPDATE positions SET description = :d WHERE external_id IN ('p9', 'p10')"),
                   {"d": "　\n\t\xa0 "})
        db.execute(text("UPDATE positions SET description = '' WHERE external_id = 'p11'"))
        db.flush()
        expected = _reference_pending(db, user)
        assert _null_blank_descriptions(db) == 3
        db.expire_all()
        assert matcher.count_pending(db, user) == expected == _reference_pending(db, user)
        assert _null_blank_descriptions(db) == 0  # idempotent


def test_blank_chars_match_python_whitespace():
    import sys

    assert set(models.BLANK_CHARS) == {c for c in map(chr, range(sys.maxunicode + 1)) if c.isspace()}


# ── drain ─────────────────────────────────────────────────────────────────────
def _reset_db():
    from app.db import engine

    models.Base.metadata.drop_all(engine)
    models.Base.metadata.create_all(engine)


def _same_run(monkeypatch, **filter_kw):
    """Drain the seeded backlog sequentially and with look-ahead; both runs must send
    the same prompts in the same order and leave the same rows."""
    seq = _drain(monkeypatch, 0, **filter_kw)
    _reset_db()
    ahead = _drain(monkeypatch, 2, **filter_kw)
    assert ahead[0] == seq[0]  # filter prompts, in order
    assert ahead[1] == seq[1]  # scoring prompts, in order
    for field in ("scored", "filtered", "errors", "budget_exhausted", "time_exhausted"):
        assert getattr(ahead[2], field) == getattr(seq[2], field), field
    assert ahead[3] == seq[3]
    return ahead


def test_drain_lookahead_sends_identical_prompts_and_writes_identical_rows(monkeypatch):
    prompts, scores, res, _ = _same_run(monkeypatch)
    assert len(prompts) > 3 and scores and res.scored and res.filtered


def test_drain_visits_newest_postings_first():
    with session_scope() as db:
        uid = _seed(db)
        user = db.get(models.User, uid)
        resume, interests, companies = matcher._active_inputs(db, user)
        rows = matcher._pending_postings(db, user, resume, interests[0], [c.id for c in companies])
        stamps = {p.id: p.first_seen_at for p in db.scalars(select(models.Position))}
        keys = [(-stamps[r.id].timestamp(), r.id) for r in rows]
        assert keys == sorted(keys)


def test_drain_lookahead_budget_error_keeps_the_same_committed_rows(monkeypatch):
    _, _, res, _ = _same_run(monkeypatch, fail_on=3, exc=OllamaBudgetError)
    assert res.budget_exhausted


def test_drain_lookahead_filter_error_marks_only_that_batch(monkeypatch):
    _, _, res, rows = _same_run(monkeypatch, fail_on=2)
    assert any("Filtering failed" in e for e in res.errors)
    assert sum(1 for r in rows if r[5] == matcher.ERROR_MODEL and r[6] == 1) >= 3


def test_drain_lookahead_stops_at_deadline(monkeypatch):
    monkeypatch.setattr(settings, "score_filter_batch_size", 3)
    monkeypatch.setattr(settings, "score_filter_lookahead", 2)
    calls = iter(range(1000))
    monkeypatch.setattr(matcher, "_past_deadline", lambda d: d is not None and next(calls) >= 3)
    with session_scope() as db:
        uid = _seed(db)
    with session_scope() as db:
        res = matcher.score_to_completion(db, db.get(models.User, uid), client=RecordingScore(),
                                          filter_client=RecordingFilter(), deadline=1.0)
        assert res.time_exhausted
        assert matcher.count_pending(db, db.get(models.User, uid)) > 0  # rest left for next run


# ── reports ───────────────────────────────────────────────────────────────────
def test_build_report_limits_and_backfill_in_sql():
    with session_scope() as db:
        user = db.get(models.User, _seed(db))
        a, b = sorted(matcher._active_inputs(db, user)[1], key=lambda i: i.id)
        mine = db.scalar(select(models.Company).where(models.Company.name == "Acme"))
        ps = list(db.scalars(select(models.Position).where(
            models.Position.company_id == mine.id, models.Position.removed_at.is_(None)).order_by(models.Position.id)))
        now = utcnow()
        resume = matcher._active_inputs(db, user)[0]
        for k, (score, interest) in enumerate([(65, a), (65, a), (75, b), (85, b), (50, a), (59, a)]):
            db.add(models.MatchResult(user_id=user.id, position_id=ps[10 + k].id, resume_id=resume.id,
                                      interest_id=interest.id, passed_filter=True, match_score=score,
                                      win_probability=10, model="m", created_at=now + timedelta(seconds=k)))
        db.flush()
        top = reporter.build_report(db, user, limit=10)
        # interest a passes at >= 60, b at >= 80; removed / unfollowed postings are
        # hidden; ties rank the newest match first
        assert [r["match_score"] for r in top] == [99, 90, 85, 65, 65]
        assert not any(r["below_threshold"] for r in top)
        assert top[3]["position_id"] == ps[11].id  # the newer of the two 65s
        filled = reporter.build_report(db, user, limit=2, min_results=5)
        assert [r["match_score"] for r in filled] == [99, 90, 75, 59, 50]
        assert [r["below_threshold"] for r in filled] == [False, False, True, True, True]
        everything = reporter.build_report(db, user, limit=3, include_below_threshold=True)
        assert [r["match_score"] for r in everything] == [99, 90, 85]
        assert reporter.build_report(db, user, limit=0) == []


def test_job_list_runs_uses_stored_count_and_backfills_legacy_rows():
    from app.routers import reports

    with session_scope() as db:
        user = db.get(models.User, _seed(db))
        new = reporter.record_job_list_snapshot(db, user, matcher.RunResult())
        legacy = models.JobListSnapshot(user_id=user.id, items_json=json.dumps([{"a": 1}, {"b": 2}]))
        db.add(legacy)
        db.flush()
        assert new.item_count == len(reporter.job_list_items(new))
        assert legacy.item_count is None
        by_id = {r.id: r.total for r in reports.get_job_list_runs(user=user, db=db)}
        assert by_id[legacy.id] == 2  # unbackfilled row still counted, from its items
        assert _backfill_snapshot_counts(db) == 1
        db.expire_all()
        assert db.get(models.JobListSnapshot, legacy.id).item_count == 2
        assert {r.id: r.total for r in reports.get_job_list_runs(user=user, db=db)} == by_id
        assert _backfill_snapshot_counts(db) == 0


def test_init_db_normalizes_blank_descriptions_once_on_upgrade(monkeypatch):
    from app import db as app_db

    calls = []
    real = app_db._null_blank_descriptions
    monkeypatch.setattr(app_db, "_null_blank_descriptions", lambda db: calls.append(1) or real(db))
    app_db.init_db()  # current schema: not an upgrade
    assert calls == []
    with app_db.engine.begin() as conn:  # simulate a database from before the column
        conn.execute(text("ALTER TABLE job_list_snapshots DROP COLUMN item_count"))
    app_db.init_db()
    assert calls == [1]
    app_db.init_db()  # column restored by the reconcile: no second pass
    assert calls == [1]
