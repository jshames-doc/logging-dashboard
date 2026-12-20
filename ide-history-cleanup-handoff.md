# Handoff: purge archived sessions from Devin Desktop IDE history

Current scope: cleanup requires an ID in `cli-archive/sessions.db` and absent
from `cli/sessions.db`. Unverified IDs and summary files are left alone. The
counts below predate that change; use a fresh `--dry-run` for current counts.

## Current status (2026-12-18): ready for offline run
Workspace pruning is implemented. Tested on temporary SQLite copies of all 508
state databases: 27 changed, backups matched the originals, integrity checks
passed, and a second scan found zero pending changes. No live cleanup was run
in this session. The read-only dry run found 3,583 global references, 33 tabs
in 26 workspaces, and 7 stale locks. Live IDs were `grass-creek` and
`calico-angle`; the tool reads the live set again at execution time.

Fully exit Devin, then run `clear-ide-history.bat` from the Desktop. Wait for
`Verified` before reopening. The tool checks saved state automatically; use
`--dry-run` to check leftover files too. Restore the matching timestamped
backup beside **each affected database** with Devin closed if rollback is needed.
Startup log and history verification still require a real relaunch.

## Goal
After `archive_sessions.py` moved `%APPDATA%\devin\cli\sessions.db` → `cli-archive\`
(3.6 GB, verified), the desktop IDE still tries to `session/load` the old sessions at
startup and lists them in history. Remove every stale `devin-cli` reference.

## Key facts discovered
- The IDE's session registry is NOT in the install dir or `sessions.db` — it lives in the
  workbench state db: `%APPDATA%\Windsurf\User\globalStorage\state.vscdb` (old "Windsurf"
  product dir; a reinstall never touches it, so "clean install" would not fix this).
- All data lives in table `ItemTable(key TEXT PRIMARY KEY, value TEXT)`; values are JSON strings.
- Backend logs (`%APPDATA%\devin\cli\logs\devin_*.log`) show the failures:
  `session/load error=Error { code: -32016 }` — count them to verify the fix.
- Live sessions = ids in `cli\sessions.db` sessions table, first column (currently just
  `grass-creek` and `calico-angle`). Entries for other agents (`devin-cloud`, `opencode`, `codex-acp`,
  `summary-agent`) and legacy `cascade-<uuid>` editor tabs must be KEPT — the cascade-uuid
  sessions are NOT in the archive db (verified: 50/50 absent) and are still valid.
- Current stale test: a `*/devin-cli/<id>` reference whose ID is confirmed in
  the archive and no longer in the live CLI database.

## Tool already built
`clear_ide_history.py` (+ `clear_ide_history.bat` in the repo, `clear-ide-history.bat` on
Desktop; `--dry-run` supported). Requires Devin FULLY CLOSED (app rewrites state on exit).
Backs up state.vscdb first. Deletes stale `acp/devin-cli` key prefixes, filters
`archivedSessions` + `localSessionAnnotations.*`, prunes `cli` leftovers
(archive-only session_locks are deleted; archive-only transcripts move into
cli-archive; summaries are left alone).

## Status
- Run #1 (10:24) already deleted 5,038 per-session keys; backup = `state.vscdb.bak-20261218-102437`.
- Devin relaunched 10:26 → still ~8 session/load errors. Root cause found: dead agent
  editor tabs serialized in `windsurfSpace.editorStates` (global) and per-workspace
  `editor.workingSets` / `memento/workbench.parts.editor`.

## Script updated (not yet run) — global state.vscdb value pruning
Dry-run shows 3,583 remaining entries:
- `__$__targetStorageMarker`: 3,406 stale key→flag marker rows for the already-deleted keys.
- `windsurfSpace.resourceToSpace`: 159 stale `vscode-cascade-editor:///cascade-acp/devin-cli/<id>` URIs (dict space→[uris]; drop empty spaces).
- `windsurfSpace.editorStates`: 4 dead cascade-editor tabs (THE session/load source).
- `devin.desktopShell.spacesMigration.*`: 6+6 entries with dead `parentSessionId`.
- `localSessionAnnotations.*`: 2 entries (+ nulls stale `parent` refs on kept entries).
- 7 fresh stale session_locks (recreated by the failed loads; cleaned next run).

## Implemented: workspaceStorage pruning
`%APPDATA%\Windsurf\User\workspaceStorage\<hash>\state.vscdb` (many dirs) — two key shapes:
- `editor.workingSets`: JSON list of window records, each `{"id","name","main":{"serializedGrid":{root}},"auxiliary":{...}}`.
- `memento/workbench.parts.editor`: `{"editorpart.state":{"serializedGrid":{root}}}`.
Same node grammar as editorStates: `{"type":"branch","data":[children]}` /
`{"type":"leaf","data":{"id":N,"editors":[{"id":"workbench.input.cascadeEditor","value":"<json>"}]}}`;
the inner `value` JSON has `"resource":"vscode-cascade-editor:/cascade-acp/devin-cli/<id>"`.
Reuse `prune_editor_space` in clear_ide_history.py: for workingSets walk `main` AND `auxiliary`
grids of each record; drop dead editors, empty leaves, empty branches. ~40 workspace dbs hold
stale refs (dead ids seen: freckle-force, sudden-azimuth, goldenrod-zone, etc. — keep live ones).

## Verify after running
1. Run `clear-ide-history.bat` (Desktop) with Devin fully closed; rerun `--dry-run` should print ~0.
2. Relaunch Devin; newest `devin_*.log` should have no `session/load` errors and history shows only live sessions.
3. Rollback if needed: restore the `state.vscdb.bak-*` file (Devin closed).

## Note
Devin must be closed to run the script — so run it AFTER this session ends.
