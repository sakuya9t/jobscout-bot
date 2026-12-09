"""Retention for the tables that only ever grow: the two trace logs (``llm_logs``,
``scoring_events``) are trimmed by age, saved job-list runs (``job_list_snapshots``)
to the newest N per user. Limits come from settings; 0 disables a rule.

Deletes go in id-ordered chunks, each its own transaction, and the ids are fetched a
chunk at a time: a first run over months of backlog (2.1M scoring events on the
September dev snapshot) neither holds one huge transaction on the managed Postgres nor
loads every id into memory."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import JobListSnapshot, LlmLog, ScoringEvent
from ..timeutil import utcnow

log = logging.getLogger(__name__)

CHUNK = 5000


@dataclass
class PruneSummary:
    llm_logs: int = 0
    scoring_events: int = 0
    job_list_snapshots: int = 0

    @property
    def total(self) -> int:
        return self.llm_logs + self.scoring_events + self.job_list_snapshots


def _delete_ids(db: Session, model, ids: list[int]) -> int:
    deleted = 0
    for start in range(0, len(ids), CHUNK):
        chunk = ids[start : start + CHUNK]
        db.execute(delete(model).where(model.id.in_(chunk)))
        db.commit()
        deleted += len(chunk)
    return deleted


def _older_than(db: Session, model, days: int, now: datetime) -> int:
    if days <= 0:
        return 0
    cutoff = now - timedelta(days=days)
    deleted, last = 0, 0
    while True:  # keyset over the primary key: each chunk starts past the last one
        ids = list(db.scalars(
            select(model.id).where(model.created_at < cutoff, model.id > last)
            .order_by(model.id).limit(CHUNK)
        ))
        if not ids:
            return deleted
        deleted += _delete_ids(db, model, ids)
        last = ids[-1]


def _beyond_newest_per_user(db: Session, keep: int) -> int:
    """Snapshots past the ``keep`` newest of their user, in the same order the
    saved-runs list shows them (created_at desc, id desc)."""
    if keep <= 0:
        return 0
    rank = (
        func.row_number()
        .over(
            partition_by=JobListSnapshot.user_id,
            order_by=(JobListSnapshot.created_at.desc(), JobListSnapshot.id.desc()),
        )
        .label("rank")
    )
    ranked = select(JobListSnapshot.id, rank).subquery()
    ids = list(db.scalars(select(ranked.c.id).where(ranked.c.rank > keep).order_by(ranked.c.id)))
    return _delete_ids(db, JobListSnapshot, ids)


def prune(db: Session, now: datetime | None = None) -> PruneSummary:
    """Apply every retention rule. Commits as it goes, so call it on a session that
    holds no other pending work."""
    now = now or utcnow()
    summary = PruneSummary(
        llm_logs=_older_than(db, LlmLog, settings.llm_log_retention_days, now),
        scoring_events=_older_than(db, ScoringEvent, settings.scoring_event_retention_days, now),
        job_list_snapshots=_beyond_newest_per_user(db, settings.job_list_snapshots_per_user),
    )
    log.info(
        "retention: deleted %d llm_logs, %d scoring_events, %d job_list_snapshots",
        summary.llm_logs, summary.scoring_events, summary.job_list_snapshots,
    )
    return summary
