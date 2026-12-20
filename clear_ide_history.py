r"""Remove the archived sessions from the Devin Desktop IDE's history.

The IDE's session registry (the sidebar history it tries to session/load on
every startup) lives in the workbench state db
    %APPDATA%\Windsurf\User\globalStorage\state.vscdb
under the old "Windsurf" product dir - a reinstall never touches it. After
archive_sessions.py moves cli\sessions.db away, those keys still point at the
old session ids, so each launch fires failing session/load requests and the
history lists ghosts.

Run with Devin FULLY CLOSED - the app caches this state and rewrites the db
on exit, which would resurrect the entries. The script:

1. refuses to run while a Devin.exe main process is up,
2. backs up each changed state.vscdb next to itself using SQLite,
3. deletes matching per-session keys under the acp/devin-cli families
   (session_start_time, userMessageCount, summaryState, sessioninfo,
   messageStore, windsurfSpace.sessionWorkspace),
4. removes "*/devin-cli/<id>" entries from windsurf.acp.session/
   archivedSessions, every devin.desktopShell.localSessionAnnotations.* map
   (plus stale "parent" refs inside kept entries), windsurfSpace.
   resourceToSpace, devin.desktopShell.spacesMigration.*, and the
   __$__targetStorageMarker flags left by deleted keys,
5. prunes dead devin-cli cascade-editor tabs from windsurfSpace.editorStates
   and workspaceStorage working sets and editor mementos,
6. deletes matching session_locks and moves matching transcripts/ into
   cli-archive/. Summaries are left alone because their filenames don't
   identify the session.

Only sessions present in cli-archive\sessions.db and absent from
cli\sessions.db are eligible. devin-cloud,
opencode, codex-acp and other agents' sessions are untouched, as are legacy
cascade-<uuid> sessions (they live outside sessions.db) and the "Devin - Next"
install's own state db.

--dry-run prints what would be removed without writing anything.
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

APPDATA = Path(os.environ["APPDATA"])
DEVIN = APPDATA / "devin"
CLI = DEVIN / "cli"
ARCHIVE = DEVIN / "cli-archive"
STATE_DB = next(
    (p for p in (
        APPDATA / "Windsurf/User/globalStorage/state.vscdb",
        APPDATA / "devin/User/globalStorage/state.vscdb",
    ) if p.exists()),
    APPDATA / "Windsurf/User/globalStorage/state.vscdb",
)

KEY_PREFIXES = (
    "windsurf.acp.session/session_start_time/acp/devin-cli/",
    "windsurf.acp.session/userMessageCount/acp/devin-cli/",
    "windsurf.acp.session/summaryState/acp/devin-cli/",
    "windsurf.acp.sessioninfo.session.acp/devin-cli/",
    "windsurf.acp.messageStore.session.acp/devin-cli/",
    "windsurfSpace.sessionWorkspace/acp/devin-cli/",
)
ARCHIVED_KEY = "windsurf.acp.session/archivedSessions"        # JSON list
ANNOT_PREFIX = "devin.desktopShell.localSessionAnnotations."  # JSON maps


def fail(msg):
    print(f"\nERROR: {msg}")
    raise SystemExit(1)


def devin_running():
    """True if the Devin desktop app's main process is up (helpers excluded)."""
    ps = (
        'Get-CimInstance Win32_Process -Filter "Name=\'Devin.exe\'" -ErrorAction Stop | '
        'Where-Object { $_.CommandLine -notmatch "--type=" '
        '-and $_.CommandLine -notmatch "\\\\extensions\\\\" } | '
        'Select-Object -First 1 -ExpandProperty ProcessId'
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=60, check=True)
        return bool(r.stdout.strip())
    except Exception as e:
        fail(f"Could not check for a running Devin ({e})")


def session_ids(db):
    """Read the session IDs without creating or changing the database."""
    try:
        with closing(sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True)) as con:
            return {sid for (sid,) in con.execute("select id from sessions")}
    except sqlite3.Error as e:
        fail(f"Cannot read session IDs from {db}: {e}")


def stale(e, archived_only):
    """True for a '*/devin-cli/<id>' entry confirmed to be archive-only."""
    if not isinstance(e, str):
        return False
    _, sep, sid = e.rpartition("/devin-cli/")
    return bool(sep and sid and "/" not in sid and sid in archived_only)


def remap_indices(data, indices):
    if isinstance(data.get("mru"), list):
        data["mru"] = [indices[i] for i in data["mru"] if i in indices]
    if isinstance(data.get("sticky"), int):
        data["sticky"] = sum(i <= data["sticky"] for i in indices) - 1
    if isinstance(data.get("preview"), int):
        preview = data.pop("preview")
        if preview in indices:
            data["preview"] = indices[preview]


def prune_editor_space(space_val, archived_only):
    """Drop dead devin-cli cascade-editor tabs from one space's serialized
    grid; prune empty leaves/branches. Returns (new_val or None, removed)."""
    grid = space_val.get("serializedGrid") if isinstance(space_val, dict) else None
    root = grid.get("root") if isinstance(grid, dict) else None
    if root is None:
        return space_val, 0
    removed = 0
    groups = []
    dropped = set()

    def dead(editor):
        if not isinstance(editor, dict) or editor.get("id") != "workbench.input.cascadeEditor":
            return False
        v = editor.get("value")
        try:
            res = json.loads(v).get("resource", "") if isinstance(v, str) else ""
        except Exception:
            return False
        return stale(res, archived_only) and res.startswith("vscode-cascade-editor:")

    def walk(node):
        nonlocal removed
        if not isinstance(node, dict):
            return node
        data = node.get("data")
        if node.get("type") == "leaf":
            if isinstance(data, dict) and isinstance(data.get("editors"), list):
                editors = data["editors"]
                indices = {}
                for i, editor in enumerate(editors):
                    if not dead(editor):
                        indices[i] = len(indices)
                if len(indices) != len(editors):
                    removed += len(editors) - len(indices)
                    data["editors"] = [editors[i] for i in indices]
                    remap_indices(data, indices)
                    if not indices:
                        dropped.add(data.get("id"))
                        return None
                if "id" in data:
                    groups.append(data["id"])
            return node
        if node.get("type") == "branch" and isinstance(data, list) and data:
            node["data"] = [c for c in (walk(x) for x in data) if c is not None]
            if not node["data"]:
                return None
        return node

    if walk(root) is None:
        return None, removed
    if dropped:
        recent = space_val.get("mostRecentActiveGroups", [])
        if isinstance(recent, list):
            recent = [i for i in recent if i not in dropped]
            if "mostRecentActiveGroups" in space_val:
                space_val["mostRecentActiveGroups"] = recent
        if space_val.get("activeGroup") in dropped:
            space_val.pop("activeGroup", None)
            if groups:
                space_val["activeGroup"] = next((i for i in recent if i in groups), groups[0])
    return space_val, removed


WORKSPACE_KEYS = ("editor.workingSets", "memento/workbench.parts.editor")


def prune_workspace(key, data, archived_only):
    if key == "memento/workbench.parts.editor" and isinstance(data, dict):
        state, n = prune_editor_space(data.get("editorpart.state"), archived_only)
        if n and state is None:
            del data["editorpart.state"]
        return data, n
    if key != "editor.workingSets" or not isinstance(data, list):
        return data, 0

    kept = []
    removed = 0
    for record in data:
        if not isinstance(record, dict):
            kept.append(record)
            continue
        aux = record.get("auxiliary")
        if isinstance(aux, dict):
            windows = aux.get("auxiliary")
            if isinstance(windows, list):
                # Window zero is the main part, not in the auxiliary array.
                indices = {0: 0}
                for i, window in enumerate(windows, 1):
                    part = window.get("state", window) if isinstance(window, dict) else window
                    state, n = prune_editor_space(part, archived_only)
                    removed += n
                    if state is not None or not n:
                        indices[i] = len(indices)
                if len(indices) != len(windows) + 1:
                    aux["auxiliary"] = [windows[i-1] for i in indices if i]
                    remap_indices(aux, indices)
            else:
                state, n = prune_editor_space(aux, archived_only)
                removed += n
                if n and state is None:
                    record.pop("auxiliary")
        main, n = prune_editor_space(record.get("main"), archived_only)
        removed += n
        if n and main is None:
            # Keep a valid main grid when another window still has tabs.
            remaining = record.get("auxiliary") or {}
            if not (remaining.get("auxiliary") or remaining.get("serializedGrid")):
                continue
            part = record["main"]
            group = part.get("activeGroup", 0)
            part["serializedGrid"]["root"] = {"type": "branch", "data": [
                {"type": "leaf", "data": {"id": group, "editors": [], "mru": []}}]}
            part["mostRecentActiveGroups"] = [group]
        kept.append(record)
    return kept, removed


def prune_value(key, data, archived_only):
    """Prune dead devin-cli refs inside a JSON value. Returns (data, removed)."""
    removed = 0
    if key == "windsurfSpace.editorStates" and isinstance(data, dict):
        for sp in list(data):
            new_val, n = prune_editor_space(data[sp], archived_only)
            removed += n
            if n and new_val is None:
                del data[sp]
            else:
                data[sp] = new_val
    elif key == "windsurfSpace.resourceToSpace" and isinstance(data, dict):
        for sp in list(data):
            lst = data[sp]
            if isinstance(lst, list):
                keep = [u for u in lst if not stale(u, archived_only)]
                removed += len(lst) - len(keep)
                if keep or not lst:
                    data[sp] = keep
                else:
                    del data[sp]
    elif key == "__$__targetStorageMarker" and isinstance(data, dict):
        for k in list(data):
            if stale(k, archived_only):
                del data[k]
                removed += 1
    elif key.startswith("devin.desktopShell.spacesMigration.") \
            and isinstance(data, dict):
        for sp in list(data):
            pid = data[sp].get("parentSessionId", "") \
                if isinstance(data[sp], dict) else ""
            if stale(pid, archived_only):
                del data[sp]
                removed += 1
    return data, removed


VALUE_KEYS = (
    "windsurfSpace.editorStates",
    "windsurfSpace.resourceToSpace",
    "__$__targetStorageMarker",
)
MIGRATION_PREFIX = "devin.desktopShell.spacesMigration."


def prune_files(archived_only, dry_run):
    locks = CLI / "session_locks"
    n = 0
    if locks.exists():
        for f in locks.glob("*.lock"):
            if f.is_file() and f.stem in archived_only:
                n += 1
                if not dry_run:
                    f.unlink()
    print(f"  {n:>5}  stale session_locks to delete")

    src = CLI / "transcripts"
    dst = ARCHIVE / "transcripts"
    n = 0
    for f in src.glob("*.json"):
        if not f.is_file() or f.stem not in archived_only:
            continue
        n += 1
        if not dry_run:
            dst.mkdir(exist_ok=True)
            target = dst / f.name
            if target.exists():
                target = dst / f"{f.stem}-{time.time_ns()}{f.suffix}"
            shutil.move(str(f), str(target))
    print(f"  {n:>5}  transcript files to move to {dst}")
    print("  Leaving summaries untouched (filenames have no session ID).")


def clean_database(path, archived_only, dry_run, workspace=False):
    mode = "ro" if dry_run else "rw"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=30)) as con:
        with con:
            con.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
            return clean_records(con, path, archived_only, dry_run, workspace)


def clean_records(con, path, archived_only, dry_run, workspace):
    deletes = []
    updates = []
    total = 0
    for prefix in (() if workspace else KEY_PREFIXES):
        keys = [k for (k,) in con.execute(
            "select key from ItemTable where instr(key, ?) = 1", (prefix,))
            if stale(k, archived_only)]
        deletes.extend(keys)
        total += len(keys)

    if workspace:
        json_keys = con.execute("select key, value from ItemTable where key in (?, ?)",
                                WORKSPACE_KEYS)
    else:
        json_keys = con.execute(
            "select key, value from ItemTable "
            "where key = ? or instr(key, ?) = 1 or instr(key, ?) = 1 "
            "or key in (?, ?, ?)",
            (ARCHIVED_KEY, ANNOT_PREFIX, MIGRATION_PREFIX, *VALUE_KEYS))
    for k, v in json_keys:
        try:
            data = json.loads(v)
        except Exception:
            print(f"  skip {k} (value is not JSON)")
            continue
        if workspace:
            new, removed = prune_workspace(k, data, archived_only)
        elif k in VALUE_KEYS or k.startswith(MIGRATION_PREFIX):
            new, removed = prune_value(k, data, archived_only)
        elif isinstance(data, list):
            new = [e for e in data if not stale(e, archived_only)]
            removed = len(data) - len(new)
        elif isinstance(data, dict):
            new = {e: val for e, val in data.items() if not stale(e, archived_only)}
            removed = len(data) - len(new)
            for val in new.values():
                if isinstance(val, dict) and stale(val.get("parent") or "", archived_only):
                    val["parent"] = None
                    removed += 1
        else:
            continue
        if removed:
            print(f"  {removed:>5}  {path.parent.name}: {k}")
            total += removed
            updates.append((json.dumps(new), k))

    if total and not dry_run:
        bak = path.with_name(path.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S"))
        bak.touch(exist_ok=False)
        # Snapshot committed pages including the WAL while our write lock
        # prevents another connection from changing the planned records.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as src, \
                closing(sqlite3.connect(bak)) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone() != ("ok",):
                fail(f"Backup failed integrity check: {bak}")
        print(f"  backed up -> {bak}")
        con.executemany("delete from ItemTable where key = ?", [(k,) for k in deletes])
        con.executemany("update ItemTable set value = ? where key = ?", updates)
    return total


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    dry_run = parser.parse_args().dry_run
    if not STATE_DB.exists():
        fail(f"{STATE_DB} not found.")
    if dry_run:
        print("Read-only dry run.")
    elif devin_running():
        fail("Devin is running - close it completely and run this again.")

    live = session_ids(CLI / "sessions.db")
    archived_only = session_ids(ARCHIVE / "sessions.db") - live
    print(f"  keeping {len(live)} live session(s): "
          + (", ".join(sorted(live)) or "-"))
    print(f"  {len(archived_only)} archive-only session(s) eligible for cleanup.")
    if not archived_only:
        print("Nothing to clean.")
        return
    total = clean_database(STATE_DB, archived_only, dry_run)
    workspaces = sorted(STATE_DB.parents[1].glob("workspaceStorage/*/state.vscdb"))
    counts = [clean_database(path, archived_only, dry_run, workspace=True) for path in workspaces]
    print(f"  {sum(counts)} stale tabs across {sum(bool(n) for n in counts)} "
          f"of {len(counts)} workspace databases.")
    total += sum(counts)

    print("Pruning cli leftovers ...")
    prune_files(archived_only, dry_run)

    print(f"\nDone. {total} history entries "
          + ("would be removed." if dry_run else "removed."))
    if not dry_run:
        print("Verifying saved state ...")
        if clean_database(STATE_DB, archived_only, True) or any(
                clean_database(path, archived_only, True, workspace=True) for path in workspaces):
            fail("Archive-only entries remain. Check the backups before reopening Devin.")
        print("Verified. Reopen Devin. Backups are beside each changed state.vscdb.")


if __name__ == "__main__":
    main()
