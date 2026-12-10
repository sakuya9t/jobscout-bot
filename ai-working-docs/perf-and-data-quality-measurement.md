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

## Live A/B test: changes that alter LLM inputs (2026-12-09)

These three ideas change what the model sees, so `measure.py` can't prove them. `scripts/ab_test.py` sent them to the real models instead, using user 1's own resume, interest ("Software Engineer", min score 50), models and API key. Postings were sampled from match rows settled since 2026-07-13, so they were scored under today's prompts. Each arm ran twice with identical prompts, which gives the repeat noise to judge it against. Calls were interleaved across arms, 3 at a time. In total: 154 calls, 98 to `deepseek-v4-pro` and 56 to `deepseek-v4.1-flash:1017`, plus one timeout retry and two requests the retired filter model rejected.

### The filter model was retired

`deepseek-v4-flash` was retired on Ollama Cloud on 2026-09-25 and now returns HTTP 410. The September snapshot shows the effect from that day:

- no filter verdicts or scores after 09-24;
- by 09-27, 80 postings carried permanent error markers (`Filtering failed: Ollama returned 410`), which are the 80 terminal errors in the quality findings above.

The matcher treats a 410 like any other failed call. It writes an error marker per posting and retries up to 3 times, then gives up on the posting. Ollama Cloud now lists `deepseek-v4.1-flash:1017` as the successor, and the filter arms below ran on it.

### Scoring: pooling filter survivors into fuller batches

60 postings were sampled, 20 from each band of their earlier score (≥70, 50–69, <50). Each was scored in three arms:

- **control:** batches sized like production since July, drawn from that distribution (sizes 1–10, mean 2.2, 43% single);
- **pool5:** 5 per call;
- **pool10:** 10 per call, today's `score_batch_size`.

| | control | pool5 | pool10 |
|---|---|---|---|
| verdicts returned | 99.2% (1 posting omitted) | 95.8% (1 call failed, 5 postings) | 100% |
| complete verdicts (reasoning, strengths, gaps, 5 sub-scores with rationales) | 100% | 100% | 100% |
| reasoning length, mean chars | 368 | 313 | 288 |
| mean score / SD | 55.3 / 17.0 | 56.7 / 17.3 | 54.5 / 17.9 |
| score change when the same call is repeated | 7.8 | 6.6 | 6.6 |
| score change vs control, beyond repeat noise (95% CI) | | +0.2 (−0.5 to +1.1) | +0.8 (−0.6 to +2.2) |
| extra postings crossing 50, beyond repeat noise (95% CI) | | −0.9% (−2.8% to +0.2%) | +5.8% (−0.8% to +13.4%) |
| extra postings crossing 70, beyond repeat noise (95% CI) | | −2.2% (−4.9% to 0%) | +0.8% (−4.2% to +6.8%) |
| win-probability change: repeat / vs control | 7.2 / | 8.8 / 7.7 | 7.1 / 9.2 |
| tokens per posting (prompt + output) | 1,256 + 2,051 | 691 + 1,626 (−30%) | 512 + 1,222 (−48%) |
| model seconds per posting | 15.1 | 12.0 (−20%) | 9.8 (−35%) |
| call time, median / max | 27 s / 85 s | 58 s / 102 s | 90 s / 188 s |

- **Pooling to 5 has no measurable effect on scores or threshold decisions**, and every verdict stays complete. Reasoning gets 15% shorter, still the 2–4 sentences the prompt asks for. Output tokens drop more than prompt tokens. The model's reasoning output seems to cost roughly a fixed amount per call, so fewer calls save the most.
- **Pooling to 10 leans worse, and doesn't fit the timeout.** The extra crossings at 50 and the win-probability drift are not significant at this sample size, but they point the same way. Reasoning is 22% shorter and slightly shorter again in positions 6–10 of a batch (274 vs 302 chars). 3 of its 12 calls took over 100 s, and one hit the 120 s `ollama_timeout` and was retried, taking 188 s in total.
- **The failed pool5 call returned valid JSON wrapped in a markdown code fence**, which `chat_json` rejects. The same happened in 2 of 822 production scoring calls since July, both single-posting. The rate doesn't seem to depend on batch size, but its cost does, since each posting in the call gets an error marker and is retried later. Stripping fences before parsing would fix it without changing any prompt.

### Filter: temperature 0 with a seed, and a title-only pre-screen

120 postings were sampled:

- 70 that went on to be scored: 30 at ≥70, 25 at 50–69, 15 below 50;
- 50 that the old filter rejected.

All filter arms ran on `deepseek-v4.1-flash:1017`. Pass rates count 2 runs per posting. "Over the real mix" weights each sample group by its true share of user 1's postings since July, of which 91% were rejected by the filter.

| | filter_now (production: 0.4, no seed) | filter_det (0, seed 11) | title_only (30 per call) | title_only, then filter_now |
|---|---|---|---|---|
| passes scored ≥70 | 93.3% | 98.3% | 96.7% | 90.0% |
| passes scored 50–69 | 84.0% | 92.0% | 90.0% | 82.0% |
| passes scored <50 | 60.0% | 66.7% | 66.7% | 56.7% |
| passes old-filter rejects | 5.0% | 5.0% | 6.0% | 5.0% |
| pass rate over the real mix | 11.6% | 12.2% | 13.0% | 11.3% |
| same verdict when repeated | 94.2% | 95.0% | 94.2% | |
| agreement with filter_now | (repeat: 94.2%) | 94.6% | 93.8% | |
| tokens per posting | 409 | 419 | 164 | 217 |
| model seconds per posting | 0.99 | 1.04 | 0.58 | 0.71 |

- **Temperature 0 with a seed does not make the filter deterministic**: 95.0% of repeats agree, against 94.2% today. Its higher pass rates on good postings come to 1 missed ≥70 verdict out of 60, against 4. That's within noise, so this change is harmless but buys nothing.
- **The title-only pre-screen is nearly as selective as the full filter**, rejecting 94% of what the old filter rejected. In front of today's filter it halves filter tokens and cuts model time per posting by 28%. It missed 6 of 60 verdicts on ≥70 postings, against 4 for the filter alone, so it may cost recall; a larger sample would be needed to settle that. The filter is also only about a third of model time per catalog posting (scoring is the rest), so the overall saving is about 10%.

### What the numbers support

1. Pool filter survivors into scoring batches of 5. The measurable quality change is shorter reasoning only, and model time per scored posting drops 20%: about 13% of total model time per catalog posting.
2. Don't pool to 10 while `ollama_timeout` is 120 s.
3. Leave the filter's temperature and the title-only pre-screen as they are.
4. Two robustness fixes that change no prompt:
   - strip markdown fences in `chat_json`;
   - treat a 404/410 "model retired" reply like an exhausted budget: stop the drain without error markers and tell the user to pick another model.

The JSONL of raw verdicts stays outside the repository, because it holds model output about the user's resume.

## Third round: pooled scoring batches and two robustness fixes

### Pooled scoring batches of 5

The drain now pools filter survivors across filter batches and scores them 5 per call (`score_batch_size`, default lowered from 10 to 5). Only an interest's last call, or the one made at a run deadline, holds fewer.
- **What the model sees:** the same prompt layout as the A/B's pool5 arm. Each posting's block doesn't depend on how many share the call.
- **Deadline:** survivors still waiting for a full batch are scored before the drain stops, so a filter verdict that was paid for is never thrown away or re-asked. The drain overshoots its deadline by at most one scoring call; the run budget leaves 10 minutes under the job timeout.
- **Stop errors:** after an exhausted quota or a missing model, waiting survivors get no row and simply return to the backlog.
- **Generic scoring failures:** a failed call still writes a retryable marker for each of its postings, now up to 5 instead of about 2.
- **SQL:** a pooled survivor was expired by the commit after its filter batch. It's refreshed together with the rest of its call in one query; the first version read `p.id` to build that query, which loaded each row on its own (+100 SELECTs per drain), and was fixed before measuring.

Equivalence on the June snapshot, against `8d6f067` (the code before this round):

| Check | Result |
|---|---|
| Drain with 1 posting per scoring call, look-ahead 0 and 2: filter calls, scoring calls, run summaries, every row | identical, including simulated call outages |
| Drain at batch size 5: filter calls | identical (58) |
| Drain at batch size 5: scoring calls | regrouped: the same postings, each sent once, every call full except the last per user × interest; 65 calls → 46 |
| Drain at batch size 5: run summaries and every `match_results` and `positions` row | identical |
| Backlog counts, reports, crawl upserts | identical |

At batch size 5 the fake model's whole-call outages are switched off, because which postings share a failing call depends on the grouping. Error texts are left out of that summary comparison, because they name how many postings a call dropped.

Drain SQL per run: SELECTs went from 909 to 962. The extra 53 are one bulk refresh per pooled call (40), one more commit per user × interest (3), and the fake outages landing on different postings (about 10). Replayed latencies don't grow with the postings in a call, so the drain benchmark's wall time says nothing about pooling. The A/B measured it instead: −30% tokens and −20% model time per scored posting.

`tests/test_perf_equivalence.py` covers the regrouping, the deadline flush and stop errors while survivors wait.

### Markdown-fenced JSON

`chat_json` now accepts a reply that is valid JSON wrapped, as a whole, in one code fence. The fallback runs only after a plain parse fails, so every reply that parsed before gives the same value. Prose around the fence, two fenced blocks, or invalid JSON inside still fail as before.

### Retired or missing model

An HTTP 410, or a 404 whose body names a model, now raises `OllamaModelUnavailableError`. It shares a new `OllamaStopError` base with `OllamaBudgetError`, and every place that stopped cleanly on an exhausted budget now does the same for it:
- the drain stops without error markers;
- the run reports the model name and says to choose another model on the LLM provider page;
- the jobs page's "LLM request failed" banner shows for it with any provider URL (it used to rely on "ollama" appearing in the message);
- the queue settles the user as done until the next reconcile;
- an interactive re-score keeps the previous score;
- the LLM provider page's connection test says the model may be retired or misspelled.

A 404 without "model" in its body, such as a wrong base URL, stays an ordinary error.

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

The live A/B test (spends the user's LLM quota; `--dry-run` shows the plan first, and a
rerun skips calls already recorded):

```bash
python scripts/ab_test.py --db <db-url-of-a-copy> --user <id> --env-file <.env with the secret key> \
    --out ab.json [--light-model <filter model>] [--only score|filter] [--dry-run]
```
