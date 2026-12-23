# Session Ledger (local Devin IDE token dashboard)

- Run: `run.bat` (starts `python server.py` on http://127.0.0.1:8765 and opens the dashboard). `--no-browser` to skip opening.
  `run.ps1` is the PowerShell equivalent.
  `server.open_dashboard` prefers the installed PWA: it finds the web-app shortcut the browser created in
  `%APPDATA%\...\Start Menu\Programs\Chrome Apps\Session Ledger.lnk` (also searched: machine Start Menu, Desktop) and
  launches it via `os.startfile`, so the app window opens instead of a browser tab; falls back to `webbrowser.open`.
  `DASHBOARD_APP` overrides the shortcut/exe path, `DASHBOARD_APP=browser` forces the browser. The shortcut is named after
  the page `<title>` in `static/index.html`, so keep `APP_TITLE` in sync when the title changes.
- Version: `APP_VERSION` in `server.py` (currently "1.0") — returned as `version` on `/api/data`, rendered as `v1.0`
  in the footer (`#appver`, set in `setData` in `app.js`), and printed in the startup line.
- Stop: `stop_server.bat` (kills the `server.py` process listening on `DASHBOARD_PORT`/8765; won't touch other programs on that port).
  The server also exits on its own ~BYE_GRACE (30s) after the last dashboard window closes: the page holds an
  `EventSource` stream to `/api/presence` open for its whole lifetime (server heartbeats every 10s; a failed write means
  the client is gone) and `pagehide` `sendBeacon`s `POST /api/bye`. Both paths call `server.close_grace`, which shortens
  the watchdog deadline to BYE_GRACE so a page reload or a second open window can ping/reconnect first. While any
  presence stream is live (`live_clients`), `server.watch_browser` cannot fire — browsers throttle or freeze JS timers
  in hidden/occluded pages (Chrome intensive throttling stalls a 20s `setInterval` to ~1/5min), which is what used to
  kill the server under an idle-but-open dashboard; the socket stays up regardless. Live presence also covers OS
  suspend/resume, where a stale `last_ping` otherwise races the client's next tick. Without a stream the watchdog falls
  back to `PING_TIMEOUT` (420s, above the ~5min throttle cap) of `/api/ping` silence; `app.js` still pings every 20s for
  quota/runway updates (and immediately on `pageshow`/`visibilitychange` to visible). The watchdog only arms on the
  first ping or presence connection, so `--no-browser` stays up.
  `app.js` also auto-rescans every 60s (`POST /api/refresh`, skipped while a scan is already running; the in-flight
  `poll()` reloads when it ends), so new sessions appear without clicking Rescan.
- Tests: `python -m unittest test_server` (requires Node.js for the model-filter unit test; uses a mocked DOM, no browser).
- `clear_ide_history.py` (`clear_ide_history.bat`, `--dry-run`): removes sessions archived by `archive_sessions.py` from the
  Devin Desktop IDE's history. The IDE's session registry lives in the workbench state db
  `%APPDATA%\Windsurf\User\globalStorage\state.vscdb` (old product dir — a reinstall doesn't touch it), not in
  `sessions.db`; left behind, the ids make every launch fire failing `session/load` requests. With Devin closed the
  script backs up the db, deletes the per-session `acp/devin-cli` key families (`session_start_time`, `userMessageCount`,
  `summaryState`, `sessioninfo`, `messageStore`, `windsurfSpace.sessionWorkspace`), strips `*/devin-cli/*` ids from
  `archivedSessions` and the `localSessionAnnotations.*` maps, deletes matching `cli/session_locks`, and moves
  matching `cli/transcripts` into `cli-archive`. Only IDs present in `cli-archive/sessions.db` and absent from
  `cli/sessions.db` qualify. `cli/summaries` is left untouched because filenames don't identify sessions.
  Other agents' (devin-cloud, opencode, codex-acp) entries are kept.
- Data source: every `%APPDATA%\devin\*\sessions.db` in a direct subfolder (`cli` = CLI, `cli-next` = IDE, `cli-archive` =
  the archived pre-2026-12 CLI db created by `archive_sessions.py`; further `<name>-archive` folders are picked up the same way),
  opened read-only and merged; override with `SESSIONS_DB` (accepts an `os.pathsep`-joined list). Port override: `DASHBOARD_PORT`.
  Each session is tagged `src` = the DB's parent folder name (the **Source** column); cache keys are `src:session-id` so
  identical session ids across DBs can't collide. UI session counts, multi-model markers (a teal left rail `tr.multi`
  on every row of a multi-listing session; `state.multi` is a sessionKey -> count Map surfaced in the row tooltip),
  details, and report counts
  also use (src, id), while the raw id stays available for display and search.
- Tokens come from `message_nodes.chat_message -> $.metadata.metrics` on assistant messages, deduped by `request_id`
  (forked branches duplicate nodes; falls back to `message_id`, and rows with neither are all counted — only non-null keys dedupe).
  Input = input_tokens + cache_creation_tokens; Cached = cache_read_tokens.
- TPS = measured output tokens / generation time, token-weighted (sum(tps_output) / sum(gen_ms)). The aggregator derives
  `gen_ms` from `total_time_ms`/`ttft_ms` itself rather than trusting the stored `tokens_per_sec` (= output /
  (total_time_ms − ttft_ms)): for ~12% of rows ttft lands within a few ms of total (the response wasn't meaningfully
  streamed, so first token ≈ completion), making the stored speed physically impossible (up to 538k tok/s observed) and
  inflating token-weighted aggregates by orders of magnitude, since such rows contribute full output tokens but ~zero
  gen time. When the streamed generation time (total − ttft) is at least `MIN_MS_PER_TOKEN` (1.0) ms per output token —
  a 1000 tok/s plausibility ceiling — it is used (ttft excluded); otherwise the row is treated as non-streamed and the
  whole round trip `total_time_ms` is used, matching what the CLI itself does for null-ttft rows (their stored
  tokens_per_sec == output/total exactly). Rows without positive output/total are unmeasured in both the numerator
  (`tps_output`) and denominator; overall output totals still include unmeasured responses.
  TPS is computed at serve time in `with_price` and per report group; shown as a table column (after Output), an
  "Avg TPS" totals card, and a report column.
  TTFT = mean `ttft_ms` over requests that recorded one (~⅔ of rows), accumulated as `ttft_sum`/`ttft_n` in model,
  daily, and report-group totals and averaged at serve time; shown as a TTFT table column, "Avg TTFT" totals cards,
  a details stat + per-model column, and a report column.
- `message_nodes.created_at` is rewritten on save; use `$.metadata.created_at` for real message times.
- Aggregates cached in `.cache/sessions_cache.json`, keyed by `src:session-id` and invalidated on `last_activity_at` change; bump `CACHE_VERSION` when the aggregate shape changes.
  Cache version 12 adds `tps_output` alongside `gen_ms` in model and daily totals; version 13 adds `ttft_sum`/`ttft_n`;
  version 14 re-derives `gen_ms` from total/ttft with the streaming plausibility floor instead of stored tokens_per_sec.
  Each session stores `models` (per-model totals) and `daily` (per-(model, local server day) totals, same fields plus `long`
  and `usage`: deduplicated request timestamps and token parts, including long-prompt parts when applicable).
- Report maker: **Report** button -> dialog backed by `GET /api/report?group=model|workspace|day|week|month&from=YYYY-MM-DD&to=YYYY-MM-DD&exc=slug,slug&hidden=1`.
  Groups the cached `daily` buckets server-side (workspace groups by the session's `working_directory`, showing the basename with the
  full path as tooltip; sessions without one fold into "—"). Price is computed per model inside each group so long-prompt tiers apply;
  `unpriced` counts models without rates; TPS is token-weighted per group). Each row also carries `series`: per-model
  `{model, tokens, price}` inside the group, which drives the stacked usage-over-time chart shown for day/week/month
  groups (columns in chronological key order regardless of table sort; top 7 models by the metric get palette colors,
  the rest fold into "other"; Cost/Tokens toggle, Cost disabled when nothing is priced). A View toggle swaps the chart
  for the sortable list (`report.view`, persisted in localStorage `ledger.reportView`, default chart). The model dropdown is Excel-style: all checked = included, "(Select all)" tri-state box,
  per-model uncheck = exclude (sent as `exc`). Sortable columns, Download CSV exports the currently shown rows.
- Table view state (search text, model set, workspace, dates, show-hidden, sort) persists in the URL hash via
  `saveView()`/`applyView()` in `app.js` (`models` is a JSON array; stale model/workspace values are pruned on restore),
  so filtered views survive reload and can be bookmarked. The sort also persists in localStorage `ledger.sort`
  (`{k, asc}`, written by `saveView`); `applyView` falls back to it whenever the hash carries no explicit `sort`,
  so a chosen sort sticks across fresh launches. Column visibility stays in localStorage `ledger.cols`.
  The table is one row per (session, model) **usage segment** (`server.flatten`): a row's `created`/`last_activity` are
  the model's own `first`/`last`, so a resumed session's earlier segments keep their original dates while the new
  segment appears as a fresh listing. Session-level dates survive as `sess_created`/`sess_last` (details dialog,
  continuation tag); quota samples stamp at the segment's `last`. A model whose `first` falls on a later local day than
  `sess_created` gets a teal `.tag.cont` badge ("cont. from Nov 4"). The "Started" column shows segment start;
  from/to date filters match on segment overlap (last_activity >= from AND created < to).
  **Allowance value** button -> `GET /api/allowance?from&to&hidden`: `server.allowance` pairs consecutive quota
  samples inside the range that share a known, unexpired `weekly_reset` into windows where `weekly` didn't rise (flat windows count: whole-percent
  quantization means their usage shows up in a later drop; top-ups are skipped), sums priced
  requests whose timestamps fall in `(start, end]`, and returns `weekly_usd = cost × 100 ÷ Δweekly%` (`monthly_usd = × 4.33`);
  `None` when no usable windows (too few samples or no drop — note tells the user why). Quota is account-wide while cost
  is local-only, so other clients' drain stays in the denominator. The model filter (`exc`) is deliberately not applied:
  an excluded model's drain can't be separated from the account-wide %, so dropping only its cost would bias the value low.
- Prices: `update_prices.bat` (or `python update_prices.py [--dry-run] [--file page.html] [--catalog-file resp.json]
  [--docs-only]`). Primary source is the account's GetCliModelConfigs RPC
  (`{api_server_url}/exa.api_server_pb.ApiServerService/GetCliModelConfigs`, POST `{"metadata": {...}}` with
  credentials.toml's windsurf_api_key): the server requires `ide_name "windsurf"` AND a plausible `ide_version` —
  placeholder versions like 0.0.0 return an empty catalog, which aborts without writing (never treated as zero
  models). `update_prices.ide_version()` sends the installed client's `codeiumVersion` from
  `%LOCALAPPDATA%\Programs\Devin\resources\app\product.json` (`DEVIN_IDE_VERSION` overrides; `CATALOG_IDE_FALLBACK`
  last). Catalog configs with no COST dimensions at all (e.g. some SWE-2 variants) are counted as "without prices",
  not malformed — docs/Legacy rates cover them. COST-kind `model_dimensions` labelled Input / Cached input / Output with `denominator "1M tokens"` are
  consumed as USD/1M-token rates (verified: every overlapping UID matches the docs page exactly); any other
  pricingType/denominator/malformed value is rejected, and a catalog or credential failure exits nonzero leaving the
  snapshot untouched — `--docs-only` is the explicit recovery path (docs page only; can't combine with
  `--catalog-file`; requires Self-serve prices). `--file`/`--catalog-file` take saved fixtures; both together = fully
  offline. Writes are atomic (`.tmp` + replace); `--dry-run` writes nothing.
- The docs page (docs.devin.ai/desktop/models `modelCostData`, Self-serve `TEAMS_TIER_PRO` preferred, Enterprise-ACU
  fallback — `TEAMS_TIER_ENTERPRISE_SAAS` accepted — matched by exact UID after tier selection) is still fetched in
  default mode for cache-write rates (the catalog has none) and out-of-catalog models; a docs outage degrades to a
  warning + trusted prior-snapshot cache-write rates. A catalog model with no docs or trusted prior cache-write rate
  is priced anyway with cache_write estimated at the input rate (`kind: "est"`, tier `Live·est`, reported in the
  summary); the estimate is never trusted, so a later docs/prior value replaces it and it can't become Legacy.
  Tiers in the Prices dialog: `Live` (catalog + fresh docs
  cache-write), `Live·cached` (catalog + reused cache-write), `Live·est` (catalog + input-rate cache-write estimate),
  Self-serve/Devin Enterprise/Enterprise SaaS
  (docs-covered), Legacy, Manual. Each model's optional `rate_sources` records per-rate
  `{kind: catalog|docs|manual|est, tier|src, date}` — reused values keep their original source/date (shown in tooltips);
  pre-migration snapshots without it are trusted only for the known docs tiers (+Legacy), never estimates like
  `Live·est`. Vanished models keep last-known rates as `Legacy` only when rates+provenance are trusted.
  `pricing.py` hot-reloads the file on mtime change; no restart or cache bump needed.
- `pricing_manual.json`: hand-entered rates for models Devin doesn't publish (e.g. Claude Haiku 5.5 from Anthropic's pricing page;
  now only covers the plain `claude-haiku-5-5` slug — the effort-suffixed slugs are published and take precedence).
  Never overwritten by the updater; published rates win if the model appears later (a manual entry whose `uids` intersect
  published uids is dropped entirely). Entries list DB slugs in `uids` and may set
  `long_prompt` rates for requests whose prompt (input + cache write + cache read) > 100K; the aggregator tracks those requests
  separately per model in the `long` bucket. The updater additionally protects entries that are ACTIVE under the
  previous snapshot: a colliding catalog/docs/Legacy candidate on the label or ANY uid defers the whole generated
  model (printed as a notice), so aliases and long-prompt tiers are never half-replaced; already-shadowed entries
  stay shadowed. `--promote-manual` performs that migration explicitly (used once for the Carbon/Hydrogen/Lightning
  families): colliding models are emitted from the catalog/docs, cache_write may fall back to the manual entry's
  own rate (`kind: "manual"`, `date` = its `noted`), `long_prompt` carries over, and a tier `"Manual"` generated
  entry bridges the entry's catalog-uncovered aliases so promotion never strands unpublished variants;
  non-colliding manual entries stay file-driven. Later catalog/docs refreshes preserve promoted long-prompt rates
  from the previous snapshot by exact UID.
- `pricing.resolve()` maps DB model slugs: OVERRIDES -> published `model_uid` (most slugs) -> ordered-token label match ignoring
  "thinking" (order matters so opus-5-5 != Opus 5), then also ignoring a 4-digit MMDD build stamp
  (`deepseek-v4-1-flash-1017-high` -> DeepSeek V4.1 Flash High). Price is computed at serve time (`server.with_price`) from
  cached token parts. Unpriced slugs (summarizer, compactor, MODEL_SWE_1_5) show "—".
- Session details: double-click a table row (or focus it and press Enter/Space) to open the native dialog.
  Details aggregate all rows for that session from `state.rows`, independent of table filters; unpriced models make the cost partial.
  Shows an Avg TPS stat and a per-model TPS column (token-weighted; "—" when no response had measurable speed).
  The dialog and model-filter unit tests use Node.js with a mocked DOM.
- **Session X-ray** (Summary / X-ray toggle `#session-views` in the details dialog, local sessions only):
  `GET /api/session?src=&id=` (`server.session_xray` -> `session_turns`) re-opens that session's source DB read-only
  and returns its individual deduplicated requests (`turns`), priced per request at serve time with the long-prompt tier
  applied, ordered by `metadata.created_at`; the same parsing/timing rules as `aggregate_session` (so turn sums reconcile
  with the model rows). Each turn carries `at, model, request_id, input, cache_write, cached, output, long, cache_break,
  ttft, total, gen_ms, tps, price, price_model`; `cache_break` flags a turn whose `cached` fell below half the previous
  same-model turn's (cache invalidation / compaction). The UI is lazy-loaded on first X-ray click, cached per opened
  session (`xray.turns`), and reset on every `showSession`; it renders summary stats (turns, cost, costliest turn,
  cache breaks, long-prompt turns, peak prompt), a context-growth bar chart (cached vs new input per turn, 100K threshold
  line, cache-break markers, long-prompt outline) and a turn table with cumulative cost; clicking/Enter on a turn expands
  its raw metrics. Unpriced turns are excluded from cost with a note; cloud sessions hide the toggle. Errors (missing
  DB, cloud, unknown session) return 404 `{error}` and render a note.
- Column picker: **Columns** dropdown in the filter bar toggles `#tbl` columns (`COLS`/`CELLS` maps in `app.js`;
  `state.hiddenCols` persisted in localStorage `ledger.cols`, all visible by default, at least one column stays shown).
  Dropdown rows drag to reorder (`state.colOrder` -> `ledger.colOrder`; `applyOrder` re-appends the `th`s, body cells
  follow in `render`); **Reset order & widths** restores defaults. Header right-edge grips (`initColResize`, `.rsz`) resize
  columns into `state.colWidths` -> `ledger.colWidths`, painted through `#colg` under `table-layout: fixed` (`.sized` class
  on `#tbl`) once the first render with rows seeds widths measured from auto layout — `title` stays widthless to absorb
  leftover table width (a resized `title` switches the leftover to proportional distribution).
- Quota columns (Daily used / Weekly used): `server.quota()` calls the CLI's `GetUserStatus` endpoint
  (`{api_server_url}/exa.seat_management_pb.SeatManagementService/GetUserStatus`, POST JSON `{"metadata": {...}}`;
  api_key + api_server_url come from `%APPDATA%\devin\credentials.toml` — the metadata block must include ide_name,
  ide_version, extension_name, extension_version or it's a 400; the key never leaves the server). Cached `QUOTA_TTL`=300s;
  invoked by `/api/data` and `/api/ping` so samples accrue while the dashboard is open.
  `record_quota` merges (fetched, daily, weekly, daily_reset, weekly_reset) samples into `.cache/quota_history.json` under a
  persistent `quota_history.lock` OS-backed file lock (`msvcrt` on Windows, `flock` elsewhere; never unlink it, and process
  exit releases ownership automatically). The cache directory is created before opening the lock (disk is authoritative —
  the in-memory `_quota_hist` is only slice-assigned from disk, never
  rebind it); unchanged values are still appended once per ~10 min for coverage, while any change (including a reset advance)
  records immediately. `python server.py --sample-only` records one sample and exits (the "Session Ledger quota sampler"
  scheduled task runs it every 15 min via `register_sampler.bat`; `unregister_sampler.bat` removes it, `sample_quota.bat`
  runs it manually; each run appends one line to `.cache/sampler.log`). It never opens sessions.db or starts the server.
  `flatten` stamps each row with the latest sample at or before the segment's `last` (bisect on sample time only — values may be
  None), so columns reflect quota in effect when that usage segment ended. Row/detail cells and quota-column sorting convert
  the stamped percent-remaining to percent-used (`100 - remaining`, rounded/clamped like the runway cards) in `app.js`;
  a value is only valid until that sample's reset for its counter, past which the cell shows "—" (tooltip explains), and
  identical percents re-record when a reset advances. Legacy 3-field samples load padded with unbounded resets. Percent
  fields only exist on quota-billed plans.
  `server.quota_runway()` projects per-counter burn rate and exhaustion from same-cycle samples (status unknown|exhausted|
  flat|lasts|ok; confidence none|low|medium|high; cycle-average fallback is always low). It's an additive `runway` field on
  `/api/data` and `/api/ping`, rendered by the `#runway` widget after the header (`setRunway`/`renderRunway`/`runwayCardHTML`
  in app.js; the ping response feeds it and a 30 s ticker advances countdowns against `runway.generated`, not the client
  clock). The API/history values stay percent-remaining, while both the runway cards and row/detail quota values display
  percent used (`100 - remaining`); runway urgency colors still key off remaining.
  The cards are buttons (`runwayCardEl`/`updateRunwayCard`): nodes persist across the ping/30 s re-renders (only
  meter/val/reset contents update) so a focused card is never destroyed; the innerHTML `runwayCardHTML` path is the
  DOM-less test fallback. Clicking one opens `#quota-history`: `GET /api/quota-history?from&to` re-reads the history
  file (no provider call) and `server.quota_history_days` returns one bar per local date per counter — `used` =
  100 - remaining of the latest in-day sample whose reset cycle hadn't ended by the day's cutoff (next local
  midnight, or now for today); any recorded reset R with `t < R < cutoff` supersedes a sample (expired own-reset or
  reset-less metadata contradicted by a known boundary), so a mid-day reset bar is post-reset and carries
  `prev_used`/`reset_at` for the old cycle's last reading. No carrying across unsampled dates, no inferred zeros, no
  forced monotonicity (top-ups lower used). Range: default last 7 dates, ≤ 90 days, `to` clamped to today,
  fully-future/inverted/over-long ranges 400. The dialog toggles Daily/Weekly without refetching (both counters are
  in the response), fetches on open and on Apply/Prev/Next/Last-7, and renders 0–100 % columns with no-sample,
  explicit-0 %, reset (↻) and today markers; bars are per-day observations, not end-of-day totals.
- Cloud sessions (`src: "cloud"`): `cloud_sessions.py` pulls Devin Cloud sessions via the v3 API as a third source.
  Auth = PAT (`cog_…`) + org id (`org-…`) from Settings -> Devin API; configured by env `DEVIN_API_TOKEN` / `DEVIN_ORG_ID`
  (optional `DEVIN_API_BASE`, default https://api.devin.ai) or gitignored `cloud_config.json` {token, org_id, api_base}
  for run.bat users. Unconfigured -> source silently disabled and `cloud:` cache keys are stripped at startup.
  One paginated call to `GET /v3/organizations/{org}/sessions/insights?first=200&after=…` yields everything (status,
  PRs, on-demand USD, ACUs, message counts, session_size, devin_mode, url) — no per-session detail fetches. Retries
  429/5xx honoring Retry-After. `sync()` is TTL-gated (`SYNC_TTL`=300, runs inside `State._refresh` and
  `--sample-only`); a failed fetch keeps last-good sessions and records `cloud.error`. Persists to
  `.cache/cloud_sessions.json` under the same lock discipline as quota_history (`cloud_sessions.lock`, tmp+replace);
  entries keyed `cloud:{session_id}`.
- The v3 API has NO token metrics for cloud sessions, so their cost can never be priced: normalized entries keep
  `models`/`daily` empty (one placeholder row per session in flatten, Model column = `devin_mode`; absent from
  reports and the allowance's local cost) and `flatten` forces `price`/`price_model` to null — never a fake $0.
  `is_archived` -> `hidden` (existing toggle filters archived rows); `workspace` = `owner/repo` from
  `pull_requests[].pr_url`. `ondemand_usd` = USD overage excluding child sessions, populated on Teams plans only —
  omitted elsewhere renders "—", $0 renders "within quota"; `acus` is its own unit (no public $/ACU rate).
  `acus_snap` keeps [t, cumulative ACUs] per session (appended only on change, capped 240) for drain attribution.
- Quota-drain attribution (`cloud_sessions.drain_estimates`): mirrors `allowance()`'s sample-window rules. An
  empirical %/ACU rate is calibrated from windows with zero local cost; `cloud_pct` (ΣΔACU × rate, capped at each
  window's drop) is then subtracted from the allowance's weekly-% delta — `allowance()` uses `adjusted_delta` so
  spend NOT attributable to local usage can't dilute `weekly_usd` (numerator stays local-priced cost only). The
  `cloud` block on `/api/allowance` reports pct_per_acu/cloud_pct/residual_usd/method so the UI can note the
  exclusion; when no local-free window exists to calibrate, the denominator is left untouched and the note says why.
  Per-session `est_drain` = ΔACU × %/ACU × implied $/% (empirical) or each window's unexplained residual split
  ∝ ΔACU (fallback). Always rendered `~$est.`, never merged into dollar totals. Archived cloud sessions still count
  toward ΔACU (their drain is real); local cost follows the `hidden` flag.
- UI: Status / Spend (`ondemand_usd` + `~est.` drain) / ACU columns default-visible (COLS/CELLS + `<th data-k>`,
  opt-out via Columns picker); local rows render "—". Second `#cloud-line` in the header shows cloud sync state
  (green synced / red error) only when enabled. The session-details dialog branches for `src === "cloud"`
  (`showCloudSession`): status/status_detail, PR links, app.devin.ai url, origin, devin_mode, message counts,
  session_size, ACUs, on-demand spend, est. drain — the model/token breakdown table and token footnote hide.
