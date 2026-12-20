r"""Archive the Devin CLI's sessions.db so the IDE can start with a fresh,
small database. Run with Devin FULLY CLOSED (use archive-sessions.bat on the
Desktop, or run this directly).

Steps: checkpoint the WAL into the main file (making the archive a single
self-contained db), move sessions.db + -wal + -shm into
%APPDATA%\devin\cli-archive\, then verify the archive opens and count its
sessions. The dashboard auto-discovers cli-archive (see _configured_dbs);
Devin creates a fresh sessions.db on next launch. Fully reversible: close
Devin and move the files back.
"""
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

APPDATA = Path(os.environ["APPDATA"]) / "devin"
SRC = APPDATA / "cli"
DST = APPDATA / "cli-archive"
FILES = ["sessions.db", "sessions.db-wal", "sessions.db-shm"]
MOVE_TIMEOUT = 90  # seconds to wait for Devin's file handles to close


def fail(msg):
    print(f"\nERROR: {msg}")
    sys.exit(1)


def main():
    db = SRC / "sessions.db"
    if not db.exists():
        fail(f"{db} not found - nothing to archive (already done?).")
    if (DST / "sessions.db").exists():
        fail(f"{DST / 'sessions.db'} already exists - refusing to overwrite it.")

    print("Checkpointing WAL into sessions.db ...")
    con = sqlite3.connect(str(db), timeout=30)
    for attempt in range(10):
        busy, log, ckpt = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not busy:
            break
        print(f"  checkpoint busy ({log} frames logged), retrying ...")
        time.sleep(2)
    else:
        con.close()
        fail("could not checkpoint the WAL - is Devin fully closed?")
    con.close()
    print(f"  checkpoint complete ({ckpt} frames).")

    print(f"Moving files to {DST} ...")
    DST.mkdir(exist_ok=True)
    deadline = time.time() + MOVE_TIMEOUT
    while True:
        try:
            for f in FILES:
                p = SRC / f
                if p.exists():
                    shutil.move(str(p), str(DST / f))
                    print(f"  moved {f}")
            break
        except PermissionError:
            if time.time() > deadline:
                fail(f"files still locked after {MOVE_TIMEOUT}s - "
                     "close Devin completely and run this again.")
            print("  file still locked (Devin not fully closed yet?), retrying ...")
            time.sleep(3)
        except OSError as e:
            fail(f"move failed: {e}")

    print("Verifying archive ...")
    arc = DST / "sessions.db"
    size_mb = arc.stat().st_size / 1e6
    con = sqlite3.connect(f"file:{arc.as_posix()}?mode=ro", uri=True)
    n = con.execute("select count(*) from sessions").fetchone()[0]
    m = con.execute("select count(*) from message_nodes").fetchone()[0]
    con.close()

    print(f"\nDone. Archive verified: {n} sessions, {m} message nodes, "
          f"{size_mb:.0f} MB in {arc}")
    print("The dashboard will show these under source 'cli-archive' automatically.")
    print("You can reopen Devin now - it will create a fresh, empty sessions.db.")


if __name__ == "__main__":
    main()
