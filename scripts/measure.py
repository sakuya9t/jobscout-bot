"""Measure JobScout's data quality and hot-path performance, and check that a change
keeps results identical to a baseline git revision.

    python scripts/measure.py quality     --db backup.db
    python scripts/measure.py equivalence --db backup.db [--pg URL] [--baseline REF]
    python scripts/measure.py perf        --db backup.db [--scale 8] [--pg URL] [--baseline REF]
    python scripts/measure.py drain       --db backup.db [--latency-scale 0.005]
    python scripts/measure.py all         --db backup.db --out report.json ...

``--db`` is a SQLite snapshot of a JobScout database, or a database URL to snapshot
first; either way it is only read.
``--pg`` is an admin URL of a disposable Postgres server (databases named
``jobscout_measure_*`` are dropped and recreated there). ``--baseline`` is the git
revision whose ``matcher.py`` / ``reporter.py`` are the reference (default ``HEAD``,
i.e. uncommitted changes are measured; once they are committed, pass the commit
before them).

* quality      – data-quality metrics of the snapshot: catalog completeness, match
                 completeness, backlog, LLM-call health, LLM self-consistency.
* equivalence  – runs the baseline and the working-tree code on identical copies and
                 diffs their outputs: backlog counts, reports, the scoring drain (every
                 prompt sent to the LLM and every row written, with a deterministic fake
                 LLM) and the crawl upsert. Edge cases (backlog, retryable/terminal error
                 markers, removed postings, blank descriptions, exclude keywords) are
                 injected first.
* perf         – times (median) and peak Python memory of the same paths, baseline vs
                 working tree, optionally on a catalog cloned ``--scale`` times; plus a
                 full drain with LLM latency replayed from the snapshot's llm_logs.
* drain        – just that replayed drain.

It never calls a real LLM or scrapes a site (both are faked/replayed, and any
non-local Python socket connection raises).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="jobscout-measure-"))
os.environ["JOBSCOUT_DATABASE_URL"] = f"sqlite:///{WORK / 'app.db'}"
os.environ.setdefault("JOBSCOUT_SECRET_KEY", "measure-secret-key-at-least-32-bytes-long")
for _k, _v in {
    "JOBSCOUT_LOG_OLLAMA": "0", "JOBSCOUT_LOG_SCORING_EVENTS": "0",
    "JOBSCOUT_SCHEDULER_ENABLED": "0", "JOBSCOUT_BACKGROUND_WORKERS_ENABLED": "0",
    "JOBSCOUT_LOG_LEVEL": "ERROR",
}.items():
    os.environ[_k] = _v
sys.path.insert(0, str(ROOT))

from sqlalchemy import MetaData, create_engine, event, func, select, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app import db as app_db  # noqa: E402
from app import models  # noqa: E402
from app.config import settings  # noqa: E402
from app.models import Company, MatchResult, Position, User  # noqa: E402
from app.routers import reports  # noqa: E402
from app.services import matcher, reporter, scraper  # noqa: E402
from app.services.ollama_client import OllamaError  # noqa: E402

NEW = {"matcher": matcher, "reporter": reporter, "reports": reports}
_SCORE_BATCH = settings.score_batch_size  # as configured, before any run changes it
_MODULES = {"matcher": "app/services/matcher.py", "reporter": "app/services/reporter.py",
            "reports": "app/routers/reports.py"}

# Everything here runs offline: refuse any Python-level connection that isn't local
# (scrapers are replayed, LLMs are faked; Postgres goes through libpq, not this).
_connect = socket.socket.connect


def _local_only(sock, address):
    if sock.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in ("127.0.0.1", "::1", "localhost"):
        raise RuntimeError(f"measure.py must not reach the network (tried {address[0]})")
    return _connect(sock, address)


socket.socket.connect = _local_only


# ── baseline code ─────────────────────────────────────────────────────────────
def load_baseline(ref: str) -> tuple[str, dict]:
    """Import ``matcher``/``reporter``/the reports router as of ``ref`` as sibling
    modules of the live ones (same package, so their relative imports resolve to
    today's models)."""
    sha = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "--short", ref], text=True).strip()
    mods = {}
    for name, rel in _MODULES.items():
        src = subprocess.check_output(["git", "-C", str(ROOT), "show", f"{ref}:{rel}"])
        path = WORK / f"_baseline_{name}.py"
        path.write_bytes(src)
        package = rel.rsplit("/", 1)[0].replace("/", ".")
        spec = importlib.util.spec_from_file_location(f"{package}._baseline_{name}", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        mods[name] = mod
    return sha, mods


# ── databases ─────────────────────────────────────────────────────────────────
_SKIP_COPY = {"llm_logs", "scoring_events"}  # traces: not read by any measured path


def _engine(url: str):
    if url.startswith("sqlite"):
        return create_engine(url, connect_args={"check_same_thread": False})
    return create_engine(url)


def make_db(src: Path, name: str, pg: str | None, *, scale: int = 1, perturb: bool = False) -> str:
    """A fresh copy of the snapshot (SQLite file, or a Postgres database when ``pg``),
    upgraded to the current schema, optionally scaled and perturbed. Returns its URL."""
    if pg is None:
        path = WORK / f"{name}.db"
        shutil.copy(src, path)
        url = f"sqlite:///{path}"
        eng = _engine(url)
        models.Base.metadata.create_all(eng)
        app_db._reconcile_schema(eng)
    else:
        admin = _engine(pg).execution_options(isolation_level="AUTOCOMMIT")
        dbname = f"jobscout_measure_{name}"
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)'))
            c.execute(text(f'CREATE DATABASE "{dbname}"'))
        admin.dispose()
        url = make_url(pg).set(database=dbname).render_as_string(hide_password=False)
        eng = _engine(url)
        models.Base.metadata.create_all(eng)
        _copy_rows(_engine(make_db(src, "_upgraded", None)), eng)  # current-schema rows
    if scale > 1:
        _scale(eng, scale)
    if perturb:
        _perturb(eng)
    eng.dispose()
    return url


def _copy_rows(src_eng, dst_eng, skip=_SKIP_COPY) -> None:
    src_md, dst_md = MetaData(), MetaData()
    src_md.reflect(src_eng)
    dst_md.reflect(dst_eng)  # reflected (plain) types: copy encrypted columns verbatim
    pg = dst_eng.dialect.name == "postgresql"
    with src_eng.connect() as s, dst_eng.begin() as d:
        for table in models.Base.metadata.sorted_tables:
            if table.name in skip or table.name not in src_md.tables:
                continue
            st, dt = src_md.tables[table.name], dst_md.tables[table.name]
            cols = [c.name for c in st.columns if c.name in dt.columns]
            result = s.execution_options(stream_results=True).execute(select(*[st.c[c] for c in cols]))
            for chunk in result.partitions(2000):
                d.execute(dt.insert(), [dict(r._mapping) for r in chunk])
            if pg and "id" in dt.columns:
                d.execute(text(
                    f"SELECT setval(pg_get_serial_sequence('{table.name}', 'id'), "
                    f"COALESCE((SELECT MAX(id) FROM {table.name}), 0) + 1, false)"
                ))
        d.execute(text("ANALYZE"))


def snapshot_from_url(url: str) -> Path:
    """A SQLite snapshot (current schema, every table) of the database at ``url``."""
    path = WORK / "snapshot.db"
    dst = _engine(f"sqlite:///{path}")
    models.Base.metadata.create_all(dst)
    _copy_rows(_engine(url), dst, skip=())
    dst.dispose()
    return path


def _scale(eng, k: int) -> None:
    """Clone every position (and its match rows) k-1 times — a catalog k× the size."""
    pcols = ("company_id,title,location,department,employment_type,url,description,"
             "posted_at,first_seen_at,removed_at,salary_min,salary_max,salary_currency,"
             "salary_period,salary_source")
    mcols = ("user_id,resume_id,interest_id,passed_filter,match_score,win_probability,"
             "reasoning,strengths,gaps,score_breakdown,model,attempts,created_at")
    with eng.begin() as c:
        for i in range(1, k):
            c.execute(text(
                f"INSERT INTO positions (external_id,{pcols}) SELECT external_id || '-x{i}',{pcols} "
                "FROM positions WHERE external_id NOT LIKE '%-x%'"))
            c.execute(text(
                f"INSERT INTO match_results (position_id,{mcols}) "
                f"SELECT p2.id,{','.join('m.' + x for x in mcols.split(','))} FROM match_results m "
                "JOIN positions p ON p.id = m.position_id JOIN positions p2 ON "
                f"p2.company_id = p.company_id AND p2.external_id = p.external_id || '-x{i}'"))
        if eng.dialect.name == "postgresql":
            c.execute(text("ANALYZE"))


def _perturb(eng) -> None:
    """Deterministic edge cases on top of the real data: a backlog to drain, retryable
    and terminal error markers, removed postings, blank descriptions written behind the
    ORM's back (legacy rows), and exclude keywords on some interests."""
    with eng.begin() as c:
        c.execute(text("DELETE FROM match_results WHERE id % 4 = 0"))
        c.execute(text("UPDATE match_results SET model = 'error', passed_filter = :f, "
                       "attempts = (id / 7) % 4 WHERE id % 7 = 1"), {"f": False})
        c.execute(text("UPDATE positions SET removed_at = first_seen_at "
                       "WHERE id % 11 = 0 AND removed_at IS NULL"))
        c.execute(text("UPDATE positions SET description = :d WHERE id % 13 = 0"), {"d": "  \n\t "})
        c.execute(text("UPDATE positions SET description = :d WHERE id % 19 = 0"), {"d": "　\xa0"})
        c.execute(text("UPDATE positions SET description = '' WHERE id % 17 = 0"))
        c.execute(text("UPDATE interests SET exclude_keywords = :x WHERE id % 2 = 0"),
                  {"x": "intern, contract"})


@contextmanager
def session(url: str):
    eng = _engine(url)
    db = Session(bind=eng, autoflush=False)
    try:
        yield db
    finally:
        db.close()
        eng.dispose()


def users(db) -> list[User]:
    return list(db.scalars(select(User).order_by(User.id)))


# ── deterministic fake LLM ────────────────────────────────────────────────────
def _h(s: str) -> int:
    return int(hashlib.md5(s.encode()).hexdigest()[:12], 16)


class _Fake:
    def __init__(self, latencies: list[float] | None = None):
        self.calls: list[tuple] = []
        self._lat = latencies or []
        self._i = 0
        self._lock = threading.Lock()

    def _record(self, *call) -> None:
        with self._lock:
            self.calls.append(call)
            delay = self._lat[self._i % len(self._lat)] if self._lat else 0
            self._i += 1
        if delay:
            time.sleep(delay)


class FakeFilter(_Fake):
    """Per-posting verdict is a hash of that posting's own header line (~40% pass);
    ~1 batch in 31 fails like a provider outage."""
    model = "fake-filter"

    def chat_text(self, system, user, temperature=0.4):
        self._record("filter", system, user, temperature)
        heads = re.findall(r"^(\d+)\. (.*)$", user, re.M)
        if heads and _h(heads[0][1]) % 31 == 0:
            raise OllamaError("simulated filter outage")
        return json.dumps([
            {"id": int(n), "match": _h(line) % 5 < 2, "reason": f"r{_h(line) % 97}"}
            for n, line in heads
        ])


class FakeScore(_Fake):
    """Verdict fields are hashes of the posting's title + id; ~1 posting in 17 is
    omitted from the batch (→ error marker) and, with ``call_outages``, ~1 call in 29
    fails outright. Which postings share a failing call depends on how they're grouped,
    so comparisons across different groupings turn call outages off."""
    model = "fake-score"
    ASPECTS = ("Vertical", "Skills", "Seniority", "Location", "Preferences")

    def __init__(self, latencies: list[float] | None = None, *, call_outages: bool = True):
        super().__init__(latencies)
        self.call_outages = call_outages

    def chat_json(self, system, user, schema, temperature=0.2, seed=None):
        self._record("score", system, user, temperature, seed)
        if self.call_outages and _h(user) % 29 == 0:
            raise OllamaError("simulated scoring outage")
        results = []
        for n, title, ext in re.findall(
            r"^### Posting (\d+)\nTitle: (.*)\nCompany position id: (.*)$", user, re.M
        ):
            k = _h(title + ext)
            if k % 17 == 0:
                continue
            results.append({
                "id": int(n), "matches_requirements": k % 3 != 0,
                "match_score": k % 101, "win_probability": (k // 7) % 101,
                "reasoning": f"fake verdict {k % 1000}",
                "strengths": [f"s{k % 13}", f"s{k % 11}"], "gaps": [f"g{k % 7}"],
                "score_breakdown": [
                    {"label": a, "score": (k >> (3 * i)) % 101, "rationale": f"{a} {k % 5}"}
                    for i, a in enumerate(self.ASPECTS)
                ],
                **({"salary_min": 100_000 + k % 50_000, "salary_max": 200_000 + k % 50_000,
                    "salary_currency": "USD", "salary_period": "year"} if k % 4 == 0 else {}),
            })
        return {"results": results}


def real_latencies(src: Path, scale: float) -> dict[str, list[float]]:
    """Observed LLM call latencies (seconds) per stage from the snapshot's llm_logs,
    multiplied by ``scale`` so a replayed drain finishes quickly."""
    eng = _engine(f"sqlite:///{src}")
    out = {"filter": [], "score": []}
    with eng.connect() as c:
        for fmt, ms in c.execute(text(
                "SELECT response_format, elapsed_ms FROM llm_logs WHERE status = 'ok' ORDER BY id")):
            out["score" if fmt == "json-schema" else "filter"].append(ms / 1000 * scale)
    eng.dispose()
    return out


# ── stats helpers ─────────────────────────────────────────────────────────────
def pct(values, q):
    v = sorted(values)
    return v[min(len(v) - 1, int(q * len(v)))] if v else None


def ratio(a, b):
    return round(a / b, 4) if b else None


def _loads(s):
    try:
        return json.loads(s) if s else None
    except (TypeError, ValueError):
        return None


# ── quality ───────────────────────────────────────────────────────────────────
def quality(src: Path, new: dict) -> dict:
    url = make_db(src, "quality", None)
    out: dict = {}
    with session(url) as db:
        pos = db.execute(select(
            Position.id, Position.company_id, Position.title, Position.location, Position.url,
            Position.description, Position.posted_at, Position.removed_at,
            Position.salary_min, Position.salary_max, Position.salary_source)).all()
        listed = [p for p in pos if p.removed_at is None]
        blank = [p for p in listed if not (p.description or "").strip()]
        ws_only = [p for p in pos if p.description and not p.description.strip()]
        lens = [len(p.description) for p in listed if (p.description or "").strip()]
        dup: dict = {}
        for p in listed:
            dup.setdefault((p.company_id, (p.title or "").strip().lower(),
                            (p.location or "").strip().lower()), []).append(p.id)
        out["catalog"] = {
            "positions": len(pos), "listed": len(listed), "removed": len(pos) - len(listed),
            "listed_without_description": len(blank),
            "listed_without_description_pct": ratio(len(blank), len(listed)),
            "whitespace_only_descriptions": len(ws_only),
            "description_chars_p10_p50_p90": [pct(lens, .1), pct(lens, .5), pct(lens, .9)],
            "listed_without_url": sum(1 for p in listed if not p.url),
            "listed_without_posted_at": sum(1 for p in listed if p.posted_at is None),
            "listed_with_salary_pct": ratio(sum(1 for p in listed if p.salary_max or p.salary_min), len(listed)),
            "salary_source": {s: sum(1 for p in listed if p.salary_source == s) for s in ("regex", "llm")},
            # same company + title + location; can be distinct requisitions (e.g. Amazon)
            "listed_sharing_company_title_location": sum(len(v) - 1 for v in dup.values() if len(v) > 1),
        }
        per_co = {}
        for c in db.scalars(select(Company).order_by(Company.id)):
            mine = [p for p in listed if p.company_id == c.id]
            per_co[c.name] = {
                "listed": len(mine), "ats": c.ats_type,
                "described_pct": ratio(sum(1 for p in mine if (p.description or "").strip()), len(mine)),
                "last_scraped_at": c.last_scraped_at.isoformat() if c.last_scraped_at else None,
            }
        out["companies"] = per_co
        newest = max((c.last_scraped_at for c in db.scalars(select(Company)) if c.last_scraped_at), default=None)
        out["stale_companies"] = {
            c.name: f"{(newest - c.last_scraped_at).days} days behind the newest crawl"
            for c in db.scalars(select(Company).where(Company.is_active == True))  # noqa: E712
            if newest and c.last_scraped_at and (newest - c.last_scraped_at).days >= 2
        }

        rows = db.scalars(select(MatchResult)).all()
        kinds = {"scored": 0, "filter_reject": 0, "excluded": 0, "error_retryable": 0, "error_terminal": 0}
        scored = []
        for m in rows:
            if m.model == matcher.ERROR_MODEL:
                kinds["error_retryable" if m.attempts < settings.score_max_attempts else "error_terminal"] += 1
            elif m.model == matcher.EXCLUDED_MODEL:
                kinds["excluded"] += 1
            elif not m.passed_filter and _loads(m.score_breakdown) == [] and not _loads(m.strengths):
                kinds["filter_reject"] += 1
            else:
                kinds["scored"] += 1
                scored.append(m)
        complete = [m for m in scored if matcher._has_real_reasoning(m.reasoning)
                    and _loads(m.strengths) and _loads(m.gaps) is not None
                    and len(_loads(m.score_breakdown) or []) >= 5]
        scores = [m.match_score for m in scored]
        removed_ids = {p.id for p in pos if p.removed_at is not None}
        active_resumes = {r for (r,) in db.execute(text("SELECT id FROM resumes WHERE is_active"))}
        out["matches"] = {
            "rows": len(rows), "by_kind": kinds,
            "scored_complete_pct": ratio(len(complete), len(scored)),
            "scored_missing_reasoning": sum(1 for m in scored if not matcher._has_real_reasoning(m.reasoning)),
            "scored_missing_strengths": sum(1 for m in scored if not _loads(m.strengths)),
            "scored_missing_gaps": sum(1 for m in scored if not _loads(m.gaps)),
            "scored_breakdown_under_5_aspects": sum(1 for m in scored if len(_loads(m.score_breakdown) or []) < 5),
            "score_p10_p50_p90": [pct(scores, .1), pct(scores, .5), pct(scores, .9)],
            "scored_passing_filter_pct": ratio(sum(1 for m in scored if m.passed_filter), len(scored)),
            "on_removed_postings": sum(1 for m in rows if m.position_id in removed_ids),
            "for_inactive_resumes": sum(1 for m in rows if m.resume_id not in active_resumes),
        }
        out["backlog"] = {f"user{u.id}": new["matcher"].count_pending(db, u) for u in users(db)}
    out["llm"] = _llm_quality(src)
    out["storage_bytes"] = _table_bytes(src)
    return out


def _llm_quality(src: Path) -> dict:
    eng = _engine(f"sqlite:///{src}")
    with eng.connect() as c:
        logs = c.execute(text(
            "SELECT created_at, model, response_format, status, elapsed_ms, prompt_tokens, eval_tokens, "
            "request_messages, response_content FROM llm_logs ORDER BY id")).all()
    eng.dispose()
    out: dict = {}
    for stage, fmt in (("filter", "text"), ("score", "json-schema")):
        calls = [r for r in logs if (r.response_format == fmt)]
        ok = [r for r in calls if r.status == "ok"]
        lat = [r.elapsed_ms / 1000 for r in ok]
        out[stage] = {
            "calls": len(calls), "errors": len(calls) - len(ok),
            "latency_s_p50_p90_mean": [pct(lat, .5), pct(lat, .9), round(statistics.mean(lat), 1) if lat else None],
            "total_s": round(sum(lat)),
        }
    # Scoring batches: postings asked vs verdicts returned, by month × batch size (by
    # month because prompt/schema changes over time would otherwise masquerade as a
    # batch-size effect).
    by_size: dict = {}
    for r in logs:
        if r.response_format != "json-schema" or r.status != "ok":
            continue
        prompt = (_loads(r.request_messages) or [{}])[-1].get("content", "")
        asked = prompt.count("### Posting ")
        if not asked:
            continue
        data = _loads(r.response_content) or {}
        res = data.get("results") if isinstance(data, dict) else None
        res = [x for x in (res or []) if isinstance(x, dict)]
        bucket = str(r.created_at)[:7] + " " + ("1-3" if asked <= 3 else "4-6" if asked <= 6 else "7-10")
        b = by_size.setdefault(bucket, {"calls": 0, "asked": 0, "returned": 0, "empty_strengths": 0,
                                        "empty_gaps": 0, "short_breakdown": 0, "scores": []})
        b["calls"] += 1
        b["asked"] += asked
        b["returned"] += min(asked, len({x.get("id") for x in res}))
        b["empty_strengths"] += sum(1 for x in res if not x.get("strengths"))
        b["empty_gaps"] += sum(1 for x in res if not x.get("gaps"))
        b["short_breakdown"] += sum(1 for x in res if len(x.get("score_breakdown") or []) < 5)
        b["scores"] += [x["match_score"] for x in res if isinstance(x.get("match_score"), int)]
    for b in by_size.values():
        scores = b.pop("scores")
        b["omitted_pct"] = ratio(b["asked"] - b["returned"], b["asked"])
        b["empty_strengths_pct"] = ratio(b["empty_strengths"], b["returned"])
        b["empty_gaps_pct"] = ratio(b["empty_gaps"], b["returned"])
        b["mean_score"] = round(statistics.mean(scores), 1) if scores else None
    out["score_batches_by_size"] = dict(sorted(by_size.items()))
    sizes = [((_loads(r.request_messages) or [{}])[-1].get("content", "")).count("### Posting ")
             for r in logs if r.response_format == "json-schema" and r.status == "ok"]
    out["postings_per_score_call_mean"] = round(statistics.mean([s for s in sizes if s]), 2) if any(sizes) else None
    out["self_consistency"] = _self_consistency(logs)
    return out


def _self_consistency(logs) -> dict:
    """The same prompt sent more than once: how often did the model answer the same?
    This is the noise floor any LLM-quality comparison has to beat."""
    groups: dict = {}
    for r in logs:
        if r.status == "ok":
            groups.setdefault((r.model, r.response_format, r.request_messages), []).append(r.response_content or "")
    filt_pairs = filt_agree = 0
    score_deltas: list[int] = []
    repeated = 0
    for (_, fmt, _), replies in groups.items():
        if len(replies) < 2:
            continue
        repeated += 1
        if fmt == "text":
            verdicts = []
            for t in replies:
                arr = matcher._extract_json_array(t) or []
                verdicts.append({x.get("id"): x.get("match") for x in arr if isinstance(x, dict)})
            for i in range(1, len(verdicts)):
                for k, v in verdicts[0].items():
                    if k in verdicts[i]:
                        filt_pairs += 1
                        filt_agree += verdicts[i][k] == v
        else:
            parsed = [{x.get("id"): x.get("match_score") for x in ((_loads(t) or {}).get("results") or [])
                       if isinstance(x, dict)} for t in replies]
            for i in range(1, len(parsed)):
                for k, v in parsed[0].items():
                    w = parsed[i].get(k)
                    if isinstance(v, int) and isinstance(w, int):
                        score_deltas.append(abs(v - w))
    return {
        "repeated_prompts": repeated,
        "filter_verdict_pairs": filt_pairs,
        "filter_verdict_agreement_pct": ratio(filt_agree, filt_pairs),
        "score_pairs": len(score_deltas),
        "score_abs_delta_mean_max": [round(statistics.mean(score_deltas), 1), max(score_deltas)] if score_deltas else None,
        "note": "filter runs at temperature 0.4 without a seed; scoring at temperature 0 + seed",
    }


def _table_bytes(src: Path) -> dict:
    eng = _engine(f"sqlite:///{src}")
    out = {}
    with eng.connect() as c:
        for table, col in (("positions", "description"), ("llm_logs", "request_messages"),
                           ("llm_logs", "response_content"), ("job_list_snapshots", "items_json")):
            n, size = c.execute(text(f"SELECT COUNT(*), COALESCE(SUM(LENGTH({col})), 0) FROM {table}")).one()
            out[f"{table}.{col}"] = {"rows": n, "bytes": size}
    eng.dispose()
    return out


# ── equivalence ───────────────────────────────────────────────────────────────
def _report_cases(db, u):
    day = db.scalar(select(func.min(MatchResult.created_at)).where(MatchResult.user_id == u.id))
    cases = {
        "dashboard(limit=10,min_results=5)": dict(limit=10, min_results=5),
        "snapshot(limit=500,include_below)": dict(limit=500, include_below_threshold=True),
        "api(min_score=50,limit=50,min_results=5)": dict(min_score=50, limit=50, min_results=5),
        "threshold-only(limit=50)": dict(limit=50),
        "backfill(min_score=101,min_results=7)": dict(min_score=101, limit=10, min_results=7),
        "limit=0": dict(limit=0, min_results=0),
    }
    if day is not None:
        cases["daily-push(on_date)"] = dict(on_date=day.date())
    return cases


def _latest(mods: dict, u: User, db) -> dict:
    return mods["reports"].get_latest_job_list(
        limit=10, offset=0, category="matching", min_score=0, min_win=0,
        posted_within_days=None, company_id=None, sort="match", user=u, db=db).model_dump()


def _compare_ranked(a: list[dict], b: list[dict]) -> str:
    """identical | tie-order (same rows up to the order of exactly-tied matches, and a
    different pick only inside the tie at the cut) | DIFFERENT."""
    if a == b:
        return "identical"
    key = lambda r: (r["match_score"], r["win_probability"])  # noqa: E731
    if len(a) != len(b) or [key(r) for r in a] != [key(r) for r in b]:
        return "DIFFERENT"
    groups_a, groups_b = {}, {}
    for r in a:
        groups_a.setdefault(key(r), []).append(json.dumps(r, sort_keys=True, default=str))
    for r in b:
        groups_b.setdefault(key(r), []).append(json.dumps(r, sort_keys=True, default=str))
    last = key(a[-1])
    for k in groups_a:
        if k != last and sorted(groups_a[k]) != sorted(groups_b[k]):
            return "DIFFERENT"
    return "tie-order"


_HEAD = re.compile(r"^(?:\d+\. (?=.* \| loc: .* \| dept: )|### Posting \d+\n)", re.M)


def _split_prompt(prompt: str) -> tuple[str, list[str]]:
    """A batch prompt as (text before the first posting, [each posting's block without
    its number])."""
    heads = list(_HEAD.finditer(prompt))
    if not heads:
        return prompt, []
    ends = [h.start() for h in heads[1:]] + [len(prompt)]
    return prompt[: heads[0].start()], [prompt[h.end() : e] for h, e in zip(heads, ends)]


def _compare_prompts(a: list[tuple], b: list[tuple]) -> str:
    """identical | tie-order (each call has the same framing and batch size, and the
    calls together carry exactly the same postings, only grouped/numbered differently
    — see the candidate-order check) | DIFFERENT."""
    if a == b:
        return "identical"
    if len(a) != len(b):
        return "DIFFERENT"
    sa = [_split_prompt(c[2]) for c in a]
    sb = [_split_prompt(c[2]) for c in b]
    same_frames = all(
        x[:2] + x[3:] == y[:2] + y[3:] and fx == fy and len(bx) == len(by)
        for x, y, (fx, bx), (fy, by) in zip(a, b, sa, sb)
    )
    same_postings = sorted(p for _, bl in sa for p in bl) == sorted(p for _, bl in sb for p in bl)
    return "tie-order" if same_frames and same_postings else "DIFFERENT"


def _runs_of_frame(calls: list[tuple]) -> list[list[int]]:
    """Posting counts of consecutive scoring calls that share framing (one user ×
    interest), one list per run."""
    runs: list[tuple[str, list[int]]] = []
    for c in calls:
        frame, blocks = _split_prompt(c[2])
        if runs and runs[-1][0] == frame:
            runs[-1][1].append(len(blocks))
        else:
            runs.append((frame, [len(blocks)]))
    return [sizes for _, sizes in runs]


def _compare_regrouped(a: list[tuple], b: list[tuple], size: int) -> str:
    """identical | regrouped (every posting is sent exactly as often, under the same
    framing and sampling options, and ``b`` fills each call to ``size`` except the last
    one of each user × interest) | DIFFERENT."""
    if a == b:
        return "identical"

    def items(calls):
        out = []
        for c in calls:
            frame, blocks = _split_prompt(c[2])
            out.extend((c[:2] + c[3:], frame, blk) for blk in blocks)
        return sorted(out, key=repr)

    full = all(all(n == size for n in sizes[:-1]) and 0 < sizes[-1] <= size
               for sizes in _runs_of_frame(b))
    return "regrouped" if full and items(a) == items(b) else "DIFFERENT"


def _snapshot_state(db) -> dict:
    m = db.execute(select(
        MatchResult.user_id, MatchResult.position_id, MatchResult.resume_id, MatchResult.interest_id,
        MatchResult.passed_filter, MatchResult.match_score, MatchResult.win_probability,
        MatchResult.reasoning, MatchResult.strengths, MatchResult.gaps, MatchResult.score_breakdown,
        MatchResult.model, MatchResult.attempts)).all()
    p = db.execute(select(
        Position.id, Position.company_id, Position.external_id, Position.title, Position.location,
        Position.url, Position.description, Position.removed_at.is_(None), Position.salary_min,
        Position.salary_max, Position.salary_currency, Position.salary_period, Position.salary_source)).all()
    return {"match_results": sorted(map(tuple, m), key=repr), "positions": sorted(map(tuple, p), key=repr)}


def _diff_state(a: dict, b: dict) -> dict:
    out = {}
    for k in a:
        sa, sb = set(a[k]), set(b[k])
        out[k] = {"rows": len(a[k]), "only_baseline": len(sa - sb), "only_new": len(sb - sa)}
    return out


def _drain(url: str, mod, lookahead: int, latencies=None, *, trace_memory: bool = False,
           score_batch_size: int | None = None, call_outages: bool = True) -> dict:
    """Run ``mod``'s drain for every user against fake LLMs; return the prompts sent,
    the run results and the final DB state (and, with ``trace_memory``, the drain's
    peak Python memory — the state snapshot afterwards is not counted).
    ``score_batch_size`` defaults to the configured one."""
    settings.score_filter_lookahead = lookahead
    settings.score_batch_size = score_batch_size or _SCORE_BATCH
    filt = FakeFilter((latencies or {}).get("filter"))
    score = FakeScore((latencies or {}).get("score"), call_outages=call_outages)
    runs = []
    peak = None
    statements: Counter = Counter()

    def count(_conn, _cursor, stmt, *_args):
        statements[stmt.lstrip().split(None, 1)[0].upper()] += 1

    with session(url) as db:
        u_list = users(db)
        event.listen(db.get_bind(), "before_cursor_execute", count)
        if trace_memory:
            tracemalloc.start()
        started = time.perf_counter()
        for u in u_list:
            res = mod.RunResult()
            mod._score_locked(db, u, res, client=score, filter_client=filt, deadline=None)
            db.commit()
            runs.append((u.id, res.scored, res.filtered, res.budget_exhausted, res.time_exhausted,
                         tuple(res.errors), len(res.match_ids)))
        wall = time.perf_counter() - started
        if trace_memory:
            peak = round(tracemalloc.get_traced_memory()[1] / 1e6, 1)
            tracemalloc.stop()
        event.remove(db.get_bind(), "before_cursor_execute", count)
        state = _snapshot_state(db)
    return {"filter_calls": filt.calls, "score_calls": score.calls, "runs": runs, "state": state,
            "wall_s": wall, "peak_mb": peak, "statements": dict(sorted(statements.items()))}


def _crawl_inputs(db) -> dict:
    """A deterministic re-crawl for every company: today's listing minus every 10th
    posting (→ removed), plus new postings incl. blank / missing descriptions."""
    out = {}
    for c in db.scalars(select(Company).order_by(Company.id)):
        stored = db.execute(select(Position).where(Position.company_id == c.id).order_by(Position.id)).scalars().all()
        sp = [scraper.ScrapedPosition(
            external_id=p.external_id, title=p.title, location=p.location, department=p.department,
            employment_type=p.employment_type, url=p.url or f"https://example.test/{c.id}/{p.external_id}",
            description=p.description, posted_at=p.posted_at) for p in stored if p.id % 10]
        for i, d in enumerate(["New role\nwith text $150,000 - $180,000 a year", "   ", None, "Another role", "\t"]):
            sp.append(scraper.ScrapedPosition(
                external_id=f"new-{c.id}-{i}", title=f"New role {i}", location="Remote",
                url=f"https://example.test/{c.id}/new-{i}", description=d))
        out[c.id] = scraper.ScrapeResult(positions=sp, live_external_ids={s.external_id for s in sp},
                                         coverage="full")
    return out


@contextmanager
def offline_scraper(inputs: dict):
    """Replay ``inputs`` as the scrape of each company, and answer detail-page
    description fetches locally — nothing here may touch the network."""
    names = ("scrape_company", "fetch_eightfold_descriptions", "fetch_uber_descriptions")
    orig = {n: getattr(scraper, n) for n in names}
    detail = lambda urls, cap: {u: f"Fetched detail for {u}" for u in urls[:cap]}  # noqa: E731
    scraper.scrape_company = lambda company: inputs[company.id]
    scraper.fetch_eightfold_descriptions = scraper.fetch_uber_descriptions = detail
    try:
        yield
    finally:
        for n, f in orig.items():
            setattr(scraper, n, f)


def _crawl(url: str, mod, inputs: dict, *, eightfold: bool) -> dict:
    with offline_scraper(inputs), session(url) as db:
        if eightfold:  # exercise the description-heal path on every company
            for c in db.scalars(select(Company)):
                c.ats_type = "eightfold"
            db.commit()
        new_counts = []
        for c in db.scalars(select(Company).order_by(Company.id)).all():
            new, errs = mod._upsert_positions(db, c)
            new_counts.append((c.id, len(new), tuple(errs)))
            db.commit()
        return {"new": new_counts, "state": _snapshot_state(db)}


def equivalence(src: Path, old: dict, new: dict, pg: str | None) -> dict:
    out: dict = {"backend": "postgres" if pg else "sqlite", "checks": []}
    check = lambda name, ok, **kw: out["checks"].append({"check": name, "result": ok, **kw})  # noqa: E731

    # 1) Read paths on the perturbed copy. Legacy blank descriptions are normalized at
    #    boot (db._null_blank_descriptions); show the baseline is unaffected by that,
    #    then compare it with the new code.
    url = make_db(src, "eq_read", pg, perturb=True)
    with session(url) as db:
        before = {u.id: old["matcher"].count_pending(db, u) for u in users(db)}
        normalized = app_db._null_blank_descriptions(db)
        db.commit()
        base = {u.id: old["matcher"].count_pending(db, u) for u in users(db)}
        mine = {u.id: new["matcher"].count_pending(db, u) for u in users(db)}
        # Only meaningful for a baseline that strips descriptions in Python; one that
        # already counts in SQL (29a3e86 on) depends on this normalization itself.
        sql_baseline = hasattr(old["matcher"], "described_clause")
        check("count_pending: baseline unchanged by blank-description normalization",
              "n/a: baseline counts in SQL" if sql_baseline
              else "identical" if before == base else "DIFFERENT", normalized_rows=normalized)
        check("count_pending: baseline vs new, every user", "identical" if base == mine else "DIFFERENT",
              users=len(base), total_backlog=sum(base.values()),
              diffs={k: (base[k], mine[k]) for k in base if base[k] != mine[k]})
        tally: dict = {}
        for u in users(db):
            for name, kw in _report_cases(db, u).items():
                r = _compare_ranked(old["reporter"].build_report(db, u, **kw),
                                    new["reporter"].build_report(db, u, **kw))
                tally.setdefault(r, []).append(f"user{u.id}:{name}")
        verdicts = []
        first_seen = dict(db.execute(select(Position.id, Position.first_seen_at)).all())
        for u in users(db):
            a_all, b_all = _drain_setup(old["matcher"], db, u), _drain_setup(new["matcher"], db, u)
            for a_rows, b_rows in zip(a_all, b_all):
                a = [(first_seen[r.id], r.id) for r in a_rows]
                b = [(first_seen[r.id], r.id) for r in b_rows]
                verdicts.append("identical" if a == b else
                                "tie-order" if sorted(a) == sorted(b) and [t[0] for t in a] == [t[0] for t in b]
                                else "DIFFERENT")
        check("drain candidate order: baseline vs new, every user × interest",
              "DIFFERENT" if "DIFFERENT" in verdicts else "identical" if set(verdicts) <= {"identical"} else "tie-order",
              counts={v: verdicts.count(v) for v in set(verdicts)},
              tied_postings=db.scalar(select(func.coalesce(func.sum(text("n")), 0)).select_from(
                  select(func.count().label("n")).select_from(Position).group_by(Position.first_seen_at)
                  .having(func.count() > 1).subquery())))
        before = {u.id: [r.model_dump() for r in old["reports"].get_job_list_runs(user=u, db=db)] for u in users(db)}
        filled = app_db._backfill_snapshot_counts(db)
        db.commit()
        base_runs = {u.id: [r.model_dump() for r in old["reports"].get_job_list_runs(user=u, db=db)] for u in users(db)}
        new_runs = {u.id: [r.model_dump() for r in new["reports"].get_job_list_runs(user=u, db=db)] for u in users(db)}
        check("GET /job-lists/runs: baseline unchanged by the item_count backfill",
              "identical" if before == base_runs else "DIFFERENT", backfilled_rows=filled)
        check("GET /job-lists/runs: baseline vs new, every user",
              "identical" if base_runs == new_runs else "DIFFERENT",
              snapshots=sum(len(v) for v in base_runs.values()))
        latest = [_latest(m, u, db) for u in users(db) for m in (old, new)]
        check("GET /job-lists/latest: baseline vs new, every user",
              "identical" if all(latest[i] == latest[i + 1] for i in range(0, len(latest), 2)) else "DIFFERENT")
        check("build_report: baseline vs new, every user × 7 parameter sets",
              "DIFFERENT" if "DIFFERENT" in tally else "identical" if set(tally) == {"identical"} else "tie-order",
              counts={k: len(v) for k, v in tally.items()},
              different=tally.get("DIFFERENT", [])[:10], tie_order=tally.get("tie-order", [])[:10])

    # 2) The scoring drain: every LLM request and every persisted row.
    #    a) One posting per scoring call: nothing for the scoring pool to regroup, so
    #       the new code must send byte-identical requests and write identical rows,
    #       call outages included.
    #    b) The configured batch size. The new code pools filter survivors into full
    #       scoring calls, so those calls are regrouped by design; with whole-call
    #       outages off, the filter calls and every row must still match exactly, and
    #       the scoring calls must carry the same postings, each sent once.
    def drained(label, mod, la, size, outages):
        u = make_db(src, f"eq_drain_{label}", pg, perturb=True)
        with session(u) as db:
            app_db._null_blank_descriptions(db)
            db.commit()
        return _drain(u, mod, la, score_batch_size=size, call_outages=outages)

    same = lambda d: all(not v["only_baseline"] and not v["only_new"] for v in d.values())  # noqa: E731
    b = drained("baseline_b1", old["matcher"], 0, 1, True)
    for la in (0, 2):
        n = drained(f"new_b1_la{la}", new["matcher"], la, 1, True)
        label = f"new_la{la}, 1 posting per scoring call"
        check(f"drain prompts: baseline vs {label} (filter calls, in order)",
              _compare_prompts(b["filter_calls"], n["filter_calls"]),
              calls=[len(b["filter_calls"]), len(n["filter_calls"])])
        check(f"drain prompts: baseline vs {label} (scoring calls, in order)",
              _compare_prompts(b["score_calls"], n["score_calls"]),
              calls=[len(b["score_calls"]), len(n["score_calls"])])
        check(f"drain results: baseline vs {label} (run summaries)",
              "identical" if b["runs"] == n["runs"] else "DIFFERENT")
        diff = _diff_state(b["state"], n["state"])
        check(f"drain DB state: baseline vs {label} (match_results + positions)",
              "identical" if same(diff) else "DIFFERENT", detail=diff)

    size = _SCORE_BATCH
    b = drained(f"baseline_b{size}", old["matcher"], 0, size, False)
    volume = {"baseline": {"filter_calls": len(b["filter_calls"]), "score_calls": len(b["score_calls"]),
                           "scored": sum(r[1] for r in b["runs"]), "filtered": sum(r[2] for r in b["runs"])}}
    for la in (0, 2):
        n = drained(f"new_b{size}_la{la}", new["matcher"], la, size, False)
        label = f"new_la{la}, score_batch_size {size}"
        check(f"drain prompts: baseline vs {label} (filter calls, in order)",
              _compare_prompts(b["filter_calls"], n["filter_calls"]),
              calls=[len(b["filter_calls"]), len(n["filter_calls"])])
        check(f"drain prompts: baseline vs {label} (scoring calls: same postings, pooled)",
              _compare_regrouped(b["score_calls"], n["score_calls"], size),
              calls=[len(b["score_calls"]), len(n["score_calls"])],
              postings_per_call=[round(sum(map(sum, _runs_of_frame(r["score_calls"])))
                                       / max(1, len(r["score_calls"])), 2) for r in (b, n)])
        # The error texts name how many postings a call dropped, which depends on the
        # grouping; compare everything else.
        strip = lambda runs: [r[:5] + r[6:] for r in runs]  # noqa: E731
        check(f"drain results: baseline vs {label} (run summaries, error texts aside)",
              "identical" if strip(b["runs"]) == strip(n["runs"]) else "DIFFERENT")
        diff = _diff_state(b["state"], n["state"])
        check(f"drain DB state: baseline vs {label} (match_results + positions)",
              "identical" if same(diff) else "DIFFERENT", detail=diff)
        volume[f"new_la{la}"] = {"score_calls": len(n["score_calls"])}
    out["drain_volume"] = volume

    # 3) The crawl upsert (dedupe, removals, new rows, salary parse, description heal).
    for eightfold in (False, True):
        states = {}
        for label, mod in (("baseline", old["matcher"]), ("new", new["matcher"])):
            u = make_db(src, f"eq_crawl_{label}", pg, perturb=True)
            with session(u) as db:
                app_db._null_blank_descriptions(db)
                db.commit()
                inputs = _crawl_inputs(db)
            states[label] = _crawl(u, mod, inputs, eightfold=eightfold)
        a, n = states["baseline"], states["new"]
        diff = _diff_state(a["state"], n["state"])
        same = a["new"] == n["new"] and all(not d["only_baseline"] and not d["only_new"] for d in diff.values())
        check(f"crawl upsert ({'eightfold heal path' if eightfold else 'full-board ATS'}): baseline vs new",
              "identical" if same else "DIFFERENT", detail=diff)
    return out


# ── perf ──────────────────────────────────────────────────────────────────────
def _time(fn, repeat: int, after=lambda: None) -> float:
    fn()  # warm
    after()
    samples = []
    for _ in range(repeat):
        t = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - t)
        after()  # e.g. empty the identity map so no run is served from the last one
    return round(statistics.median(samples) * 1000, 2)


def _peak(fn, after=lambda: None) -> float:
    tracemalloc.start()
    try:
        fn()
        return round(tracemalloc.get_traced_memory()[1] / 1e6, 2)
    finally:
        tracemalloc.stop()
        after()


def _busiest_user(db) -> User:
    return max(users(db), key=lambda u: len(matcher._user_companies(db, u)) * 10_000
               + (db.scalar(select(func.count()).select_from(MatchResult).where(MatchResult.user_id == u.id)) or 0))


def _drain_setup(m, db, u) -> list[list]:
    """The drain's candidate postings per active interest, in drain order, through
    whichever API ``m`` has: the matcher before 29a3e86 loaded every listed posting and
    filtered in Python; later ones ask SQL for the pending ids."""
    resume, interests, companies = m._active_inputs(db, u)
    if not (resume and interests and companies):
        return []
    cids = [c.id for c in companies]
    if hasattr(m, "_pending_postings"):
        return [m._pending_postings(db, u, resume, i, cids) for i in interests]
    described = m._described(list(db.scalars(select(Position).where(
        Position.company_id.in_(cids), Position.removed_at.is_(None)))))
    already = {(r.position_id, r.interest_id) for r in db.scalars(select(MatchResult).where(
        MatchResult.user_id == u.id, MatchResult.resume_id == resume.id).where(m._settled_clause()))}
    return [[p for p in described if (p.id, i.id) not in already] for i in interests]


def perf(src: Path, old: dict, new: dict, pg: str | None, scale: int, repeat: int) -> dict:
    url = make_db(src, f"perf_x{scale}", pg, scale=scale)
    out: dict = {"backend": "postgres" if pg else "sqlite", "scale": scale, "cases": []}
    with session(url) as db:
        app_db._null_blank_descriptions(db)
        app_db._backfill_snapshot_counts(db)
        db.commit()
        out["positions"] = db.scalar(select(func.count()).select_from(Position))
        out["match_results"] = db.scalar(select(func.count()).select_from(MatchResult))
        u = _busiest_user(db)
        everyone = users(db)

        cases = {
            "count_pending (busiest user)": lambda m, r: m["matcher"].count_pending(db, u),
            "count_pending (every user = one status sweep)":
                lambda m, r: [m["matcher"].count_pending(db, x) for x in everyone],
            "build_report dashboard (limit=10, min_results=5)":
                lambda m, r: r.build_report(db, u, limit=10, min_results=5),
            "build_report snapshot (limit=500, include_below)":
                lambda m, r: r.build_report(db, u, limit=500, include_below_threshold=True),
            "GET /job-lists/latest (dashboard poll)": lambda m, r: _latest(m, u, db),
            "GET /job-lists/runs (saved-runs list)": lambda m, r: m["reports"].get_job_list_runs(user=u, db=db),
        }
        for name, fn in cases.items():
            row = {"case": name}
            for label, mods in (("baseline", old), ("new", new)):
                call = lambda f=fn, mods=mods: f(mods, mods["reporter"])  # noqa: E731
                row[f"{label}_ms"] = _time(call, repeat, db.expunge_all)
                row[f"{label}_peak_mb"] = _peak(call, db.expunge_all)
            out["cases"].append(row)
        row = {"case": "drain setup (candidate load, busiest user)"}
        for label, m in (("baseline", old["matcher"]), ("new", new["matcher"])):
            fn = lambda m=m: _drain_setup(m, db, u)  # noqa: E731
            row[f"{label}_ms"] = _time(fn, max(1, repeat // 3), db.expunge_all)
            row[f"{label}_peak_mb"] = _peak(fn, db.expunge_all)
        out["cases"].append(row)

    # Crawl upsert of the biggest company (scrape replayed, no network).
    with session(url) as db:
        inputs = _crawl_inputs(db)
        cid = max(inputs, key=lambda k: len(inputs[k].positions))
    row = {"case": f"crawl upsert (largest company, {len(inputs[cid].positions)} postings)"}
    for label, mod in (("baseline", old["matcher"]), ("new", new["matcher"])):
        with offline_scraper(inputs), session(url) as db:
            c = db.get(Company, cid)

            def call(c=c, mod=mod):
                mod._upsert_positions(db, c)
                db.rollback()
            row[f"{label}_ms"] = _time(call, max(1, repeat // 3))
            row[f"{label}_peak_mb"] = _peak(call)
    out["cases"].append(row)
    for r in out["cases"]:
        r["speedup"] = ratio(r["baseline_ms"], r["new_ms"])
        r["memory_ratio"] = ratio(r["baseline_peak_mb"], r["new_peak_mb"])
    return out


def drain_perf(src: Path, old: dict, new: dict, pg: str | None, latency_scale: float) -> dict:
    """A full drain of the perturbed backlog with every LLM call taking a latency
    replayed from the snapshot's llm_logs (× ``latency_scale``). Replayed latencies
    don't grow with the postings in a call, so they understate a pooled scoring call;
    the live A/B (scripts/ab_test.py) measures that properly."""
    lat = real_latencies(src, latency_scale)
    out = {"latency_scale": latency_scale, "runs": {}}
    variants = [("baseline", old["matcher"], 0), ("new_la0", new["matcher"], 0),
                ("new_la2", new["matcher"], 2)]
    if hasattr(old["matcher"], "_filtered_batches"):  # the baseline has look-ahead too
        variants.insert(1, ("baseline_la2", old["matcher"], 2))
    for label, mod, la in variants:
        u = make_db(src, f"drainperf_{label}", pg, perturb=True)
        with session(u) as db:
            app_db._null_blank_descriptions(db)
            db.commit()
        r = _drain(u, mod, la, lat)
        u2 = make_db(src, f"drainperf_{label}_mem", pg, perturb=True)
        with session(u2) as db:
            app_db._null_blank_descriptions(db)
            db.commit()
        peak = _drain(u2, mod, la, trace_memory=True)["peak_mb"]  # separate: tracing slows a run
        llm_s = sum(lat["filter"][i % len(lat["filter"])] for i in range(len(r["filter_calls"]))) + \
            sum(lat["score"][i % len(lat["score"])] for i in range(len(r["score_calls"])))
        out["runs"][label] = {
            "wall_s": round(r["wall_s"], 2), "llm_latency_sum_s": round(llm_s, 2),
            "filter_calls": len(r["filter_calls"]), "score_calls": len(r["score_calls"]),
            "peak_mb": peak, "sql_statements": r["statements"],
        }
    b = out["runs"]["baseline"]["wall_s"]
    for k, v in out["runs"].items():
        v["speedup_vs_baseline"] = ratio(b, v["wall_s"])
    settings.score_filter_lookahead = 2
    return out


# ── cli ───────────────────────────────────────────────────────────────────────
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=("quality", "equivalence", "perf", "drain", "all"))
    ap.add_argument("--db", required=True,
                    help="SQLite snapshot file, or a database URL to snapshot first (read-only)")
    ap.add_argument("--pg", help="admin URL of a disposable Postgres server")
    ap.add_argument("--baseline", default="HEAD", help="git revision to compare against (default HEAD)")
    ap.add_argument("--scale", type=int, default=1, help="clone the catalog N× for perf")
    ap.add_argument("--repeat", type=int, default=9)
    ap.add_argument("--latency-scale", type=float, default=0.005,
                    help="multiply replayed LLM latencies by this in the drain benchmark")
    ap.add_argument("--out", type=Path, help="write the JSON report here")
    args = ap.parse_args()

    report: dict = {"snapshot": make_url(args.db).render_as_string() if "://" in args.db else Path(args.db).name}
    try:
        args.db = snapshot_from_url(args.db) if "://" in args.db else Path(args.db)
        if args.what in ("equivalence", "perf", "drain", "all"):
            report["baseline"], old = load_baseline(args.baseline)
        if args.what in ("quality", "all"):
            report["quality"] = quality(args.db, NEW)
        backends = [None] + ([args.pg] if args.pg else [])
        if args.what in ("equivalence", "all"):
            report["equivalence"] = [equivalence(args.db, old, NEW, b) for b in backends]
        if args.what in ("perf", "all"):
            report["perf"] = [perf(args.db, old, NEW, b, s, args.repeat)
                              for b in backends for s in sorted({1, args.scale})]
        if args.what in ("perf", "drain", "all"):
            report["drain"] = drain_perf(args.db, old, NEW, None, args.latency_scale)
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    blob = json.dumps(report, indent=2, default=str)
    if args.out:
        args.out.write_text(blob)
    print(blob)


if __name__ == "__main__":
    main()
