"""Turn stored MatchResults into a ranked, user-facing daily report."""
from __future__ import annotations

import html
import json
from datetime import date, datetime, timedelta

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session, defer

from ..models import (
    Application,
    ApplicationKit,
    Company,
    Interest,
    JobListSnapshot,
    MatchResult,
    Position,
    Subscription,
    User,
)
from ..timeutil import utcnow
from . import salary
from .matcher import ERROR_MODEL
from .urlmatch import normalize_posting_url


JOB_LIST_SNAPSHOT_LIMIT = 500
# Categories the dashboard job list can request (see build_job_list).
JOB_CATEGORIES = ("matching", "all")


def _loads(value: str | None) -> list[str]:
    try:
        return json.loads(value) if value else []
    except json.JSONDecodeError:
        return []


def _loads_score_breakdown(value: str | None, match: MatchResult, pos: Position) -> list[dict]:
    """Load stored aspect scores. Older rows predate this field, so synthesize a
    conservative breakdown from the top-level score; each synthetic rationale says
    it is estimated until the role is rescored with the expanded rubric."""
    if value:
        try:
            items = json.loads(value)
        except json.JSONDecodeError:
            items = []
        if isinstance(items, list):
            out = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                label = str(item.get("label") or "").strip()
                if not label:
                    continue
                try:
                    score = int(item.get("score", 0))
                except (TypeError, ValueError):
                    score = 0
                out.append({
                    "label": label[:80],
                    "score": max(0, min(100, score)),
                    "rationale": str(item.get("rationale") or "").strip()[:240],
                })
            if out:
                return out[:5]
    if not match.passed_filter:
        return []
    overall = max(0, min(100, int(match.match_score or 0)))
    win = max(0, min(100, int(match.win_probability or 0)))
    has_strengths = bool(_loads(match.strengths))
    location_score = min(100, overall + 10) if pos.location else overall
    estimated = "Estimated from the existing overall score; rescore this role for model-provided detail."
    return [
        {"label": "Vertical experience", "score": max(0, min(100, round(overall * 0.95))), "rationale": estimated},
        {"label": "Skills overlap", "score": max(0, min(100, overall + (8 if has_strengths else 0))), "rationale": estimated},
        {"label": "Seniority fit", "score": max(0, min(100, round((overall + win) / 2) + 5)), "rationale": estimated},
        {"label": "Location fit", "score": max(0, min(100, location_score)), "rationale": estimated},
        {"label": "Preferences", "score": max(0, min(100, round(overall * 0.9))), "rationale": estimated},
    ]


def _listed_at(pos: Position) -> datetime | None:
    """The job's effective 'listed' date: the ATS-reported post date when we have
    one, else when our crawler first saw it (so undated sources still get a date)."""
    return pos.posted_at or pos.first_seen_at


def _visible_positions_clause(user: User):
    """WHERE clause keeping only positions a user should still see: ones currently
    listed (``removed_at`` NULL), plus any they've already applied to — so a posting
    that closed after they applied stays reachable (its detail page and report row)
    rather than vanishing with its application record. Applied to every match-listing
    query. (The dashboard job list itself then excludes applied postings, which live
    in the Application History view instead — see ``build_job_list``.)"""
    applied = select(Application.position_id).where(Application.user_id == user.id)
    return or_(Position.removed_at.is_(None), Position.id.in_(applied))


def _followed_companies_clause(user: User):
    """WHERE clause keeping only positions the user still has a reason to see: ones
    whose company they currently follow (a custom company they own, or a preset they
    still subscribe to), plus any they've already applied to.

    Unfollowing a preset only deletes the ``Subscription`` — the shared positions and
    the user's ``MatchResult`` rows persist (other followers still use them) — so
    without this every match-listing query would keep surfacing the unfollowed
    company's jobs. The applied-to exception mirrors ``_visible_positions_clause``:
    a job you've already applied to stays on your list even after you unfollow the
    company, rather than vanishing along with its application record."""
    owned = select(Company.id).where(Company.user_id == user.id)
    subscribed = select(Subscription.company_id).where(Subscription.user_id == user.id)
    applied = select(Application.position_id).where(Application.user_id == user.id)
    return or_(
        Position.company_id.in_(owned),
        Position.company_id.in_(subscribed),
        Position.id.in_(applied),
    )


def _match_row(match: MatchResult, pos: Position, company: Company, *,
               below_threshold: bool, non_matching: bool = False) -> dict:
    """Build one dashboard/report row dict from a (match, position, company)."""
    listed = _listed_at(pos)
    return {
        "position_id": pos.id,
        "company": company.name,
        "title": pos.title,
        "location": pos.location,
        "url": pos.url,
        "match_score": match.match_score,
        "win_probability": match.win_probability,
        "reasoning": match.reasoning,
        "strengths": _loads(match.strengths),
        "gaps": _loads(match.gaps),
        "below_threshold": below_threshold,
        "non_matching": non_matching,
        # True once the posting left the company's board; the row only survives the
        # listing query at all because the user applied to it (see _visible_positions_clause).
        "removed": pos.removed_at is not None,
        "scored_at": match.created_at.isoformat() if match.created_at else None,
        "listed_at": listed.isoformat() if listed else None,
        # Preformatted pay range parsed from the posting (None when none stated). The
        # raw max + period ride along so the job list can sort by salary (annualized).
        "salary_display": salary.format_range(
            pos.salary_min, pos.salary_max, pos.salary_currency, pos.salary_period
        ),
        "salary_min": pos.salary_min,
        "salary_max": pos.salary_max,
        "salary_currency": pos.salary_currency,
        "salary_period": pos.salary_period,
        "applied": False,  # overlaid per-user by tag_applied (live, not stored)
        # Application-kit status overlaid by tag_kit_status (live, not stored):
        # None (no kit yet) | "generating" | "ok" | "error".
        "kit_status": None,
    }


def tag_applied(db: Session, user: User, items: list[dict]) -> list[dict]:
    """Set each item's ``applied`` flag from the user's Application rows. Done at
    render time (not stored) so the toggle reflects the latest status even on a
    frozen saved list. Mutates and returns ``items``."""
    ids = [m["position_id"] for m in items if m.get("position_id") is not None]
    if not ids:
        return items
    applied = set(
        db.scalars(
            select(Application.position_id).where(
                Application.user_id == user.id, Application.position_id.in_(ids)
            )
        )
    )
    for m in items:
        m["applied"] = m.get("position_id") in applied
    return items


def tag_kit_status(db: Session, user: User, items: list[dict]) -> list[dict]:
    """Set each item's ``kit_status`` from the user's ApplicationKit rows (None when
    no kit has been requested for that position). Overlaid live at render time — like
    ``tag_applied`` — so the job list reflects the current status even on a frozen
    saved list. Mutates and returns ``items``."""
    ids = [m["position_id"] for m in items if m.get("position_id") is not None]
    if not ids:
        return items
    statuses = dict(
        db.execute(
            select(ApplicationKit.position_id, ApplicationKit.status).where(
                ApplicationKit.user_id == user.id, ApplicationKit.position_id.in_(ids)
            )
        ).all()
    )
    for m in items:
        m["kit_status"] = statuses.get(m.get("position_id"))
    return items


def tag_removed(db: Session, user: User, items: list[dict]) -> list[dict]:
    """Set each item's ``removed`` flag from the current Position state. Overlaid live
    at render time — like ``tag_applied`` — so a frozen saved job-list still reflects
    a posting that has since left the board. Mutates and returns ``items``."""
    ids = [m["position_id"] for m in items if m.get("position_id") is not None]
    if not ids:
        return items
    removed = set(
        db.scalars(
            select(Position.id).where(
                Position.id.in_(ids), Position.removed_at.is_not(None)
            )
        )
    )
    for m in items:
        m["removed"] = m.get("position_id") in removed
    return items


def build_report(
    db: Session,
    user: User,
    min_score: int | None = None,
    limit: int = 50,
    on_date: date | None = None,
    min_results: int = 0,
    include_below_threshold: bool = False,
) -> list[dict]:
    """Ranked list of matches for a user, scored highest-first. Only postings the
    LLM judged a match (``passed_filter``) are included, gated by ``min_score``
    (defaults to each interest's own threshold; pass a number to override).

    ``min_results`` guarantees a minimum number of rows even when fewer clear the
    threshold, by backfilling with the next-highest-scoring matches (each tagged
    ``below_threshold``). The web dashboard uses this so the user always sees
    something; the Telegram push leaves it 0 so it stays threshold-only.
    ``include_below_threshold`` returns the whole ranked list, preserving the
    below-threshold tag; this powers the dashboard job-list history.
    ``on_date`` restricts to matches scored that UTC day (the daily push).

    Only the rows returned are fetched: the threshold split and both limits run in
    SQL, and the position's description (unused here) is never loaded. Equal scores
    rank newest first, so the cut at ``limit`` is deterministic."""
    stmt = (
        select(MatchResult, Position, Company)
        .join(Position, MatchResult.position_id == Position.id)
        .join(Company, Position.company_id == Company.id)
        .options(defer(Position.description))
        .where(MatchResult.user_id == user.id, MatchResult.passed_filter == True)  # noqa: E712
        .where(_visible_positions_clause(user))
        .where(_followed_companies_clause(user))
        .order_by(
            MatchResult.match_score.desc(),
            MatchResult.win_probability.desc(),
            MatchResult.created_at.desc(),
            MatchResult.id.desc(),
        )
    )
    if on_date is not None:
        # created_at is stored naive-UTC; filter by the [midnight, +1 day) UTC
        # range in SQL rather than a Python-side local .date() comparison, which
        # silently drops/duplicates rows whenever the server isn't on UTC.
        day_start = datetime(on_date.year, on_date.month, on_date.day)
        stmt = stmt.where(
            MatchResult.created_at >= day_start,
            MatchResult.created_at < day_start + timedelta(days=1),
        )
    # Per-interest thresholds, for when min_score isn't overridden (70 for a match
    # whose interest is gone). ``cutoff`` is the same rule as a SQL expression.
    thresholds = {i.id: i.min_score for i in db.scalars(select(Interest).where(Interest.user_id == user.id))}
    cutoff = min_score if min_score is not None else func.coalesce(
        select(Interest.min_score)
        .where(Interest.id == MatchResult.interest_id, Interest.user_id == user.id)
        .scalar_subquery(),
        70,
    )

    def fetch(query, n: int) -> list[dict]:
        if n <= 0:
            return []
        out = []
        for match, pos, company in db.execute(query.limit(n)).all():
            threshold = min_score if min_score is not None else thresholds.get(match.interest_id, 70)
            out.append(_match_row(match, pos, company, below_threshold=match.match_score < threshold))
        return out

    if include_below_threshold:
        return fetch(stmt, limit)

    report = fetch(stmt.where(MatchResult.match_score >= cutoff), limit)
    if len(report) < min_results:
        # Backfill with the highest-scoring below-threshold matches so the dashboard
        # always shows something.
        report += fetch(stmt.where(MatchResult.match_score < cutoff), min_results - len(report))
    return report


def _salary_annual_usd_sql():
    """Position.salary_max scaled to an annual *USD* figure in SQL — mirroring
    salary.ANNUAL_FACTOR + salary.USD_RATES — so a mixed-currency, mixed-period list
    sorts on one footing. NULL stays NULL (sorted last by the caller)."""
    annual = case(
        (Position.salary_period == "hour", Position.salary_max * 2080),
        (Position.salary_period == "month", Position.salary_max * 12),
        (Position.salary_period == "week", Position.salary_max * 52),
        else_=Position.salary_max,
    )
    rate = case(
        *[(Position.salary_currency == cur, factor)
          for cur, factor in salary.USD_RATES.items() if cur != "USD"],
        else_=1.0,
    )
    return annual * rate


def _job_list_order(sort: str) -> list:
    """ORDER BY for the live job list. ``salary_desc``/``salary_asc`` rank by the
    annualized pay ceiling with postings that disclose no pay always last (``is_(None)``
    sorts False<True on both SQLite and Postgres, so no DB-specific NULLS LAST needed),
    tie-broken by match quality. Anything else is the default best-match ordering."""
    if sort in ("salary_desc", "salary_asc"):
        sal = _salary_annual_usd_sql()
        return [
            sal.is_(None),
            sal.asc() if sort == "salary_asc" else sal.desc(),
            MatchResult.match_score.desc(),
            MatchResult.created_at.desc(),
        ]
    return [
        MatchResult.passed_filter.desc(),
        MatchResult.match_score.desc(),
        MatchResult.win_probability.desc(),
        MatchResult.created_at.desc(),
    ]


def build_job_list(
    db: Session,
    user: User,
    *,
    category: str = "matching",
    min_score: int = 0,
    min_win: int = 0,
    posted_within_days: int | None = None,
    company_id: int | None = None,
    sort: str = "match",
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[dict], int]:
    """One page of the dashboard job list, plus the total count in that category.

    ``category="matching"`` returns only jobs the AI judged a fit (passed_filter),
    below-threshold ones tagged. ``category="all"`` additionally includes
    non-matching jobs — filter-rejected and keyword-excluded — but never transient
    scoring-error markers. Matches rank first (by score), then non-matching by
    recency. Pagination is server-side via ``limit``/``offset``.

    ``min_score`` / ``min_win`` keep only matches scoring at least that (0 = off).
    They gate real matches; non-matching rows have no meaningful score, so in the
    "all" category they're shown regardless of the thresholds.

    ``posted_within_days`` keeps only postings listed within that many days
    (None/<=0 = off), by the job's effective listed date — the ATS post date, or
    our first-seen date when the source carries none. The filter is applied to the
    query before counting/paging, so ``total`` and the top-N (e.g. top-5) selection
    both reflect only the date-filtered pool.

    ``company_id`` (None = all) narrows to one company's postings, applied — like
    the date filter — before counting/paging so the total reflects the scope."""
    # Applied positions move to the Application History view, so they drop out of the
    # job list here — and reappear the moment they're unmarked. (The shared visibility/
    # follow clauses keep their "or applied" branch so the detail page and URL lookup
    # still surface them; only this list hides them.)
    applied = select(Application.position_id).where(Application.user_id == user.id)
    base = (
        select(MatchResult, Position, Company)
        .join(Position, MatchResult.position_id == Position.id)
        .join(Company, Position.company_id == Company.id)
        .where(MatchResult.user_id == user.id)
        .where(_visible_positions_clause(user))
        .where(_followed_companies_clause(user))
        .where(Position.id.not_in(applied))
    )
    if company_id is not None:
        base = base.where(Position.company_id == company_id)
    if posted_within_days and posted_within_days > 0:
        cutoff = utcnow() - timedelta(days=posted_within_days)
        base = base.where(
            func.coalesce(Position.posted_at, Position.first_seen_at) >= cutoff
        )
    if category == "all":
        # Everything except error markers (those are failures, not "non-matching").
        base = base.where(MatchResult.model.is_distinct_from(ERROR_MODEL))
        if min_score > 0 or min_win > 0:
            base = base.where(
                (MatchResult.passed_filter == False)  # noqa: E712 — non-matching: exempt
                | ((MatchResult.match_score >= min_score) & (MatchResult.win_probability >= min_win))
            )
    else:
        base = base.where(MatchResult.passed_filter == True)  # noqa: E712
        if min_score > 0:
            base = base.where(MatchResult.match_score >= min_score)
        if min_win > 0:
            base = base.where(MatchResult.win_probability >= min_win)

    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0

    rows = db.execute(
        base.order_by(*_job_list_order(sort))
        .offset(max(0, offset))
        .limit(limit)
    ).all()

    thresholds = {i.id: i.min_score for i in db.scalars(select(Interest).where(Interest.user_id == user.id))}
    items = []
    for match, pos, company in rows:
        non_matching = not match.passed_filter
        below = (not non_matching) and match.match_score < thresholds.get(match.interest_id, 70)
        items.append(_match_row(match, pos, company, below_threshold=below, non_matching=non_matching))
    tag_applied(db, user, items)
    tag_kit_status(db, user, items)
    return items, total


def position_visible(db: Session, user: User, position_id: int) -> bool:
    """Whether ``position_id`` is in the user's job list — i.e. it has been scored
    for them (a MatchResult exists) and is still listed (or they applied to it). The
    same gate the detail page and kit generation use, so a removed posting the user
    never applied to is treated as gone."""
    return db.scalar(
        select(MatchResult.id)
        .join(Position, MatchResult.position_id == Position.id)
        .where(MatchResult.user_id == user.id, MatchResult.position_id == position_id)
        .where(_visible_positions_clause(user))
        .where(_followed_companies_clause(user))
        .limit(1)
    ) is not None


def lookup_position_by_url(db: Session, user: User, raw_url: str | None) -> dict | None:
    """Resolve a pasted posting URL to a position in *this user's* job list. Matches on
    a normalized key (see ``urlmatch``), scoped by the same visibility gate as
    ``position_visible`` / ``build_position_detail`` so a URL not in the user's list (or
    unparseable) returns None. Returns a light summary with live ``applied`` /
    ``kit_status`` overlays, suitable for the job-list URL lookup box."""
    key = normalize_posting_url(raw_url)
    if key is None:
        return None
    rows = db.execute(
        select(
            Position.id,
            Position.url,
            Position.title,
            Position.location,
            Position.removed_at,
            Company.name,
        )
        .join(MatchResult, MatchResult.position_id == Position.id)
        .join(Company, Position.company_id == Company.id)
        .where(MatchResult.user_id == user.id, Position.url.is_not(None))
        .where(_visible_positions_clause(user))
        .where(_followed_companies_clause(user))
        .distinct()
    ).all()
    row = next((r for r in rows if normalize_posting_url(r.url) == key), None)
    if row is None:
        return None
    # The position's best stored match, ranked like build_position_detail.
    best = db.execute(
        select(MatchResult.match_score, MatchResult.win_probability)
        .where(MatchResult.user_id == user.id, MatchResult.position_id == row.id)
        .order_by(
            MatchResult.passed_filter.desc(),
            MatchResult.match_score.desc(),
            MatchResult.win_probability.desc(),
        )
        .limit(1)
    ).first()
    item = {
        "position_id": row.id,
        "company": row.name,
        "title": row.title,
        "location": row.location,
        "removed": row.removed_at is not None,
        "match_score": best.match_score if best else None,
        "win_probability": best.win_probability if best else None,
        "applied": False,
        "kit_status": None,
    }
    tag_applied(db, user, [item])
    tag_kit_status(db, user, [item])
    return item


def build_position_detail(db: Session, user: User, position_id: int) -> dict | None:
    """The detail-page payload for one position: its posting fields plus the user's
    best stored match (a passing match, highest score, else the highest-scoring
    row). Returns None when the position isn't in the user's job list. ``applied``
    is overlaid live like the job list."""
    row = db.execute(
        select(MatchResult, Position, Company)
        .join(Position, MatchResult.position_id == Position.id)
        .join(Company, Position.company_id == Company.id)
        .where(MatchResult.user_id == user.id, MatchResult.position_id == position_id)
        .where(_visible_positions_clause(user))
        .where(_followed_companies_clause(user))
        .order_by(
            MatchResult.passed_filter.desc(),
            MatchResult.match_score.desc(),
            MatchResult.win_probability.desc(),
        )
        .limit(1)
    ).first()
    if row is None:
        return None
    match, pos, company = row
    listed = _listed_at(pos)
    detail = {
        "position_id": pos.id,
        "company": company.name,
        "title": pos.title,
        "location": pos.location,
        "department": pos.department,
        "employment_type": pos.employment_type,
        "url": pos.url,
        "description": pos.description,
        "listed_at": listed.isoformat() if listed else None,
        "match_score": match.match_score,
        "win_probability": match.win_probability,
        "reasoning": match.reasoning,
        "strengths": _loads(match.strengths),
        "gaps": _loads(match.gaps),
        "score_breakdown": _loads_score_breakdown(match.score_breakdown, match, pos),
        "non_matching": not match.passed_filter,
        "removed": pos.removed_at is not None,
        "applied": False,
        "salary_min": pos.salary_min,
        "salary_max": pos.salary_max,
        "salary_currency": pos.salary_currency,
        "salary_period": pos.salary_period,
        "salary_display": salary.format_range(
            pos.salary_min, pos.salary_max, pos.salary_currency, pos.salary_period
        ),
    }
    tag_applied(db, user, [detail])
    return detail


def build_application_history(
    db: Session, user: User, *, limit: int = 20, offset: int = 0,
) -> tuple[list[dict], int]:
    """One page of the application-history view, newest application first, plus the
    total number of applications. Built straight from the ``Application`` rows (not the
    match list), so it includes applied postings that no longer match any active
    interest, were screened out, or have no stored match at all (e.g. their only match
    was dropped when an interest's criteria changed). Each row carries the posting's
    best surviving match for a score when one exists, the current ``removed`` state,
    and live ``kit_status``. None of the job-list visibility/follow filters apply —
    applying is itself the reason to keep the row. Pagination is server-side via
    ``limit``/``offset``, mirroring the job list."""
    total = db.scalar(
        select(func.count()).select_from(Application).where(Application.user_id == user.id)
    ) or 0
    if total == 0:
        return [], 0
    rows = db.execute(
        select(Application, Position, Company)
        .join(Position, Application.position_id == Position.id)
        .join(Company, Position.company_id == Company.id)
        .where(Application.user_id == user.id)
        .order_by(Application.applied_at.desc(), Application.id.desc())
        .offset(max(0, offset))
        .limit(limit)
    ).all()
    if not rows:
        return [], total

    # The best surviving match per applied position on this page, ranked like
    # build_position_detail (a passing match, then highest score). One query for the
    # page's positions; the first row seen per position is its best because the result
    # is globally rank-ordered.
    position_ids = [pos.id for _app, pos, _co in rows]
    best: dict[int, MatchResult] = {}
    for match in db.scalars(
        select(MatchResult)
        .where(MatchResult.user_id == user.id, MatchResult.position_id.in_(position_ids))
        .order_by(
            MatchResult.passed_filter.desc(),
            MatchResult.match_score.desc(),
            MatchResult.win_probability.desc(),
        )
    ):
        best.setdefault(match.position_id, match)

    items = [_application_row(app, pos, company, best.get(pos.id)) for app, pos, company in rows]
    tag_kit_status(db, user, items)
    return items, total


def _application_row(app: Application, pos: Position, company: Company,
                     match: MatchResult | None) -> dict:
    """Build one application-history row from an (application, position, company) and
    the position's best surviving match (or None when it has no stored match)."""
    listed = _listed_at(pos)
    return {
        "position_id": pos.id,
        "company": company.name,
        "title": pos.title,
        "location": pos.location,
        "url": pos.url,
        "applied_at": app.applied_at,
        "status": app.status,
        "match_score": match.match_score if match else None,
        "win_probability": match.win_probability if match else None,
        "non_matching": (not match.passed_filter) if match else False,
        "removed": pos.removed_at is not None,
        "listed_at": listed.isoformat() if listed else None,
        "salary_display": salary.format_range(
            pos.salary_min, pos.salary_max, pos.salary_currency, pos.salary_period
        ),
        "kit_status": None,  # overlaid by tag_kit_status
    }


def _match_out_payload(match: dict) -> dict:
    keep = {
        "position_id", "company", "title", "location", "url", "match_score",
        "win_probability", "reasoning", "strengths", "gaps", "below_threshold",
        "non_matching", "removed", "listed_at", "salary_display",
        # Stored so a frozen snapshot can still be re-sorted by salary on read.
        "salary_min", "salary_max", "salary_currency", "salary_period",
    }
    return {k: v for k, v in match.items() if k in keep}


def record_job_list_snapshot(db: Session, user: User, result) -> JobListSnapshot:
    """Persist the dashboard's ranked job-list after a scan completes."""
    report = build_report(
        db,
        user,
        limit=JOB_LIST_SNAPSHOT_LIMIT,
        include_below_threshold=True,
    )
    snapshot = JobListSnapshot(
        user_id=user.id,
        new_positions=result.new_positions,
        scored=result.scored,
        filtered=getattr(result, "filtered", 0),
        errors=json.dumps(result.errors),
        items_json=json.dumps([_match_out_payload(m) for m in report]),
        item_count=len(report),
    )
    db.add(snapshot)
    db.flush()
    return snapshot


def job_list_items(snapshot: JobListSnapshot) -> list[dict]:
    try:
        data = json.loads(snapshot.items_json or "[]")
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def sort_items_by_salary(items: list[dict], sort: str) -> list[dict]:
    """Re-order stored snapshot rows by annualized pay for ``salary_desc``/``salary_asc``
    (no-op otherwise). Postings without a parsed range — including older snapshots saved
    before salary fields existed — always sort last, regardless of direction."""
    if sort not in ("salary_desc", "salary_asc"):
        return items
    keyed = [(salary.annual_usd(m.get("salary_max"), m.get("salary_period"),
                                m.get("salary_currency")), m) for m in items]
    present = sorted((kv for kv in keyed if kv[0] is not None),
                     key=lambda kv: kv[0], reverse=(sort == "salary_desc"))
    absent = [m for k, m in keyed if k is None]
    return [m for _, m in present] + absent


def filter_items_posted_within(items: list[dict], posted_within_days: int | None) -> list[dict]:
    """Keep stored job-list items whose ``listed_at`` falls within the window.
    No-op when the window is off (None/<=0). Items missing/with an unparseable
    ``listed_at`` (e.g. snapshots saved before this field existed) are kept rather
    than silently dropped."""
    if not posted_within_days or posted_within_days <= 0:
        return items
    cutoff = utcnow() - timedelta(days=posted_within_days)
    kept = []
    for item in items:
        raw = item.get("listed_at")
        try:
            listed = datetime.fromisoformat(raw) if raw else None
        except (TypeError, ValueError):
            listed = None
        if listed is None or listed >= cutoff:
            kept.append(item)
    return kept


def filter_items_by_company(items: list[dict], company_name: str | None) -> list[dict]:
    """Keep stored job-list items for one company (exact ``company`` name match).
    No-op when ``company_name`` is falsy. Used on the frozen-snapshot path, whose
    items carry the company name (not its id) — the caller resolves id -> name."""
    if not company_name:
        return items
    return [m for m in items if m.get("company") == company_name]


# Substrings that mark a run warning as an LLM-communication failure (vs a scrape
# or config warning) — the matcher tags these with "Filtering failed"/"Scoring
# failed", and budget/quota exhaustion names Ollama. Used to raise the dashboard's
# "LLM requests failed" banner.
_LLM_FAILURE_HINTS = (
    "filtering failed", "scoring failed", "scoring stopped early", "ollama", "quota", "budget",
)
# An *incomplete/invalid batch* is a content-quality issue, not a provider/auth
# failure: the request succeeded (HTTP 200, valid JSON) — the model just omitted or
# malformed some postings' verdicts, and those pairs are retried up to
# ``score_max_attempts``. Keep the warning in the list but don't raise the red
# "check your provider key and model names" banner, which would mislead.
_LLM_CONTENT_HINTS = ("incomplete batch", "invalid batch")


def is_llm_failure(message: str) -> bool:
    low = (message or "").lower()
    if any(hint in low for hint in _LLM_CONTENT_HINTS):
        return False
    return any(hint in low for hint in _LLM_FAILURE_HINTS)


def llm_failed(errors: list[str]) -> bool:
    """Whether any run warning indicates an LLM request failed (bad key/model,
    unreachable provider, or exhausted quota)."""
    return any(is_llm_failure(e) for e in errors)


def job_list_errors(snapshot: JobListSnapshot) -> list[str]:
    try:
        data = json.loads(snapshot.errors or "[]")
    except json.JSONDecodeError:
        return []
    return [_normalize_snapshot_error(str(item)) for item in data] if isinstance(data, list) else []


def _normalize_snapshot_error(message: str) -> str:
    """Older snapshots used 'scoring cap' for the candidate-screening budget.
    Normalize on display so historical runs match the current wording."""
    if message.startswith("Reached this run's scoring cap "):
        return (
            message
            .replace("scoring cap", "candidate evaluation cap", 1)
            .replace("remain unscored", "remain unevaluated", 1)
        )
    return message


def report_to_markdown(user_email: str, report: list[dict]) -> str:
    if not report:
        return f"# JobScout — {datetime.now():%Y-%m-%d}\n\nNo strong new matches today."
    lines = [f"# JobScout daily report — {datetime.now():%Y-%m-%d}", f"_for {user_email}_", ""]
    for i, m in enumerate(report, 1):
        lines.append(f"## {i}. {m['title']} — {m['company']}")
        loc = f" · {m['location']}" if m["location"] else ""
        lines.append(f"**Match {m['match_score']}/100 · Win chance {m['win_probability']}%**{loc}")
        if m["url"]:
            lines.append(f"<{m['url']}>")
        if m["reasoning"]:
            lines.append(f"\n{m['reasoning']}")
        if m["strengths"]:
            lines.append("\n**Why you're a strong fit:**")
            lines += [f"- {s}" for s in m["strengths"]]
        if m["gaps"]:
            lines.append("\n**Watch-outs:**")
            lines += [f"- {g}" for g in m["gaps"]]
        lines.append("")
    return "\n".join(lines)


def report_to_telegram(report: list[dict], errors: list[str] | None = None) -> str:
    """Compact HTML for Telegram sendMessage (parse_mode=HTML). ``errors`` are
    the run's warnings, appended so a user whose scrape/API key is broken sees
    *why* there are no matches instead of a silent empty report."""
    out: list[str] = []
    if report:
        out.append(f"<b>JobScout — {len(report)} strong match(es) today</b>")
        for m in report[:10]:
            # Escape everything sourced from scraped pages / LLM output so it
            # can't break the HTML message or inject Telegram markup.
            loc = f" · {html.escape(m['location'])}" if m["location"] else ""
            head = f"\n<b>{html.escape(m['title'])}</b> @ {html.escape(m['company'])}{loc}"
            score = f"\nMatch {m['match_score']}/100 · Win {m['win_probability']}%"
            why = f"\n{html.escape(m['reasoning'])}" if m["reasoning"] else ""
            link = f'\n<a href="{html.escape(m["url"], quote=True)}">View posting</a>' if m["url"] else ""
            out.append(head + score + why + link)
    else:
        out.append("<b>JobScout</b>\nNo strong new matches today.")
    if errors:
        out.append("\n\n<b>⚠️ Run warnings</b>")
        # No re-slice here: RunResult already caps at 5 unique messages plus an
        # "… and N more" tail — slicing to 5 would cut exactly that tail line.
        for e in errors:
            out.append(f"\n• {html.escape(e)}")
    return "".join(out)
