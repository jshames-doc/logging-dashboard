# Session Ledger

A local, read-only dashboard for token usage across your Devin sessions.
It reads the Devin `sessions.db` files directly from your machine — every
`sessions.db` in a direct subfolder of `%APPDATA%\devin` (the CLI's `cli`, the
IDE's `cli-next`, archives, and so on) — aggregates token metrics per session
and model, estimates cost at published rates, and serves a single-page
dashboard on `127.0.0.1`.
It can also list your **Devin Cloud** sessions (the ones started from
app.devin.ai, automations, etc.) as a third source, if you give it a personal
access token — see below. Your session data never leaves your machine.

![Session Ledger dashboard](screenshot.png)

## Requirements

- Windows (`run.bat` / `stop_server.bat`; macOS/Linux users see below)
- Python 3.8+ on PATH — **no pip installs**, stdlib only
- The Devin CLI / Devin Desktop installed, so a `sessions.db` exists under
  `%APPDATA%\devin\cli` or `%APPDATA%\devin\cli-next`
- Node.js — only needed to run the unit tests, not the dashboard

## Run

```bat
run.bat
```

Starts `python server.py` on http://127.0.0.1:8765 and opens the dashboard.
If you've installed it as a web app (PWA), the app window opens instead of a
browser tab; otherwise your default browser is used. `DASHBOARD_APP` overrides
the shortcut/exe to launch, and `DASHBOARD_APP=browser` forces the browser.
Use `run.bat --no-browser` to skip opening it entirely.

Stop it with `stop_server.bat` (kills the `server.py` process on the port) or
Ctrl+C in the server window. The server also exits on its own about 30s after
the last dashboard window closes: the page holds an `EventSource` stream open
to `/api/presence` for its whole lifetime and signals `/api/bye` on unload, so a
reload or a second window can reconnect first. If a page never opens that
stream, it falls back to shutting down after ~7 minutes without a ping —
browsers throttle timers in hidden tabs, so pings alone aren't reliable.
`--no-browser` keeps it running.

### macOS / Linux

The batch files are Windows-only, but the server itself is portable:

```sh
SESSIONS_DB=/path/to/sessions.db python server.py
```

`SESSIONS_DB` is required there because the default paths use `%APPDATA%`.
It accepts several paths joined by `os.pathsep` (`;` on Windows, `:` elsewhere).

## Using the dashboard

- One row per **(session, model) usage segment**. A session you resume later
  shows each model's segment on its own row with its own dates — the earlier
  segment keeps its original start, and the new one is tagged "cont. from …".
  Sessions with no metrics show a single empty row.
- **Input** = input tokens + cache-write tokens. **Cached** = cache-read tokens.
- **TPS** = output tokens ÷ generation time, token-weighted; shown as a column
  and an "Avg TPS" totals card (also in session details and reports). Responses
  that never streamed (first token ≈ completion) are measured by their whole
  round trip instead, so a few odd rows can't inflate the average.
- **TTFT** = mean time to first token over the requests that recorded one; shown
  as a column, an "Avg TTFT" totals card, a details stat, and a report column.
- Forked branches duplicate assistant responses; they're deduplicated by `request_id`.
- Filter by search text, model (multi-select), workspace, and date range.
  Toggle "Show hidden" to include hidden sessions. Click column headers to sort.
  The **Source** column shows where a session came from (`cli` vs
  `cli-next` vs `cloud`); hide it via the Columns picker. Drag rows in the
  Columns picker to reorder columns, and drag a header's right edge to
  resize it — column order and widths persist locally (Reset order & widths
  restores the defaults).
- Filter/sort state is kept in the URL hash, so a filtered view survives
  reloads and can be bookmarked.
- **Daily used / Weekly used** show the account quota used at each session's
  last activity. The Devin `GetUserStatus` endpoint (the same call the CLI's
  `/usage` panel makes) reports percent remaining; the dashboard displays
  `100 − remaining`, consistently with the runway cards. A value is only valid
  until that sample's reset; past it the cell shows `—`. Percent fields only
  exist on quota-billed plans.
- The **quota runway** strip under the header likewise shows each quota meter as
  percentage used, plus its reset countdown. The widget updates on the page's
  normal 20-second ping; countdowns tick locally. Click a Daily or Weekly card
  to open the **Quota history** chart: one bar per local date showing that
  counter's last valid sample of the day (observations, not end-of-day totals).
  Switch counters without refetching, pick any From/To range up to 90 days, or
  page through with ←/→ 7 days. Days with no valid sample are marked, not
  interpolated; a ↻ marks a date where the counter reset (the bar shows the new
  cycle — hover the column for the old cycle's last reading).
- **Double-click a row** (or focus it and press Enter) for full session details
  across all models, regardless of table filters.
- In that dialog, the **X-ray** toggle (local sessions only) opens a
  per-request timeline of the session: summary stats (turns, cost, costliest
  turn, cache breaks, long-prompt turns, peak prompt), a context-growth chart of
  cached vs new input per turn with the 100K threshold line and cache-break
  markers, and a turn table with cumulative cost. Click a turn to see its raw
  metrics. Unpriced turns are excluded from the cost with a note.
- **$ Prices** shows the rate card; **Rescan database** re-reads `sessions.db`
  (only sessions whose `last_activity_at` changed are re-aggregated). The
  dashboard also rescans automatically every minute — the button just does
  it immediately.
- **Report** opens the report maker: Excel-style model checkboxes (all included
  by default, uncheck to exclude), a response-date range, and grouping by
  model, workspace, day, week, or month. Time-period groups show a stacked
  usage-over-time chart (Cost/Tokens toggle; top 7 models colored, rest folded
  into "other"); a View toggle swaps it for the sortable list. Results are
  exportable to CSV. **Allowance value** estimates the weekly/monthly dollar
  value of your quota from drops between consecutive quota samples. It always
  costs every model (the model filter doesn't apply), since quota is account-wide.
  When cloud sessions are configured, the portion of the drop attributable to
  cloud usage is estimated and excluded — the result reflects what your local
  usage would have drained.
- Token and cost figures come straight from `sessions.db`, so they're accurate
  regardless of when you run the dashboard. The **Allowance value** estimate is
  different: quota is only sampled while the dashboard is open, so for the most
  accurate result keep it running during Devin coding sessions — or register
  the background sampler below so history accrues around the clock.

## Devin Cloud sessions (optional)

The dashboard can also list sessions that ran in Devin Cloud rather than in
your local IDE — ones started from app.devin.ai, automations, the mobile app,
and so on. These live on Devin's servers, not in `sessions.db`, so they're
fetched over the [Devin API](https://docs.devin.ai/api-reference/v3) using a
personal access token (PAT).

To enable it, create `cloud_config.json` next to `server.py`:

```json
{
  "token": "cog_…",
  "org_id": "org-…"
}
```

Both values come from **app.devin.ai → Settings → Devin API** — generate a
PAT on the PATs tab and copy your organization ID. The file is gitignored.
Environment variables (`DEVIN_API_TOKEN`, `DEVIN_ORG_ID`, optional
`DEVIN_API_BASE`) also work and take precedence over the file.

What you get:

- Cloud sessions appear as rows with Source `cloud`. A "Cloud synced" status
  line under the header mirrors the main sync dot — a fetch failure leaves
  the last-good data in place and marks the line red.
- Fetching is throttled to at most once per 5 minutes and results are cached
  in `.cache/cloud_sessions.json`, so the dashboard works through API outages.
- Cloud rows show **Status** (running / suspended / finished, plus the
  suspend reason), **Spend** (`ondemand_usd`, when your plan reports it —
  Teams plans only; a `~$est.` quota-drain estimate is appended where quota
  history allows it), and **ACU** consumed. Devin doesn't publish enough data
  to compute a token cost for cloud sessions, so their Cost is `—`, never a
  fake `$0`.
- The details dialog shows the session's app.devin.ai link, PR links, origin,
  mode, message counts, and a `~$est.` quota-drain estimate where quota
  history allows it.
- Fetch failures never break the dashboard — the local sources behave exactly
  as before, and with no config at all the feature stays fully inert.

## Background quota sampling (optional)

Quota history is what makes the runway projection, the Quota history chart,
and the Allowance value estimate useful — they're only as good as their
sample coverage. While the
dashboard is open it checks quota at most every 5 minutes and records a sample
whenever a value changes (unchanged values are re-recorded about every 10
minutes so coverage stays continuous); to keep history accruing when
it's closed, register a scheduled task:

- `register_sampler.bat` — creates the **Session Ledger quota sampler**
  scheduled task, which runs `pythonw server.py --sample-only` every 15
  minutes (registered directly on `pythonw.exe` so no console window
  flashes). It runs as the current user and needs the Devin credentials and
  network access.
- `unregister_sampler.bat` — deletes the task.
- `sample_quota.bat` — runs one sample manually (useful for checking the
  setup; the line is also appended to `.cache\sampler.log`).

Verify with `schtasks /Query /TN "Session Ledger quota sampler" /V /FO LIST`
and `type .cache\sampler.log` — one line per run. `--sample-only` only calls
the `GetUserStatus` endpoint and writes to `.cache`; it never opens
`sessions.db` or starts the server. The sampler uses the same
`%APPDATA%\devin\credentials.toml` API key as the dashboard — the key is sent
only to Devin's API for authentication, never exposed to the browser or
stored in this repository.

## Configuration

| Env var          | Default                                                    | Purpose                              |
|------------------|------------------------------------------------------------|--------------------------------------|
| `SESSIONS_DB`    | every `%APPDATA%\devin\*\sessions.db`                 | Database paths (`os.pathsep`-joined)      |
| `DASHBOARD_PORT` | `8765`                                                     | Port to listen on                    |
| `DASHBOARD_APP`  | installed "Session Ledger" web app, else browser           | App/browser to open; `browser` forces a browser tab |
| `DEVIN_API_TOKEN` / `DEVIN_ORG_ID` | unset (cloud sync off)          | Devin Cloud PAT + org ID; `cloud_config.json` also works |
| `DEVIN_API_BASE` | `https://api.devin.ai`                                      | API endpoint override               |

Each configured database that exists is scanned; sessions are tagged with a
**Source** label taken from the database's parent folder. Aggregates are cached
in `.cache/sessions_cache.json`, keyed by `source:session-id` and each session's
`last_activity_at`, so rescans are incremental.

## Pricing

Estimated costs use published per-model rates stored in `pricing_data.json`,
sourced primarily from the account's `GetCliModelConfigs` RPC (the same model
catalog the IDE uses), supplemented by the public
[docs.devin.ai/desktop/models](https://docs.devin.ai/desktop/models) rate card
for cache-write rates and models the catalog doesn't cover.

- `update_prices.bat` (or `python update_prices.py`) fetches the catalog and
  docs page, prints a diff, and atomically rewrites `pricing_data.json`. The
  file is hot-reloaded on change — no restart needed. A catalog or credential
  failure exits nonzero and leaves the snapshot untouched; `--docs-only` is
  the explicit docs-only recovery path. `python update_prices.py --dry-run`
  previews changes without writing; `--file page.html` and
  `--catalog-file resp.json` parse saved fixtures (both together = fully
  offline).
- Each rate records its provenance (`rate_sources`) and the Prices dialog
  groups models into tiers: Live, Live·cached, Live·est, Self-serve, Devin
  Enterprise, Enterprise SaaS, Legacy, and Manual. Models with no matching rate
  (e.g. summarizer/compactor models) show `—` instead of a price. A catalog
  model with no published cache-write rate is still priced, with cache-write
  estimated at its input rate (tier `Live·est`); the estimate is never trusted,
  so a later docs or prior-snapshot value replaces it.
- `pricing_manual.json` holds hand-entered rates for models Devin doesn't
  publish. It's never overwritten by the updater — published rates win on
  collision, and entries active under the previous snapshot are protected
  from being half-replaced (`--promote-manual` performs that migration
  explicitly). Entries can define `long_prompt` rates for requests whose
  prompt exceeds 100K tokens.

## Tests

```bat
python -m unittest test_server
```

Uses a mocked DOM via Node.js for the front-end logic tests; no browser needed.

## Project layout

```
server.py            HTTP server + sqlite aggregation + cache
cloud_sessions.py    Devin Cloud v3 API sync (optional PAT source)
cloud_config.json    Your PAT + org ID (gitignored, you create it)
pricing.py           Rate lookup, model-slug resolution, hot-reload
pricing_data.json    Published rates (written by update_prices.py)
pricing_manual.json  Hand-entered rates (never auto-overwritten)
update_prices.py     Fetches the catalog RPC + parses the docs.devin.ai rate card
static/              Single-page dashboard (index.html, app.js, style.css)
run.bat / stop_server.bat / update_prices.bat   Windows helpers
sample_quota.bat / register_sampler.bat / unregister_sampler.bat   Quota sampler
test_server.py       Unit tests
cloud-sessions-plan.md       Design notes for the Devin Cloud source
quota-runway-build-spec.md   Design spec for quota runway projections
screenshot.png       Dashboard screenshot used above
ledger.ico           Application icon
.gitignore           Keeps cloud_config.json, .cache/ and local artifacts out of git
.cache/              Generated at runtime: sessions_cache.json, quota_history.json, cloud_sessions.json, sampler.log
```

## Privacy

The server binds `127.0.0.1` only and opens `sessions.db` read-only. While the
dashboard is open — and every 15 minutes if you register the background
sampler — it polls the Devin `GetUserStatus` endpoint to fill the quota
columns and runway, using the API key in
`%APPDATA%\devin\credentials.toml` — the key is sent only to Devin's own API
and never leaves the server otherwise. The only other outbound calls are
`update_prices.py` fetching the public pricing page and the account's
model-catalog RPC — plus, only if you configure a PAT, `cloud_sessions.py`
fetching your own session list from `api.devin.ai` (the PAT is sent to that
API for authentication, same as the quota API key, and stays in the gitignored
`cloud_config.json` or your environment). Your session data stays
in `%APPDATA%` and is never copied into this repo.

## License

[MIT](LICENSE)
