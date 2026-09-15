# Manual Quote Refresh and Curve Analysis Implementation Plan

> For agentic workers: use executing-plans for inline implementation. Verification and Git operations require explicit user authorization in this workspace.

**Goal:** Refresh prices during manual scans, publish results progressively, and explain historical holding-period risk without adding default hard filters.

**Architecture:** Keep the existing Flask worker and bounded platform adapters. Distinguish newly retrieved quotes from daily historical candles. Add explanatory risk fields and a lightweight interactive SVG price/volume chart.

**Tech Stack:** Python, Flask, requests, SQLite, HTML/CSS and browser JavaScript. No added dependencies.

## Global Constraints

- Quote refresh never resets BUFF quotas, bypasses a pause, retries after a block, or changes identity matching.
- BUFF remains limited to 2 requests per scan, 6 per rolling hour, 24 per rolling day and a 30-second completion-to-start interval.
- Manual scans do not use old or imported quotes as newly fetched recommendations.
- A platform response is not a guarantee of an executable price; upstream data may lag.
- Ratios remain 0.1 through 1, with 0.85 displayed as 8.5-fold discount.
- No account changes, purchases, listings, automatic background scans, live verification, tests, or Git commands are part of this implementation.

## Files and Steps

### 1. Refresh quote adapters

- Modify app.py: add force_refresh to shared search and fresh_since to the recommendation callback.
- Modify market_sources.py: add fresh to collection, bypass quote TTLs only for manual refresh, and preserve both observation and retrieval timestamps.
- Modify buff_access.py: bypass cached payload reads when fresh is true; keep reservation, locks, cooldowns, quotas and response validation intact.
- Reuse a Steam result only when it was retrieved after this scan started and still matches the exact game and normalized market identity.
- Never return an older cached quote after a refresh failure.

### 2. Publish prices and analyze history

- Modify market_recommendations.py: mark manual scans with fresh_quotes and scan_started_at.
- Publish each eligible price before waiting for history when no explicit history filter is enabled.
- Attempt history analysis in basic mode too; reuse candles fetched on the same UTC day.
- Keep cached or imported history explicitly identified when a network refresh fails.
- Aggregate only the last 30 completed UTC days; preserve missing dates and sparse series.
- Keep sufficient-history checks for stress estimation: at least max(21, hold_days * 2 + 1) valid days, recent data, bounded gaps and at least 5 continuous holding windows.
- Assess weekly price direction, volatility, maximum drawdown, price position, volume change, fees and historical holding downside.
- Return consider, watch or insufficient with reasons. These labels do not become default eligibility filters.
- Preserve explicit advanced and stress-threshold filters.
- A stopped scan keeps completed quote results and marks unfinished curve analysis as insufficient.

### 3. Display the analysis

- Modify recommendations.html: show buy retrieval and Steam query timestamps separately.
- Display a 30-day price line and daily-volume bars, with gaps and UTC labels.
- Support pointer, touch selection and keyboard left/right/Home/End inspection.
- Show risk explanations, seven-day changes, volatility, drawdown, price position and the fee-aware wallet break-even price.
- Retain unchanged card DOM and expanded details during progressive updates.
- Poll local job status once per second while scanning; this does not issue market requests.

## Decision Heuristics

- Weekly decline of at least 8 percent or rise of at least 15 percent produces a caution.
- Daily log-return volatility above 8 percent or drawdown above 25 percent produces a caution.
- An ask above the historical high or over 12 percent above the 30-day median produces a caution.
- Low daily volume or recent-week volume below 60 percent of the previous week produces a caution.
- Insufficient stress net proceeds or nonpositive cash-equivalent profit produces a caution.
- Missing or stale usable history produces insufficient, not an invented stable-market conclusion.
- Consider means no listed historical caution fired; it is not a calibrated probability, a forecast, or a profit guarantee.

## Verification Status

Implementation only. No tests, benchmarks, browser checks or live platform requests were run. A separately authorized check should cover cache bypass with quota enforcement, progressive results and cancellation, missing/foreign-currency history, flat or gapped curves, and pointer/keyboard behavior on both themes and mobile layouts.
