"""Retention: which rows each rule deletes, which it keeps, and that 0 turns it off."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app import models
from app.config import settings
from app.db import session_scope
from app.services import retention, scheduler
from app.timeutil import utcnow


@pytest.fixture
def limits(monkeypatch):
    def set_(logs=30, events=30, runs=3):
        monkeypatch.setattr(settings, "llm_log_retention_days", logs)
        monkeypatch.setattr(settings, "scoring_event_retention_days", events)
        monkeypatch.setattr(settings, "job_list_snapshots_per_user", runs)
    set_()
    return set_


def _seed(db, now):
    users = [models.User(email=f"u{i}@x.com", hashed_password="h") for i in range(2)]
    db.add_all(users)
    db.flush()
    for age in (1, 29, 31, 90):
        at = now - timedelta(days=age)
        db.add(models.LlmLog(created_at=at, model=f"{age}d"))
        db.add(models.ScoringEvent(created_at=at, event="drain", detail=f"{age}d"))
    # user 0: 5 runs, two of them sharing the newest timestamp; user 1: 2 runs
    for i, days in enumerate((5, 4, 3, 1, 1)):
        db.add(models.JobListSnapshot(user_id=users[0].id, created_at=now - timedelta(days=days),
                                      errors="[]", items_json="[]", item_count=i))
    for i, days in enumerate((400, 300)):
        db.add(models.JobListSnapshot(user_id=users[1].id, created_at=now - timedelta(days=days),
                                      errors="[]", items_json="[]", item_count=i))
    db.commit()
    return [u.id for u in users]


def _runs(db, user_id):
    return [s.item_count for s in db.scalars(
        select(models.JobListSnapshot)
        .where(models.JobListSnapshot.user_id == user_id)
        .order_by(models.JobListSnapshot.created_at.desc(), models.JobListSnapshot.id.desc())
    )]


def test_prune_applies_each_rule(limits):
    now = utcnow()
    with session_scope() as db:
        u0, u1 = _seed(db, now)
        summary = retention.prune(db, now=now)
        assert (summary.llm_logs, summary.scoring_events, summary.job_list_snapshots) == (2, 2, 2)
        assert sorted(db.scalars(select(models.LlmLog.model))) == ["1d", "29d"]
        assert sorted(db.scalars(select(models.ScoringEvent.detail))) == ["1d", "29d"]
        # The newest 3 in the saved-runs list order (created_at desc, then id desc) stay.
        assert _runs(db, u0) == [4, 3, 2]
        # A user under the cap keeps everything, however old.
        assert _runs(db, u1) == [1, 0]
        # Running again finds nothing more to do.
        assert retention.prune(db, now=now).total == 0


def test_zero_disables_each_rule(limits):
    limits(logs=0, events=0, runs=0)
    now = utcnow()
    with session_scope() as db:
        _seed(db, now)
        assert retention.prune(db, now=now).total == 0
        assert db.query(models.LlmLog).count() == 4
        assert db.query(models.JobListSnapshot).count() == 7


def test_prune_deletes_in_chunks(limits, monkeypatch):
    """Small chunks: snapshots past the cap and old logs both take several rounds."""
    monkeypatch.setattr(retention, "CHUNK", 2)
    limits(runs=1)
    now = utcnow()
    with session_scope() as db:
        u0, _ = _seed(db, now)
        # Old and recent logs interleaved by id, so chunk boundaries fall on both.
        for i in range(9):
            db.add(models.LlmLog(created_at=now - timedelta(days=60 if i % 3 else 1), model=f"x{i}"))
        db.commit()
        summary = retention.prune(db, now=now)
        assert (summary.llm_logs, summary.job_list_snapshots) == (2 + 6, 5)
        assert _runs(db, u0) == [4]
        assert sorted(db.scalars(select(models.LlmLog.model))) == ["1d", "29d", "x0", "x3", "x6"]


def test_saved_runs_endpoint_after_prune(limits):
    """The saved-runs list and the latest list still work once older runs are gone."""
    from fastapi.testclient import TestClient

    from app.main import app

    limits(runs=1)
    with TestClient(app) as client:
        token = client.post("/api/auth/register",
                            json={"email": "runs@x.com", "password": "secret123"}).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        now = utcnow()
        with session_scope() as db:
            user = db.scalars(select(models.User).where(models.User.email == "runs@x.com")).one()
            for days in (3, 2, 1):
                db.add(models.JobListSnapshot(user_id=user.id, created_at=now - timedelta(days=days),
                                              errors="[]", items_json="[]", item_count=0))
        with session_scope() as db:
            retention.prune(db, now=now)
        runs = client.get("/api/job-lists/runs", headers=headers).json()
        assert len(runs) == 1
        assert client.get("/api/job-lists/latest", headers=headers).json()["id"] == runs[0]["id"]


def test_daily_job_prunes_and_survives_a_prune_failure(monkeypatch):
    calls = []
    monkeypatch.setattr(retention, "prune", lambda db: calls.append("prune"))
    monkeypatch.setattr(scheduler.matcher, "scrape_for_all_users", lambda: calls.append("scrape") or {})
    from app.services import evaluator
    monkeypatch.setattr(evaluator, "enqueue_pending_and_drain", lambda: 0)
    scheduler.daily_job()
    assert calls == ["prune", "scrape"]

    def boom(db):
        raise RuntimeError("db down")
    calls.clear()
    monkeypatch.setattr(retention, "prune", boom)
    scheduler.daily_job()
    assert calls == ["scrape"]
