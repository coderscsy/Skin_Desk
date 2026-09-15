# BUFF Cookie Access Implementation Plan

> Execute inline for the user-approved Cookie and conservative request-budget scope.

**Goal:** Support user-supplied BUFF web Cookies without uncontrolled background requests or automatic credential fallbacks.

**Architecture:** Centralize BUFF reads in `buff_access.py`. Reuse the recommendation SQLite database for durable request reservations, pauses, credentials and timestamped caches. Both recommendation collection and the original price-reference path depend on this access layer; the latter is cache-only.

**Tech Stack:** Python, requests, SQLite, Flask, native Windows/POSIX file locks, existing HTML/JavaScript.

## Global Constraints

- Manual scans only, two BUFF attempts per scan, six per rolling hour, 24 per rolling 24 hours.
- Serialize requests, wait at least 30 seconds after the preceding completion, cache for 30 minutes without replacing acquisition timestamps.
- Failures count; no retries, redirects, CAPTCHA bypass or alternate credential fallback.
- HTTP/JSON rate limits pause at least 24 hours and honor longer Retry-After values. Authentication and unexpected payloads require manual attention.
- Cookie/Token updates, repeated clicks and restarts retain budgets and pauses. Saving credentials and resuming do not contact BUFF.
- Preserve existing user files and UTF-8 source text. Do not run tests, inspect changes again or perform real account requests without a separate user request. No Git operations in this task.

## Task 1: Centralize and persist access

- Create `buff_access.py`: `BuffAccess.configure`, `status`, `begin_batch`, `finish_batch`, `fetch_json`, `resume`, `remember_quotes`, `cached_quote`.
- Reserve attempts inside `BEGIN IMMEDIATE` before dispatch. Hold a cross-process file lock during the inter-request wait and network request. Close SQLite connections and HTTP responses on every path.
- Use fixed HTTPS endpoints and a separate session with automatic retries and redirects disabled. Never expose upstream response bodies or submitted credentials in error messages.

## Task 2: Integrate existing entry points

- Modify `market_sources.py` to route all BUFF catalogue reads through the shared access object and preserve timestamps on cache hits.
- Modify `market_recommendations.py` to issue one batch identifier per explicit scan, expose local status/settings/resume routes, and close the batch on completion or cancellation.
- Modify `app.py` to supply the shared instance and replace per-item network refreshes with exact-name, fresh-cache lookup only.

## Task 3: Explain and package the feature

- Modify `recommendations.html` with theme-compatible Cookie/Token controls, explicit mode selection, local counters, pause reasons, timestamps and manual resume.
- Modify `Dockerfile` to copy the new module; use the existing ignored database filename pattern for all private state.
- Update `docs/recommendations.md` with scope, workflow, rate-limit semantics and honest verification limits.
- Deliver the implementation without claiming account safety, full-market coverage, test success or live endpoint success.
