"""Application configuration, loaded from environment / .env."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_SECRET = "dev-insecure-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="JOBSCOUT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Core
    secret_key: str = DEFAULT_SECRET
    database_url: str = "sqlite:///./jobscout.db"
    data_dir: Path = Path("./data")
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60 * 24 * 7  # one week
    # Set the session cookie's Secure flag (HTTPS-only). Leave off for localhost
    # dev; turn on (JOBSCOUT_COOKIE_SECURE=1) behind HTTPS in production.
    cookie_secure: bool = False
    # Internal/admin endpoints (e.g. POST /api/admin/crawl) require this token in an
    # X-Admin-Token header. Empty (default) disables them with 503 — never an open
    # trigger. Set JOBSCOUT_ADMIN_TOKEN to a long random string to enable.
    admin_token: str = ""

    # Registration control (see app/invites.py). When on (default), /api/auth/register
    # requires a valid invite code; set JOBSCOUT_REQUIRE_INVITE=0 for open registration
    # (local dev / tests). invite_secret is the HMAC key for codes; empty falls back to
    # secret_key so there's no extra key to manage — set it only to rotate invites
    # independently of sessions (rotating invalidates outstanding codes).
    require_invite: bool = True
    invite_secret: str = ""

    # Forgot-password: how long a mailed (Telegram-delivered) temporary password stays
    # valid before the login route rejects it. Short on purpose — it's a single-use
    # credential sitting in a chat log. JOBSCOUT_PASSWORD_RESET_TTL_MINUTES.
    password_reset_ttl_minutes: int = 30

    # Rate limiting (see app/ratelimit.py). In-process per-IP limits: a global blanket
    # plus stricter caps on login/register. Disable for tests/dev with
    # JOBSCOUT_RATE_LIMIT_ENABLED=0. Behind a multi-instance deploy these are per-instance
    # only — front the app with a CDN/WAF as the real DoS shield (docs/DEPLOY.md).
    rate_limit_enabled: bool = True
    rate_limit_global_per_minute: int = 120
    rate_limit_auth_per_minute: int = 5      # login attempts / IP / minute
    rate_limit_register_per_hour: int = 5    # signups / IP / hour (also throttles code guessing)
    # Trust the left-most X-Forwarded-For hop for the client IP (correct behind a proxy
    # like App Platform's router / nginx). Turn OFF for a directly-exposed server, where the header is
    # client-controlled and could be spoofed to dodge the limit.
    trust_forwarded_for: bool = True

    @property
    def secret_is_default(self) -> bool:
        return self.secret_key == DEFAULT_SECRET

    # Logging
    # Central logging is configured by app/logging_config.py:configure_logging().
    log_level: str = "INFO"
    # Optional rotating log file. Empty = log to stderr only.
    log_file: str = ""
    log_max_bytes: int = 5_000_000
    log_backup_count: int = 3
    # Persist every Ollama request/response (full prompt + completion) to the
    # llm_logs table (see services/llm_log.py); stdout gets only a terse summary.
    # Prompts carry resume + job text, so they can be large and sensitive — set
    # JOBSCOUT_LOG_OLLAMA=0 in shared environments to disable the wire log.
    log_ollama: bool = True
    # Truncate each stored prompt/response to this many chars (0 = store in full).
    log_ollama_max_chars: int = 0
    # Persist scoring-queue / worker lifecycle events (enqueue/claim/finalize/error/
    # reconcile/worker spawn-exit) to the scoring_events table instead of stdout, so a
    # flaky drain is traceable without the per-batch stdout noise (see
    # services/scoring_log.py). Set JOBSCOUT_LOG_SCORING_EVENTS=0 to disable the table.
    log_scoring_events: bool = True
    # Retention, applied once a day after the scrape (and by `jobscout prune`). The two
    # trace tables above are debugging logs that otherwise grow without limit (about
    # 13 KB per LLM call). 0 keeps rows forever.
    llm_log_retention_days: int = 30
    scoring_event_retention_days: int = 30
    # Saved job-list runs kept per user, newest first. A drain saves one (~0.4 MB), so
    # an active user piles up hundreds. Older runs drop out of the saved-runs list.
    # 0 keeps every run.
    job_list_snapshots_per_user: int = 50

    # Ollama / LLM
    # Provider base URL, API key, and the main/light model names are now per-user
    # (see app/llm_providers.py + the LlmConfig table); only the request timeout
    # stays a deployment-wide setting.
    ollama_timeout: int = 120

    # Telegram is now per-user (each user brings their own bot token + linked chat;
    # see app/models.py:User and routers/telegram_config.py) — no deployment-wide
    # token. The scheduler still pushes the daily report, through each user's bot.

    # Scheduler
    daily_run_hour: int = 8
    daily_run_minute: int = 0
    scheduler_enabled: bool = True
    # Background worker threads (evaluator + kit_worker) started in the app lifespan.
    # They drain scoring/kit-generation backlogs off the request path on a long-lived
    # server. Set JOBSCOUT_BACKGROUND_WORKERS_ENABLED=0 on a short-lived/serverless host
    # where threads don't survive a freeze — there scoring is enqueued durably and drained
    # by the `jobscout run-scoring` cron instead of in-process workers.
    background_workers_enabled: bool = True

    # Scraping
    # TODO(browser): reserved flag for a future Playwright fallback for JS-heavy
    # career pages. NOT yet implemented — the scraper currently always uses plain
    # HTTP regardless of this value. See app/services/scraper.py:scrape_html.
    use_browser: bool = False
    scrape_user_agent: str = "Mozilla/5.0 (compatible; JobScoutBot/0.1)"
    scrape_max_positions_per_company: int = 40
    # Per-response buffer cap (bounds memory from a hostile/misconfigured endpoint).
    # Large popular boards are legitimately big — a full Greenhouse board with
    # descriptions (~5MB) or a big Ashby board (~11MB) — so this must clear them.
    scrape_max_response_mb: int = 32
    # Google careers has no ATS API; we page its server-rendered results (20/page).
    # Cap pages so a run pulls a bounded slice instead of all ~thousands of roles.
    scrape_google_max_pages: int = 20
    # Eightfold (PCSX) pages 10 roles each, newest-first; paging stops early once
    # postings predate scrape_max_age_days, so this only caps very high-volume
    # boards (60 pages = 600 newest roles) to bound request count per crawl.
    scrape_eightfold_max_pages: int = 60
    # Eightfold's search API returns no job description — it lives only on each job's
    # detail page (a JSON-LD block). Without it, every posting is description-less and
    # the matcher skips it, so we fetch detail pages to enrich/backfill descriptions.
    # That's one request per job, so cap how many we fetch per crawl (newest-first);
    # the rest are picked up on subsequent crawls. Fetched in bounded-concurrency
    # batches (scrape_eightfold_desc_workers) to stay polite. 0 disables enrichment.
    # (Uber's board has the same no-description-in-listing shape; its detail fetches
    # are governed by these same two knobs.)
    scrape_eightfold_max_descriptions: int = 150
    scrape_eightfold_desc_workers: int = 10
    # Amazon (amazon.jobs) and Apple (jobs.apple.com) have no third-party ATS but
    # expose JSON search APIs we page newest-first like eightfold; these cap the
    # request count per crawl (amazon ~100 roles/page, apple 20/page) — paging stops
    # early once postings predate scrape_max_age_days.
    scrape_amazon_max_pages: int = 30
    scrape_apple_max_pages: int = 50
    # Uber (uber.com/careers) serves a JSON RPC we page 100 roles at a time, but the
    # results aren't date-sorted, so full coverage means walking to the board's last
    # page (~700 live roles ≈ 7 pages); the cap just bounds a runaway board.
    scrape_uber_max_pages: int = 12
    # Only pull postings posted/updated within this many days, to bound how much we
    # store and score. Applies only to sources that expose a date (greenhouse/
    # lever/ashby); Google careers and the HTML fallback carry no per-posting date,
    # so their postings are always kept. 0 = no age filter. Availability tracking now
    # prunes closed roles independently (Position.removed_at), so this window can be
    # generous without leaving stale postings around.
    scrape_max_age_days: int = 90

    # Preset crawl pacing. The shared preset catalog is crawled once per run, but as
    # the preset list grows, firing every board back-to-back hammers a dozen-plus
    # career sites in the same few seconds. Instead the crawl spreads the companies
    # across this many minutes: the first board is crawled immediately, then a gap is
    # waited between each subsequent company so the requests trickle out over the
    # window. 0 = no spacing (back-to-back — tests and a one-off catch-up crawl).
    scrape_preset_spread_minutes: int = 30
    # Random +/- fraction applied to each inter-company gap so boards aren't hit on a
    # perfectly fixed cadence (0.0 = exact even spacing; 0.3 = each gap varies +/-30%).
    scrape_preset_spread_jitter: float = 0.3

    # Scoring
    # Stage-1 relevance filtering is batched: one cheap call screens this many
    # postings at once (returns a verdict per posting), cutting filter calls ~Nx.
    score_filter_batch_size: int = 10
    # How many filter batches may run ahead of the batch being scored. The filter calls
    # run on one background thread, in batch order with byte-identical prompts, so the
    # cheap model's latency hides behind the slower scoring calls without changing what
    # either model sees. A drain then has at most 2 requests in flight (one filter, one
    # scoring); at a run deadline up to this many already-sent filter calls are
    # discarded. 0 = fully sequential (filter, then score, then the next filter).
    score_filter_lookahead: int = 2
    # Stage-2 scoring is also batched: postings that pass the cheap filter are pooled
    # across filter batches and scored this many per expensive request (an interest's
    # last call, or one at a run deadline, may hold fewer). The 2026-12 live A/B
    # (ai-working-docs/perf-and-data-quality-measurement.md) found 5 scored within repeat
    # noise of the old ~2-per-call batches at 30% fewer tokens; 10 moved more postings
    # across the score cutoff and its calls took up to 188 s, past ``ollama_timeout``.
    score_batch_size: int = 5
    # Scoring determinism. The same (resume, posting) pair used to swing 30+ points
    # between identical calls because the scoring model sampled stochastically. Run it
    # at temperature 0 with a fixed seed so a single sample is reproducible; the headline
    # match_score is additionally derived from the rubric sub-scores in code (see
    # matcher._derive_match_score), which damps the residual variance a cloud backend
    # can't fully pin down. These are deliberately NOT applied to cover-letter / résumé
    # generation, which want some variety.
    score_temperature: float = 0.0
    score_seed: int = 11
    # A single (posting, interest) pair can fail to score — a transient provider error,
    # or the model returning an incomplete/invalid batch that omits it. Rather than mark
    # it permanently failed on the first miss, retry it on later runs up to this many
    # total attempts, then leave a terminal marker so it isn't re-billed forever.
    # `jobscout retry-failed` clears terminal markers to force another round.
    score_max_attempts: int = 3
    # Auto-resolve for terminal per-posting failures: a marker that used up its retries
    # is cleared once it's this old, so the pair re-enters the backlog and gets a fresh
    # round on a later run — a failed posting never sits stuck forever. 0 disables the
    # sweep (markers then stay until `jobscout retry-failed`).
    score_marker_retry_after_hours: int = 24
    # Background evaluation: a worker drains each user's whole scoring backlog to
    # completion off the request path (see app/services/evaluator.py). This bounds
    # how many users drain concurrently. Internal — not a user-facing knob.
    eval_max_workers: int = 2

    # Scoring queue (services/scoring_queue.py), drained in-process by the bounded
    # worker pool (and by the `jobscout run-scoring` CLI for an out-of-process drain).
    # This drains every user's matching backlog separately from the daily scrape.
    # scoring_max_concurrency is THE database-connection throttle: at most this many
    # users drain at once, so concurrent DB connections stay constant in the number of
    # users (each held connection = one PgBouncer client on DigitalOcean Managed
    # Postgres; the pool's size is shared with the web app, so keep this well under it).
    scoring_max_concurrency: int = 3
    # Wall-clock cap for one cron run (under the workflow's 60-min timeout), so a huge
    # backlog spans several runs instead of being killed mid-drain. 0 = no cap.
    scoring_run_budget_seconds: int = 3000
    # A job stuck "running" longer than this (its worker crashed/was killed) is
    # reclaimed by the next reconcile sweep so its user isn't stranded.
    scoring_stale_minutes: int = 60
    # Self-healing retry/backoff for queue jobs (see scoring_queue.reconcile). A job
    # that keeps orphaning/erroring is reclaimed and retried up to this many consecutive
    # failed attempts, then "parked" (kicked out of the active queue) so it stops
    # hot-looping...
    scoring_job_max_attempts: int = 5
    # ...and is automatically requeued for a fresh round once it's been parked this
    # long — so a parked job never sits failed forever (auto-resolve).
    scoring_job_retry_cooldown_minutes: int = 60

    @property
    def resume_dir(self) -> Path:
        return self.data_dir / "resumes"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.resume_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings


settings = get_settings()
