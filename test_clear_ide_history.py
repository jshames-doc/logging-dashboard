import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import clear_ide_history as history


def leaf(group, *refs):
    editors = [{"id": "workbench.input.cascadeEditor",
                "value": json.dumps({"resource": "vscode-cascade-editor:/" + ref})}
               for ref in refs]
    return {"type": "leaf", "data": {"id": group, "editors": editors,
                                     "mru": list(reversed(range(len(refs))))}}


def grid(*nodes):
    return {"serializedGrid": {"root": {"type": "branch", "data": list(nodes)}}}


class WorkspaceCleanup(unittest.TestCase):
    def test_mixed_groups(self):
        dead = "cascade-acp/devin-cli/old"
        mixed = leaf(2, "cascade-uuid", dead, "cascade-acp/devin-cli/live",
                     "cascade-acp/devin-cloud/old", "cascade-acp/opencode/old")
        before = mixed["data"]["editors"]
        mixed["data"].update(preview=1, sticky=2)
        part = grid(leaf(1, dead), mixed)
        part.update(activeGroup=1, mostRecentActiveGroups=[1, 2])
        key = "memento/workbench.parts.editor"
        data, n = history.prune_workspace(key, {"editorpart.state": part}, {"old"})
        self.assertEqual(n, 2)
        self.assertEqual(part["activeGroup"], 2)
        self.assertEqual(part["mostRecentActiveGroups"], [2])
        self.assertEqual(part["serializedGrid"]["root"]["data"], [mixed])
        self.assertEqual(mixed["data"]["editors"], before[:1] + before[2:])
        self.assertEqual(mixed["data"]["mru"], [3, 2, 1, 0])
        self.assertNotIn("preview", mixed["data"])
        self.assertEqual(mixed["data"]["sticky"], 1)
        self.assertEqual(history.prune_workspace(key, data, {"old"})[1], 0)

    def test_auxiliary_survives_empty_main(self):
        dead = "cascade-acp/devin-cli/old"
        live = grid(leaf(3, "cascade-acp/devin-cli/live"))
        aux = {"auxiliary": [grid(leaf(2, dead)), live], "mru": [2, 1, 0]}
        sets = [{"main": grid(leaf(1, dead)), "auxiliary": aux},
                {"main": grid(leaf(4, dead))}]
        result, n = history.prune_workspace("editor.workingSets", sets, {"old"})
        self.assertEqual(n, 3)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["auxiliary"], {"auxiliary": [live], "mru": [1, 0]})
        self.assertNotIn(dead, json.dumps(result))


class ArchiveScope(unittest.TestCase):
    def test_cleanup_requires_archive_membership(self):
        ids = ("archived", "overlap", "live", "unverified")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli, archive = root / "cli", root / "cli-archive"
            state_db = root / "User" / "globalStorage" / "state.vscdb"
            for folder, members in ((cli, ("overlap", "live")),
                                     (archive, ("archived", "overlap"))):
                folder.mkdir()
                with closing(sqlite3.connect(folder / "sessions.db")) as con, con:
                    con.execute("create table sessions (title text, id text primary key)")
                    con.executemany("insert into sessions values ('same title', ?)",
                                    [(sid,) for sid in members])
            state_db.parent.mkdir(parents=True)
            refs = [f"acp/devin-cli/{sid}" for sid in ids]
            prefix = history.KEY_PREFIXES[0]
            with closing(sqlite3.connect(state_db)) as con, con:
                con.execute("create table ItemTable (key text primary key, value text)")
                con.executemany("insert into ItemTable values (?, '{}')",
                                [(prefix + sid,) for sid in ids])
                con.execute("insert into ItemTable values (?, ?)",
                            (history.ARCHIVED_KEY, json.dumps(refs)))
            for folder, suffix in (("session_locks", "lock"), ("transcripts", "json")):
                (cli / folder).mkdir()
                for sid in ids:
                    (cli / folder / f"{sid}.{suffix}").touch()
            summary = cli / "summaries" / "history_abcd.md"
            summary.parent.mkdir()
            summary.touch()
            os.utime(summary, (1_600_000_000, 1_600_000_000))

            with (patch.multiple(history, CLI=cli, ARCHIVE=archive, STATE_DB=state_db),
                  patch.object(history, "devin_running", return_value=False),
                  patch("sys.argv", ["clear_ide_history.py"]), redirect_stdout(io.StringIO())):
                history.main()

            with closing(sqlite3.connect(state_db)) as con:
                records = dict(con.execute("select key, value from ItemTable"))
            self.assertEqual(set(records), {history.ARCHIVED_KEY, *(prefix + sid for sid in ids[1:])})
            self.assertEqual(json.loads(records[history.ARCHIVED_KEY]), refs[1:])
            self.assertEqual({p.stem for p in (cli / "session_locks").glob("*.lock")}, set(ids[1:]))
            self.assertEqual({p.stem for p in (cli / "transcripts").glob("*.json")}, set(ids[1:]))
            self.assertTrue((archive / "transcripts" / "archived.json").is_file())
            self.assertTrue(summary.is_file())

    def test_missing_archive_does_not_start_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = root / "cli"
            cli.mkdir()
            with closing(sqlite3.connect(cli / "sessions.db")) as con:
                con.execute("create table sessions (id text primary key)")
            state_db = root / "state.vscdb"
            state_db.touch()
            archive = root / "cli-archive"
            archive.mkdir()
            with (patch.multiple(history, CLI=cli, ARCHIVE=archive, STATE_DB=state_db),
                  patch.object(history, "clean_database") as clean,
                  patch("sys.argv", ["clear_ide_history.py", "--dry-run"]),
                  redirect_stdout(io.StringIO()) as stdout):
                with self.assertRaises(SystemExit) as raised:
                    history.main()
            self.assertEqual(raised.exception.code, 1)
            self.assertIn(str(archive / "sessions.db"), stdout.getvalue())
            clean.assert_not_called()
            self.assertFalse((archive / "sessions.db").exists())
