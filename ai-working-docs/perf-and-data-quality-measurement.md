# Performance changes and data-quality measurement

Measured 2026-12-09 against the code at `4a650c8`. The tool is
`scripts/measure.py`, and `tests/test_perf_equivalence.py` keeps the same guarantees
in CI.

## What changed

| Change | Where |
|---|---|
| Backlog count (`count_pending`) is two SQL `COUNT`s, not a load of every posting and its description | `matcher.count_pending` |
| The drain lists pending postings as ids plus 3 short columns, and loads full rows one batch at a time | `matcher._pending_postings`, `_load_positions`, `_score_locked` |
| Filter calls for the next 2 batches run on one background thread while the current batch is scored. Prompts are unchanged and calls stay in order. `score_filter_lookahead=0` restores the old sequential loop | `matcher._filtered_batches`, `config.score_filter_lookahead` |
| `build_report` applies the threshold split and limits in SQL and doesn't load descriptions. Matches with equal scores rank newest first, so the cut is deterministic | `reporter.build_report` |
| The crawl upsert doesn't load descriptions to dedupe | `matcher._upsert_positions` |
| `JobListSnapshot.item_count` is stored, so `/job-lists/runs` no longer parses every snapshot. `/job-lists/latest` no longer loads the snapshot's item list | `models`, `reporter.record_job_list_snapshot`, `routers/reports.py` |
| Blank descriptions are stored as NULL: a model validator, plus a one-time cleanup on the upgrade that adds `item_count`. This makes the SQL check `description <> ''` agree exactly with Python's `(d or "").strip()` | `models.Position`, `db._null_blank_descriptions`, `db.init_db` |

## How "no data-quality loss" was checked

`measure.py equivalence` runs the baseline code (loaded from git) and the working
tree on identical copies of a real snapshot, on SQLite and on Postgres 17. Before
the comparison it injects edge cases:

- a backlog, from 25% of match rows deleted;
- retryable and terminal error markers;
- removed postings;
- blank and unicode-whitespace descriptions written behind the ORM;
- exclude keywords on some interests.

It then compares:

- `count_pending` for every user;
- `build_report` for every user, with 7 parameter sets;
- the `/job-lists/runs` and `/job-lists/latest` responses;
- the scoring drain, using a deterministic fake LLM that has outages and omitted postings built in. It compares every prompt sent, in order, plus the run summaries and every resulting `match_results` and `positions` row;
- the crawl upsert, with a replayed scrape, including the eightfold/uber description-heal path.

If every prompt is byte-identical, the real model receives exactly what it did before, so LLM-side quality cannot change.

The June backup (1,869 positions, also scaled 8×) gave the same outcome. Results on the September dev snapshot: 63,644 positions, 16,061 matches, 2,339 pending pairs after the edge cases were injected. The drain made 182 filter calls and 172 scoring calls.

| Check | SQLite | Postgres |
|---|---|---|
| backlog counts, every user | identical | identical |
| `/job-lists/runs`, `/job-lists/latest` | identical | identical |
| drain: scoring prompts, run summaries, all written rows | identical | identical |
| drain: filter prompts | identical | same postings; batch order differs only among postings with the same `first_seen_at` (2 of 182 calls) |
| crawl upsert (both paths) | identical | identical |
| `build_report` | same rows; order among exactly-tied scores differs (6 of 67 cases) | same |

The two non-identical results have the same cause, and both make results deterministic.

- **23,782 postings share an exact `first_seen_at` with another posting.** The old code left their relative order to the database's row order. That order is plain row-id order on SQLite. On Postgres it is physical heap order, which changes after any UPDATE, so the old batching was already non-deterministic there. The new code breaks ties by id.
- **`build_report` scores that are exactly equal.** They used to come back in whatever order the database returned them. They now rank newest first.

## Performance results

Postgres 17 (the production engine), September snapshot. Median times; memory is peak Python allocation.

| Path | Before | After |
|---|---|---|
| `count_pending`, run twice per 4 s dashboard poll | 299 ms / 116 MB | 9.5 ms / 0.1 MB |
| status sweep over all users (`reconcile`) | 318 ms | 18 ms |
| `build_report` dashboard (`/api/run`) | 56 ms / 15 MB | 4.5 ms / 0.1 MB |
| `build_report` snapshot (after every drain) | 54 ms / 15 MB | 35 ms / 4 MB |
| `GET /job-lists/runs` (user with 157 snapshots, 67 MB) | 206 ms / 71 MB | 1.4 ms / 0.4 MB |
| drain start-up | 560 ms / 144 MB | 17 ms / 0.1 MB |
| drain peak memory, whole run | 106 MB | 9 MB |
| crawl upsert, Amazon (28k postings) | 2.0 s / 425 MB | 1.6 s / 93 MB |
| drain wall time, LLM latency replayed from `llm_logs` | 1.0× | 1.58× faster with look-ahead (1.11× without) |

On SQLite (dev only) the backlog count gains less: 278 → 125 ms, because SQLite reads each description to evaluate `<> ''`. Postgres doesn't need to read the text for that test.

The drain gain comes from overlapping filter calls (39% of all LLM time in the logs) with scoring calls. It never adds concurrency beyond one filter call plus one scoring call per drain. `GET /job-lists/latest` is unchanged (52 ms); its cost is `build_job_list`.

## Data-quality findings (September snapshot)

- **Uber crawl has been failing since 2026-08-07** (51 days behind every other company), and only 62% of its 668 listed postings have a description. Everything else crawled the same day, and at least 95% of each other company's postings have a description.
- **Catalog.** 53,933 listed postings; 0.9% have no description; 3.9% have no post date; 42% have a salary, almost all from the regex (22,891) and only 4 from the LLM.
- **Matches.** 1,747 scored, 11,265 filter rejects, 2,969 keyword exclusions, 80 terminal errors. 95% of scored rows are complete: 30 lack reasoning, 60 lack strengths, and none has a short breakdown.
- **LLM self-consistency (noise floor).** Sending the same filter prompt twice gave the same verdict 95% of the time (912 pairs). The filter runs at temperature 0.4 with no seed. The same scoring prompt sent twice differed by 8.5 points on average, max 65 (85 pairs), even at temperature 0 with a seed. Any A/B test of a prompt-changing optimization has to detect effects larger than this noise.
- **Scoring batch size.** Scoring calls average 2.8 postings. Across all logs, bigger batches looked worse (56% → 65% of results with empty strengths), but that is the June prompt version. From July on, 0–5% of results have empty strengths at every batch size, except July's 4–6 bucket at 12%. Only 12 calls ever had 7–10 postings, though, so the logs can't settle whether bigger batches hurt quality.
- **Growth.** `llm_logs` holds 69 MB for 5,237 calls; `job_list_snapshots` holds 70 MB, 67 MB of it for one user (uncompressed text). Neither table was pruned; the second round below adds retention.

## Second round (on top of `29a3e86`)

| Change | Where |
|---|---|
| Retention, run before each daily scrape (in-process job and `run-daily`) and by `jobscout prune`. It deletes LLM logs and scoring events older than 30 days and keeps the newest 50 saved runs per user. Each limit is a setting; 0 turns that rule off | `services/retention.py`, `config`, `scheduler.daily_job`, `cli` |
| Rows loaded ahead by the filter look-ahead and then expired by a commit are refreshed in one query per batch, instead of one SELECT per row | `matcher._filtered_batches` |
| `/api/evaluation/status` checks the one user's queue row on the request's own session. It used to open a second session (a second Postgres connection under `NullPool`) and list every active user | `scoring_queue.is_active`, `routers/reports.py` |
| Hashed bundles under `/static/assets/` are served `immutable` for a year. `index.html`, icons and the manifest are served `no-cache` (revalidated, 304 when unchanged). Before, nothing had a `Cache-Control` header, so a browser could cache `index.html` by heuristic and request bundles a newer build had deleted | `main._SpaStaticFiles` |
| Polling pauses while the tab is hidden and runs one tick as soon as it is visible again | `frontend/src/composables/usePolling.ts` (bundle rebuilt) |

Equivalence, rerun on the September snapshot against `29a3e86`: every check is identical on SQLite and Postgres. That covers all 354 prompts in order, every written row, the backlog counts, both endpoints, `build_report` and the crawl upsert. The June backup against `4a650c8` gives the same results as the first round.

| Measurement (September snapshot, Postgres) | Before | After |
|---|---|---|
| SELECTs per drain with look-ahead (sequential loop: 3,309) | 5,116 | 3,490 |
| drain wall time, latency replayed (sequential: 29.2 s) | 20.1 s | 19.8 s |
| DB sessions per status poll | 2 | 1 |
| first prune: 2,134,494 scoring events, 4,887 LLM logs, 107 saved runs | | 27.5 s, 2.7 MB peak |
| a daily prune after that | | 0.45 s |

On local Postgres the 1,626 fewer SELECTs barely move wall time; on the managed database each round trip costs more.

**`scoring_events` was the largest table in the dev snapshot: 2.13 million rows, 389 MB.** 711,000 of its drain cycles did nothing (`did_run=False`), all between 2026-06-26 and 2026-07-13, 650,000 of them on 07-13. That loop has not recurred since. Retention removes these rows. A plain `VACUUM` only makes the space reusable; the table file stays at 118 MB. Running `VACUUM FULL scoring_events` once on production would return the space to the OS, but it locks the table while it runs.

Measured, and left unchanged:

- **The per-pair lookup before each match write**, 630 SELECTs on the June drain, about 0.6 s per drain against minutes of LLM time. Batching it would change how two concurrent drains settle the same pair: today the second one updates the row in place.
- **HTML stripping of postings already stored**: 0.6 ms each, about 12 s of CPU across a day's crawl.
- **One HTTP client per request in the scraper.** The crawl is a background job deliberately paced over 30 minutes, so TLS reuse saves no one any waiting.
- **Lazy route chunks.** The bundle is 84 KB gzipped, and with immutable caching only the first visit after a deploy downloads it.
- **`expire_on_commit=False` for the drain.** The remaining refreshes are about 200 SELECTs per drain. Turning expiry off would keep a drain on stale interest and resume values if the user edits them mid-drain.

## Not done: changes that alter LLM inputs

The following would change what the model sees. They can only be judged by a live A/B test against the noise floor above, which costs API credits:

- pooling filter survivors so scoring batches are full;
- a title-only pre-screen;
- running the filter at temperature 0 with a seed.

## Re-running

```bash
# offline only: fake LLMs, replayed scrapes, non-local Python sockets refused
python scripts/measure.py all --db <sqlite-snapshot-or-db-url> \
    --pg postgresql+psycopg2://postgres:<pw>@127.0.0.1:<port>/postgres \
    --baseline <commit-before-the-change> --out report.json
```

`--pg` must point at a disposable server: databases named `jobscout_measure_*` are
dropped and recreated there. `--baseline` defaults to `HEAD`, which only compares
uncommitted changes.
