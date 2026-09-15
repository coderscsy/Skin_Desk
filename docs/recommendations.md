# Cross-market purchase recommendations

Entry point: `/recommendations`, linked above the inventory page's add form.
All new routes inherit the application's existing HTTP Basic authentication gate.
The feature only collects prices and presents analysis; no purchase/listing operation is called.

## Data sources

- BUFF defaults to explicitly configured Cookie mode, using the read-only `/api/market/goods` web endpoint. Paste the user's BUFF Cookie in the recommendation page; saving never probes the account. This is not a replacement for official developer API authorization, and access is not guaranteed.
- BUFF official developer API remains an explicit optional mode: `https://buff.163.com/developer/documentation`, read-only `/api/market/items?game=cs2`. Only base-variant on-sale prices are accepted, not float/pattern variants or pre-sale prices. The application never falls back between Cookie, Token and anonymous access. Existing saved tokens are inactive until Token mode is selected.
- IGXE: public `https://www.igxe.cn/market/csgo` and corresponding game pages. Read the SSR product data using a restricted literal parser. Do not execute remote JavaScript. Only `min_price` for a matching `app_id` and `market_hash_name` is used; AGS, rental and reference prices are not used.
- Steam current price: the application's existing exact-name `search/render` path, requested in CNY. Original short-cache timestamps are preserved.
- Steam history: authenticated `pricehistory`, only when the account's wallet currency can be identified as CNY. Missing/ambiguous currency is a data gap, not a reason to guess an exchange rate.
- JSON import allows additional platforms and externally obtained CNY histories. Every quote requires its original timestamp. Imports are explicitly labeled.

Website endpoints and payloads can change. Unknown schemas fail closed and show a source error.

## Method

1. Collect up to two public catalogue pages from each supported source, or the official BUFF batch catalogue. Deduplicate exact game/item identities. Disclose catalogue size and the analysis cap (default 40).
2. Consider only CNY purchase and Steam quotes no more than 30 minutes old, within the specified budget/unit price range.
3. Advanced filters default to disabled. Base mode requires only fresh positive CNY quotes, budget/unit-price conditions and the supplied discount thresholds; it does not reject candidates solely for missing history or low trading volume. Existing history cache/imports may supply risk references. New history/wallet requests are made only when advanced filters are enabled or an explicit stress-discount threshold is supplied.
4. Historical analysis aggregates 30 completed UTC days into volume-weighted medians. Stress estimates require at least 21 valid days (29 for a 14-day hold), recent observations, no gap over 3 days, and at least five complete holding-period samples. Without these inputs, base mode returns current prices with null stress values and risk notices. Enabling advanced filters makes history completeness, the minimum trading volume, daily volatility at most 8%, drawdown at most 25%, weekly price movement at most 20%, and the historical-price-deviation check mandatory. Listing counts are never treated as trading volume.
5. Conservative gross sale = min(current lowest minus one cent, 7-day median, 30-day median) * (1 - stress) * (1 - slippage). Stress is the largest of 5%, the historical holding-return 10th-percentile downside, and daily log-return volatility * sqrt(hold days) * 1.65. This is a heuristic scenario, not a forecast or statistical guarantee.
6. Deduct Steam fees using integer cents and per-component minimum fees. Current discount ratio = purchase cost / net current Steam proceeds, with no factor of ten in the comparison. Inputs accept ratios from 0.1 to 1: 0.85 corresponds to 8.5 zhe. The explicit editable menus offer 0.05 increments, custom decimals, keyboard selection and an empty stress option. Current threshold defaults to 0.9. Stress is an independent optional ratio condition. Disabling advanced filters never removes fees, and missing stress history cannot satisfy an explicit stress threshold.
7. Default ranking is current discount ascending. Optional composite ranking uses current wallet ROI * data coverage * liquidity factor / (1 + 4 * drawdown); the profit mode uses current single-item cash-equivalent gain. Show at most ten qualified items; never fill with incomplete data. Stress values remain separate risk references and are not an implicit discount filter.
8. Cash-equivalent proceeds = wallet proceeds * user-entered wallet value (default 75%). This is a valuation, not a withdrawable balance. The headline, card prices, primary profits and top statistic use the current scenario. Stress discounts and stress profits have a separate reference row and expandable details.

The preferred API inputs are `discount_ratio: 0.85` and `stress_discount_ratio: null`. Direct percentage inputs `target_discount` / `stress_target_discount` remain compatibility fields; new ratio inputs take precedence. Results include explicit `current_discount_ratio` and `stress_discount_ratio`; old percentage fields remain for older clients. Null stress data is not zero profit. New reports use `filter_version: 3` and `discount_unit: ratio`.

## Interaction and lookup behavior

- Stopping immediately sets the job to `stopping`, rejects another scan until the worker drains, and stops subsequent lookups. Cancellable waits check the event, including the Steam session lock. HTTP requests already on the wire must finish or reach their socket timeout; they cannot be recalled. Recommendation reads use shorter 4-second connect / 8-second idle-read timeouts. This is not a guaranteed total request deadline.
- Recommendation history reads do not silently renew Steam login or retry authentication. The user must log in on the main page when necessary. BUFF quotas, serialization, cooldowns and no-retry rules are unchanged.
- Steam matching first reuses fresh, same-game search-cache quotes. Recovery uses English search, one available localized name and at most one second page, with at most three search calls per item. Only actual uncached requests are paced. HTTP errors or rate-limit warnings stop recovery rather than switching endpoints repeatedly.
- Normalize HTML entities, NFC Unicode and spacing, allowing a unique case-insensitive identity when no case-exact identity exists. Never strip wear, StatTrak, souvenir or variant qualifiers. Ambiguous identities and missing CNY prices remain excluded and receive an official Steam verification link, not another item's price.
- SQLite schemas are initialized once per instance instead of on each status poll. Report serialization/persistence no longer holds the job-state lock. Poll responses can return an unchanged revision instead of a full report, and cards only rerender when ranked results change. Exclusion rows render when expanded; hidden tabs stop progress polling. The hidden stop button is no longer overridden by button display CSS.
- No tests, performance benchmarks or live account queries were run for this change. Runtime and network behavior remain to be verified with separate user authorization.

The holding period defaults to the user's seven-day assumption and is configurable. Actual availability can differ by game/platform/item. Historical stability does not guarantee future prices or execution at the lowest ask.

## Runtime and persistence

- One recommendation scan runs at a time. UI polls progress and supports cooperative cancellation.
- BUFF network reads use only `BuffAccess.fetch_json`. Requests are serialized using a process lock and an OS file lock for processes sharing the same data directory. The next request starts at least 30 seconds after the previous request finishes. Other sources retain their existing pacing.
- Each manual recommendation scan can reserve at most two BUFF HTTP attempts. All attempts, including failures, count toward six per rolling hour and 24 per rolling 24 hours. Reservations are committed to SQLite before dispatch, so a crash cannot refund an attempt. Credential changes, mode changes, repeated clicks and restarts cannot reset counters. Local audit records are retained for 30 days.
- BUFF catalogues cache for 30 minutes with original acquisition timestamps. Cache hits consume no HTTP allowance, including during cooldown. Only cached quotes under 30 minutes old are eligible for ranking. IGXE retains its 10-minute cache and Steam history its 6-hour cache.
- The main price refresher and its manual refresh action only reuse exact game/name BUFF quotes from this cache; they no longer send per-item BUFF requests. Steam price refresh itself is unchanged.
- BUFF HTTP 429 or recognizable rate-limit JSON pauses for at least 24 hours, or longer if Retry-After requires it. There is no 24-hour cap on Retry-After. Manual resume is required after the deadline. HTTP 401/403, redirects, HTML challenges and unrecognized payloads pause immediately for manual attention. Network/server failures receive a five-minute pause, with no automatic retry. Resume never clears counters or makes a request.
- BUFF uses a separate HTTPS-verifying session with retries disabled, redirects disabled and fixed read-only endpoints. It never inherits Steam cookies, netrc authentication or environment proxies. No CAPTCHA bypass, proxy rotation or automatic reauthentication is implemented.
- Reports, imports, caches, request counters and optional BUFF credentials live in `SKINDESK_DATA/recommendations.sqlite3`. The coordination file is `recommendations.sqlite3.buff.lock`. Both match the existing Git/Docker ignore pattern. Credentials are local private data, not encrypted storage; they are never included in API responses or logs. Protect the directory with OS permissions, use the app access password on NAS, and do not share its backups.
- Docker copies the new modules and page. Existing `/data` mounting provides persistence.
- No network scan starts merely by opening the new page or importing the application.

These are conservative application limits, not platform-approved safe rates. Other programs, browsers and deployments with separate data directories are not counted. Low frequency cannot guarantee account safety or full-market coverage. Imported data is the alternative when account access is undesirable.

## Cookie workflow

1. Open the recommendation page and find BUFF Cookie and access protection.
2. Select Cookie mode, enter the BUFF web Cookie, and save. Do not use a Steam Cookie.
3. Inspect local hourly/daily counters, then start a manual scan. A second uncached catalogue page requires at least a 30-second wait.
4. If paused, handle login or verification on the official site. Replace the Cookie if needed, wait for any mandatory cooldown, and explicitly resume. A separate manual scan is still required.
5. Clear the Cookie or disable BUFF to stop using that credential. These actions leave counters and pause state intact.

## Validation

The existing recommendation tests cover the preceding fee/data-quality/parser implementation; they are not evidence of validation for the new Cookie transport. No tests or live account requests were run for this change. Future validation should use an offline HTTP fixture and isolated temporary data directory to cover cache hits, failed-attempt accounting, per-scan/rolling limits, cross-process serialization, restart persistence, long Retry-After values, soft-200 challenges, cancellation and credential non-disclosure before any user-approved live check.
