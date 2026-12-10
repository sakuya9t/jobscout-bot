"""Live A/B test of the matcher changes that alter what the model sees.

`measure.py` proves the optimizations that keep prompts byte-identical; these three
cannot be proved that way, because they change the prompts. This script sends them to
the real models with one user's own resume, interest, models and API key, and
compares each variant with production on the same postings:

  scoring  control  each posting scored in batches sized like production's (sizes drawn
                    from the user's own scoring calls in llm_logs)
           pool5    survivors pooled into batches of 5
           pool10   batches of score_batch_size (10): what pooling filter survivors gives
  filter   filter_now   production filter: batches of 10, temperature 0.4, no seed
           filter_det   the same prompts at temperature 0 with the scoring seed
           title_only   title, location and department only, 30 per call, as a pre-screen

Every arm runs twice with identical prompts, so its effect can be judged against the
noise of simply repeating a call. Samples come from the user's settled match rows:
postings the scoring model rated (by score band) and postings the filter rejected.

Each call is appended to ``<out>.calls.jsonl`` as it completes, and a rerun with the
same arguments skips calls already recorded, so an interruption never re-bills them.
The analysis goes to ``<out>`` (aggregates only); the JSONL holds model output about
the user's resume, so keep it private.

  python scripts/ab_test.py --db <db url> --user 1 --env-file <path to .env> \\
      --out ab.json [--dry-run]

Only the LLM provider's host is contacted; ``--db`` should be a copy, but nothing is
written to it.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]


def _env_value(path: Path, key: str) -> str | None:
    for line in path.read_text().splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip().strip("'\"")
    return None


def _configure(args) -> None:
    """Point the app at ``--db`` and take the secret key (which decrypts the stored API
    key) from ``--env-file``, before any app module is imported."""
    os.environ["JOBSCOUT_DATABASE_URL"] = args.db
    if args.env_file and "JOBSCOUT_SECRET_KEY" not in os.environ:
        key = _env_value(Path(args.env_file), "JOBSCOUT_SECRET_KEY")
        if key:
            os.environ["JOBSCOUT_SECRET_KEY"] = key
    for k, v in {"JOBSCOUT_LOG_OLLAMA": "0", "JOBSCOUT_LOG_SCORING_EVENTS": "0",
                 "JOBSCOUT_SCHEDULER_ENABLED": "0", "JOBSCOUT_BACKGROUND_WORKERS_ENABLED": "0",
                 "JOBSCOUT_LOG_LEVEL": "ERROR"}.items():
        os.environ[k] = v
    sys.path.insert(0, str(ROOT))


SEED = 20261209
SCORE_STRATA = {"scored>=70": (70, 101), "scored50-69": (50, 70), "scored<50": (0, 50)}
TITLE_ONLY_BATCH = 30
TITLE_ONLY_NOTE = (
    "\nYou see ONLY each posting's title, location and department, not its description. "
    "Use match=false only when those alone clearly rule the role out; when they don't "
    "settle it, use match=true."
)


# ── network: only the LLM host, with per-call attempt counts ──────────────────
class _HttpxProxy:
    """Stands in for ``httpx`` inside ollama_client: refuses any host but the LLM
    provider's and counts the attempts the production retry policy makes per call."""

    def __init__(self, real, host: str):
        self._real, self._host, self.local = real, host, threading.local()

    def __getattr__(self, name):
        return getattr(self._real, name)

    def post(self, url, *a, **kw):
        if urlparse(url).hostname != self._host:
            raise RuntimeError(f"ab_test: refusing to contact {url}")
        self.local.attempts = getattr(self.local, "attempts", 0) + 1
        return self._real.post(url, *a, **kw)

    def get(self, url, *a, **kw):
        if urlparse(url).hostname != self._host:
            raise RuntimeError(f"ab_test: refusing to contact {url}")
        return self._real.get(url, *a, **kw)


# ── data ──────────────────────────────────────────────────────────────────────
def _production_batch_sizes(db, model: str, since: str) -> Counter:
    from sqlalchemy import text

    rows = db.execute(text(
        "select request_messages from llm_logs where model = :m and status = 'ok' "
        "and response_format = 'json-schema' and created_at >= :since"
    ), {"m": model, "since": since}).scalars()
    sizes = Counter()
    for msgs in rows:
        n = (msgs or "").count("### Posting ")
        if n:
            sizes[n] += 1
    return sizes


def _sample(db, user, resume, interest, cfg, args):
    from sqlalchemy import select

    from app.models import MatchResult, Position
    from app.services import matcher

    def pool(*conds):
        rows = db.execute(
            select(MatchResult.position_id, MatchResult.match_score)
            .join(Position, Position.id == MatchResult.position_id)
            .where(MatchResult.user_id == user.id, MatchResult.resume_id == resume.id,
                   MatchResult.interest_id == interest.id, MatchResult.created_at >= args.since,
                   matcher.described_clause(), *conds)
            .order_by(MatchResult.position_id)
        ).all()
        return rows

    scored = pool(MatchResult.passed_filter.is_(True), MatchResult.model == cfg.main_model)
    rejected = pool(MatchResult.passed_filter.is_(False), MatchResult.model == cfg.light_model)
    rng = random.Random(SEED)
    stored = {pid: s for pid, s in scored}
    by_stratum = {k: [pid for pid, s in scored if lo <= s < hi] for k, (lo, hi) in SCORE_STRATA.items()}
    score_ids = {k: rng.sample(v, min(args.score_per_stratum, len(v))) for k, v in by_stratum.items()}
    filter_n = {"scored>=70": 30, "scored50-69": 25, "scored<50": 15}
    filter_ids = {k: rng.sample(by_stratum[k], min(n, len(by_stratum[k]))) for k, n in filter_n.items()}
    filter_ids["filter-rejected"] = rng.sample([pid for pid, _ in rejected], min(50, len(rejected)))
    population = {k: len(v) for k, v in by_stratum.items()} | {"filter-rejected": len(rejected)}
    return score_ids, filter_ids, stored, population


def _batches(ids: list[int], sizes: list[int]) -> list[list[int]]:
    out, i = [], 0
    for n in sizes:
        if i >= len(ids):
            break
        out.append(ids[i : i + n])
        i += n
    return out


def _plan(score_ids, filter_ids, prod_sizes: Counter, args) -> list[dict]:
    """Every call to make, in a fixed order: (experiment, arm, run, batch)."""
    calls = []
    rng = random.Random(SEED + 1)
    all_score = sorted(p for v in score_ids.values() for p in v)
    sizes, weights = zip(*sorted(prod_sizes.items())) if prod_sizes else ((2,), (1,))
    for arm in ("control", "pool5", "pool10"):
        ids = all_score[:]
        rng.shuffle(ids)
        if arm == "control":
            draw = rng.choices(sizes, weights=weights, k=len(ids))
        else:
            draw = [5 if arm == "pool5" else args.pool_size] * len(ids)
        for b, batch in enumerate(_batches(ids, draw)):
            for run in (1, 2):
                calls.append({"exp": "score", "arm": arm, "run": run, "batch": b, "ids": batch})
    all_filter = sorted(p for v in filter_ids.values() for p in v)
    ids = all_filter[:]
    rng.shuffle(ids)
    for arm, size in (("filter_now", args.filter_batch), ("filter_det", args.filter_batch),
                      ("title_only", TITLE_ONLY_BATCH)):
        for b, batch in enumerate(_batches(ids, [size] * len(ids))):
            for run in (1, 2):
                calls.append({"exp": "filter", "arm": arm, "run": run, "batch": b, "ids": batch})
    return calls


def _key(c: dict) -> str:
    return f"{c['exp']}/{c['arm']}/{c['run']}/{c['batch']}"


# ── calls ─────────────────────────────────────────────────────────────────────
def _title_only_prompt(interest, positions) -> str:
    from app.services import matcher

    blocks = [f"{i}. {p.title} | loc: {p.location or 'n/a'} | dept: {p.department or 'n/a'}"
              for i, p in enumerate(positions, 1)]
    return ("## CANDIDATE REQUIREMENTS\n" + matcher._requirement_lines(interest) + "\n\n"
            "## JOB POSTINGS (decide a match for each, by its number)\n" + "\n".join(blocks) + "\n")


def _verdict_row(v) -> dict | None:
    from app.services import matcher

    if v is None:
        return None
    aspects = {matcher._aspect_key(s.label) for s in v.score_breakdown} - {None}
    return {
        "score": v.match_score, "win": v.win_probability, "mr": v.matches_requirements,
        "reasoning_chars": len(v.reasoning or ""), "strengths": len(v.strengths),
        "gaps": len(v.gaps), "aspects": len(aspects),
        "rationales": sum(1 for s in v.score_breakdown if (s.rationale or "").strip()),
        "salary": [v.salary_min, v.salary_max, v.salary_currency, v.salary_period],
    }


def _run_call(c: dict, ctx: dict) -> dict:
    from app.config import settings
    from app.services import matcher
    from app.services.ollama_client import OllamaBudgetError, OllamaError

    positions = [ctx["positions"][i] for i in c["ids"]]
    client = ctx["score_client"] if c["exp"] == "score" else ctx["filter_client"]
    proxy: _HttpxProxy = ctx["proxy"]
    proxy.local.attempts = 0
    stats = ctx["stats"]
    stats.payload = None
    out = dict(c, model=client.model)
    started = time.perf_counter()
    try:
        if c["exp"] == "score":
            prompt = matcher._build_score_prompt(ctx["resume"], ctx["interest"], positions, single=False)
            data = client.chat_json(matcher.SYSTEM_PROMPT, prompt, matcher.MATCH_BATCH_SCHEMA,
                                    temperature=settings.score_temperature, seed=settings.score_seed)
            parsed = matcher._parse_score_response(data, positions, single=False)
            out["verdicts"] = {str(p.id): _verdict_row(v) for p, v in parsed}
        else:
            if c["arm"] == "title_only":
                system = matcher.FILTER_SYSTEM_PROMPT + TITLE_ONLY_NOTE
                prompt = _title_only_prompt(ctx["interest"], positions)
            else:
                system = matcher.FILTER_SYSTEM_PROMPT
                prompt = matcher._build_filter_batch_prompt(ctx["interest"], positions)
            if c["arm"] == "filter_det":
                text = client.chat_text_seeded(system, prompt, 0.0, settings.score_seed)
            else:
                text = client.chat_text(system, prompt)
            ids_answered = {item.get("id") for item in matcher._extract_json_array(text) or []
                            if isinstance(item, dict)}
            verdicts = matcher._parse_filter_batch(text, positions)
            out["verdicts"] = {str(p.id): verdicts[p.id][0] for p in positions}
            out["answered"] = sum(1 for i in range(1, len(positions) + 1) if i in ids_answered)
        out["prompt_chars"] = len(prompt)
    except OllamaBudgetError as exc:
        out["error"], out["budget"] = str(exc)[:300], True
    except OllamaError as exc:
        out["error"] = str(exc)[:300]
    out["elapsed_s"] = round(time.perf_counter() - started, 2)
    out["attempts"] = proxy.local.attempts
    p = stats.payload or {}
    out["prompt_tokens"], out["eval_tokens"] = p.get("prompt_eval_count"), p.get("eval_count")
    out["done_reason"] = p.get("done_reason")
    return out


def _clients(cfg):
    from app.services.ollama_client import OllamaClient

    stats = threading.local()

    class Recording(OllamaClient):
        """Production client; keeps the raw payload so token counts can be read."""

        def _send(self, body):
            payload = super()._send(body)
            stats.payload = payload
            return payload

        def chat_text_seeded(self, system, user, temperature, seed):
            payload = self._send({
                "model": self.model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "stream": False,
                "options": {"temperature": temperature, "seed": seed},
            })
            return payload.get("message", {}).get("content", "")

    score = Recording(base_url=cfg.base_url, api_key=cfg.api_key, model=cfg.main_model)
    light = Recording(base_url=cfg.base_url, api_key=cfg.api_key, model=cfg.light_model)
    return score, light, stats


# ── analysis ──────────────────────────────────────────────────────────────────
def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.fmean(xs), 3) if xs else None


def _spearman(a: list[float], b: list[float]) -> float | None:
    if len(a) < 3:
        return None

    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
                j += 1
            for k in range(i, j + 1):
                r[order[k]] = (i + j) / 2
            i = j + 1
        return r

    ra, rb = ranks(a), ranks(b)
    ma, mb = statistics.fmean(ra), statistics.fmean(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    den = (sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb)) ** 0.5
    return round(num / den, 3) if den else None


def _cost(rows: list[dict], n_postings: int) -> dict:
    """Spend for ``n_postings`` posting-verdicts over every call made, failed ones
    included: a reply that fails to parse still used its tokens and time."""
    ok = [r for r in rows if "error" not in r]
    pt = sum(r["prompt_tokens"] or 0 for r in rows)
    et = sum(r["eval_tokens"] or 0 for r in rows)
    per = n_postings or 1
    return {
        "calls": len(rows), "failed_calls": len(rows) - len(ok),
        "retried_calls": sum(1 for r in rows if (r.get("attempts") or 0) > 1),
        "postings_per_call": round(n_postings / max(1, len({_key(r) for r in rows})), 2),
        "prompt_tokens_per_posting": round(pt / per), "eval_tokens_per_posting": round(et / per),
        "call_seconds_mean": _mean([r["elapsed_s"] for r in rows]),
        "call_seconds_max": max((r["elapsed_s"] for r in rows), default=None),
        "model_seconds_per_posting": round(sum(r["elapsed_s"] for r in rows) / per, 2),
        "truncated_calls": sum(1 for r in rows if r.get("done_reason") not in (None, "stop")),
    }


def _by_run(rows: list[dict]) -> dict[int, dict[int, object]]:
    out: dict[int, dict[int, object]] = {1: {}, 2: {}}
    for r in rows:
        for pid, v in (r.get("verdicts") or {}).items():
            out[r["run"]][int(pid)] = v
        if "error" in r:
            for pid in r["ids"]:
                out[r["run"]].setdefault(pid, None)
    return out


def _bootstrap(pids, f, n=2000) -> list[float] | None:
    rng = random.Random(SEED + 7)
    vals = []
    for _ in range(n):
        s = [rng.choice(pids) for _ in pids]
        v = f(s)
        if v is not None:
            vals.append(v)
    if not vals:
        return None
    vals.sort()
    return [round(vals[int(0.025 * len(vals))], 3), round(vals[int(0.975 * len(vals)) - 1], 3)]


def analyze_scoring(rows, score_ids, stored, all_rows, thresholds=(50, 70)) -> dict:
    """``rows``: the latest record per call (verdicts); ``all_rows``: every call made,
    failures included (cost and failure rates)."""
    arms = {a: _by_run([r for r in rows if r["exp"] == "score" and r["arm"] == a])
            for a in ("control", "pool5", "pool10")}
    pids = sorted(p for v in score_ids.values() for p in v)
    out: dict = {"postings": len(pids), "arms": {}}

    def score(arm, run, pid):
        v = arms[arm][run].get(pid)
        return v["score"] if v else None

    def pair_diffs(a1, r1, a2, r2, sel):
        return [abs(score(a1, r1, p) - score(a2, r2, p)) for p in sel
                if score(a1, r1, p) is not None and score(a2, r2, p) is not None]

    def within(arm, sel):
        return _mean(pair_diffs(arm, 1, arm, 2, sel))

    def cross(arm, sel):
        return _mean([d for r1 in (1, 2) for r2 in (1, 2) for d in pair_diffs("control", r1, arm, r2, sel)])

    def agree(arm_a, runs_a, arm_b, runs_b, t, sel=pids):
        same = []
        for p in sel:
            for ra in runs_a:
                for rb in runs_b:
                    if (ra, arm_a) == (rb, arm_b):
                        continue
                    a, b = score(arm_a, ra, p), score(arm_b, rb, p)
                    if a is not None and b is not None:
                        same.append((a >= t) == (b >= t))
        return round(sum(same) / len(same), 3) if same else None

    for arm in arms:
        verdicts = [v for run in (1, 2) for v in arms[arm][run].values() if v]
        total = sum(len(arms[arm][run]) for run in (1, 2))
        complete = [v for v in verdicts if v["reasoning_chars"] and v["strengths"] and v["gaps"]
                    and v["aspects"] >= 4 and v["rationales"] >= 4]
        rows_arm = [r for r in rows if r["exp"] == "score" and r["arm"] == arm]
        made = [r for r in all_rows if r["exp"] == "score" and r["arm"] == arm]
        o = {
            "verdict_rate": round(len(verdicts) / total, 3) if total else None,
            "complete_rate": round(len(complete) / len(verdicts), 3) if verdicts else None,
            "empty_strengths": sum(1 for v in verdicts if not v["strengths"]),
            "empty_gaps": sum(1 for v in verdicts if not v["gaps"]),
            "short_breakdown": sum(1 for v in verdicts if v["aspects"] < 4),
            "reasoning_chars_mean": _mean([v["reasoning_chars"] for v in verdicts]),
            "mean_score": _mean([v["score"] for v in verdicts]),
            "score_sd": round(statistics.pstdev([v["score"] for v in verdicts]), 2) if verdicts else None,
            "repeat_win_abs_diff": _mean([abs(arms[arm][1][p]["win"] - arms[arm][2][p]["win"]) for p in pids
                                          if arms[arm][1].get(p) and arms[arm][2].get(p)]),
            "repeat_abs_diff": within(arm, pids),
            "cost": _cost(made, len(pids) * 2),
            "failed_call_postings": sum(len(r["ids"]) for r in made if "error" in r),
            "failures": sorted({r["error"][:60] for r in made if "error" in r}),
        }
        for t in thresholds:
            o[f"repeat_same_side_of_{t}"] = agree(arm, (1,), arm, (2,), t)
        sa = [p for p in pids if score(arm, 1, p) is not None and score(arm, 2, p) is not None]
        o["repeat_spearman"] = _spearman([score(arm, 1, p) for p in sa], [score(arm, 2, p) for p in sa])
        if arm != "control":
            o["vs_control_abs_diff"] = cross(arm, pids)
            o["vs_control_mean_shift"] = _mean([
                score(arm, r2, p) - score("control", r1, p) for p in pids for r1 in (1, 2) for r2 in (1, 2)
                if score(arm, r2, p) is not None and score("control", r1, p) is not None])
            # Excess disagreement: cross-arm |diff| minus the mean of the two arms' own
            # repeat |diff|. Near 0 => the variant moves scores no more than re-asking does.
            def excess(sel, arm=arm):
                c, w1, w2 = cross(arm, sel), within("control", sel), within(arm, sel)
                return None if None in (c, w1, w2) else c - (w1 + w2) / 2
            o["excess_abs_diff"] = round(excess(pids), 2) if excess(pids) is not None else None
            o["excess_abs_diff_ci95"] = _bootstrap(pids, excess)
            o["vs_control_win_abs_diff"] = _mean([
                abs(arms[arm][r2][p]["win"] - arms["control"][r1][p]["win"]) for p in pids
                for r1 in (1, 2) for r2 in (1, 2) if arms[arm][r2].get(p) and arms["control"][r1].get(p)])
            for t in thresholds:
                o[f"vs_control_same_side_of_{t}"] = agree("control", (1, 2), arm, (1, 2), t)

                # Extra flips across the threshold beyond what repeating a call causes.
                def excess_flips(sel, arm=arm, t=t):
                    c = agree("control", (1, 2), arm, (1, 2), t, sel)
                    w1 = agree("control", (1,), "control", (2,), t, sel)
                    w2 = agree(arm, (1,), arm, (2,), t, sel)
                    return None if None in (c, w1, w2) else (w1 + w2) / 2 - c
                o[f"excess_flips_at_{t}"] = round(excess_flips(pids), 3)
                o[f"excess_flips_at_{t}_ci95"] = _bootstrap(pids, excess_flips)
            sc = [p for p in pids if score(arm, 1, p) is not None and score("control", 1, p) is not None]
            o["vs_control_spearman"] = _spearman([score("control", 1, p) for p in sc],
                                                 [score(arm, 1, p) for p in sc])
        if arm == "pool10":  # does a posting's place in a long batch matter?
            pos_of = {}
            for r in rows_arm:
                for i, pid in enumerate(r["ids"], 1):
                    pos_of[(r["run"], pid)] = i
            for label, lo, hi in (("positions_1_5", 1, 5), ("positions_6_10", 6, 10)):
                vs = [arms[arm][run][pid] for (run, pid), i in pos_of.items()
                      if lo <= i <= hi and arms[arm][run].get(pid)]
                o[label] = {"n": len(vs), "reasoning_chars_mean": _mean([v["reasoning_chars"] for v in vs]),
                            "strengths_mean": _mean([v["strengths"] for v in vs]),
                            "gaps_mean": _mean([v["gaps"] for v in vs])}
        out["arms"][arm] = o
    # The stored production score as a third reference (written by an earlier run).
    out["control_vs_stored_abs_diff"] = _mean([
        abs(score("control", r, p) - stored[p]) for p in pids for r in (1, 2)
        if score("control", r, p) is not None and stored.get(p) is not None])
    out["by_stratum_repeat_abs_diff"] = {
        k: {arm: within(arm, v) for arm in arms} for k, v in score_ids.items()}
    return out


def analyze_filter(rows, filter_ids, population, all_rows) -> dict:
    arms = {a: _by_run([r for r in rows if r["exp"] == "filter" and r["arm"] == a])
            for a in ("filter_now", "filter_det", "title_only")}
    pids = sorted(p for v in filter_ids.values() for p in v)
    out: dict = {"postings": len(pids), "population": population, "arms": {}}

    def passed(arm, run, pid):
        return arms[arm][run].get(pid)

    def pass_rate(arm, sel):
        vals = [passed(arm, r, p) for p in sel for r in (1, 2) if passed(arm, r, p) is not None]
        return round(sum(vals) / len(vals), 3) if vals else None

    def agree(a, ra, b, rb):
        same = [passed(a, ra, p) == passed(b, rb, p) for p in pids
                if passed(a, ra, p) is not None and passed(b, rb, p) is not None]
        return round(sum(same) / len(same), 3) if same else None

    total_pop = sum(population.values()) or 1
    for arm in arms:
        rows_arm = [r for r in rows if r["exp"] == "filter" and r["arm"] == arm]
        made = [r for r in all_rows if r["exp"] == "filter" and r["arm"] == arm]
        rates = {k: pass_rate(arm, v) for k, v in filter_ids.items()}
        o = {
            "pass_rate": rates,
            # pass rate over the real mix of postings this user's filter sees
            "population_pass_rate": round(sum((rates[k] or 0) * n for k, n in population.items()) / total_pop, 3),
            "repeat_agreement": agree(arm, 1, arm, 2),
            "unanswered_ids": sum(len(r["ids"]) - r.get("answered", 0) for r in rows_arm if "error" not in r),
            "cost": _cost(made, len(pids) * 2),
            "failures": sorted({r["error"][:60] for r in made if "error" in r}),
        }
        if arm != "filter_now":
            o["agreement_with_filter_now"] = _mean([agree("filter_now", a, arm, b) for a in (1, 2) for b in (1, 2)])
        out["arms"][arm] = o
    out["filter_now_cross_run_agreement"] = out["arms"]["filter_now"]["repeat_agreement"]
    # Title pre-screen in front of today's filter: a posting reaches scoring only if both
    # pass it. Recall per stratum, and filter tokens per posting over the real mix.
    pipe = {}
    for k, sel in filter_ids.items():
        both = [passed("title_only", r, p) and passed("filter_now", r, p) for p in sel for r in (1, 2)
                if passed("title_only", r, p) is not None and passed("filter_now", r, p) is not None]
        pipe[k] = round(sum(both) / len(both), 3) if both else None
    t_cost, f_cost = out["arms"]["title_only"]["cost"], out["arms"]["filter_now"]["cost"]
    t_pass = out["arms"]["title_only"]["population_pass_rate"]
    tok = lambda c: c["prompt_tokens_per_posting"] + c["eval_tokens_per_posting"]  # noqa: E731
    out["title_then_filter"] = {
        "pass_rate": pipe,
        "tokens_per_posting": round(tok(t_cost) + t_pass * tok(f_cost)),
        "filter_only_tokens_per_posting": tok(f_cost),
        "model_seconds_per_posting": round(t_cost["model_seconds_per_posting"]
                                           + t_pass * f_cost["model_seconds_per_posting"], 2),
        "filter_only_model_seconds_per_posting": f_cost["model_seconds_per_posting"],
    }
    return out


# ── main ──────────────────────────────────────────────────────────────────────
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True, help="database URL (a copy; read only)")
    ap.add_argument("--user", type=int, required=True)
    ap.add_argument("--env-file", help=".env holding JOBSCOUT_SECRET_KEY (decrypts the API key)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--since", default="2026-07-13", help="sample match rows from this date (current prompts)")
    ap.add_argument("--score-per-stratum", type=int, default=20)
    ap.add_argument("--pool-size", type=int, default=10)
    ap.add_argument("--filter-batch", type=int, default=10)
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true", help="show the plan and stop before any call")
    ap.add_argument("--only", choices=("score", "filter"), help="run one experiment's calls")
    ap.add_argument("--light-model", help="filter model to call instead of the user's saved one "
                    "(sampling still uses the saved one's past verdicts)")
    ap.add_argument("--limit", type=int, help="make at most this many calls, one arm at a time (smoke test)")
    ap.add_argument("--analyze-only", action="store_true", help="recompute the analysis from the JSONL")
    args = ap.parse_args()
    _configure(args)

    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Interest, Position, Resume, User
    from app.services import llm, ollama_client

    out_path = Path(args.out)
    log_path = out_path.with_suffix(".calls.jsonl")
    with session_scope() as db:
        user = db.get(User, args.user)
        resume = db.scalar(select(Resume).where(Resume.user_id == user.id, Resume.is_active.is_(True)))
        interests = list(db.scalars(select(Interest).where(Interest.user_id == user.id,
                                                           Interest.is_active.is_(True)).order_by(Interest.id)))
        if not (resume and interests):
            sys.exit("user has no active resume or interest")
        interest = interests[0]
        cfg = llm.effective_config(db, user)
        prod_sizes = _production_batch_sizes(db, cfg.main_model, args.since)
        score_ids, filter_ids, stored, population = _sample(db, user, resume, interest, cfg, args)
        calls = _plan(score_ids, filter_ids, prod_sizes, args)
        ids = {p for c in calls for p in c["ids"]}
        positions = {p.id: p for p in db.scalars(select(Position).where(Position.id.in_(ids)))}
        for p in positions.values():
            db.expunge(p)
        db.expunge(resume)
        db.expunge(interest)

    done = {}
    if log_path.exists():
        for line in log_path.read_text().splitlines():
            r = json.loads(line)
            if "error" not in r:
                done[_key(r)] = r
    todo = [c for c in calls if _key(c) not in done]
    plan = Counter((c["exp"], c["arm"]) for c in calls)
    print(f"models: score={cfg.main_model} filter={cfg.light_model} | interest #{interest.id}")
    print(f"production scoring batch sizes since {args.since}: {dict(sorted(prod_sizes.items()))}")
    print("sample:", {k: len(v) for k, v in score_ids.items()}, {k: len(v) for k, v in filter_ids.items()})
    print("calls per arm (both runs):", {f"{e}/{a}": n for (e, a), n in plan.items()})
    print(f"total {len(calls)} calls, {len(done)} already recorded, {len(todo)} to make")
    if args.dry_run:
        return

    if todo and not args.analyze_only:
        host = urlparse(cfg.base_url).hostname
        proxy = _HttpxProxy(ollama_client.httpx, host)
        ollama_client.httpx = proxy
        client_cfg = replace(cfg, light_model=args.light_model) if args.light_model else cfg
        score_client, filter_client, stats = _clients(client_cfg)
        health = score_client.health()
        if health != "ok":
            sys.exit(f"LLM provider check failed: {health}")
        ctx = {"positions": positions, "resume": resume, "interest": interest, "proxy": proxy,
               "score_client": score_client, "filter_client": filter_client, "stats": stats}
        random.Random(SEED + 2).shuffle(todo)  # interleave arms so drift over time hits all
        if args.only:
            todo = [c for c in todo if c["exp"] == args.only]
        if args.limit:
            first = {}
            for c in todo:
                first.setdefault((c["exp"], c["arm"]), c)
            todo = list(first.values())[: args.limit]
        stop = threading.Event()
        lock = threading.Lock()
        started = time.perf_counter()

        def work(c):
            if stop.is_set():
                return None
            r = _run_call(c, ctx)
            with lock, log_path.open("a") as f:
                f.write(json.dumps(r) + "\n")
            if r.get("budget"):
                stop.set()
            return r

        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            futures = [pool.submit(work, c) for c in todo]
            for n, fut in enumerate(as_completed(futures), 1):
                r = fut.result()
                if r is not None:
                    done[_key(r)] = r if "error" not in r else done.get(_key(r), r)
                    flag = f" ERROR {r['error'][:80]}" if "error" in r else ""
                    print(f"[{n}/{len(todo)} {time.perf_counter() - started:5.0f}s] {_key(r)} "
                          f"{r['elapsed_s']}s{flag}", flush=True)
        if stop.is_set():
            sys.exit("stopped: the provider reported the budget/quota exhausted")

    # Every call made (cost, failures), and the latest record per call (verdicts): a
    # call that failed and was retried on a rerun counts once as a failure.
    planned = {_key(c) for c in calls}
    all_rows = [r for r in map(json.loads, log_path.read_text().splitlines()) if _key(r) in planned]
    latest = {}
    for r in all_rows:
        latest[_key(r)] = r
    rows = [latest[_key(c)] for c in calls if _key(c) in latest]
    report = {
        "models": {"score": cfg.main_model, "filter": args.light_model or cfg.light_model,
                   "filter_sampled_from": cfg.light_model},
        "since": args.since,
        "production_score_batch_sizes": dict(sorted(prod_sizes.items())),
        "scoring": analyze_scoring(rows, score_ids, stored, all_rows),
        "filter": analyze_filter(rows, filter_ids, population, all_rows),
    }
    out_path.write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
