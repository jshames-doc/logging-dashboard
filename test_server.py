import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import urllib.error

import cloud_sessions
import server
import pricing

SCHEMA = """
CREATE TABLE sessions (id TEXT PRIMARY KEY, working_directory TEXT, model TEXT, created_at INTEGER,
  last_activity_at INTEGER, title TEXT, hidden INTEGER DEFAULT 0);
CREATE TABLE message_nodes (row_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, node_id INTEGER,
  chat_message TEXT, created_at INTEGER);
CREATE INDEX idx_message_nodes_session ON message_nodes(session_id);
"""


def msg(role, rid=None, mid="m", model=None, inp=0, out=0, cw=0, cr=0, at=None, tps=None, tot=None, ttft=None):
    meta = {"request_id": rid, "generation_model": model, "created_at": at}
    if role == "assistant" and rid:
        meta["metrics"] = {"input_tokens": inp, "output_tokens": out, "cache_creation_tokens": cw, "cache_read_tokens": cr}
        if tps is not None and out and tot is None and ttft is None:
            # convenience: synthesize a healthy streamed timing at that speed (ttft 100 ms, then generation)
            ttft, tot = 100.0, 100.0 + out * 1000.0 / tps
        if tot is not None:
            meta["metrics"]["total_time_ms"] = tot
        if ttft is not None:
            meta["metrics"]["ttft_ms"] = ttft
    return json.dumps({"message_id": mid, "role": role, "content": "", "metadata": meta}, separators=(",", ":"))


def day_of(iso):
    """Local-day bucket key for an ISO timestamp (mirrors aggregate_session)."""
    return datetime.fromtimestamp(server.parse_ts(iso, 0)).date().isoformat()


def week_of(iso):
    i = datetime.fromtimestamp(server.parse_ts(iso, 0)).date().isocalendar()
    return f"{i[0]}-W{i[1]:02d}"


class DBFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "s.db"
        c = sqlite3.connect(self.db)
        c.executescript(SCHEMA)
        c.execute("INSERT INTO sessions VALUES ('s1',?,'',100,300,'T',0)", ("C:\\ws\\a",))
        nodes = [
            msg("user", mid="u1"),
            msg("assistant", "r1", "a1", "model-a", inp=4, out=10, cw=100, cr=1000, tps=250),
            msg("assistant", "r1", "a1", "model-a", inp=4, out=10, cw=100, cr=1000, tps=250),  # forked duplicate
            msg("tool", mid="t1"),
            msg("assistant", "r2", "a2", "model-b", inp=1, out=5, cw=None, cr=50, tps=100),
            msg("assistant", "r3", "a3", "model-a", inp=2, out=3, cw=0, cr=7),  # no tokens_per_sec
            msg("assistant", mid="a4"),  # no metrics
        ]
        c.executemany("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES ('s1',?,?,?)",
                      [(i, n, 100 + i) for i, n in enumerate(nodes)])
        priced = [
            msg("assistant", "r1", "a1", "claude-sonnet-4-6", inp=4, out=10, cw=100, cr=1000),
            msg("assistant", "r3", "a3", "claude-sonnet-4-6", inp=2, out=3, cw=0, cr=7),
        ]
        c.executemany("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES ('s2',?,?,?)",
                      [(i, n, 200 + i) for i, n in enumerate(priced)])
        c.commit()
        c.close()
        self.conn = server.connect(self.db)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()


class AggregationTest(DBFixture):
    def test_aggregates_per_model_and_dedupes(self):
        res = {m["model"]: m for m in server.aggregate_session(self.conn, "s1")[0]}
        self.assertEqual(set(res), {"model-a", "model-b"})
        a = res["model-a"]
        self.assertEqual((a["messages"], a["input"], a["output"], a["cached"]), (2, 106, 13, 1007))
        self.assertEqual((a["first"], a["last"]), (101, 105))
        b = res["model-b"]
        self.assertEqual((b["messages"], b["input"], b["output"], b["cached"]), (1, 1, 5, 50))

    def test_tps_generation_time_accumulated_and_served(self):
        res = {m["model"]: m for m in server.aggregate_session(self.conn, "s1")[0]}
        # gen_ms = output / tokens_per_sec * 1000: r1 10/250 -> 40 ms, r2 5/100 -> 50 ms; r3 has no tps
        self.assertAlmostEqual(res["model-a"]["gen_ms"], 40.0)
        self.assertAlmostEqual(res["model-b"]["gen_ms"], 50.0)
        self.assertEqual(res["model-a"]["tps_output"], 10)
        served = {k: server.with_price(m) for k, m in res.items()}
        self.assertEqual(served["model-a"]["tps"], 250.0)  # 10 measured output tokens / 0.04 s
        self.assertEqual(served["model-b"]["tps"], 100.0)

    def test_tps_generation_time_derivation(self):
        c = sqlite3.connect(self.db)
        nodes = [
            msg("assistant", "t1", "t1", "model-a", inp=1, out=0, tot=500, ttft=100),   # no output: no generation time
            msg("assistant", "t2", "t2", "model-a", inp=1, out=4),                      # no total_time: unmeasurable
            msg("assistant", "t3", "t3", "model-a", inp=1, out=4, tot=120, ttft=100),   # streamed: gen = 20 ms
            msg("assistant", "t4", "t4", "model-a", inp=1, out=4, tot=80),              # no ttft: whole round trip
            msg("assistant", "t5", "t5", "model-a", inp=1, out=50, tot=4201, ttft=4200),  # ttft≈total: not really
                                                                                        # streamed -> whole round trip
        ]
        c.executemany("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES ('s9',?,?,?)",
                      [(i, n, 400 + i) for i, n in enumerate(nodes)])
        c.commit()
        c.close()
        (m,) = server.aggregate_session(self.conn, "s9")[0]
        self.assertEqual((m["messages"], m["output"]), (5, 62))
        self.assertAlmostEqual(m["gen_ms"], 20.0 + 80.0 + 4201.0)
        self.assertEqual(m["tps_output"], 4 + 4 + 50)  # t1/t2 contribute no measured output
        self.assertAlmostEqual(server.with_price(m)["tps"], round(58 * 1000.0 / 4301.0, 1))

    def test_tps_plausibility_floor_boundary(self):
        c = sqlite3.connect(self.db)
        nodes = [
            # 50 tokens in exactly 50 ms = 1000 tok/s, at the floor: accepted as streamed
            msg("assistant", "t1", "t1", "model-a", inp=1, out=50, tot=150, ttft=100),
            # 50 tokens in 49 ms: faster than 1000 tok/s, implausible -> falls back to total
            msg("assistant", "t2", "t2", "model-a", inp=1, out=50, tot=149, ttft=100),
        ]
        c.executemany("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES ('s8',?,?,?)",
                      [(i, n, 400 + i) for i, n in enumerate(nodes)])
        c.commit()
        c.close()
        (m,) = server.aggregate_session(self.conn, "s8")[0]
        self.assertAlmostEqual(m["gen_ms"], 50.0 + 149.0)

    def test_untracked_speed_yields_null_tps(self):
        res = {m["model"]: server.with_price(m) for m in server.aggregate_session(self.conn, "s2")[0]}
        self.assertIsNone(res["claude-sonnet-4-6"]["tps"])

    def test_refresh_reuses_cache_when_unchanged(self):
        fake = {"s1": {"last_activity": 300, "models": [{"model": "cached"}]}}
        out = server.refresh_sessions(self.conn, fake)
        self.assertEqual(out["s1"]["models"], [{"model": "cached"}])
        fake["s1"]["last_activity"] = 299
        out = server.refresh_sessions(self.conn, fake)
        self.assertEqual({m["model"] for m in out["s1"]["models"]}, {"model-a", "model-b"})

    def test_flatten_one_row_per_model(self):
        rows = server.flatten(server.refresh_sessions(self.conn, {}))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["id"] == "s1" and r["workspace"] == "C:\\ws\\a" for r in rows))

    def test_timestamped_usage_is_deduped_and_preserves_token_parts(self):
        _, daily = server.aggregate_session(self.conn, "s1")
        usage = sorted((u for b in daily for u in b["usage"]), key=lambda u: u["at"])
        self.assertEqual([u["at"] for u in usage], [101, 104, 105])
        self.assertEqual(usage[0], {"at": 101, "input": 4, "output": 10,
                                    "cache_write": 100, "cache_read": 1000})

    def test_timestamped_usage_preserves_long_prompt_pricing_and_real_time(self):
        c = sqlite3.connect(self.db)
        c.execute("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES (?,?,?,?)",
                  ("long", 0, msg("assistant", "long", model="claude-haiku-5-5",
                                 inp=100001, out=10, cw=20, cr=30,
                                 at="2026-10-20T12:00:00Z"), 999))
        c.commit()
        c.close()
        models, daily = server.aggregate_session(self.conn, "long")
        usage = daily[0]["usage"][0]
        self.assertEqual(usage["at"], server.parse_ts("2026-10-20T12:00:00Z", 0))
        self.assertEqual(usage["long"], {"input": 100001, "output": 10,
                                        "cache_write": 20, "cache_read": 30})
        self.assertEqual(pricing.cost(models[0]["model"], usage, usage["long"])[1],
                         server.with_price(models[0])["price"])
        at = usage["at"]
        samples = [(at - 1, 90, 90, None, at + 100), (at + 1, 80, 80, None, at + 100)]
        r = server.allowance(samples, {"long": {"hidden": False, "daily": daily}})
        self.assertEqual(r["cost"], server.with_price(models[0])["price"])

    def test_cache_rebuilds_legacy_aggregates_and_roundtrips_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            path.write_text(json.dumps({"version": 11, "sessions": {"s1": {}}}))
            self.assertEqual(server.load_cache(path), {})
            sessions = server.refresh_sessions(self.conn, {})
            server.save_cache(sessions, path)
            loaded = server.load_cache(path)
            self.assertEqual(loaded, sessions)
            self.assertTrue(loaded["s1"]["daily"][0]["usage"])
            self.assertEqual(loaded["s1"]["models"][0]["tps_output"], 10)
            self.assertEqual(sum(b["tps_output"] for b in loaded["s1"]["daily"]), 15)

    def test_aggregation_skips_malformed_rows(self):
        c = sqlite3.connect(self.db)
        rows = [
            (0, json.dumps({"message_id": "b1", "role": "assistant",
                            "metadata": {"request_id": "bad1", "metrics": 5}}), 500),  # metrics not an object
            (1, json.dumps({"message_id": "b2", "role": "assistant",
                            "metadata": {"request_id": "bad2",
                                         "metrics": {"input_tokens": "lots", "output_tokens": 2}}}), 500),
            (2, msg("assistant", "bad3", "b3", "model-a", inp=9, out=9), None),  # no usable timestamp
            (3, msg("assistant", "good1", "g1", "model-a", inp=3, out=2), 500),
        ]
        c.executemany("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES ('s7',?,?,?)", rows)
        c.commit()
        c.close()
        models, daily = server.aggregate_session(self.conn, "s7")
        res = {m["model"]: m for m in models}
        self.assertEqual((res["model-a"]["messages"], res["model-a"]["input"], res["model-a"]["output"]), (1, 3, 2))
        self.assertEqual((len(daily), daily[0]["messages"], daily[0]["input"]), (1, 1, 3))

    def test_metrics_without_request_or_message_id_all_counted(self):
        bare = lambda i: json.dumps({"role": "assistant", "content": "",
                                     "metadata": {"generation_model": "model-a",
                                                  "metrics": {"input_tokens": i, "output_tokens": i}}},
                                    separators=(",", ":"))
        mid_only = lambda i: json.dumps({"message_id": "x1", "role": "assistant", "content": "",
                                         "metadata": {"generation_model": "model-a",
                                                      "metrics": {"input_tokens": i, "output_tokens": i}}},
                                        separators=(",", ":"))
        nodes = [bare(1), bare(2), mid_only(4), mid_only(4)]  # mid_only pair is a forked duplicate
        c = sqlite3.connect(self.db)
        c.executemany("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES ('s8',?,?,?)",
                      [(i, n, 600 + i) for i, n in enumerate(nodes)])
        c.commit()
        c.close()
        (m,) = server.aggregate_session(self.conn, "s8")[0]
        self.assertEqual((m["messages"], m["input"], m["output"]), (3, 7, 7))


class SessionXrayTest(DBFixture):
    def add(self, sid, nodes):
        c = sqlite3.connect(self.db)
        c.executemany("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES (?,?,?,?)",
                      [(sid, i, n, 100 + i) for i, n in enumerate(nodes)])
        c.commit()
        c.close()

    def test_turns_dedupe_price_and_timing_match_aggregates(self):
        turns = server.session_turns(self.conn, "s1", "fallback-model")
        self.assertEqual([t["request_id"] for t in turns], ["r1", "r2", "r3"])
        t0, t1, t2 = turns
        self.assertEqual((t0["at"], t0["model"], t0["input"], t0["cache_write"], t0["cached"], t0["output"]),
                         (101, "model-a", 104, 100, 1000, 10))
        self.assertEqual((t0["ttft"], t0["total"], t0["gen_ms"], t0["tps"]), (100, 140, 40.0, 250.0))
        self.assertEqual((t1["ttft"], t1["total"], t1["gen_ms"], t1["tps"]), (100, 150, 50.0, 100.0))
        self.assertEqual(t2["model"], "model-a")
        self.assertIsNone(t2["ttft"])
        self.assertIsNone(t2["tps"])
        self.assertFalse(t0["long"])
        self.assertFalse(t0["cache_break"])
        self.assertIsNone(t0["price"])  # model-a has no published rate
        self.add("s6", [msg("assistant", "f1", "f1", None, inp=1, out=1, tot=10)])
        self.assertEqual(server.session_turns(self.conn, "s6", "fallback-model")[0]["model"], "fallback-model")
        agg = {m["model"]: m for m in server.aggregate_session(self.conn, "s1")[0]}
        for name, m in agg.items():
            mine = [t for t in turns if t["model"] == name]
            self.assertEqual(sum(t["input"] for t in mine), m["input"])
            self.assertEqual(sum(t["cached"] for t in mine), m["cached"])
            self.assertEqual(sum(t["output"] for t in mine), m["output"])

    def test_turns_priced_with_long_prompt_tier(self):
        self.add("s3", [
            msg("assistant", "h1", "h1", "claude-haiku-5-5", inp=10, out=100, cw=1_000, cr=50_000),
            msg("assistant", "h2", "h2", "claude-haiku-5-5", inp=20, out=200, cw=2_000, cr=150_000),
        ])
        t1, t2 = server.session_turns(self.conn, "s3")
        r, lr = pricing.RATES["Claude Haiku 5.5"], pricing.LONG_RATES["Claude Haiku 5.5"]
        self.assertFalse(t1["long"])
        self.assertTrue(t2["long"])
        self.assertEqual((t1["price_model"], t2["price_model"]), ("Claude Haiku 5.5", "Claude Haiku 5.5"))
        self.assertAlmostEqual(t1["price"], (10 * r[0] + 100 * r[1] + 1_000 * r[2] + 50_000 * r[3]) / 1e6)
        self.assertAlmostEqual(t2["price"], (20 * lr[0] + 200 * lr[1] + 2_000 * lr[2] + 150_000 * lr[3]) / 1e6)

    def test_cache_breaks_flag_same_model_drops_only(self):
        self.add("s4", [
            msg("assistant", "c1", "c1", "model-a", inp=1, out=1, cw=100, cr=0, tot=10),
            msg("assistant", "c2", "c2", "model-a", inp=1, out=1, cw=100, cr=1000, tot=10),   # first cached read
            msg("assistant", "c3", "c3", "model-a", inp=1, out=1, cw=50, cr=900, tot=10),    # above half
            msg("assistant", "c4", "c4", "model-a", inp=1, out=1, cw=900, cr=300, tot=10),   # below half -> break
            msg("assistant", "c5", "c5", "model-b", inp=1, out=1, cw=10, cr=10, tot=10),     # model switch
            msg("assistant", "c6", "c6", "model-b", inp=1, out=1, cw=100, cr=4, tot=10),     # same model -> break
        ])
        turns = server.session_turns(self.conn, "s4")
        self.assertEqual([t["cache_break"] for t in turns], [False, False, False, True, False, True])

    def test_turn_tps_plausibility_floor(self):
        self.add("s5", [
            msg("assistant", "p1", "p1", "model-a", inp=1, out=50, tot=4201, ttft=4200),  # non-streamed -> total
            msg("assistant", "p2", "p2", "model-a", inp=1, out=4, tot=120, ttft=100),     # streamed -> gen 20 ms
        ])
        t1, t2 = server.session_turns(self.conn, "s5")
        self.assertEqual((t1["gen_ms"], t1["tps"]), (4201, round(50 * 1000.0 / 4201, 1)))
        self.assertEqual((t2["gen_ms"], t2["tps"]), (20.0, 200.0))

    def test_xray_resolves_source_and_reports_errors(self):
        res = server.session_xray("cli", "s1", sources=[("cli", self.db)])
        self.assertEqual(res["src"], "cli")
        self.assertEqual(len(res["turns"]), 3)
        self.assertIn("error", server.session_xray("cloud", "s1", sources=[("cli", self.db)]))
        self.assertIn("error", server.session_xray("missing", "s1", sources=[("cli", self.db)]))
        self.assertIn("error", server.session_xray("cli", "nope", sources=[("cli", self.db)]))
        self.assertIn("error", server.session_xray("cli", "s1", sources=[("cli", Path(self.tmp.name) / "gone.db")]))
        self.assertEqual(server.session_xray("", "s1", sources=[("other", self.db)])["src"], "other")


class MultiDBTest(unittest.TestCase):
    def _mk(self, folder, sid, model, wd):
        db = Path(self.tmp.name) / folder / "sessions.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(db)
        c.executescript(SCHEMA)
        c.execute("INSERT INTO sessions VALUES (?,?,'',100,300,'T',0)", (sid, wd))
        c.execute("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES (?,?,?,?)",
                  (sid, 0, msg("assistant", "r1", "a1", model, inp=4, out=10), 150))
        c.commit()
        c.close()
        return db

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_refresh_merges_dbs_with_source_labels(self):
        # same session id in both DBs must not collide; rows carry the DB label
        a = self._mk("cli", "shared", "model-a", "C:\\ws\\one")
        b = self._mk("cli-next", "shared", "model-b", "C:\\ws\\two")
        ca, cb = server.connect(a), server.connect(b)
        try:
            merged = server.refresh_sessions(ca, {}, src="cli")
            merged.update(server.refresh_sessions(cb, merged, src="cli-next"))
        finally:
            ca.close()
            cb.close()
        self.assertEqual(set(merged), {"cli:shared", "cli-next:shared"})
        rows = server.flatten(merged)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["src"] for r in rows}, {"cli", "cli-next"})
        self.assertEqual({r["id"] for r in rows}, {"shared"})  # raw id kept for display

    def test_cache_reuse_is_scoped_per_source(self):
        db = self._mk("cli", "s1", "model-a", "C:\\ws\\one")
        conn = server.connect(db)
        try:
            cache = server.refresh_sessions(conn, {}, src="cli")
            self.assertEqual(set(cache), {"cli:s1"})
            out = server.refresh_sessions(conn, cache, src="cli")
            self.assertEqual(out["cli:s1"]["models"], cache["cli:s1"]["models"])
        finally:
            conn.close()


class ModelFilterTest(unittest.TestCase):
    def run_script(self, script):
        setup = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const elements = new Map();
const element = (id) => {
  if (!elements.has(id)) elements.set(id, {
    value: "", checked: false, textContent: "", innerHTML: "", open: false,
    style: {}, listeners: {},
    classList: { _s: new Set(), toggle(c, on) { on ? this._s.add(c) : this._s.delete(c); }, contains(c) { return this._s.has(c); } },
    addEventListener(type, fn) { this.listeners[type] = fn; },
    contains(target) { return target === this; },
    querySelectorAll() { return []; },
    focus() { this.focused = true; },
    showModal() { this.open = true; },
    close() { this.open = false; },
    getBoundingClientRect() { return { left: 0, top: 0, right: 800, bottom: 600 }; },
  });
  return elements.get(id);
};
const document = {
  getElementById: element,
  querySelectorAll: () => [],
  addEventListener(type, fn) { this[type] = fn; },
};
const context = vm.createContext({ document, Intl, fetch: () => new Promise(() => {}), setInterval: () => 0,
  URLSearchParams, addEventListener: () => {}, EventSource: function () {}, navigator: { sendBeacon: () => {} } });
vm.runInContext(fs.readFileSync("static/app.js", "utf8"), context);
"""
        result = subprocess.run(["node", "-e", setup + script], cwd=Path(__file__).parent,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_multi_model_filter_and_reset(self):
        self.run_script(r"""
vm.runInContext(`
  state.rows = [
    { id: "a", model: "model-a", workspace: "one", created: 100 },
    { id: "b", model: "model-b", workspace: "one", created: 100 },
    { id: "c", model: "model-c", workspace: "two", created: 100 },
    { id: "h", model: "model-b", workspace: "one", created: 100, hidden: true },
  ];
  state.models = new Set(["model-a", "model-b"]);
`, context);
const ids = () => Array.from(vm.runInContext("filtered().map(r => r.id)", context));
assert.deepEqual(ids(), ["a", "b"]);
vm.runInContext("render()", context);
assert.ok(element("totals").innerHTML.includes(">2<"));
assert.ok(!element("rows").innerHTML.includes("model-c"));
element("f-ws").value = "two";
assert.deepEqual(ids(), []);
element("f-ws").value = "";
element("f-hidden").checked = true;
assert.deepEqual(ids(), ["a", "b", "h"]);
element("q").value = "model-a";
assert.deepEqual(ids(), ["a"]);
element("q").value = "";
vm.runInContext("fillModels(['model-a', 'model-b', 'model-c'])", context);
assert.equal(element("f-model-label").textContent, "2 models selected");
vm.runInContext("fillModels(['model-b', 'model-c'])", context);
assert.deepEqual(Array.from(vm.runInContext("state.models", context)), ["model-b"]);
assert.equal(element("f-model-label").textContent, "model-b");
vm.runInContext("render = () => {}", context);
element("f-model-options").listeners.change({ target: { type: "checkbox", value: "model-c", checked: true } });
assert.deepEqual(ids(), ["b", "c", "h"]);
element("f-model-options").listeners.change({ target: { type: "checkbox", value: "model-b", checked: false } });
assert.deepEqual(ids(), ["c"]);
element("f-model-all").listeners.click();
assert.deepEqual(ids(), ["a", "b", "c", "h"]);
assert.equal(element("f-model-label").textContent, "All models");
vm.runInContext("state.models.add('model-a')", context);
element("clear").listeners.click();
assert.deepEqual(ids(), ["a", "b", "c"]);
assert.equal(element("f-model-label").textContent, "All models");
element("f-model").open = true;
document.keydown({ key: "Escape" });
assert.equal(element("f-model").open, false);
assert.equal(element("f-model-label").focused, true);
element("f-model").open = true;
document.click({ target: element("f-model") });
assert.equal(element("f-model").open, true);
document.click({ target: element("q") });
assert.equal(element("f-model").open, false);
""")

    def test_column_visibility_dropdown(self):
        self.run_script(r"""
vm.runInContext(`
  setData({ rows: [
    { id: "a", title: "A", model: "model-a", workspace: "ws1", created: 100, last_activity: 200,
      messages: 3, input: 10, output: 5, cached: 7, price: 1.5, tps: 87.5, first: 100, last: 200 },
  ], db: "db" });
`, context);
assert.ok(element("rows").innerHTML.includes('class="model"'));
assert.ok(element("rows").innerHTML.includes("41.2%"));  // cache hit = cached / (input + cached)
assert.ok(element("rows").innerHTML.includes("87.5"));   // TPS cell
assert.ok(element("f-cols-options").innerHTML.includes('value="hit"'));
assert.equal(element("f-cols-label").textContent, "Columns");
element("f-cols-options").listeners.change({ target: { type: "checkbox", value: "model", checked: false } });
assert.ok(!element("rows").innerHTML.includes('class="model"'));
assert.ok(element("rows").innerHTML.includes('class="ws"'));
assert.equal(element("f-cols-label").textContent, "18 of 19 columns");
const target = { type: "checkbox", value: "hit", checked: false };
for (const k of ["created", "last_activity", "title", "workspace", "src", "messages", "input", "output", "tps", "ttft", "cached", "price", "status", "ondemand_usd", "acus", "quota_day", "quota_week"])
  element("f-cols-options").listeners.change({ target: { type: "checkbox", value: k, checked: false } });
element("f-cols-options").listeners.change({ target });
assert.equal(target.checked, true);  // last visible column can't be hidden
assert.equal(vm.runInContext("state.hiddenCols.size", context), 18);
element("f-cols-all").listeners.click();
assert.equal(element("f-cols-label").textContent, "Columns");
assert.ok(element("rows").innerHTML.includes('class="model"'));
""")

    def test_quota_columns_show_used_and_sort_by_used(self):
        self.run_script(r"""
vm.runInContext(`
  const row = (id, day, week) => ({ id, title: id, model: "m", workspace: "", src: "cli", created: 100,
    last_activity: 200, first: 100, last: 200, messages: 0, input: 0, output: 0, cached: 0,
    price: null, hidden: false, quota_day: day, quota_week: week, quota_t: 150 });
  state.rows = [row("low-use", 90, 80), row("high-use", 20, 30)];
  state.colOrder = ["quota_day", "quota_week", "title"];
  state.hiddenCols = new Set();
  state.sortKey = "quota_day";
  state.asc = false;
  render();
`, context);
let html = element("rows").innerHTML;
assert.ok(html.includes(">10%</td>"));   // daily: 100 - 90 remaining
assert.ok(html.includes(">80%</td>"));   // daily: 100 - 20 remaining
assert.ok(html.includes(">20%</td>"));   // weekly: 100 - 80 remaining
assert.ok(html.includes(">70%</td>"));   // weekly: 100 - 30 remaining
assert.ok(html.includes("Daily quota used · sampled"));
assert.ok(html.indexOf('data-session-id="high-use"') < html.indexOf('data-session-id="low-use"'));
vm.runInContext("state.asc = true; render()", context);
html = element("rows").innerHTML;
assert.ok(html.indexOf('data-session-id="low-use"') < html.indexOf('data-session-id="high-use"'));
""")

    def test_row_cap_notice_expands_on_click(self):
        self.run_script(r"""
vm.runInContext(`
  state.rows = Array.from({ length: 4100 }, (_, i) => ({ id: "s" + i, model: "m", workspace: "", created: i, last_activity: i }));
  render();
`, context);
assert.equal(element("more").hidden, false);
assert.ok(element("more").textContent.includes("of 4,100"), element("more").textContent);
assert.ok(!element("rows").innerHTML.includes('data-session-id="s2099"'));
element("more").listeners.click();
assert.equal(element("more").hidden, false);
assert.ok(element("rows").innerHTML.includes('data-session-id="s2099"'));
assert.ok(element("more").textContent.includes("100 more"), element("more").textContent);
element("more").listeners.click();
assert.equal(element("more").hidden, true);
assert.ok(element("rows").innerHTML.includes('data-session-id="s4099"'));
""")

    def test_report_model_select_all(self):
        self.run_script(r"""
vm.runInContext(`
  state.rows = [
    { id: "a", model: "model-a" }, { id: "b", model: "model-b" },
    { id: "c", model: "model-b" }, { id: "d", model: "—" },
  ];
  fillReportModels();
`, context);
assert.deepEqual(Array.from(vm.runInContext("report.models", context)), ["model-a", "model-b"]);
assert.equal(element("report-model-label").textContent, "All models");
assert.equal(element("report-models-all").checked, true);
element("report-models").listeners.change({ target: { type: "checkbox", id: "", value: "model-a", checked: false } });
assert.equal(element("report-model-label").textContent, "1 of 2 models");
assert.equal(element("report-models-all").indeterminate, true);
element("report-models").listeners.change({ target: { type: "checkbox", id: "report-models-all", checked: false } });
assert.equal(element("report-model-label").textContent, "0 of 2 models");
assert.equal(element("report-models-all").indeterminate, false);
assert.equal(element("report-model-options").innerHTML.includes(" checked"), false);
element("report-models").listeners.change({ target: { type: "checkbox", id: "report-models-all", checked: true } });
assert.equal(element("report-model-label").textContent, "All models");
assert.ok(element("report-model-options").innerHTML.includes("model-a"));
element("report-models").listeners.change({ target: { type: "checkbox", id: "", value: "model-b", checked: false } });
vm.runInContext("fillReportModels()", context);
assert.equal(element("report-model-label").textContent, "1 of 2 models");
""")

    def test_report_workspace_group_shows_basename(self):
        self.run_script(r"""
vm.runInContext(`
  report.group = "workspace";
  report.rows = [
    { key: "C:\\\\ws\\\\proj", label: "C:\\\\ws\\\\proj", sessions: 2, models: 1, messages: 5,
      input: 10, output: 5, cached: 3, cache_write: 0, tps: 50, price: 1.2, unpriced: 0 },
    { key: "/home/u/lib", label: "/home/u/lib", sessions: 1, models: 1, messages: 2,
      input: 6, output: 2, cached: 1, cache_write: 0, tps: null, price: null, unpriced: 1 },
  ];
  report.totals = { sessions: 3, models: 2, messages: 7, input: 16, output: 7, cached: 4,
    cache_write: 0, tps: 50, price: 1.2, unpriced: 1 };
  renderReport();
`, context);
const html = element("report-rows").innerHTML;
assert.ok(element("report-head").innerHTML.includes("Workspace"));
assert.ok(element("report-head").innerHTML.includes("Models"));
assert.ok(html.includes('title="C:\\ws\\proj"'));  // full path on hover
assert.ok(html.includes(">proj<"));               // basename shown
assert.ok(html.includes('title="/home/u/lib"'));
assert.ok(html.includes(">lib<"));
assert.ok(html.includes("—"));                    // unpriced row
assert.equal(element("report-chart").hidden, true);  // chart only for time groups
assert.equal(element("report-view").hidden, true);   // so is the chart/list toggle
assert.equal(element("report-body").hidden, false);  // list always shown for other groups
""")

    def test_report_chart_stacks_models_by_period(self):
        self.run_script(r"""
vm.runInContext(`
  report.group = "day";
  report.rows = [
    { key: "2026-10-12", label: "Oct 12, 2026", sessions: 1, models: 2, messages: 2,
      input: 30, output: 11, cached: 0, cache_write: 0, tps: null, price: 1.0, unpriced: 0,
      series: [ { model: "model-a", tokens: 15, price: 0.7 }, { model: "model-b", tokens: 26, price: 0.3 } ] },
    { key: "2026-10-13", label: "Oct 13, 2026", sessions: 1, models: 1, messages: 1,
      input: 30, output: 7, cached: 0, cache_write: 0, tps: null, price: 0.5, unpriced: 0,
      series: [ { model: "model-a", tokens: 37, price: 0.5 } ] },
  ];
  report.totals = null;
  renderReport();
`, context);
assert.equal(element("report-chart").hidden, false);
assert.ok(element("chart-legend").innerHTML.includes("model-a"));
assert.ok(element("chart-legend").innerHTML.includes("model-b"));
assert.ok(element("chart-plot").innerHTML.includes("background:#e8a33d"));  // top model takes first color
assert.ok(element("chart-x").innerHTML.includes("Oct 12"));                 // year stripped from ticks
assert.equal(element("chart-m-cost").disabled, false);
assert.ok(element("chart-m-cost").classList.contains("on"));                // cost metric is the default
element("chart-m-tok").listeners.click();
assert.ok(element("chart-m-tok").classList.contains("on"));
assert.ok(element("chart-plot").innerHTML.includes("tok"));                 // tooltips show token counts
assert.equal(element("report-view").hidden, false);
assert.equal(element("report-body").hidden, true);                          // chart replaces the list
element("rv-list").listeners.click();
assert.equal(element("report-chart").hidden, true);
assert.equal(element("report-body").hidden, false);                         // back to the sortable list
assert.ok(element("rv-list").classList.contains("on"));
element("rv-chart").listeners.click();
assert.equal(element("report-chart").hidden, false);
assert.equal(element("report-body").hidden, true);
""")

    def test_runway_widget_cards_and_states(self):
        self.run_script(r"""
vm.runInContext(`
  setRunway({ generated: 1000000, plan: "Pro", error: null, sample_age_s: 120,
    history: { samples_24h: 12, samples_7d: 84, oldest: 995000, newest: 999880 },
    daily: { remaining: 62, reset: 1008000, cycle_start: 920000, rate_per_hr: 5.2,
             hours_left: 11.92, exhausts_at: 1042912, status: "ok", confidence: "high",
             samples: 7, sampled_at: 999880 },
    weekly: { remaining: 40, reset: 1604800, cycle_start: 400000, rate_per_hr: 0,
              hours_left: null, exhausts_at: null, status: "flat", confidence: "low",
              samples: 2, sampled_at: 999880 } });
`, context);
const html = element("runway").innerHTML;
assert.equal(element("runway").hidden, false);
assert.ok(html.includes("38%"));
assert.ok(html.includes("quota used"));
assert.ok(html.includes("Resets in"));
assert.ok(html.includes('role="meter"'));
assert.ok(html.includes('aria-valuenow="38"'));
const unknown = vm.runInContext(`runwayCardHTML("daily", { remaining: null, reset: null,
  cycle_start: null, rate_per_hr: null, hours_left: null, exhausts_at: null,
  status: "unknown", confidence: "none", samples: 0, sampled_at: null }, 1000000)`, context);
assert.ok(unknown.includes("Reset time unknown"));
assert.ok(unknown.includes("Quota unknown"));
const bothUnknown = { generated: 1000000, plan: "Pro", error: null, sample_age_s: null,
  history: { samples_24h: 0, samples_7d: 0, oldest: null, newest: null },
  daily: { remaining: null, reset: null, cycle_start: null, rate_per_hr: null, hours_left: null,
           exhausts_at: null, status: "unknown", confidence: "none", samples: 0, sampled_at: null },
  weekly: { remaining: null, reset: null, cycle_start: null, rate_per_hr: null, hours_left: null,
            exhausts_at: null, status: "unknown", confidence: "none", samples: 0, sampled_at: null } };
vm.runInContext(`setRunway(${JSON.stringify(bothUnknown)})`, context);
assert.ok(element("runway").innerHTML.includes("not reported"));
vm.runInContext(`setRunway(${JSON.stringify({ ...bothUnknown, plan: null })})`, context);
assert.equal(element("runway").hidden, true);
vm.runInContext(`setRunway(${JSON.stringify({ ...bothUnknown, error: "nope" })})`, context);
assert.ok(element("runway").innerHTML.includes("Quota unavailable"));
""")

    def test_quota_history_dialog(self):
        self.run_script(r"""
(async () => {
// DOM-capable elements for the stable runway-card path (the shared mock has
// no createElement, so renderRunway falls back to innerHTML elsewhere)
const mkEl = (tag) => ({
  tagName: tag, className: "", type: "", title: "", textContent: "", innerHTML: "",
  open: false, style: {}, listeners: {}, dataset: {}, children: [], attrs: {},
  classList: { _s: new Set(), toggle(c, on) { on ? this._s.add(c) : this._s.delete(c); }, contains(c) { return this._s.has(c); } },
  setAttribute(k, v) { this.attrs[k] = v; },
  removeAttribute(k) { delete this.attrs[k]; },
  addEventListener(t, fn) { this.listeners[t] = fn; },
  appendChild(c) { this.children.push(c); return c; },
  remove() { this.removed = true; },
  contains(t) { return t === this; },
  querySelectorAll() { return []; },
  focus() { this.focused = true; },
  showModal() { this.open = true; },
  close() { this.open = false; },
  getBoundingClientRect() { return { left: 0, top: 0, right: 800, bottom: 600 }; },
});
document.createElement = mkEl;
const runway = element("runway");
runway.children = [];
runway.appendChild = function (c) { this.children.push(c); return c; };
vm.runInContext(`
  setRunway({ generated: 1000000, plan: "Pro", error: null,
    history: { samples_24h: 1, samples_7d: 1, oldest: 999000, newest: 999000 },
    daily: { remaining: 62, reset: 1008000, status: "ok" },
    weekly: { remaining: 40, reset: 1604800, status: "flat" } });
`, context);
assert.equal(runway.children.length, 2);                 // stable card nodes, not innerHTML
assert.equal(runway.children[0].tagName, "button");      // focusable history triggers
assert.ok(runway.children[0].listeners.click);
const resp = { from: "2026-12-14", to: "2026-12-20", today: "2026-12-20", generated: 1000000,
  coverage: { samples: 3, first: 999000, last: 999900 },
  days: [
    { date: "2026-12-14",
      daily: { used: 20, sampled_at: 999100, reset: 1999000, prev_used: null, reset_at: null, observed_at: 999100 },
      weekly: { used: 55, sampled_at: 999100, reset: 2000000, prev_used: null, reset_at: null, observed_at: 999100 } },
    { date: "2026-12-15",
      daily: { used: 0, sampled_at: 999200, reset: 1999000, prev_used: null, reset_at: null, observed_at: 999200 },
      weekly: { used: null, sampled_at: null, reset: null, prev_used: 80, reset_at: 999250, observed_at: 999240 } },
    { date: "2026-12-16",
      daily: { used: null, sampled_at: null, reset: null, prev_used: null, reset_at: null, observed_at: null },
      weekly: { used: 60, sampled_at: 999300, reset: 2000000, prev_used: null, reset_at: null, observed_at: 999300 } },
  ] };
vm.runInContext(`
  fetchCalls = [];
  fetch = (u) => { fetchCalls.push(u); return Promise.resolve({ json: () => Promise.resolve(${JSON.stringify(resp)}) }); };
`, context);
const dailyCard = runway.children[0];
dailyCard.listeners.click();                             // Daily card opens the dialog in daily mode
assert.equal(element("quota-history").open, true);
assert.equal(vm.runInContext("qh.mode", context), "daily");
assert.equal(vm.runInContext("fetchCalls.length", context), 1);
assert.ok(vm.runInContext("fetchCalls[0]", context).startsWith("/api/quota-history?"));
await new Promise((r) => setTimeout(r, 30));
let plot = element("qh-plot").innerHTML;
assert.ok(plot.includes("qh-bar"));
assert.ok(plot.includes("qh-zerolab"));                  // real 0% gets an explicit label
assert.ok(plot.includes("qh-col miss"));                 // Dec 16 daily: no sample
assert.ok(plot.includes("20% used"));                    // accessible details carry the value
assert.ok(element("qh-x").innerHTML.includes('title="2026-12-14"'));
assert.equal(element("qh-note").hidden, true);           // covered days exist -> no note
element("qh-weekly").listeners.click();                  // mode switch reuses the response
assert.equal(vm.runInContext("fetchCalls.length", context), 1);
assert.ok(element("qh-weekly").classList.contains("on"));
plot = element("qh-plot").innerHTML;
assert.ok(plot.includes("qh-rmark"));                    // Dec 15 weekly reset marker
assert.ok(plot.includes("60% used"));                    // weekly value differs from daily's
element("qh-apply").listeners.click();                   // a range change does refetch
assert.equal(vm.runInContext("fetchCalls.length", context), 2);
await new Promise((r) => setTimeout(r, 30));
element("quota-history").listeners.close();              // focus returns to the opening card
assert.equal(dailyCard.focused, true);
})().catch((e) => { console.error(e); process.exit(1); });
""")

    def test_session_details_include_all_models_and_handle_unpriced_usage(self):
        self.run_script(r"""
vm.runInContext(`
  state.rows = [
    { id: 's"1', title: '<script>title</script>', workspace: 'C:/work/<demo>', created: 100,
      last_activity: 400, hidden: true, model: 'model-a', messages: 2, input: 100,
      cache_write: 40, output: 20, cached: 300, price: 1.25, price_model: 'Model A', tps: 500, gen_ms: 40, tps_output: 20, first: 110, last: 200 },
    { id: 's"1', title: '<script>title</script>', workspace: 'C:/work/<demo>', created: 100,
      last_activity: 400, hidden: true, model: '<model-b>', messages: 3, input: 50,
      cache_write: 10, output: 30, cached: 150, price: null, price_model: null, tps: null, first: 210, last: 350 },
    { id: 'other', title: 'Other session', workspace: '', created: 500, last_activity: 600,
      model: 'model-c', messages: 99, input: 999, output: 0, cached: 0, price: 50, first: 500, last: 600 },
  ];
  state.models.add('model-a');
`, context);
element("f-hidden").checked = true;
vm.runInContext("render()", context);
assert.ok(element("rows").innerHTML.includes('data-session-id="s&quot;1"'));
assert.ok(element("rows").innerHTML.includes('tabindex="0"'));
const row = { dataset: { sessionId: 's"1' }, focus() { this.focused = true; } };
const cell = { closest: () => row };
element("rows").listeners.dblclick({ target: cell });
assert.equal(element("session-details").open, true);
assert.equal(element("session-title").textContent, '<script>title</script>');
assert.ok(element("session-meta").innerHTML.includes('C:/work/&lt;demo&gt;'));
assert.ok(element("session-meta").innerHTML.includes('Hidden'));
assert.ok(element("session-stats").innerHTML.includes('150'));
assert.ok(element("session-stats").innerHTML.includes('450'));
assert.ok(element("session-stats").innerHTML.includes('75.0%'));
assert.ok(element("session-stats").innerHTML.includes('$1.25'));
assert.ok(element("session-stats").innerHTML.includes('Avg TPS'));
assert.ok(element("session-stats").innerHTML.includes('500.0'));  // only model-a has measured output
assert.ok(!element("session-stats").innerHTML.includes('1250.0'));
assert.ok(element("session-cost-note").textContent.includes('1 model without published rates'));
assert.ok(element("session-models").innerHTML.includes('&lt;model-b&gt;'));
assert.ok(element("session-models").innerHTML.includes('500.0'));  // model-a TPS cell
assert.ok(!element("session-models").innerHTML.includes('model-c'));
assert.ok(!element("session-models").innerHTML.includes('<model-b>'));
element("session-details").listeners.click({ target: element("session-models") });
assert.equal(element("session-details").open, true);
element("session-details").listeners.click({ target: element("session-details"), clientX: 10, clientY: 10 });
assert.equal(element("session-details").open, true);
element("session-close").listeners.click();
assert.equal(element("session-details").open, false);
element("session-details").listeners.close();
assert.equal(row.focused, true);
let prevented = false;
element("rows").listeners.keydown({ target: cell, key: 'Enter', preventDefault() { prevented = true; } });
assert.equal(prevented, true);
assert.equal(element("session-details").open, true);
element("session-details").listeners.click({ target: element("session-details"), clientX: -1, clientY: -1 });
assert.equal(element("session-details").open, false);
vm.runInContext("showSession('other')", context);
assert.equal(element("session-title").textContent, 'Other session');
assert.ok(!element("session-models").innerHTML.includes('&lt;model-b&gt;'));
vm.runInContext(`
  state.rows = [{ id: 'empty', title: '', workspace: '', created: 100, last_activity: 100,
    model: '—', messages: 0, input: 0, output: 0, cached: 0, price: null, first: 100, last: 100 }];
  showSession('empty');
`, context);
assert.equal(element("session-title").textContent, 'Untitled');
assert.ok(element("session-stats").innerHTML.includes('0.0%'));
assert.ok(!element("session-stats").innerHTML.includes('NaN'));
assert.ok(element("session-cost-note").textContent.includes('No published rates'));
""")

    def test_session_xray_timeline_chart_and_expansion(self):
        self.run_script(r"""
(async () => {
context.URLSearchParams = URLSearchParams;
const turns = [
  { at: 1700000000, model: "claude-sonnet-4-6", request_id: "r1", input: 1100, cache_write: 100,
    cached: 1000, output: 10, long: false, cache_break: false, ttft: 100, total: 140, gen_ms: 40,
    tps: 250, price: 0.01, price_model: "Claude Sonnet 4.6" },
  { at: 1700000060, model: "claude-sonnet-4-6", request_id: "r2", input: 120000, cache_write: 20000,
    cached: 100000, output: 500, long: true, cache_break: true, ttft: 200, total: 5200, gen_ms: 5000,
    tps: 100, price: 0.25, price_model: "Claude Sonnet 4.6" },
  { at: 1700000120, model: "unpriced-model", request_id: "r3", input: 10, cache_write: 0,
    cached: 0, output: 5, long: false, cache_break: false, ttft: null, total: null, gen_ms: null,
    tps: null, price: null, price_model: null },
];
vm.runInContext(`
  state.rows = [{ id: 's1', src: 'cli', title: 'X-ray me', workspace: 'w', created: 100, last_activity: 200,
    model: 'claude-sonnet-4-6', messages: 3, input: 120110, output: 515, cached: 101000, price: 0.26,
    price_model: 'Claude Sonnet 4.6', first: 100, last: 200 }];
`, context);
const urls = [];
context.fetch = (url) => { urls.push(url); return Promise.resolve({ ok: true, json: async () => ({ turns }) }); };
vm.runInContext("showSession('s1', 'cli')", context);
assert.equal(element("session-views").hidden, false);
assert.equal(element("sx-summary").classList.contains("on"), true);
assert.equal(element("session-xray").hidden, true);
assert.equal(element("session-breakdown").hidden, false);
element("sx-xray").listeners.click();
assert.equal(element("session-xray").hidden, false);
assert.equal(element("session-meta").hidden, true);
assert.equal(element("session-stats").hidden, true);
assert.equal(element("session-breakdown").hidden, true);
assert.equal(element("sx-xray").classList.contains("on"), true);
assert.equal(urls.length, 1);
assert.ok(urls[0].startsWith("/api/session?"));
assert.ok(urls[0].includes("id=s1"));
assert.ok(urls[0].includes("src=cli"));
await new Promise((r) => setTimeout(r, 10));
const stats = element("xray-stats").innerHTML;
assert.ok(stats.includes("Costliest turn · #2"));
assert.ok(stats.includes("$0.2500"));
assert.ok(stats.includes("Est. cost · partial"));
assert.ok(stats.includes("Cache breaks"));
assert.ok(stats.includes("Long-prompt turns"));
assert.ok(stats.includes("220K"));  // peak prompt
assert.ok(element("xray-note").textContent.includes("1 of 3 turns use models without published rates"));
assert.equal(element("xray-chart").hidden, false);
const plot = element("xray-plot").innerHTML;
assert.ok(plot.includes("xray-thresh"));
assert.ok(plot.includes("xray-mark break"));
assert.ok(plot.includes("xray-col long"));
assert.ok(plot.includes("xray-seg ca"));
const rowsHtml = element("xray-rows").innerHTML;
assert.ok(rowsHtml.includes('data-n="1"'));
assert.ok(rowsHtml.includes('data-n="2"'));
assert.ok(rowsHtml.includes("cache break"));
assert.ok(rowsHtml.includes("tag hot"));
assert.ok(rowsHtml.includes("unpriced-model"));
assert.ok(rowsHtml.includes("$0.2600"));  // cumulative cost after turn 2
// expand turn 2 to show raw metrics
const row2 = { dataset: { n: "2" } };
element("xray-rows").listeners.click({ target: { closest: () => row2 } });
assert.ok(element("xray-rows").innerHTML.includes("xray-detail"));
assert.ok(element("xray-rows").innerHTML.includes("long-prompt tier"));
assert.ok(element("xray-rows").innerHTML.includes("5,200 ms"));
// collapse via keyboard
let prevented = false;
element("xray-rows").listeners.keydown({ target: { closest: () => row2 }, key: "Enter", preventDefault() { prevented = true; } });
assert.equal(prevented, true);
assert.ok(!element("xray-rows").innerHTML.includes("xray-detail"));
// switching back to Summary restores the summary sections without refetching
element("sx-summary").listeners.click();
assert.equal(element("session-xray").hidden, true);
assert.equal(element("session-meta").hidden, false);
assert.equal(element("session-breakdown").hidden, false);
assert.equal(urls.length, 1);
// error state
context.fetch = () => Promise.resolve({ ok: false, json: async () => ({ error: "source database unavailable" }) });
vm.runInContext(`
  state.rows.push({ id: 's2', src: 'cli', title: 'Broken', workspace: 'w', created: 100, last_activity: 200,
    model: 'm', messages: 1, input: 1, output: 1, cached: 0, price: null, first: 100, last: 200 });
  showSession('s2', 'cli');
`, context);
element("sx-xray").listeners.click();
await new Promise((r) => setTimeout(r, 10));
assert.ok(element("xray-note").textContent.includes("source database unavailable"));
assert.equal(element("xray-chart").hidden, true);
assert.equal(element("xray-rows").innerHTML, "");
// cloud sessions hide the X-ray toggle and restore the summary sections
vm.runInContext(`
  state.rows.push({ id: 'c1', src: 'cloud', title: 'Cloud', workspace: 'o/r', created: 100,
    last_activity: 200, model: '—', messages: 0, input: 0, output: 0, cached: 0, price: null,
    first: 100, last: 200, status: 'finished' });
  showSession('c1', 'cloud');
`, context);
assert.equal(element("session-views").hidden, true);
assert.equal(element("session-xray").hidden, true);
assert.equal(element("session-meta").hidden, false);
assert.equal(element("session-stats").hidden, false);
assert.equal(element("session-breakdown").hidden, true);
})().catch((e) => { console.error(e); process.exit(1); });
""")

    def test_session_identity_is_scoped_by_source(self):
        self.run_script(r"""
vm.runInContext(`
  const common = { id: 'shared', workspace: 'work', created: 100, last_activity: 200,
    first: 100, last: 200, messages: 1, input: 1, output: 10, cached: 0,
    price: null, gen_ms: 0, tps_output: 0 };
  setData({db: 'test', rows: [
    {...common, src: 'cli', title: 'CLI session', model: 'cli-model-a'},
    {...common, src: 'cli', title: 'CLI session', model: 'cli-model-b'},
    {...common, src: 'cli-next', title: 'IDE session', model: 'ide-model'},
  ]});
`, context);
assert.match(element("totals").innerHTML, /Sessions<\/div><div class="val">2<\/div>/);
assert.equal(vm.runInContext("state.multi.size", context), 1);
assert.equal(vm.runInContext("state.multi.has(sessionKey({src:'cli',id:'shared'}))", context), true);
assert.equal(vm.runInContext("state.multi.has(sessionKey({src:'cli-next',id:'shared'}))", context), false);
assert.ok(element("rows").innerHTML.includes('data-session-src="cli-next"'));
const ideRow = {dataset: {sessionId: 'shared', sessionSrc: 'cli-next'}, focus() {}};
element("rows").listeners.dblclick({target: {closest: () => ideRow}});
assert.equal(element("session-title").textContent, 'IDE session');
assert.ok(element("session-models").innerHTML.includes('ide-model'));
assert.ok(!element("session-models").innerHTML.includes('cli-model'));
const cliRow = {dataset: {sessionId: 'shared', sessionSrc: 'cli'}, focus() {}};
element("rows").listeners.keydown({target: {closest: () => cliRow}, key: 'Enter', preventDefault() {}});
assert.equal(element("session-title").textContent, 'CLI session');
assert.ok(element("session-models").innerHTML.includes('cli-model-a'));
assert.ok(element("session-models").innerHTML.includes('cli-model-b'));
assert.ok(!element("session-models").innerHTML.includes('ide-model'));
""")

    def test_totals_tps_uses_only_measured_output(self):
        self.run_script(r"""
vm.runInContext(`
  renderTotals([
    {id:'a', input:0, output:13, cached:0, messages:2, gen_ms:40, tps_output:10},
    {id:'b', input:0, output:5, cached:0, messages:1, gen_ms:50, tps_output:5},
    {id:'c', input:0, output:1000, cached:0, messages:1, gen_ms:0, tps_output:0},
  ]);
`, context);
assert.match(element("totals").innerHTML, /Avg TPS<\/div><div class="val">166\.7<\/div>/);
""")

    def test_prices_source_text_and_provenance_tooltips(self):
        self.run_script(r"""
const src = vm.runInContext(`srcLink("GetCliModelConfigs + https://docs.devin.ai/desktop/models")`, context);
assert.ok(!src.includes("<a"));  // RPC identifier is text, not a broken relative link
assert.equal(vm.runInContext(`srcLink("x <b>")`, context), "x &lt;b&gt;");
assert.ok(vm.runInContext(`srcLink("https://docs.devin.ai/desktop/models")`, context).includes("href="));
const prov = vm.runInContext(`provTitle({rate_sources: {
  input: {kind: "catalog", src: "GetCliModelConfigs", date: "2026-02-01"},
  output: {kind: "catalog", src: "GetCliModelConfigs", date: "2026-02-01"},
  cache_read: {kind: "catalog", src: "GetCliModelConfigs", date: "2026-02-01"},
  cache_write: {kind: "docs", tier: "Self-serve", date: "2026-01-01"}}})`, context);
assert.ok(prov.includes("input: GetCliModelConfigs, observed 2026-02-01"));
assert.ok(prov.includes("cache write: docs page (Self-serve), observed 2026-01-01"));
vm.runInContext(`
  prices.data = {tier: "Live", fetched: "2026-02-01", source: "GetCliModelConfigs",
    models: [{uid: "m-1", label: "M", input: 1, output: 2, cache_write: 3, cache_read: 0.4,
              tier: "Live·cached", rate_sources: {
                input: {kind: "catalog", date: "2026-02-01"},
                output: {kind: "catalog", date: "2026-02-01"},
                cache_read: {kind: "catalog", date: "2026-02-01"},
                cache_write: {kind: "docs", tier: "Self-serve", date: "2026-01-01"}}}]};
  renderPrices();
`, context);
const html = element("prices-rows").innerHTML;
assert.ok(html.includes("Live·cached"));  // cached provenance tagged, not sold as fresh
assert.ok(html.includes("cache write: docs page (Self-serve), observed 2026-01-01"));
""")


class ReportTest(DBFixture):
    D12 = "2026-10-12T12:00:00Z"  # midday UTC: same local day for nearly all timezones
    D13 = "2026-10-13T12:00:00Z"

    def add_session(self, sid, nodes, hidden=0):
        c = sqlite3.connect(self.db)
        c.execute("INSERT INTO sessions VALUES (?,?,'',100,300,'T',?)", (sid, f"C:\\ws\\{sid}", hidden))
        c.executemany("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES (?,?,?,?)",
                      [(sid, i, n, 100 + i) for i, n in enumerate(nodes)])
        c.commit()
        c.close()

    def refresh(self):
        return server.refresh_sessions(self.conn, {})

    def test_daily_buckets_dedupe_and_group_by_day(self):
        self.add_session("s4", [
            msg("assistant", "d1", "d1", "model-a", inp=10, out=5, at=self.D12, tps=100),
            msg("assistant", "d2", "d2", "model-b", inp=20, out=6, at=self.D12, tps=200),
            msg("assistant", "d3", "d3", "model-a", inp=30, out=7, at=self.D13, tps=70),
            msg("assistant", "d1", "d1", "model-a", inp=10, out=5, at=self.D12, tps=100),  # forked duplicate
        ])
        sessions = self.refresh()
        self.assertEqual(len(sessions["s4"]["daily"]), 3)
        days = {r["key"]: r for r in server.report(sessions, group="day")["rows"]}
        d12, d13 = day_of(self.D12), day_of(self.D13)
        self.assertEqual((days[d12]["messages"], days[d12]["input"], days[d12]["output"]), (2, 30, 11))
        self.assertEqual((days[d12]["sessions"], days[d12]["models"]), (1, 2))
        self.assertEqual((days[d13]["messages"], days[d13]["input"]), (1, 30))
        series = {s["model"]: s for s in days[d12]["series"]}  # per-model chart data, deduped like the totals
        self.assertEqual(set(series), {"model-a", "model-b"})
        self.assertEqual((series["model-a"]["tokens"], series["model-b"]["tokens"]), (15, 26))
        # token-weighted: 11 output / (5/100 + 6/200 s) and 7 / (7/70 s)
        self.assertEqual((days[d12]["tps"], days[d13]["tps"]), (137.5, 70.0))

    def test_report_filters_models_days_and_hidden(self):
        self.add_session("s4", [
            msg("assistant", "d1", "d1", "model-a", inp=10, out=5, at=self.D12),
            msg("assistant", "d3", "d3", "model-a", inp=30, out=7, at=self.D13),
        ])
        self.add_session("s5", [msg("assistant", "h1", "h1", "model-h", inp=1, out=1, at=self.D12)], hidden=1)
        sessions = self.refresh()
        keys = {r["key"] for r in server.report(sessions, exclude={"model-a"}, group="model")["rows"]}
        self.assertNotIn("model-a", keys)
        self.assertIn("model-b", keys)
        self.assertNotIn("model-h", keys)  # hidden session excluded by default
        keys = {r["key"] for r in server.report(sessions, group="model", hidden=True)["rows"]}
        self.assertIn("model-h", keys)
        days = {r["key"] for r in server.report(sessions, from_day=day_of(self.D13), group="day")["rows"]}
        self.assertEqual(days, {day_of(self.D13)})
        days = {r["key"] for r in server.report(sessions, to_day=day_of(self.D12), group="day")["rows"]}
        self.assertIn(day_of(self.D12), days)
        self.assertNotIn(day_of(self.D13), days)

    def test_report_groups_by_week_and_month(self):
        self.add_session("s4", [
            msg("assistant", "w1", "w1", "model-a", inp=5, out=1, at="2026-10-14T12:00:00Z"),
            msg("assistant", "w2", "w2", "model-a", inp=5, out=1, at="2026-10-16T12:00:00Z"),
            msg("assistant", "w3", "w3", "model-a", inp=5, out=1, at="2026-10-21T12:00:00Z"),
        ])
        sessions = self.refresh()
        weeks = {r["key"]: r for r in server.report(sessions, group="week")["rows"]}
        self.assertEqual(weeks[week_of("2026-10-14T12:00:00Z")]["input"], 10)
        self.assertEqual(weeks[week_of("2026-10-21T12:00:00Z")]["input"], 5)
        months = {r["key"]: r for r in server.report(sessions, group="month")["rows"]}
        mk = day_of("2026-10-14T12:00:00Z")[:7]
        self.assertEqual(months[mk]["input"], 15)
        self.assertEqual(months[mk]["label"], "October 2026")

    def test_report_groups_by_workspace(self):
        self.add_session("s4", [
            msg("assistant", "w1", "w1", "model-a", inp=10, out=5, at=self.D12),
            msg("assistant", "w2", "w2", "model-b", inp=4, out=2, at=self.D13),
        ])
        c = sqlite3.connect(self.db)
        c.execute("INSERT INTO sessions VALUES ('sn',NULL,'',100,300,'T',0)")  # no working_directory
        c.execute("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES ('sn',0,?,700)",
                  (msg("assistant", "n1", "n1", "model-a", inp=3, out=1, at=self.D12),))
        c.commit()
        c.close()
        sessions = self.refresh()
        rows = {r["key"]: r for r in server.report(sessions, group="workspace")["rows"]}
        self.assertEqual(set(rows), {"C:\\ws\\a", "C:\\ws\\s4", "—"})
        ws = rows["C:\\ws\\s4"]
        self.assertEqual((ws["label"], ws["sessions"], ws["models"]), ("C:\\ws\\s4", 1, 2))
        self.assertEqual((ws["input"], ws["output"]), (14, 7))
        self.assertEqual(rows["—"]["input"], 3)
        self.assertEqual(server.report(sessions, group="workspace")["totals"]["sessions"], 3)

    def test_report_prices_per_model_within_groups(self):
        self.add_session("s6", [
            msg("assistant", "p1", "p1", "claude-sonnet-4-6", inp=10, out=5, cw=10, cr=100, at=self.D12),
            msg("assistant", "p2", "p2", "model-a", inp=10, out=5, at=self.D12),
        ])
        sessions = self.refresh()
        row = next(r for r in server.report(sessions, group="day")["rows"] if r["key"] == day_of(self.D12))
        ir, orr, cwr, crr = pricing.RATES["Claude Sonnet 4.6"]
        self.assertAlmostEqual(row["price"], (10 * ir + 5 * orr + 10 * cwr + 100 * crr) / 1e6)
        self.assertEqual(row["unpriced"], 1)
        self.assertIsNone(row["tps"])  # this day's buckets have no tokens_per_sec
        by_model = {r["key"]: r for r in server.report(sessions, group="model")["rows"]}
        self.assertEqual(by_model["claude-sonnet-4-6"]["price_model"], "Claude Sonnet 4.6")
        self.assertIsNone(by_model["model-a"]["price"])
        self.assertEqual(by_model["model-a"]["tps"], 250.0)  # only s1's 10 measured tokens / 0.04 s

    def test_report_session_counts_are_scoped_by_source(self):
        session = self.refresh()["s1"]
        sessions = {f"{src}:s1": {**session, "src": src} for src in ("cli", "cli-next")}
        for group in server.REPORT_GROUPS:
            with self.subTest(group=group):
                rep = server.report(sessions, group=group)
                self.assertEqual(rep["totals"]["sessions"], 2)
                self.assertTrue(all(row["sessions"] == 2 for row in rep["rows"]))
                self.assertEqual(rep["totals"]["messages"], 6)

    def test_report_tps_is_token_weighted(self):
        self.add_session("s4", [
            msg("assistant", "d1", "d1", "model-x", inp=10, out=5, at=self.D12, tps=100),
            msg("assistant", "d2", "d2", "model-y", inp=20, out=6, at=self.D12, tps=200),
            msg("assistant", "d3", "d3", "model-x", inp=30, out=7, at=self.D13, tps=70),
            msg("assistant", "d4", "d4", "model-x", out=300, at=self.D12),  # unknown speed
            msg("assistant", "d5", "d5", "model-z", out=1000, at=self.D12),  # wholly unmeasured model
        ])
        sessions = self.refresh()
        models = {r["key"]: r for r in server.report(sessions, group="model")["rows"]}
        self.assertEqual((models["model-x"]["tps"], models["model-y"]["tps"]), (80.0, 200.0))
        self.assertIsNone(models["model-z"]["tps"])
        self.assertEqual(models["model-x"]["output"], 312)
        days = {r["key"]: r for r in server.report(sessions, group="day")["rows"]}
        self.assertEqual(days[day_of(self.D12)]["tps"], 137.5)
        # from_day isolates s4: 18 measured tokens / 0.18 s, all 1318 output tokens still counted
        tot = server.report(sessions, group="model", from_day=day_of(self.D12))["totals"]
        self.assertEqual(tot["tps"], 100.0)
        self.assertEqual(tot["output"], 1318)

    def test_report_empty_when_all_models_excluded(self):
        rep = server.report(self.refresh(), exclude={"model-a", "model-b"}, group="model")
        self.assertEqual(rep["rows"], [])
        self.assertEqual(rep["totals"]["messages"], 0)
        self.assertIsNone(rep["totals"]["price"])


class PricingTest(DBFixture):
    def test_resolve_maps_db_slugs_to_labels(self):
        cases = {
            "claude-sonnet-4-6": "Claude Sonnet 4.6",
            "swe-2-high": "SWE-2 High",
            "gpt-5-6-luna-high": "GPT-5.6 Luna High Thinking",
            "gpt-6-luna-high-priority": "GPT-6 Luna High Thinking Fast",
            "gpt-6-luna-none": "GPT-6 Luna No Thinking",
            "MODEL_GOOGLE_GEMINI_3_0_FLASH_MEDIUM": "Gemini 3 Flash Medium",
            "glm-5-2": "GLM-5.2 High",
            "swe-1-7": "SWE-1.7 Medium",
            "claude-opus-5-5-medium": "Claude Opus 5.5 Medium",
            "claude-sonnet-5-5-medium": "Claude Sonnet 5.5 Medium",
            "gpt-5-5-high": "GPT-5.5 High Thinking",
            "gpt-6-1-sol-medium": "GPT-6.1 Sol Medium Thinking",
            "gpt-5-3-codex-medium": "GPT-5.3-Codex Medium",
        }
        for slug, label in cases.items():
            self.assertEqual(pricing.resolve(slug), label, slug)

    def test_resolve_unpriced_slugs(self):
        for slug in ("summarizer", "compactor", "MODEL_SWE_1_5", "model-a"):
            self.assertIsNone(pricing.resolve(slug), slug)

    def test_manual_price_with_long_prompt_tier(self):
        # Effort-suffixed haiku slugs are published now; the manual entry covers the plain slug.
        self.assertEqual(pricing.resolve("claude-haiku-5-5-high"), "Claude Haiku 5.5 High")
        self.assertEqual(pricing.resolve("claude-haiku-5-5"), "Claude Haiku 5.5")
        r, lr = pricing.RATES["Claude Haiku 5.5"], pricing.LONG_RATES["Claude Haiku 5.5"]
        c = sqlite3.connect(self.db)
        nodes = [  # prompt = input + cache write + cache read; only the second exceeds 100K
            msg("assistant", "h1", "h1", "claude-haiku-5-5", inp=10, out=100, cw=1_000, cr=50_000),
            msg("assistant", "h2", "h2", "claude-haiku-5-5", inp=20, out=200, cw=2_000, cr=150_000),
        ]
        c.executemany("INSERT INTO message_nodes (session_id,node_id,chat_message,created_at) VALUES ('s3',?,?,?)",
                      [(i, n, 300 + i) for i, n in enumerate(nodes)])
        c.commit()
        c.close()
        m = server.with_price(server.aggregate_session(self.conn, "s3")[0][0])
        short = 10 * r[0] + 100 * r[1] + 1_000 * r[2] + 50_000 * r[3]
        long = 20 * lr[0] + 200 * lr[1] + 2_000 * lr[2] + 150_000 * lr[3]
        self.assertAlmostEqual(m["price"], (short + long) / 1e6)
        self.assertEqual(m["price_model"], "Claude Haiku 5.5")

    def test_long_tier_ignored_for_models_without_it(self):
        parts = {"input": 10, "output": 10, "cache_write": 0, "cache_read": 200_000}
        _, flat = pricing.cost("claude-sonnet-4-6", parts)
        _, tiered = pricing.cost("claude-sonnet-4-6", parts, parts)
        self.assertAlmostEqual(flat, tiered)

    def test_resolve_prefers_published_uid(self):
        self.assertEqual(pricing.resolve("claude-5-fable-low"), "Claude Fable 5 Low")
        self.assertEqual(pricing.resolve("CLAUDE-OPUS-5-5-MEDIUM-FAST"), "Claude Opus 5.5 Medium Fast")

    def test_resolve_swe_2_1_priority_slugs(self):
        # SWE-2.1 priority uids are in the client catalog but unpublished on the
        # docs page (no cache-write rate), so they're covered by a manual entry.
        for slug in ("swe-2-1-priority", "swe-2-1-low-priority", "swe-2-1-medium-priority",
                     "swe-2-1-high-priority", "swe-2-1-xhigh-priority", "swe-2-1-max-priority"):
            self.assertEqual(pricing.resolve(slug), "SWE-2.1 Priority", slug)
        self.assertEqual(pricing.price_info("swe-2-1-medium-priority"),
                         ("SWE-2.1 Priority", (0.5, 2.5, 0.0, 0.05)))

    def test_resolve_ignores_mmdd_build_stamp(self):
        # Labels carry the build stamp now (DeepSeek V4.1 Flash 1017 High); a
        # stamped or unstamped slug lands on the stamped family label.
        stamped = pricing.resolve("deepseek-v4-1-flash-1017-high")
        self.assertEqual(stamped, "DeepSeek V4.1 Flash 1017 High")
        self.assertEqual(pricing.resolve("deepseek-v4-1-flash-high"), stamped)
        self.assertEqual(pricing.resolve("deepseek-v4-1-flash-1232-high"), None)  # not a date: stays unpriced

    def test_session_price_from_token_parts(self):
        res = {m["model"]: server.with_price(m) for m in server.aggregate_session(self.conn, "s2")[0]}
        m = res["claude-sonnet-4-6"]
        ir, orr, cwr, crr = pricing.RATES["Claude Sonnet 4.6"]
        expected = (4 * ir + 100 * cwr + 10 * orr + 1000 * crr + 2 * ir + 0 * cwr + 3 * orr + 7 * crr) / 1e6
        self.assertAlmostEqual(m["price"], expected)
        self.assertEqual(m["price_model"], "Claude Sonnet 4.6")

    def test_unpriced_model_has_null_price(self):
        res = {m["model"]: server.with_price(m) for m in server.aggregate_session(self.conn, "s1")[0]}
        self.assertIsNone(res["model-a"]["price"])
        self.assertIsNone(res["model-a"]["price_model"])


PAGE = r"""<script>self.__next_f.push([1,"...modelCostData=[{\"tier\":`TEAMS_TIER_DEVIN_ENTERPRISE`,\"model_uid\":`m-a`,\"label\":`Model A`,\"model_provider\":`P`,\"input_cost_per_million_usd\":2.5,\"output_cost_per_million_usd\":10,\"cache_write_cost_per_million_usd\":0,\"cache_read_cost_per_million_usd\":.25,\"credit_multiplier\":1,\"is_recommended\":false},{\"tier\":`TEAMS_TIER_PRO`,\"model_uid\":`m-a`,\"label\":`Model A`,\"input_cost_per_million_usd\":9,\"output_cost_per_million_usd\":9,\"cache_write_cost_per_million_usd\":9,\"cache_read_cost_per_million_usd\":9},{\"tier\":`TEAMS_TIER_DEVIN_ENTERPRISE`,\"model_uid\":`m-b`,\"label\":`Model B`,\"input_cost_per_million_usd\":1,\"output_cost_per_million_usd\":2,\"cache_write_cost_per_million_usd\":3,\"cache_read_cost_per_million_usd\":4}]"])</script>
<script>modelCostData=[{\"tier\":`TEAMS_TIER_DEVIN_ENTERPRISE`,\"model_uid\":`m-a`,\"label\":`Model A`,\"input_cost_per_million_usd\":2.5,\"output_cost_per_million_usd\":10,\"cache_write_cost_per_million_usd\":0,\"cache_read_cost_per_million_usd\":.25}]</script>"""


def cat_cfg(uid, label=None, inp=1.0, cached=0.1, out=5.0,
            ptype="MODEL_PRICING_TYPE_STATIC_CREDIT", denom="1M tokens", drop=(), extra=()):
    """A sanitized GetCliModelConfigs config: COST dimensions in USD per 1M tokens."""
    dims = [{"label": lab, "value": v, "denominator": denom, "kind": "MODEL_DIMENSION_KIND_COST"}
            for lab, v in (("Input", inp), ("Cached input", cached), ("Output", out))]
    return {"label": label if label is not None else uid, "modelUid": uid, "pricingType": ptype,
            "modelDimensions": [d for d in dims if d["label"] not in drop] + list(extra)}


class UpdatePricesTest(unittest.TestCase):
    def test_parse_and_select_docs_with_enterprise_fallback(self):
        import update_prices
        entries = update_prices.parse(PAGE)
        self.assertEqual(len(entries), 3)  # duplicate page copy de-duplicated
        tier, docs = update_prices.select_docs(entries)
        self.assertEqual(tier, "TEAMS_TIER_PRO")
        self.assertEqual(set(docs), {"m-a", "m-b"})
        # Self-serve wins for the shared uid; the Enterprise-only uid falls back.
        self.assertEqual((docs["m-a"]["tier"], docs["m-a"]["cache_write"]), ("Self-serve", 9.0))
        self.assertEqual((docs["m-b"]["tier"], docs["m-b"]["cache_read"]), ("Devin Enterprise", 4.0))

    def test_diff_reports_changes(self):
        import update_prices
        m = lambda label, i: {"label": label, "input": i, "output": 1, "cache_write": 0, "cache_read": 0}
        lines = update_prices.diff({"models": [m("A", 1), m("B", 1)]}, {"models": [m("A", 2), m("C", 1)]})
        self.assertEqual([l[0] for l in lines], ["+", "-", "~"])

    def test_diff_reports_tier_and_provenance_changes(self):
        import update_prices
        base = {"uid": "m-1", "label": "M", "input": 1, "output": 1, "cache_write": 0, "cache_read": 0}
        old = {**base, "tier": "Self-serve"}
        rs = {c: {"kind": "catalog", "date": "2026-01-01"} for c in ("input", "output", "cache_read")}
        new = {**base, "tier": "Live",
               "rate_sources": rs | {"cache_write": {"kind": "docs", "tier": "Self-serve", "date": "2026-01-01"}}}
        lines = update_prices.diff({"models": [old]}, {"models": [new]})
        self.assertEqual(len(lines), 1)
        self.assertIn("tier Self-serve -> Live", lines[0])
        self.assertIn("sources Self-serve -> catalog+docs", lines[0])

    def test_merge_keeps_unpublished_models_as_legacy(self):
        import update_prices
        m = lambda label, uid=None, tier="Devin Enterprise": {"label": label, "uid": uid or label.lower(),
            "input": 1, "output": 1, "cache_write": 0, "cache_read": 0, "tier": tier}
        old = {"fetched": "2026-01-01", "models": [m("A"), m("B"), m("C", uid="shared-uid")]}
        docs = {"a": m("A", tier="Self-serve"), "shared-uid": m("Z", uid="shared-uid", tier="Self-serve")}
        models, stats = update_prices.merge({}, docs, old, None, "2026-02-01")
        kept = {x["label"]: x for x in models}
        self.assertEqual(set(kept), {"A", "B", "Z"})
        self.assertEqual(kept["B"]["tier"], "Legacy")
        self.assertEqual(kept["B"]["rate_sources"]["cache_write"],
                         {"kind": "docs", "tier": "Devin Enterprise", "date": "2026-01-01"})
        self.assertEqual(kept["A"]["tier"], "Self-serve")  # docs-published, not Legacy
        self.assertEqual(stats["legacy"], 1)

    def test_pricing_survives_malformed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path, manual_path = Path(tmp) / "d.json", Path(tmp) / "m.json"
            orig = pricing.DATA_PATH, pricing.MANUAL_PATH
            write = lambda p, text, mtime: (p.write_text(text), os.utime(p, (mtime, mtime)))
            try:
                pricing.DATA_PATH, pricing.MANUAL_PATH = data_path, manual_path
                write(data_path, json.dumps({"models": [
                    {"uid": "x-9", "label": "X 9", "input": "3", "output": 0,
                     "cache_write": 0, "cache_read": 0}, 42, {"label": "No Rates"}]}), 1000)
                self.assertEqual(pricing.price_info("x-9"), ("X 9", (3.0, 0.0, 0.0, 0.0)))
                self.assertIsNone(pricing.resolve("claude-haiku-5-5-high"))  # manual file absent
                write(manual_path, "{ not json ]", 1500)
                self.assertIsNone(pricing.resolve("claude-haiku-5-5-high"))
                write(data_path, "[1, 2, 3]", 2000)  # valid JSON, not an object
                write(manual_path, json.dumps({"models": [{"label": "Claude Haiku 5.5",
                    "uids": ["claude-haiku-5-5-high"], "input": 0.1, "output": 0.5,
                    "cache_write": 0.125, "cache_read": 0.01}]}), 2500)
                self.assertIsNone(pricing.resolve("x-9"))
                self.assertEqual(pricing.resolve("claude-haiku-5-5-high"), "Claude Haiku 5.5")
            finally:
                pricing.DATA_PATH, pricing.MANUAL_PATH = orig
                pricing._load()

    def test_pricing_reloads_when_file_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.json"
            write = lambda rate, mtime: (path.write_text(json.dumps({"models": [
                {"uid": "x-1", "label": "X 1", "input": rate, "output": 0, "cache_write": 0, "cache_read": 0}]})),
                os.utime(path, (mtime, mtime)))
            orig = pricing.DATA_PATH
            try:
                pricing.DATA_PATH = path
                write(1.0, 1000)
                self.assertEqual(pricing.price_info("x-1"), ("X 1", (1.0, 0, 0, 0)))
                write(2.0, 2000)
                self.assertEqual(pricing.price_info("x-1"), ("X 1", (2.0, 0, 0, 0)))
            finally:
                pricing.DATA_PATH = orig
                pricing._load()


class UpdatePricesCatalogTest(unittest.TestCase):
    """Validated USD catalog entries from a (sanitized) GetCliModelConfigs response."""

    def test_validates_and_ignores_unrelated_dimensions(self):
        import update_prices
        models, rejected = update_prices.catalog_models({"clientModelConfigs": [
            cat_cfg("m-a", "Model A", inp=8, cached=0.2, out=40, extra=[
                {"label": "Context", "value": 400, "denominator": "K tokens",
                 "kind": "MODEL_DIMENSION_KIND_TEXT"},
                {"label": "Input", "value": 99, "denominator": "1M tokens",
                 "kind": "MODEL_DIMENSION_KIND_COST_FUZZY"}]),  # wrong kind: ignored, not a duplicate
            cat_cfg("m-z", "Zero", inp=0, cached=0, out=0),
        ]})
        self.assertEqual(rejected, {})
        self.assertEqual(models["m-a"], {"uid": "m-a", "label": "Model A",
                                         "input": 8.0, "output": 40.0, "cache_read": 0.2})
        self.assertEqual(models["m-z"], {"uid": "m-z", "label": "Zero",
                                         "input": 0.0, "output": 0.0, "cache_read": 0.0})

    def test_rejection_reasons(self):
        import update_prices
        cases = [
            ("empty uid", [{"label": "No UID", "modelUid": "", "pricingType":
                            "MODEL_PRICING_TYPE_STATIC_CREDIT"}], "uid or label"),
            ("empty label", [cat_cfg("m-1", label=" ")], "uid or label"),
            ("credit pricing", [cat_cfg("m-2", ptype="MODEL_PRICING_TYPE_CREDITS")], "pricingType"),
            ("bad denominator", [cat_cfg("m-3", denom="1K tokens")], "denominator"),
            ("missing cached input", [cat_cfg("m-4", drop=("Cached input",))], "cache_read"),
            ("bool value", [cat_cfg("m-5", inp=True)], "Input value"),
            ("negative value", [cat_cfg("m-6", inp=-1)], "Input value"),
            ("string value", [cat_cfg("m-7", inp="3")], "Input value"),
            ("nan value", [cat_cfg("m-8", inp=float("nan"))], "Input value"),
            ("inf value", [cat_cfg("m-9", inp=float("inf"))], "Input value"),
            ("duplicate dim", [cat_cfg("m-10", extra=[{"label": "Input", "value": 9,
                "denominator": "1M tokens", "kind": "MODEL_DIMENSION_KIND_COST"}])], "duplicate Input"),
            ("non-dict config", [42], "not an object"),
        ]
        for name, cfgs, want in cases:
            with self.subTest(name):
                models, rejected = update_prices.catalog_models({"clientModelConfigs": cfgs})
                self.assertEqual(models, {}, rejected)
                self.assertTrue(any(want in r for r in rejected), (name, rejected))

    def test_conflicting_duplicate_uids_rejected_identical_deduped(self):
        import update_prices
        models, rejected = update_prices.catalog_models({"clientModelConfigs": [
            cat_cfg("m-1", inp=1), cat_cfg("m-1", inp=9)]})
        self.assertEqual(models, {})
        self.assertTrue(any("conflicting duplicate uid" in r for r in rejected))
        models, rejected = update_prices.catalog_models({"clientModelConfigs": [
            cat_cfg("m-1"), cat_cfg("m-1"), cat_cfg("m-2")]})
        self.assertEqual(sorted(models), ["m-1", "m-2"])

    def test_malformed_response_raises(self):
        import update_prices
        with self.assertRaises(ValueError):
            update_prices.catalog_models([1, 2])
        with self.assertRaises(ValueError):
            update_prices.catalog_models({"clientModelConfigs": "nope"})
        models, _ = update_prices.catalog_models({"clientModelConfigs": []})
        self.assertEqual(models, {})

    def test_priceless_config_is_not_reported_as_malformed(self):
        import update_prices
        bare = {"label": "SWE-2 High", "modelUid": "swe-2-high",
                "pricingType": "MODEL_PRICING_TYPE_STATIC_CREDIT"}
        _, rejected = update_prices.catalog_models({"clientModelConfigs": [bare]})
        self.assertEqual(rejected, {"no price dimensions": 1})

    def test_ide_version_from_installed_product(self):
        import update_prices
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"DEVIN_IDE_VERSION": ""}):
            prod = Path(tmp) / "product.json"
            prod.write_text(json.dumps({"codeiumVersion": "1.50.0", "version": "9.9.9"}))
            self.assertEqual(update_prices.ide_version(prod), "1.50.0")
            prod.write_text(json.dumps({"codeiumVersion": "dev"}))
            self.assertEqual(update_prices.ide_version(prod), update_prices.CATALOG_IDE_FALLBACK)
            self.assertEqual(update_prices.ide_version(Path(tmp) / "missing.json"),
                             update_prices.CATALOG_IDE_FALLBACK)
            os.environ["DEVIN_IDE_VERSION"] = "2.0.0"
            self.assertEqual(update_prices.ide_version(prod), "2.0.0")


class UpdatePricesMergeTest(unittest.TestCase):
    def setUp(self):
        import update_prices
        self.up = update_prices
        self.docs = update_prices.select_docs(update_prices.parse(PAGE))[1]

    def cm(self, uid, label=None, **rates):
        d = {"uid": uid, "label": label or uid, "input": 1, "output": 2, "cache_read": 0.1}
        d.update(rates)
        return {uid: d}

    def test_catalog_uses_selfserve_cache_write_over_enterprise(self):
        models, _ = self.up.merge(self.cm("m-a", "Model A"), self.docs, None, None, "2026-02-01")
        a = next(m for m in models if m["uid"] == "m-a")
        self.assertEqual(a["cache_write"], 9.0)  # Self-serve, not the Enterprise duplicate's 0
        self.assertEqual(a["tier"], "Live")
        self.assertEqual(a["rate_sources"]["cache_write"],
                         {"kind": "docs", "tier": "Self-serve", "date": "2026-02-01"})
        self.assertEqual(a["rate_sources"]["input"]["kind"], "catalog")
        # m-b is not in the catalog: docs covers it at the Enterprise fallback tier.
        b = next(m for m in models if m["uid"] == "m-b")
        self.assertEqual((b["tier"], b["cache_write"]), ("Devin Enterprise", 3.0))
        self.assertEqual(b["rate_sources"]["input"]["kind"], "docs")

    def test_catalog_uses_enterprise_cache_write_when_no_selfserve(self):
        models, stats = self.up.merge(self.cm("m-b", "Model B"), {}, None, None, "2026-02-01")
        # No docs and no fallback: priced anyway, cache_write estimated at the input rate.
        self.assertEqual((models[0]["cache_write"], models[0]["tier"]), (1.0, "Live·est"))
        self.assertEqual(models[0]["rate_sources"]["cache_write"],
                         {"kind": "est", "date": "2026-02-01"})
        self.assertEqual(stats["est_cw"], ["m-b"])
        models, _ = self.up.merge(self.cm("m-b", "Model B"), self.docs, None, None, "2026-02-01")
        b = next(m for m in models if m["uid"] == "m-b")
        self.assertEqual(b["rate_sources"]["cache_write"]["tier"], "Devin Enterprise")
        self.assertEqual(b["cache_write"], 3.0)

    def test_cache_write_falls_back_to_trusted_snapshot(self):
        old = {"fetched": "2026-01-01", "models": [
            {"uid": "m-x", "label": "X", "input": 1, "output": 2, "cache_write": 3,
             "cache_read": 0.5, "tier": "Self-serve"}]}
        models, _ = self.up.merge(self.cm("m-x", "X"), {}, old, None, "2026-02-01")
        m = models[0]
        self.assertEqual((m["cache_write"], m["tier"]), (3.0, "Live·cached"))
        self.assertEqual(m["rate_sources"]["cache_write"],
                         {"kind": "docs", "tier": "Self-serve", "date": "2026-01-01"})

    def test_zero_docs_cache_write_wins_over_fallback(self):
        old = {"fetched": "2026-01-01", "models": [
            {"uid": "m-x", "label": "X", "input": 1, "output": 2, "cache_write": 3,
             "cache_read": 0.5, "tier": "Self-serve"}]}
        docs = {"m-x": {"uid": "m-x", "label": "X", "tier": "Self-serve",
                        "input": 1, "output": 2, "cache_write": 0, "cache_read": 0.5}}
        models, _ = self.up.merge(self.cm("m-x", "X"), docs, old, None, "2026-02-01")
        self.assertEqual((models[0]["cache_write"], models[0]["tier"]), (0.0, "Live"))

    def test_missing_cache_write_estimates_input_rate(self):
        models, stats = self.up.merge(self.cm("m-x", "X"), {}, None, None, "2026-02-01")
        self.assertEqual((models[0]["cache_write"], models[0]["tier"]), (1.0, "Live·est"))
        self.assertEqual(models[0]["rate_sources"]["cache_write"],
                         {"kind": "est", "date": "2026-02-01"})
        self.assertEqual(stats["est_cw"], ["m-x"])
        # A previous cache_write rate is not enough: its provenance must be trusted.
        old = {"fetched": "2026-01-01", "models": [
            {"uid": "m-x", "label": "X", "input": 1, "output": 2, "cache_write": 3,
             "cache_read": 0.5, "tier": "Live·est"}]}
        models, stats = self.up.merge(self.cm("m-x", "X"), {}, old, None, "2026-02-01")
        self.assertEqual((models[0]["cache_write"], models[0]["tier"]), (1.0, "Live·est"))
        self.assertEqual(stats["est_cw"], ["m-x"])

    def test_second_update_preserves_reused_provenance(self):
        docs = {"m-x": {"uid": "m-x", "label": "X", "tier": "Self-serve",
                        "input": 1, "output": 2, "cache_write": 3, "cache_read": 0.5}}
        first, _ = self.up.merge(self.cm("m-x", "X"), docs, None, None, "2026-01-01")
        self.assertEqual(first[0]["tier"], "Live")
        snapshot = {"fetched": "2026-01-01", "models": first}
        second, _ = self.up.merge(self.cm("m-x", "X"), {}, snapshot, None, "2026-02-01")
        m = second[0]
        self.assertEqual(m["tier"], "Live·cached")
        # The reused rate keeps its original docs provenance and date.
        self.assertEqual(m["rate_sources"]["cache_write"],
                         {"kind": "docs", "tier": "Self-serve", "date": "2026-01-01"})
        self.assertEqual(m["rate_sources"]["input"]["date"], "2026-02-01")  # re-observed

    def test_estimates_never_become_trusted(self):
        est = {"kind": "est", "date": "2026-01-01"}
        old = {"fetched": "2026-01-01", "models": [
            {"uid": "m-e", "label": "E", "input": 1, "output": 2, "cache_write": 3,
             "cache_read": 0.4, "tier": "Live·est"},
            {"uid": "m-f", "label": "F", "input": 1, "output": 2, "cache_write": 3,
             "cache_read": 0.4, "tier": "Live",
             "rate_sources": {**{c: {"kind": "catalog", "date": "2026-01-01"}
                                 for c in ("input", "output", "cache_read")},
                              "cache_write": est}}]}
        # No catalog: neither is retained as Legacy.
        models, stats = self.up.merge({}, {}, old, None, "2026-02-01")
        self.assertEqual(models, [])
        self.assertEqual(stats["dropped"], 2)
        # In the catalog: the estimated cache_write can't be reused, so both
        # are re-estimated at the input rate.
        models, stats = self.up.merge({**self.cm("m-e", "E"), **self.cm("m-f", "F")},
                                      {}, old, None, "2026-02-01")
        self.assertEqual(len(models), 2)
        self.assertTrue(all(m["cache_write"] == m["input"] and m["tier"] == "Live·est"
                            and m["rate_sources"]["cache_write"]["kind"] == "est"
                            for m in models))
        self.assertEqual(sorted(stats["est_cw"]), ["m-e", "m-f"])

    def test_trusted_legacy_survives_new_format_provenance_preserved(self):
        old = {"fetched": "2026-01-01", "models": [
            {"uid": "m-nf", "label": "NF", "input": 1, "output": 2, "cache_write": 3,
             "cache_read": 0.4, "tier": "Live",
             "rate_sources": {"input": {"kind": "catalog", "date": "2025-12-01"},
                              "output": {"kind": "catalog", "date": "2025-12-01"},
                              "cache_read": {"kind": "catalog", "date": "2025-12-01"},
                              "cache_write": {"kind": "docs", "tier": "Self-serve",
                                              "date": "2025-11-01"}}}]}
        models, stats = self.up.merge({}, {}, old, None, "2026-02-01")
        self.assertEqual(len(models), 1)
        m = models[0]
        self.assertEqual(m["tier"], "Legacy")
        self.assertEqual(m["rate_sources"]["cache_write"],
                         {"kind": "docs", "tier": "Self-serve", "date": "2025-11-01"})

    def test_manual_collision_defers_by_label_and_any_uid(self):
        manual = {"models": [{"label": "Cat Manual", "uids": ["m-man", "m-man-alias"],
                              "input": 1, "output": 2, "cache_write": 3, "cache_read": 0.4}]}
        catalog = {**self.cm("m-man-alias", "Alias Pub"), **self.cm("m-x", "X")}
        docs = {"m-man": {"uid": "m-man", "label": "Man Pub", "tier": "Self-serve",
                          "input": 1, "output": 2, "cache_write": 0, "cache_read": 0.1},
                "m-other": {"uid": "m-other", "label": "Cat Manual", "tier": "Self-serve",
                            "input": 1, "output": 2, "cache_write": 0, "cache_read": 0.1},
                "m-x": {"uid": "m-x", "label": "X", "tier": "Self-serve",
                        "input": 1, "output": 2, "cache_write": 0, "cache_read": 0.1}}
        models, stats = self.up.merge(catalog, docs, None, manual, "2026-02-01")
        self.assertEqual({m["label"] for m in models}, {"X"})
        self.assertEqual(sorted(stats["protected"]), ["m-man", "m-man-alias", "m-other"])

    def test_manual_shadowed_entry_stays_shadowed(self):
        old = {"fetched": "2026-01-01", "models": [
            {"uid": "m-man", "label": "Pub", "input": 1, "output": 2, "cache_write": 3,
             "cache_read": 0.4, "tier": "Self-serve"}]}
        manual = {"models": [{"label": "Cat Manual", "uids": ["m-man"],
                              "input": 9, "output": 9, "cache_write": 9, "cache_read": 9}]}
        # m-man already shadowed the manual entry: catalog may keep pricing it.
        models, stats = self.up.merge(self.cm("m-man", "Pub"), {}, old, manual, "2026-02-01")
        self.assertEqual(stats["protected"], [])
        self.assertEqual(models[0]["label"], "Pub")

    def test_manual_protection_preserves_aliases_and_long_tier(self):
        manual = {"models": [{"label": "Claude Haiku 5.5", "uids": ["claude-haiku-5-5"],
                              "input": 0.1, "output": 0.5, "cache_write": 0.125, "cache_read": 0.01,
                              "long_prompt": {"input": 0.5, "output": 2.5,
                                              "cache_write": 0.625, "cache_read": 0.05}}]}
        catalog = {**self.cm("claude-haiku-5-5", "Haiku Pub")}
        models, stats = self.up.merge(catalog, {}, None, manual, "2026-02-01")
        self.assertEqual(models, [])
        self.assertEqual(stats["protected"], ["claude-haiku-5-5"])
        with tempfile.TemporaryDirectory() as tmp:
            data_path, manual_path = Path(tmp) / "d.json", Path(tmp) / "m.json"
            data_path.write_text(json.dumps({"fetched": "2026-02-01", "models": models}))
            manual_path.write_text(json.dumps(manual))
            orig = pricing.DATA_PATH, pricing.MANUAL_PATH
            try:
                pricing.DATA_PATH, pricing.MANUAL_PATH = data_path, manual_path
                pricing._load()
                self.assertEqual(pricing.resolve("claude-haiku-5-5"), "Claude Haiku 5.5")
                parts = {"input": 100, "output": 1, "cache_write": 60_000, "cache_read": 50_000}
                _, flat = pricing.cost("claude-haiku-5-5", parts)
                _, tiered = pricing.cost("claude-haiku-5-5", parts, parts)
                self.assertGreater(tiered, flat)  # long-prompt tier still applies
            finally:
                pricing.DATA_PATH, pricing.MANUAL_PATH = orig
                pricing._load()

    def test_promote_manual_overrides_and_keeps_uncovered_aliases(self):
        manual = {"models": [{"label": "Cat Manual", "uids": ["m-man", "m-man-alias", "m-man-extra"],
                              "source": "user-provided", "noted": "2026-01-15",
                              "input": 1, "output": 2, "cache_write": 3, "cache_read": 0.4,
                              "long_prompt": {"input": 5, "output": 10,
                                              "cache_write": 6, "cache_read": 0.5}},
                             {"label": "Unrelated", "uids": ["m-unrelated"], "input": 9,
                              "output": 9, "cache_write": 9, "cache_read": 9}]}
        catalog = {**self.cm("m-man", "Cat Manual Pub"), **self.cm("m-man-alias", "Alias Pub"),
                   **self.cm("m-x", "X")}
        docs = {"m-x": {"uid": "m-x", "label": "X", "tier": "Self-serve",
                        "input": 1, "output": 2, "cache_write": 0, "cache_read": 0.1}}
        models, stats = self.up.merge(catalog, docs, None, manual, "2026-02-01", promote=True)
        by_uid = {m.get("uid") or tuple(m.get("uids", ())): m for m in models}
        # Catalog-published variants: catalog rates, manual cache_write fallback.
        pub = next(m for m in models if m.get("uid") == "m-man")
        self.assertEqual((pub["input"], pub["cache_write"], pub["tier"]), (1.0, 3.0, "Live·cached"))
        self.assertEqual(pub["rate_sources"]["cache_write"],
                         {"kind": "manual", "date": "2026-01-15"})
        self.assertEqual(pub["long_prompt"]["input"], 5)  # carried over
        self.assertEqual(sorted(stats["promoted"]), ["m-man", "m-man-alias"])
        # The uncovered alias stays priced via a Manual-tier generated entry.
        kept = next(m for m in models if m.get("uids") == ["m-man-extra"])
        self.assertEqual((kept["tier"], kept["cache_write"], kept["label"]),
                         ("Manual", 3.0, "Cat Manual"))
        self.assertEqual(kept["rate_sources"]["input"]["kind"], "manual")
        self.assertEqual(kept["long_prompt"]["input"], 5)
        self.assertEqual(stats["manual_kept"], 1)
        # A manual entry the catalog doesn't touch stays file-driven, not snapshotted.
        self.assertIsNone(next((m for m in models if m.get("label") == "Unrelated"), None))
        # Next normal run: the manual entry is now shadowed, nothing deferred or duplicated.
        snapshot = {"fetched": "2026-02-01", "models": models}
        models2, stats2 = self.up.merge(catalog, docs, snapshot, manual, "2026-03-01")
        self.assertEqual(stats2["protected"], [])
        self.assertEqual(stats2["manual_kept"], 0)
        self.assertEqual(sorted(m.get("uid") or m.get("uids")[0] for m in models2),
                         sorted(m.get("uid") or m.get("uids")[0] for m in models))
        for uid in ("m-man", "m-man-alias"):
            self.assertEqual(next(m for m in models2 if m.get("uid") == uid).get("long_prompt"),
                             by_uid[uid]["long_prompt"])
        # Switching to docs-only coverage must preserve the promoted tiers too.
        docs2 = {m["uid"]: {**m, "tier": "Self-serve"} for m in models2 if m.get("uid")}
        models3, _ = self.up.merge({}, docs2, {"fetched": "2026-03-01", "models": models2},
                                   manual, "2026-04-01")
        for uid in ("m-man", "m-man-alias"):
            self.assertEqual(next(m for m in models3 if m.get("uid") == uid).get("long_prompt"),
                             by_uid[uid]["long_prompt"])
        # The uncovered alias survives (all-manual provenance keeps tier Manual)
        # with its uids and long_prompt intact.
        kept2 = next(m for m in models2 if m.get("uids") == ["m-man-extra"])
        self.assertEqual((kept2["tier"], kept2["cache_write"]), ("Manual", 3.0))
        self.assertEqual(kept2["long_prompt"]["input"], 5)
        self.assertEqual(kept2["rate_sources"]["cache_write"],
                         {"kind": "manual", "date": "2026-01-15"})
        self.assertEqual((stats2["legacy"], stats2["manual_retained"]), (0, 1))

    def test_promote_without_collision_behaves_normally(self):
        models, stats = self.up.merge(self.cm("m-a", "Model A"), self.docs, None, None,
                                      "2026-02-01", promote=True)
        a = next(m for m in models if m["uid"] == "m-a")
        self.assertEqual((a["cache_write"], a["tier"]), (9.0, "Live"))
        self.assertEqual(stats["promoted"], [])

    def test_validate_rejects_ambiguity(self):
        m = lambda uid, label, i: {"uid": uid, "label": label, "input": i,
                                   "output": 1, "cache_write": 0, "cache_read": 0}
        self.up.validate([m("a", "M", 1), m("b", "M", 1)])  # same rates: aliases are fine
        with self.assertRaises(ValueError):
            self.up.validate([m("a", "M", 1), m("a", "N", 1)])  # duplicate uid
        with self.assertRaises(ValueError):
            self.up.validate([m("a", "M", 1), m("b", "M", 9)])  # label, different rates


class UpdatePricesMainTest(unittest.TestCase):
    def setUp(self):
        import update_prices
        self.up = update_prices
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.out, self.manual = root / "pricing_data.json", root / "pricing_manual.json"
        self._p = mock.patch.multiple(update_prices, OUT=self.out, MANUAL=self.manual)
        self._p.start()
        self.addCleanup(self._p.stop)
        self.addCleanup(self.tmp.cleanup)

    def fixture(self, name, obj):
        p = Path(self.tmp.name) / name
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
        return str(p)

    def offline(self, catalog=None, page=PAGE):
        cat = self.fixture("cat.json", {"clientModelConfigs": catalog if catalog is not None
                                        else [cat_cfg("m-a", "Model A")]})
        html = self.fixture("page.html", page)
        return ["--catalog-file", cat, "--file", html]

    def test_offline_fixture_run(self):
        with mock.patch.object(server, "_credentials",
                               side_effect=AssertionError("credentials must not be read")):
            self.up.main(self.offline())
        new = json.loads(self.out.read_text())
        a = next(m for m in new["models"] if m["uid"] == "m-a")
        self.assertEqual((a["cache_write"], a["tier"]), (9.0, "Live"))
        self.assertIn("GetCliModelConfigs", new["source"])

    def test_malformed_or_empty_catalog_aborts(self):
        self.out.write_text("OLD")
        for cat_obj in ("{ not json", {"clientModelConfigs": []}, {"clientModelConfigs": "x"},
                        {"clientModelConfigs": [cat_cfg("m-1", drop=("Cached input",))]}):
            cat = self.fixture("cat.json", cat_obj)
            with self.assertRaises(SystemExit, msg=str(cat_obj)[:40]):
                self.up.main(["--catalog-file", cat])
            self.assertEqual(self.out.read_text(), "OLD")

    def test_rpc_failure_and_missing_credentials_leave_file_unchanged(self):
        self.out.write_text("OLD")
        with mock.patch.object(server, "_credentials", return_value=("k", "http://x")), \
             mock.patch.object(self.up, "fetch_catalog", side_effect=RuntimeError("boom")):
            with self.assertRaises(SystemExit):
                self.up.main([])
        with mock.patch.object(server, "_credentials", return_value=None):
            with self.assertRaises(SystemExit):
                self.up.main([])
        self.assertEqual(self.out.read_text(), "OLD")

    def test_docs_outage_uses_trusted_historical_cache_write(self):
        old = {"fetched": "2026-01-01", "models": [
            {"uid": "m-x", "label": "X", "input": 1, "output": 2, "cache_write": 3,
             "cache_read": 0.5, "tier": "Self-serve"}]}
        self.out.write_text(json.dumps(old))
        with mock.patch.object(self.up, "fetch_docs", side_effect=RuntimeError("down")):
            self.up.main(self.offline(catalog=[cat_cfg("m-x", "X")]))
        new = json.loads(self.out.read_text())
        m = next(m for m in new["models"] if m["uid"] == "m-x")
        self.assertEqual((m["cache_write"], m["tier"]), (3.0, "Live·cached"))

    def test_unreadable_fixtures_and_files_abort(self):
        cat = self.fixture("cat.json", {"clientModelConfigs": [cat_cfg("m-a")]})
        with self.assertRaises(SystemExit):  # missing docs fixture file
            self.up.main(["--catalog-file", cat, "--file", str(Path(self.tmp.name) / "no.html")])
        self.manual.write_text("{ not json")
        with self.assertRaises(SystemExit):  # manual file can't establish protection
            self.up.main(self.offline())
        self.manual.write_text("{}")
        self.out.write_text("{ not json")
        with self.assertRaises(SystemExit):  # prior snapshot must not be discarded
            self.up.main(self.offline())

    def test_docs_only_modes(self):
        with self.assertRaises(SystemExit):  # contradictory flags
            self.up.main(["--docs-only", "--catalog-file", "x"])
        with self.assertRaises(SystemExit):  # no Self-serve entries in fixture
            self.up.main(["--docs-only", "--file",
                          self.fixture("page.html", PAGE.replace("TEAMS_TIER_PRO", "TEAMS_TIER_X"))])
        self.up.main(["--docs-only", "--file", self.fixture("page.html", PAGE)])
        new = json.loads(self.out.read_text())
        self.assertEqual((new["source"], new["tier"]), (self.up.URL, "Self-serve"))
        a = next(m for m in new["models"] if m["uid"] == "m-a")
        self.assertEqual((a["tier"], a["rate_sources"]["input"]["kind"]), ("Self-serve", "docs"))

    def test_dry_run_writes_nothing(self):
        self.up.main(self.offline() + ["--dry-run"])
        self.assertFalse(self.out.exists())
        self.assertFalse(self.out.with_suffix(".tmp").exists())
        self.out.write_text(json.dumps({"fetched": "2026-01-01", "models": []}))
        self.up.main(self.offline() + ["--dry-run"])
        self.assertEqual(json.loads(self.out.read_text()), {"fetched": "2026-01-01", "models": []})

    def test_write_snapshot_failure_preserves_old_file(self):
        self.out.write_text("OLD")
        with mock.patch.object(Path, "replace", side_effect=OSError("denied")):
            with self.assertRaises(OSError):
                self.up.write_snapshot({"x": 1}, self.out)
        self.assertEqual(self.out.read_text(), "OLD")
        self.assertFalse(self.out.with_suffix(".tmp").exists())


class OpenDashboardTest(unittest.TestCase):
    def test_find_app_shortcut_searches_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            apps = Path(tmp) / "Chrome Apps"
            apps.mkdir()
            lnk = apps / "Session Ledger.lnk"
            lnk.write_text("")
            self.assertEqual(server.find_app_shortcut(roots=[Path(tmp) / "missing", Path(tmp)]), lnk)
            self.assertIsNone(server.find_app_shortcut("Other App", roots=[Path(tmp)]))

    def test_open_dashboard_prefers_installed_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            lnk = Path(tmp) / "Session Ledger.lnk"
            lnk.write_text("")
            with mock.patch.dict(os.environ, {"DASHBOARD_APP": str(lnk)}), \
                 mock.patch.object(server.os, "startfile", create=True) as startfile, \
                 mock.patch.object(server.webbrowser, "open") as browser:
                server.open_dashboard("http://127.0.0.1:8765/")
            startfile.assert_called_once_with(str(lnk))
            browser.assert_not_called()

    def test_open_dashboard_falls_back_to_browser(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_APP": "browser"}), \
             mock.patch.object(server.webbrowser, "open") as browser:
            server.open_dashboard("http://127.0.0.1:8765/")
        browser.assert_called_once_with("http://127.0.0.1:8765/")

    def test_open_dashboard_falls_back_when_launch_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            lnk = Path(tmp) / "Session Ledger.lnk"
            lnk.write_text("")
            with mock.patch.dict(os.environ, {"DASHBOARD_APP": str(lnk)}), \
                 mock.patch.object(server.os, "startfile", side_effect=OSError, create=True), \
                 mock.patch.object(server.webbrowser, "open") as browser:
                server.open_dashboard("http://127.0.0.1:8765/")
            browser.assert_called_once_with("http://127.0.0.1:8765/")


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        self._state = (server.last_ping[0], server.live_clients[0])
        self._orig_sleep = time.sleep
        patcher = mock.patch.object(server.time, "sleep",
                                    lambda n: self._orig_sleep(0.001))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._restore)

    def _restore(self):
        server.last_ping[0], server.live_clients[0] = self._state

    def _watch(self):
        srv = mock.Mock()
        threading.Thread(target=server.watch_browser, args=(srv,), daemon=True).start()
        return srv

    def _until_shutdown(self, srv):
        for _ in range(300):
            if srv.shutdown.called:
                return
            self._orig_sleep(0.01)

    def test_stale_pings_shut_down(self):
        server.last_ping[0] = time.time() - server.PING_TIMEOUT - 1
        srv = self._watch()
        self._until_shutdown(srv)
        srv.shutdown.assert_called_once_with()

    def test_live_presence_blocks_timeout_until_disconnect(self):
        server.last_ping[0] = time.time() - server.PING_TIMEOUT - 1
        server.live_clients[0] = 1
        srv = self._watch()
        self._orig_sleep(0.1)
        srv.shutdown.assert_not_called()
        server.live_clients[0] = 0
        self._until_shutdown(srv)
        srv.shutdown.assert_called_once_with()

    def test_never_arms_without_a_ping(self):
        server.last_ping[0] = 0.0
        srv = self._watch()
        self._orig_sleep(0.05)
        srv.shutdown.assert_not_called()

    def test_close_grace_shortens_timeout_and_ignores_unarmed(self):
        server.last_ping[0] = 0.0
        server.close_grace()
        self.assertEqual(server.last_ping[0], 0.0)
        server.last_ping[0] = time.time()
        server.close_grace()
        self.assertAlmostEqual(server.last_ping[0],
                               time.time() - server.PING_TIMEOUT + server.BYE_GRACE,
                               delta=1.0)


class QuotaTest(unittest.TestCase):
    def setUp(self):
        server._quota.update(at=0.0, data=None)
        self._hist = server._quota_hist
        server._quota_hist = []

    def tearDown(self):
        server._quota_hist = self._hist

    def _http(self, plan_status):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps(
            {"userStatus": {"planStatus": plan_status}}).encode()
        return resp

    def test_fetch_quota_maps_plan_status(self):
        ps = {"planInfo": {"planName": "Pro"},
              "dailyQuotaRemainingPercent": 92, "weeklyQuotaRemainingPercent": "78",
              "dailyQuotaResetAtUnix": "1793520000", "weeklyQuotaResetAtUnix": "1794100000"}
        with mock.patch("urllib.request.urlopen", return_value=self._http(ps)) as uo:
            q = server.fetch_quota(("KEY", "https://server.example"))
        self.assertEqual((q["daily"], q["weekly"]), (92, 78))
        self.assertEqual((q["daily_reset"], q["weekly_reset"]), (1793520000, 1794100000))
        self.assertEqual(q["plan"], "Pro")
        req = uo.call_args[0][0]
        self.assertIn("GetUserStatus", req.full_url)
        self.assertEqual(json.loads(req.data)["metadata"]["api_key"], "KEY")

    def test_fetch_quota_omits_absent_fields(self):
        with mock.patch("urllib.request.urlopen", return_value=self._http({})):
            q = server.fetch_quota(("K", "https://server.example"))
        self.assertNotIn("daily", q)
        self.assertIsNone(q["plan"])

    def test_quota_caches_within_ttl(self):
        with mock.patch.object(server, "_credentials", return_value=("K", "https://x")), \
             mock.patch.object(server, "fetch_quota", return_value={"daily": 5}) as fq, \
             mock.patch.object(server, "record_quota"):
            self.assertEqual(server.quota()["daily"], 5)
            self.assertEqual(server.quota()["daily"], 5)
            self.assertEqual(fq.call_count, 1)

    def test_quota_reports_missing_credentials(self):
        q = server.quota(path=Path("does/not/exist.toml"))
        self.assertIn("error", q)

    def test_record_quota_appends_changes_and_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "h.json"
            server.record_quota({"daily": 92, "weekly": 78, "fetched": 1000,
                                 "daily_reset": 2000, "weekly_reset": 9000}, path=path)
            server.record_quota({"daily": 92, "weekly": 78, "fetched": 1100,
                                 "daily_reset": 2000, "weekly_reset": 9000}, path=path)  # unchanged: skipped
            server.record_quota({"daily": 90, "weekly": 78, "fetched": 1200,
                                 "daily_reset": 2000, "weekly_reset": 9000}, path=path)
            server.record_quota({"error": "x"}, path=path)  # errors not recorded
            self.assertEqual(server._quota_hist, [(1000, 92, 78, 2000, 9000), (1200, 90, 78, 2000, 9000)])
            self.assertEqual(json.loads(path.read_text())["samples"],
                             [[1000, 92, 78, 2000, 9000], [1200, 90, 78, 2000, 9000]])

    def test_record_quota_rerecords_same_percent_after_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "h.json"
            server.record_quota({"daily": 92, "fetched": 1000, "daily_reset": 2000}, path=path)
            server.record_quota({"daily": 92, "fetched": 3000, "daily_reset": 4000}, path=path)
            self.assertEqual(len(server._quota_hist), 2)  # new cycle: validity extended

    def test_history_load_preserves_missing_values_and_legacy_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "h.json"
            path.write_text(json.dumps({"samples": [[100, 90, None, 200, None],  # weekly missing
                                                    [50, 92, 78],              # legacy 3-tuple
                                                    [100, 90, 80, 200, 400]]}))  # timestamp tie with Nones
            self.assertEqual(server.load_quota_history(path),
                             [(50, 92, 78, None, None), (100, 90, None, 200, None), (100, 90, 80, 200, 400)])

    def test_sample_at_returns_latest_at_or_before(self):
        samples = [(100, 90, 80, None, None), (300, 85, 75, None, None)]
        self.assertEqual(server._sample_at(samples, 250), (100, 90, 80))
        self.assertEqual(server._sample_at(samples, 300), (300, 85, 75))
        self.assertIsNone(server._sample_at(samples, 50))

    def test_sample_at_handles_missing_values_and_exact_match(self):
        samples = [(100, 90, None, None, None)]
        self.assertEqual(server._sample_at(samples, 100), (100, 90, None))

    def test_sample_at_expires_values_past_their_reset(self):
        samples = [(100, 90, 80, 200, 400)]
        self.assertEqual(server._sample_at(samples, 250), (100, None, 80))  # daily reset passed
        self.assertEqual(server._sample_at(samples, 500), (100, None, None))  # both reset
        self.assertEqual(server._sample_at(samples, 150), (100, 90, 80))

    def test_flatten_stamps_quota_at_last_activity(self):
        server._quota_hist = [(100, 90, 80, 500, 500)]
        sessions = {"cli:s": {"id": "s", "src": "cli", "title": "", "workspace": "", "created": 50,
                              "last_activity": 200, "hidden": False, "models": [], "daily": []}}
        row = server.flatten(sessions)[0]
        self.assertEqual((row["quota_day"], row["quota_week"], row["quota_t"]), (90, 80, 100))
        sessions["cli:s"]["last_activity"] = 10  # before the first sample
        row = server.flatten(sessions)[0]
        self.assertIsNone(row["quota_day"])
        self.assertIsNone(row["quota_t"])
        sessions["cli:s"]["last_activity"] = 600  # after the sample's resets
        row = server.flatten(sessions)[0]
        self.assertIsNone(row["quota_day"])
        self.assertEqual(row["quota_t"], 100)  # sample exists but expired


class RunwayTest(unittest.TestCase):
    NOW = 1_800_000_000

    def r(self, samples=None, quota_data=None):
        return server.quota_runway(samples=samples or [], quota_data=quota_data or {}, now=self.NOW)

    def test_unknown_without_samples(self):
        r = self.r([])
        for name in ("daily", "weekly"):
            c = r[name]
            self.assertEqual(c["status"], "unknown")
            self.assertEqual(c["confidence"], "none")
            self.assertIsNone(c["remaining"])
            self.assertIsNone(c["rate_per_hr"])
            self.assertIsNone(c["hours_left"])
        self.assertIsNone(r["sample_age_s"])
        self.assertEqual(r["history"]["samples_24h"], 0)
        self.assertIsNone(r["history"]["newest"])

    def test_single_sample_cycle_average(self):
        # one sample 1h ago at 80%, reset in 1h: cycle-average burn (~0.91/hr) still outlasts it
        c = self.r([(self.NOW - 3600, 80, None, self.NOW + 3600, None)])["daily"]
        self.assertEqual(c["status"], "lasts")
        self.assertAlmostEqual(c["rate_per_hr"], 0.91, places=2)
        self.assertEqual(c["confidence"], "low")
        self.assertIsNone(c["hours_left"])

    def test_projects_early_exhaustion(self):
        reset = self.NOW + 28800
        samples = [(self.NOW - 3600, 90, None, reset, None), (self.NOW, 70, None, reset, None)]
        c = self.r(samples)["daily"]
        self.assertAlmostEqual(c["rate_per_hr"], 20.0)
        self.assertEqual(c["status"], "ok")
        self.assertAlmostEqual(c["hours_left"], 3.5)
        self.assertEqual(c["exhausts_at"], self.NOW + 12600)
        self.assertEqual(c["confidence"], "medium")

    def test_lasts_until_reset(self):
        c = self.r([(self.NOW - 14400, 80, None, self.NOW + 7200, None)])["daily"]
        self.assertEqual(c["status"], "lasts")
        self.assertIsNone(c["hours_left"])
        self.assertIsNone(c["exhausts_at"])

    def test_flat_at_full_quota(self):
        c = self.r([(self.NOW - 600, 100, None, self.NOW + 3600, None)])["daily"]
        self.assertEqual(c["status"], "flat")
        self.assertEqual(c["rate_per_hr"], 0.0)

    def test_top_up_is_flat(self):
        reset = self.NOW + 43200
        samples = [(self.NOW - 3600, 60, None, reset, None), (self.NOW, 80, None, reset, None)]
        c = self.r(samples)["daily"]
        self.assertEqual(c["rate_per_hr"], 0.0)
        self.assertEqual(c["status"], "flat")

    def test_exhausted(self):
        c = self.r([(self.NOW - 600, 0, None, self.NOW + 3600, None)])["daily"]
        self.assertEqual(c["status"], "exhausted")
        self.assertEqual(c["hours_left"], 0)
        self.assertEqual(c["exhausts_at"], self.NOW)

    def test_expired_reset_is_unknown(self):
        c = self.r([(self.NOW - 600, 80, None, self.NOW - 60, None)])["daily"]
        self.assertEqual(c["status"], "unknown")
        self.assertEqual(c["reset"], self.NOW - 60)  # still reported so the UI can explain

    def test_missing_reset_is_unknown(self):
        c = self.r([(self.NOW - 600, 80, None, None, None)])["daily"]
        self.assertEqual(c["status"], "unknown")
        self.assertIsNone(c["reset"])

    def test_uses_previous_reset_for_cycle_start(self):
        samples = [(self.NOW - 90000, 90, None, self.NOW - 82800, None),  # previous cycle's reset
                   (self.NOW - 3600, 80, None, self.NOW + 3600, None)]
        c = self.r(samples)["daily"]
        self.assertEqual(c["cycle_start"], self.NOW - 82800)

    def test_weekly_period_fallback(self):
        c = self.r([(self.NOW - 3600, None, 80, None, self.NOW + 7200)])["weekly"]
        self.assertEqual(c["cycle_start"], self.NOW + 7200 - 604800)
        self.assertEqual(c["remaining"], 80)

    def test_confidence_levels(self):
        reset = self.NOW + 43200
        mk = lambda age, v: (self.NOW - age, v, None, reset, None)
        c = self.r([mk(7200, 95), mk(3600, 90), mk(1800, 85), mk(300, 80)])["daily"]
        self.assertEqual(c["confidence"], "high")
        c = self.r([mk(1800, 90), mk(0, 85)])["daily"]
        self.assertEqual(c["confidence"], "medium")
        c = self.r([mk(3600, 80)])["daily"]
        self.assertEqual(c["confidence"], "low")

    def test_history_counts(self):
        h = self.r([(self.NOW - 100, 90, 80, None, None),
                    (self.NOW - 90000, 90, 80, None, None)])["history"]
        self.assertEqual((h["samples_24h"], h["samples_7d"]), (1, 2))
        self.assertEqual((h["oldest"], h["newest"]), (self.NOW - 90000, self.NOW - 100))

    def test_skips_malformed_samples(self):
        r = self.r([None, "junk", (self.NOW - 50, 92, 78),  # legacy 3-tuple, padded
                    (self.NOW - 100, 90, 80, self.NOW + 3600, self.NOW + 86400)])
        self.assertEqual(r["daily"]["remaining"], 90)
        self.assertEqual(r["history"]["samples_7d"], 2)

    def test_error_exposed_counters_compute(self):
        r = self.r([(self.NOW - 100, 90, 80, self.NOW + 3600, self.NOW + 86400)],
                   {"error": "boom"})
        self.assertEqual(r["error"], "boom")
        self.assertEqual(r["daily"]["remaining"], 90)

    def test_snapshot_merges_into_cycle(self):
        # no history, but the fresh snapshot still lands as the newest cycle point
        r = self.r([], {"fetched": self.NOW, "daily": 75, "daily_reset": self.NOW + 3600})
        c = r["daily"]
        self.assertEqual(c["remaining"], 75)
        self.assertEqual(c["samples"], 1)
        self.assertEqual(c["sampled_at"], self.NOW)


class RecordQuotaMergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "h.json"
        self._hist = server._quota_hist
        server._quota_hist = []

    def tearDown(self):
        server._quota_hist = self._hist

    def _write(self, samples):
        self.path.write_text(json.dumps({"samples": samples}), encoding="utf-8")

    def _disk(self):
        return json.loads(self.path.read_text())["samples"]

    def _hold_lock(self):
        lock = self.path.with_suffix(".lock")
        lock.write_text("other-process")
        script = r"""
import os
import sys
with open(sys.argv[1], "r+b") as f:
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("locked", flush=True)
    if sys.stdin.readline().strip() == "crash":
        os._exit(0)
"""
        process = subprocess.Popen([sys.executable, "-c", script, str(lock)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.communicate, "\n", timeout=10)
        self.assertEqual(process.stdout.readline().strip(), "locked")
        return lock, process

    def test_creates_missing_cache_directory(self):
        path = Path(self.tmp.name) / ".cache" / "quota_history.json"
        self.assertTrue(server.record_quota(
            {"daily": 90, "fetched": 1000, "daily_reset": 2000}, path=path))
        self.assertEqual(server.load_quota_history(path), [(1000, 90, None, 2000, None)])

    def test_preserves_external_samples(self):
        self._write([[100, 90, 80, 200, 9000]])
        self.assertTrue(server.record_quota(
            {"daily": 85, "fetched": 1000, "daily_reset": 2000}, path=self.path))
        self.assertEqual(self._disk(), [[100, 90, 80, 200, 9000], [1000, 85, None, 2000, None]])

    def test_deduplicates_last_sample(self):
        server.record_quota({"daily": 90, "fetched": 1000, "daily_reset": 2000}, path=self.path)
        same = server.record_quota({"daily": 90, "fetched": 1100, "daily_reset": 2000}, path=self.path)
        self.assertFalse(same)  # unchanged values within 10 min are thinned
        self.assertEqual(len(self._disk()), 1)

    def test_thins_unchanged_samples(self):
        server.record_quota({"daily": 90, "fetched": 1000, "daily_reset": 2000}, path=self.path)
        self.assertTrue(server.record_quota(
            {"daily": 90, "fetched": 1700, "daily_reset": 2000}, path=self.path))
        self.assertEqual(len(self._disk()), 2)  # unchanged but >=10 min old: kept for coverage

    def test_ignores_stale_in_memory(self):
        self._write([[100, 90, 80, 200, 9000]])
        server._quota_hist[:] = [(500, 50, 50, 600, 600)]  # stale: not on disk anymore
        server.record_quota({"daily": 85, "fetched": 1000, "daily_reset": 2000}, path=self.path)
        self.assertEqual(self._disk(), [[100, 90, 80, 200, 9000], [1000, 85, None, 2000, None]])
        self.assertEqual(server._quota_hist,
                         [(100, 90, 80, 200, 9000), (1000, 85, None, 2000, None)])

    def test_updates_global_from_disk(self):
        self._write([[100, 90, 80, 200, 9000]])
        server.record_quota({"daily": 85, "fetched": 1000, "daily_reset": 2000}, path=self.path)
        self.assertEqual(server._quota_hist,
                         [(100, 90, 80, 200, 9000), (1000, 85, None, 2000, None)])

    def test_lock_timeout_skips_write(self):
        lock, _ = self._hold_lock()
        self.assertFalse(server.record_quota(
            {"daily": 90, "fetched": 1000, "daily_reset": 2000},
            path=self.path, lock_timeout=0.05))
        self.assertFalse(self.path.exists())  # nothing written
        self.assertTrue(lock.exists())        # someone else's lock is left alone

    def test_recovers_stale_lock(self):
        lock = self.path.with_suffix(".lock")
        lock.write_text("crashed")  # a crashed writer's stale lock
        old = time.time() - 60
        os.utime(lock, (old, old))
        self.assertTrue(server.record_quota(
            {"daily": 90, "fetched": 1000, "daily_reset": 2000}, path=self.path))
        self.assertTrue(lock.exists())
        self.assertEqual(self._disk(), [[1000, 90, None, 2000, None]])

    def test_keeps_lock_file_and_releases_lock_on_success(self):
        self.assertTrue(server.record_quota(
            {"daily": 90, "fetched": 1000, "daily_reset": 2000}, path=self.path))
        self.assertTrue(self.path.with_suffix(".lock").exists())
        self.assertTrue(server.record_quota(
            {"daily": 80, "fetched": 1100, "daily_reset": 2000}, path=self.path))
        self.assertEqual(len(self._disk()), 2)

    def test_does_not_steal_old_active_lock(self):
        lock, _ = self._hold_lock()
        old = time.time() - 60
        os.utime(lock, (old, old))
        self.assertFalse(server.record_quota(
            {"daily": 90, "fetched": 1000, "daily_reset": 2000},
            path=self.path, lock_timeout=0.05))
        self.assertFalse(self.path.exists())

    def test_never_unlinks_stale_lock(self):
        lock = self.path.with_suffix(".lock")
        lock.write_text("crashed")
        old = time.time() - 60
        os.utime(lock, (old, old))
        with mock.patch.object(Path, "unlink", side_effect=AssertionError("lock must stay in place")):
            self.assertTrue(server.record_quota(
                {"daily": 90, "fetched": 1000, "daily_reset": 2000}, path=self.path))

    def test_releases_lock_after_process_crash(self):
        lock, process = self._hold_lock()
        process.stdin.write("crash\n")
        process.stdin.flush()
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertTrue(lock.exists())
        self.assertTrue(server.record_quota(
            {"daily": 90, "fetched": 1000, "daily_reset": 2000},
            path=self.path, lock_timeout=0.05))

    def test_concurrent_processes_preserve_all_samples(self):
        script = r"""
import sys
import server
sys.stdin.readline()
worker = int(sys.argv[2])
for i in range(8):
    if not server.record_quota({"daily": worker * 10 + i, "fetched": 1000 + worker * 100 + i},
                               path=sys.argv[1]):
        sys.exit(1)
"""
        processes = []
        for worker in range(3):
            process = subprocess.Popen([sys.executable, "-c", script, str(self.path), str(worker)],
                                       cwd=Path(__file__).parent, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(process.communicate, timeout=10)
            processes.append(process)
        for process in processes:
            process.stdin.write("\n")
            process.stdin.flush()
        for process in processes:
            out, err = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 0, out + err)
        self.assertEqual(self._disk(), [
            [1000 + worker * 100 + i, worker * 10 + i, None, None, None]
            for worker in range(3) for i in range(8)
        ])

    def test_does_not_record_errors(self):
        self.assertFalse(server.record_quota({"error": "x"}, path=self.path))
        self.assertFalse(self.path.exists())


class SamplerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old = server.QUOTA_HISTORY_PATH
        server.QUOTA_HISTORY_PATH = Path(self.tmp.name) / "h.json"
        self.addCleanup(setattr, server, "QUOTA_HISTORY_PATH", old)
        sync_p = mock.patch.object(cloud_sessions, "sync", return_value={"enabled": False})
        sync_p.start()
        self.addCleanup(sync_p.stop)

    def test_sample_only_success_logs_line(self):
        data = {"plan": "Pro", "fetched": 1760000000, "daily": 62, "weekly": 41,
                "daily_reset": 1760083200, "weekly_reset": 1760601600}
        with mock.patch.object(server, "quota", return_value=data), \
             mock.patch("sys.stdout", new=io.StringIO()) as out, \
             mock.patch("sys.stderr", new=io.StringIO()) as err:
            rc = server.run_sample_only()
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue(), "")
        line = out.getvalue()
        self.assertIn("quota sampled at", line)
        self.assertIn("plan=Pro", line)
        self.assertIn("daily=62", line)
        self.assertIn("daily_reset=", line)
        self.assertIn("weekly=41", line)
        log = (Path(self.tmp.name) / "sampler.log").read_text()
        self.assertIn("daily=62", log)

    def test_sample_only_omits_null_counters(self):
        with mock.patch.object(server, "quota", return_value={"fetched": 1760000000, "daily": 62}), \
             mock.patch("sys.stdout", new=io.StringIO()) as out:
            rc = server.run_sample_only()
        self.assertEqual(rc, 0)
        self.assertIn("daily=62", out.getvalue())
        self.assertNotIn("weekly=", out.getvalue())
        self.assertNotIn("plan=", out.getvalue())

    def test_sample_only_error_returns_one(self):
        with mock.patch.object(server, "quota", return_value={"error": "nope"}), \
             mock.patch("sys.stdout", new=io.StringIO()) as out, \
             mock.patch("sys.stderr", new=io.StringIO()) as err:
            rc = server.run_sample_only()
        self.assertEqual(rc, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("nope", err.getvalue())
        self.assertIn("quota sample failed",
                      (Path(self.tmp.name) / "sampler.log").read_text())

    def test_main_sample_only_exits_without_server(self):
        with mock.patch.object(sys, "argv", ["server.py", "--sample-only"]), \
             mock.patch.object(server, "run_sample_only", return_value=0) as rso, \
             mock.patch.object(server, "DB_SOURCES", [("none", Path("no/such.db"))]), \
             mock.patch.object(server, "Server") as srv:
            with self.assertRaises(SystemExit) as cm:
                server.main()
        self.assertEqual(cm.exception.code, 0)
        rso.assert_called_once()
        srv.assert_not_called()


class AllowanceTest(unittest.TestCase):
    DAY = "2026-10-20"

    def _t(self, offset=0):
        return int(datetime.fromisoformat(self.DAY).timestamp()) + offset

    def _bucket(self, model="claude-sonnet-4-6", day=DAY, **kw):
        b = {"day": day, "model": model, "messages": 1, "input": 110, "output": 20,
             "cached": 0, "cache_write": 10, "gen_ms": 0,
             "long": {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}}
        b.update(kw)
        b.setdefault("usage", [{"at": int(datetime.fromisoformat(day).timestamp()) + 1,
                                 "input": b["input"] - b["cache_write"], "output": b["output"],
                                 "cache_write": b["cache_write"], "cache_read": b["cached"],
                                 "long": b["long"]}])
        return b

    def _sessions(self, *buckets, hidden=False):
        return {"cli:s": {"id": "s", "src": "cli", "title": "", "workspace": "",
                          "created": 0, "last_activity": 0, "hidden": hidden,
                          "models": [], "daily": list(buckets)}}

    def _usd(self, b):
        parts = {"input": b["input"] - b["cache_write"], "output": b["output"],
                 "cache_write": b["cache_write"], "cache_read": b["cached"]}
        return pricing.cost(b["model"], parts, b["long"])[1]

    def test_weekly_value_from_sample_window(self):
        d0, d1 = self._t(), self._t(86400)
        reset = self._t(604800)
        samples = [(d0, 90, 90, d1, reset), (d1, 90, 80, d1 + 86400, reset)]
        b = self._bucket()
        r = server.allowance(samples, self._sessions(b))
        usd = self._usd(b)
        self.assertEqual(r["weekly_delta"], 10)
        self.assertAlmostEqual(r["cost"], usd, places=4)
        self.assertAlmostEqual(r["weekly_usd"], round(usd * 10, 2), places=4)
        self.assertAlmostEqual(r["monthly_usd"], round(usd * 10 * 4.33, 2), places=4)

    def test_window_spanning_weekly_reset_skipped(self):
        d0, d1 = self._t(), self._t(86400)
        samples = [(d0, 90, 90, d1, self._t(604800)),
                   (d1, 90, 80, d1 + 86400, self._t(1209600))]
        r = server.allowance(samples, self._sessions(self._bucket()))
        self.assertEqual(r["windows"], 0)
        self.assertIsNone(r["weekly_usd"])

    def test_unpriced_models_not_costed(self):
        d0, d1 = self._t(), self._t(86400)
        reset = self._t(604800)
        samples = [(d0, 90, 90, d1, reset), (d1, 90, 85, d1 + 86400, reset)]
        sess = self._sessions(self._bucket(), self._bucket(model="MODEL_SWE_1_5"))
        r = server.allowance(samples, sess)
        self.assertEqual(r["unpriced"], 1)
        self.assertAlmostEqual(r["cost"], self._usd(self._bucket()), places=4)

    def test_hidden_sessions_skipped_unless_requested(self):
        d0, d1 = self._t(), self._t(86400)
        reset = self._t(604800)
        samples = [(d0, 90, 90, d1, reset), (d1, 90, 85, d1 + 86400, reset)]
        sess = self._sessions(self._bucket(), hidden=True)
        self.assertEqual(server.allowance(samples, sess)["cost"], 0)
        self.assertGreater(server.allowance(samples, sess, hidden=True)["cost"], 0)

    def test_short_burst_is_costed_in_full_not_prorated_over_day(self):
        d0, end, reset = self._t(), self._t(300), self._t(604800)
        samples = [(d0, 90, 90, None, reset), (end, 80, 80, None, reset)]
        with mock.patch.object(server, "cost", return_value=("priced", 24.0)):
            r = server.allowance(samples, self._sessions(self._bucket()))
        self.assertEqual(r["cost"], 24.0)
        self.assertEqual(r["weekly_usd"], 240.0)
        self.assertEqual(r["monthly_usd"], 1039.2)

    def test_requests_outside_windows_are_not_costed_and_boundaries_count_once(self):
        d0, mid, end, reset = self._t(), self._t(300), self._t(600), self._t(604800)
        samples = [(d0, 90, 90, None, reset), (mid, 80, 80, None, reset),
                   (end, 70, 70, None, reset)]
        b = self._bucket()
        b["usage"] = [{**b["usage"][0], "at": t}
                      for t in (d0 - 1, d0, mid, end, end + 1)]
        with mock.patch.object(server, "cost", return_value=("priced", 24.0)) as price:
            r = server.allowance(samples, self._sessions(b))
        self.assertEqual(price.call_count, 2)
        self.assertEqual(r["cost"], 48.0)
        self.assertEqual(r["weekly_delta"], 20)

    def test_missing_or_expired_reset_does_not_establish_a_valid_window(self):
        d0, d1 = self._t(), self._t(14 * 86400)
        for r0, r1 in ((None, None), (None, self._t(21 * 86400)),
                       (self._t(604800), self._t(604800)), (d1, d1)):
            with self.subTest(resets=(r0, r1)):
                samples = [(d0, 90, 90, None, r0), (d1, 80, 80, None, r1)]
                r = server.allowance(samples, self._sessions(self._bucket()))
                self.assertEqual(r["windows"], 0)
                self.assertIsNone(r["weekly_usd"])

    def test_requests_in_no_drop_gaps_are_costed(self):
        d0, mid, end, reset = self._t(), self._t(300), self._t(600), self._t(604800)
        samples = [(d0, 90, 90, None, reset), (mid, 90, 90, None, reset),
                   (end, 80, 80, None, reset)]
        b = self._bucket()
        b["usage"] = [{**b["usage"][0], "at": t} for t in (d0 + 1, mid, mid + 1)]
        with mock.patch.object(server, "cost", return_value=("priced", 24.0)) as price:
            r = server.allowance(samples, self._sessions(b))
        self.assertEqual(price.call_count, 3)  # sub-1% usage in the flat window shows up in the next drop
        self.assertEqual(r["cost"], 72.0)
        self.assertEqual(r["weekly_delta"], 10)

    def test_top_up_window_skipped(self):
        d0, end, reset = self._t(), self._t(300), self._t(604800)
        samples = [(d0, 80, 80, None, reset), (end, 90, 90, None, reset)]
        r = server.allowance(samples, self._sessions(self._bucket(day=self.DAY)))
        self.assertEqual(r["windows"], 0)
        self.assertIsNone(r["weekly_usd"])

    def test_date_range_limits_samples(self):
        d0, mid, d2 = self._t(), self._t(43200), self._t(172800)
        reset = self._t(604800)
        samples = [(d0, 90, 90, None, reset), (mid, 90, 85, None, reset), (d2, 90, 80, None, reset)]
        r = server.allowance(samples, self._sessions(self._bucket()),
                             from_day=self.DAY, to_day=self.DAY)
        self.assertEqual(r["samples_in_range"], 2)  # sample at d2 falls outside the inclusive range
        self.assertEqual(r["weekly_delta"], 5)

    def test_no_drop_or_history_yields_null_estimate(self):
        r = server.allowance([], self._sessions(self._bucket()))
        self.assertIsNone(r["weekly_usd"])
        self.assertEqual(r["samples_in_range"], 0)


class CloudSessionsTest(unittest.TestCase):
    ITEM = {"session_id": "devin-abc", "title": "Fix the thing", "status": "running",
            "status_detail": "working", "created_at": 1000, "updated_at": 2000,
            "is_archived": False, "on_demand_usage": 1.25, "acus_consumed": 12.5,
            "num_devin_messages": 30, "num_user_messages": 4, "session_size": "m",
            "devin_mode": "swe-2-high", "url": "https://app.devin.ai/sessions/devin-abc",
            "origin": "webapp", "parent_session_id": None,
            "pull_requests": [{"pr_url": "https://github.com/acme/widgets/pull/3", "pr_state": "open"}]}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "cloud.json"
        self._mem = dict(cloud_sessions._mem)
        cloud_sessions._mem.update(sessions=None, last_sync=None, error=None, last_attempt=0.0)
        self.addCleanup(cloud_sessions._mem.update, self._mem)
        env = {"DEVIN_API_TOKEN": "cog_test", "DEVIN_ORG_ID": "org-1"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        # the repo's own cloud_config.json (if any) must not leak into tests;
        # keep the real function for the file-fallback test below
        self._real_file_config = cloud_sessions._file_config
        fcp = mock.patch.object(cloud_sessions, "_file_config", return_value={})
        fcp.start()
        self.addCleanup(fcp.stop)

    def _http(self, payload):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps(payload).encode()
        return resp

    def test_config_from_env_and_file(self):
        self.assertEqual(cloud_sessions.config()[:2], ("cog_test", "org-1"))
        self.assertEqual(cloud_sessions.config()[2], cloud_sessions.DEFAULT_API_BASE)
        cfg_path = Path(self.tmp.name) / "cfg.json"
        cfg_path.write_text(json.dumps({"token": "cog_file", "org_id": "org-9", "api_base": "https://x/"}))
        self.assertEqual(self._real_file_config(cfg_path)["token"], "cog_file")
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(cloud_sessions, "_file_config", return_value=self._real_file_config(cfg_path)):
            self.assertEqual(cloud_sessions.config(), ("cog_file", "org-9", "https://x"))

    def test_disabled_when_unconfigured(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(cloud_sessions.configured())
            self.assertFalse(cloud_sessions.status()["enabled"])

    def test_normalize_shape_and_fields(self):
        e = cloud_sessions.normalize(self.ITEM, now=5000)
        for k in ("id", "src", "title", "workspace", "created", "last_activity",
                  "hidden", "models", "daily"):
            self.assertIn(k, e)
        self.assertEqual((e["id"], e["src"], e["workspace"]), ("devin-abc", "cloud", "acme/widgets"))
        self.assertEqual((e["created"], e["last_activity"]), (1000, 2000))
        self.assertEqual((e["models"], e["daily"]), ([], []))
        self.assertEqual(e["ondemand_usd"], 1.25)
        self.assertEqual(e["acus"], 12.5)
        self.assertEqual(e["acus_snap"], [[5000, 12.5]])
        self.assertEqual(e["devin_mode"], "swe-2-high")

    def test_normalize_omitted_on_demand_stays_null(self):
        item = {k: v for k, v in self.ITEM.items() if k != "on_demand_usage"}
        self.assertIsNone(cloud_sessions.normalize(item, now=1)["ondemand_usd"])
        item["on_demand_usage"] = 0
        self.assertEqual(cloud_sessions.normalize(item, now=1)["ondemand_usd"], 0.0)

    def test_workspace_derivation(self):
        self.assertEqual(cloud_sessions._repo([{"pr_url": "https://github.com/o/r/pull/1"}]), "o/r")
        self.assertEqual(cloud_sessions._repo([{"pr_url": "https://github.com/o/r.git/pull/1"}]), "o/r")
        self.assertEqual(cloud_sessions._repo([]), "")
        self.assertEqual(cloud_sessions._repo([{"pr_url": "https://gitlab.com/o/r"}]), "")

    def test_acus_snap_history_accumulates(self):
        e = cloud_sessions.normalize(self.ITEM, now=100)
        e2 = cloud_sessions.normalize(self.ITEM, e, now=200)      # unchanged: no new point
        self.assertEqual(e2["acus_snap"], [[100, 12.5]])
        e3 = cloud_sessions.normalize({**self.ITEM, "acus_consumed": 20}, e2, now=300)
        self.assertEqual(e3["acus_snap"], [[100, 12.5], [300, 20.0]])

    def test_fetch_follows_cursor_pagination(self):
        pages = [{"items": [self.ITEM], "has_next_page": True, "end_cursor": "cur1"},
                 {"items": [{"session_id": "devin-xyz"}], "has_next_page": False}]
        with mock.patch.object(cloud_sessions, "_http_get", side_effect=pages) as g:
            items = cloud_sessions.fetch_insights(("tok", "org-1", "https://api.test"))
        self.assertEqual(len(items), 2)
        self.assertEqual(g.call_count, 2)
        self.assertIn("after=cur1", g.call_args_list[1][0][0])
        self.assertIn("organizations/org-1/sessions/insights?first=200", g.call_args_list[0][0][0])

    def test_http_get_retries_on_429(self):
        err = urllib.error.HTTPError("https://x", 429, "rate", {"Retry-After": "0"}, None)
        with mock.patch("urllib.request.urlopen",
                        side_effect=[err, self._http({"items": []})]) as uo, \
             mock.patch.object(cloud_sessions.time, "sleep"):
            self.assertEqual(cloud_sessions._http_get("https://x", "tok"), {"items": []})
        self.assertEqual(uo.call_count, 2)
        req = uo.call_args_list[0][0][0]
        self.assertEqual(req.headers["Authorization"], "Bearer tok")

    def test_http_get_retry_exhaustion_raises(self):
        err = urllib.error.HTTPError("https://x", 500, "down", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=err) as uo, \
             mock.patch.object(cloud_sessions.time, "sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                cloud_sessions._http_get("https://x", "tok", retries=3)
        self.assertEqual(uo.call_count, 3)

    def test_http_get_no_retry_on_4xx(self):
        err = urllib.error.HTTPError("https://x", 403, "forbidden", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=err) as uo:
            with self.assertRaises(urllib.error.HTTPError):
                cloud_sessions._http_get("https://x", "tok")
        self.assertEqual(uo.call_count, 1)  # auth errors surface immediately

    def test_fetch_stops_on_repeated_cursor(self):
        page = {"items": [{"session_id": "s1"}], "has_next_page": True, "end_cursor": "same"}
        with mock.patch.object(cloud_sessions, "_http_get", return_value=page) as g:
            items = cloud_sessions.fetch_insights(("tok", "org-1", "https://api.test"))
        self.assertEqual(len(items), 2)      # fetched twice, then broke on repeat cursor
        self.assertEqual(g.call_count, 2)

    def test_entries_lazy_loads_from_disk(self):
        self.cache.write_text(json.dumps({"last_sync": 100, "error": None,
                                          "sessions": {"devin-x": cloud_sessions.normalize(
                                              {"session_id": "devin-x"}, now=5)}}))
        ents = cloud_sessions.entries(path=self.cache)
        self.assertEqual(list(ents), ["cloud:devin-x"])
        self.assertEqual(ents["cloud:devin-x"]["src"], "cloud")

    def test_normalize_missing_acus_keeps_previous(self):
        e = cloud_sessions.normalize(self.ITEM, now=100)
        item = {k: v for k, v in self.ITEM.items() if k != "acus_consumed"}
        e2 = cloud_sessions.normalize(item, e, now=200)
        self.assertEqual(e2["acus"], 12.5)          # last-known, not a bogus 0
        self.assertEqual(e2["acus_snap"], [[100, 12.5]])  # no phantom drop recorded
        e3 = cloud_sessions.normalize(item, now=200)      # no history: starts at 0
        self.assertEqual(e3["acus"], 0.0)

    def test_normalize_filters_non_http_urls(self):
        item = {**self.ITEM, "url": "javascript:alert(1)",
                "pull_requests": [{"pr_url": "javascript:x", "pr_state": "open"},
                                  {"pr_url": "https://github.com/o/r/pull/1", "pr_state": "open"}]}
        e = cloud_sessions.normalize(item, now=1)
        self.assertIsNone(e["url"])
        self.assertEqual(len(e["pull_requests"]), 1)
        self.assertTrue(e["pull_requests"][0]["pr_url"].startswith("https://"))

    def test_sync_persists_and_ttl_gates(self):
        with mock.patch.object(cloud_sessions, "fetch_insights", return_value=[self.ITEM]) as fi:
            st = cloud_sessions.sync(path=self.cache, force=True)
            self.assertTrue(st["enabled"])
            self.assertIsNone(st["error"])
            self.assertEqual(len(cloud_sessions.entries(path=self.cache)), 1)
            cloud_sessions.sync(path=self.cache)  # inside TTL: no refetch
            self.assertEqual(fi.call_count, 1)
        data = json.loads(self.cache.read_text())
        self.assertIn("devin-abc", data["sessions"])
        self.assertEqual(data["sessions"]["devin-abc"]["src"], "cloud")

    def test_sync_preserves_other_process_snapshots(self):
        with mock.patch.object(cloud_sessions, "fetch_insights") as fetch, \
             mock.patch.object(cloud_sessions.time, "time") as clock:
            def sync(at, acus):
                clock.return_value = at
                fetch.return_value = [{**self.ITEM, "acus_consumed": acus}]
                cloud_sessions.sync(path=self.cache, force=True)

            sync(100, 1)
            dashboard = dict(cloud_sessions._mem)
            sync(200, 2)  # sampler writes while the dashboard still has the first snapshot
            cloud_sessions._mem.update(dashboard)
            sync(300, 3)
            expected = [[100, 1], [200, 2], [300, 3]]
            self.assertEqual(cloud_sessions.entries()["cloud:devin-abc"]["acus_snap"], expected)
            cloud_sessions._mem.update(dashboard)
            fetch.side_effect = RuntimeError("offline")
            cloud_sessions.sync(path=self.cache, force=True)
            sessions, stamp, error = cloud_sessions.load(self.cache)
            self.assertEqual((stamp, error), (300, "offline"))
            self.assertEqual(sessions["devin-abc"]["acus_snap"], expected)

    def test_sync_failure_keeps_last_good_and_records_error(self):
        with mock.patch.object(cloud_sessions, "fetch_insights", return_value=[self.ITEM]):
            cloud_sessions.sync(path=self.cache, force=True)
        with mock.patch.object(cloud_sessions, "fetch_insights", side_effect=RuntimeError("boom")):
            st = cloud_sessions.sync(path=self.cache, force=True)
        self.assertEqual(st["error"], "boom")
        self.assertEqual(st["sessions"], 1)  # last-good entries survive
        self.assertIn("cloud:devin-abc", cloud_sessions.entries(path=self.cache))

    def test_flatten_passthrough_and_null_price(self):
        entry = cloud_sessions.normalize(self.ITEM, now=100)
        row = server.flatten({"cloud:devin-abc": entry})[0]
        self.assertEqual(row["src"], "cloud")
        self.assertEqual(row["model"], "swe-2-high")
        self.assertIsNone(row["price"])           # unpriceable: never $0
        self.assertIsNone(row["price_model"])
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["ondemand_usd"], 1.25)
        self.assertEqual(row["acus"], 12.5)
        self.assertEqual(row["url"], self.ITEM["url"])

    def test_cloud_entries_absent_from_report(self):
        entry = cloud_sessions.normalize(self.ITEM, now=100)
        r = server.report({"cloud:devin-abc": entry}, group="model")
        self.assertEqual(r["rows"], [])

    def _cloud_entry(self, sid, snaps):
        e = {"id": sid, "src": "cloud", "title": "", "workspace": "", "created": 0,
             "last_activity": 0, "hidden": False, "models": [], "daily": [],
             "acus_snap": snaps}
        return e

    def test_acu_at_step_function(self):
        snap = [[100, 5.0], [300, 9.0]]
        self.assertEqual(cloud_sessions._acu_at(snap, 50), 5.0)   # earliest known
        self.assertEqual(cloud_sessions._acu_at(snap, 100), 5.0)
        self.assertEqual(cloud_sessions._acu_at(snap, 299), 5.0)
        self.assertEqual(cloud_sessions._acu_at(snap, 300), 9.0)

    def test_drain_estimates_empirical(self):
        # window A (1000->2000): cloud-only, drop 5% over 10 ΔACU -> 0.5 %/ACU
        # window B (2000->3000): drop 10%, cloud 10 ΔACU + $1 local cost
        samples = [(1000, 90, 90, None, 99999), (2000, 90, 85, None, 99999),
                   (3000, 90, 75, None, 99999)]
        usage = {"at": 2500, "input": 1, "output": 1, "cache_write": 0, "cache_read": 0}
        sessions = {
            "cli:s": {"id": "s", "src": "cli", "title": "", "workspace": "", "created": 0,
                      "last_activity": 0, "hidden": False, "models": [],
                      "daily": [{"day": "2026-01-01", "model": "m", "usage": [usage]}]},
            "cloud:c1": self._cloud_entry("c1", [[1200, 5.0], [1800, 15.0], [2600, 25.0]]),
        }
        est = cloud_sessions.drain_estimates(samples, sessions,
                                             lambda m, u, l=None: ("m", 1.0))
        self.assertAlmostEqual(est["pct_per_acu"], 0.5)
        self.assertAlmostEqual(est["cloud_pct"], 10.0)      # 5% in A + 5% in B
        self.assertAlmostEqual(est["adjusted_delta"], 5.0)  # 15 - 10
        self.assertEqual(est["method"], "empirical")
        per = est["per_session"]["c1"]
        self.assertAlmostEqual(per["dacu"], 20.0)
        self.assertAlmostEqual(per["pct"], 10.0)
        self.assertAlmostEqual(per["est_usd"], 2.0)         # 10% × ($1 / 5%)

    def test_empirical_session_shares_respect_each_window_cap(self):
        samples = [(t, None, w, None, 9999) for t, w in
                   [(100, 100), (200, 95), (300, 93), (400, 93), (500, 88)]]
        sessions = {
            "cloud:a": self._cloud_entry("a", [[100, 0], [200, 10], [300, 25], [400, 35]]),
            "cloud:b": self._cloud_entry("b", [[100, 0], [300, 5]]),
            "cli:s": {"daily": [{"model": "m", "usage": [{"at": t} for t in (250, 350, 450)]}]},
        }
        est = cloud_sessions.drain_estimates(samples, sessions, lambda *_: ("m", 1.0))
        # 5% calibration, 2% split 3:1, zero in the flat window, 5% local.
        self.assertEqual(est["cloud_pct"], 7)
        self.assertEqual(est["per_session"]["a"]["pct"], 6.5)
        self.assertEqual(est["per_session"]["b"]["pct"], 0.5)
        self.assertAlmostEqual(est["residual_usd"], 7 * 3 / 5)

    def test_drain_estimates_residual_fallback(self):
        # two windows, different local-cost density; no cloud-only window means
        # pct_per_acu stays None and each window's unexplained residual
        # (drop × implied$/% − local cost) is split across cloud ΔACU
        samples = [(1000, 90, 90, None, 99999), (2000, 90, 80, None, 99999),
                   (3000, 90, 70, None, 99999)]
        usage_a = {"at": 1500, "input": 1, "output": 1, "cache_write": 0, "cache_read": 0}
        usage_b = {"at": 2500, "input": 9, "output": 1, "cache_write": 0, "cache_read": 0}
        sessions = {
            "cli:s": {"id": "s", "src": "cli", "title": "", "workspace": "", "created": 0,
                      "last_activity": 0, "hidden": False, "models": [],
                      "daily": [{"day": "2026-01-01", "model": "m", "usage": [usage_a, usage_b]}]},
            "cloud:c1": self._cloud_entry("c1", [[0, 0.0], [1500, 6.0], [2500, 9.0]]),
            "cloud:c2": self._cloud_entry("c2", [[0, 0.0], [1500, 4.0], [2500, 4.0]]),
        }
        est = cloud_sessions.drain_estimates(samples, sessions,
                                             lambda m, u, l=None: ("m", u["input"]))
        self.assertIsNone(est["pct_per_acu"])   # both windows have local cost
        self.assertEqual(est["cloud_pct"], 0.0)
        self.assertEqual(est["adjusted_delta"], 20.0)
        self.assertEqual(est["method"], "residual")
        # implied $/% = ($1+$9)/20% = 0.5; window A residual = 10×0.5 − 1 = $4,
        # split 6:4 -> c1 $2.40, c2 $1.60; window B residual = 10×0.5 − 9 < 0 -> 0
        self.assertAlmostEqual(est["per_session"]["c1"]["est_usd"], 2.4)
        self.assertAlmostEqual(est["per_session"]["c2"]["est_usd"], 1.6)
        self.assertAlmostEqual(est["residual_usd"], 4.0)

    def test_drain_estimates_skips_unpriced_windows_for_calibration(self):
        # window with only UNPRICED local usage can't certify cloud-only drain —
        # treating it as cloud would inflate %/ACU and bias the allowance high
        samples = [(1000, 90, 90, None, 99999), (2000, 90, 80, None, 99999)]
        usage = {"at": 1500, "input": 1, "output": 1, "cache_write": 0, "cache_read": 0}
        sessions = {
            "cli:s": {"id": "s", "src": "cli", "title": "", "workspace": "", "created": 0,
                      "last_activity": 0, "hidden": False, "models": [],
                      "daily": [{"day": "2026-01-01", "model": "unpriced", "usage": [usage]}]},
            "cloud:c1": self._cloud_entry("c1", [[0, 0.0], [1500, 5.0]]),
        }
        est = cloud_sessions.drain_estimates(samples, sessions,
                                             lambda m, u, l=None: (None, None))
        self.assertIsNone(est["pct_per_acu"])   # no clean calibration window
        self.assertEqual(est["unpriced_usage"], 1)
        self.assertIsNone(est["method"])        # implied is None too ($0 local cost)

    def test_drain_estimates_no_windows(self):
        est = cloud_sessions.drain_estimates([], {"cloud:c1": self._cloud_entry("c1", [[1, 5]])},
                                             lambda m, u, l=None: (None, None))
        self.assertEqual(est["windows"], 0)
        self.assertEqual(est["per_session"], {})

    def test_allowance_excludes_cloud_drain(self):
        d0, d1, d2, reset = 1000, 2000, 3000, 99999
        samples = [(d0, 90, 90, None, reset), (d1, 90, 85, None, reset),
                   (d2, 90, 75, None, reset)]
        usage = {"at": 2500, "input": 1, "output": 1, "cache_write": 0, "cache_read": 0}
        local = {"cli:s": {"id": "s", "src": "cli", "title": "", "workspace": "", "created": 0,
                           "last_activity": 0, "hidden": False, "models": [],
                           "daily": [{"day": "2026-01-01", "model": "m", "usage": [usage]}]}}
        cloud = {"cloud:c1": self._cloud_entry("c1", [[1200, 5.0], [1800, 15.0], [2600, 25.0]])}
        with mock.patch.object(server, "cost", return_value=("m", 1.0)):
            plain = server.allowance(samples, local)
            mixed = server.allowance(samples, {**local, **cloud})
        self.assertEqual(plain["weekly_usd"], round(1.0 * 100 / 15, 2))  # unseparated: biased low
        self.assertEqual(mixed["weekly_usd"], 20.0)                       # 10% est. cloud drain excluded
        self.assertEqual(mixed["cloud"]["cloud_pct"], 10.0)
        self.assertEqual(mixed["cloud"]["method"], "empirical")


class QuotaHistoryTest(unittest.TestCase):
    """quota_history_days buckets quota samples per local date per counter."""

    def setUp(self):
        # a fixed "now" at 15:00 local today keeps today's cutoff deterministic
        self.today = date.today()
        self.now = self._midnight(self.today) + 54000

    def _midnight(self, d):
        return int(datetime(d.year, d.month, d.day).timestamp())

    def _run(self, samples, first, last):
        return server.quota_history_days(samples, first.isoformat(), last.isoformat(), now=self.now)

    def test_default_range_is_last_seven_days(self):
        r = server.quota_history_days([], now=self.now)
        self.assertEqual(len(r["days"]), 7)
        self.assertEqual(r["days"][0]["date"], (self.today - timedelta(days=6)).isoformat())
        self.assertEqual(r["days"][-1]["date"], self.today.isoformat())
        self.assertEqual(r["today"], self.today.isoformat())
        self.assertEqual(r["coverage"]["samples"], 0)

    def test_validation_errors(self):
        d = self.today.isoformat()
        self.assertIn("error", server.quota_history_days([], "nope", d, now=self.now))
        self.assertIn("error", server.quota_history_days([], d, (self.today - timedelta(days=1)).isoformat(), now=self.now))
        self.assertIn("error", server.quota_history_days([], (self.today + timedelta(days=1)).isoformat(),
                                                       (self.today + timedelta(days=3)).isoformat(), now=self.now))
        self.assertIn("error", server.quota_history_days([], (self.today - timedelta(days=100)).isoformat(),
                                                       d, now=self.now))

    def test_to_clamped_at_today(self):
        r = server.quota_history_days([], self.today.isoformat(),
                                      (self.today + timedelta(days=5)).isoformat(), now=self.now)
        self.assertNotIn("error", r)
        self.assertEqual(r["to"], self.today.isoformat())
        self.assertEqual(len(r["days"]), 1)

    def test_latest_in_day_sample_wins_per_counter(self):
        d = self.today - timedelta(days=1)
        lo, hi = self._midnight(d), self._midnight(self.today)
        samples = [(lo + 3600, 90, 70, hi + 3600, hi + 500000),
                   (lo + 7200, 80, 60, hi + 3600, hi + 500000)]
        day = self._run(samples, d, d)["days"][0]
        self.assertEqual((day["daily"]["used"], day["daily"]["sampled_at"]), (20, lo + 7200))
        self.assertEqual(day["daily"]["reset"], hi + 3600)
        self.assertEqual(day["weekly"]["used"], 40)  # counters bucket independently

    def test_midday_reset_shows_post_reset_and_previous_cycle(self):
        d = self.today - timedelta(days=1)
        lo, hi = self._midnight(d), self._midnight(self.today)
        reset = lo + 10 * 3600
        samples = [(lo + 3600, 80, 55, reset, hi + 500000),
                   (lo + 7200, 75, 54, reset, hi + 500000),           # closing pre-reset obs
                   (reset + 3600, 96, 53, hi + 86400, hi + 500000)]   # new daily cycle
        day = self._run(samples, d, d)["days"][0]
        self.assertEqual(day["daily"]["used"], 4)
        self.assertEqual(day["daily"]["reset_at"], reset)
        self.assertEqual(day["daily"]["prev_used"], 25)
        self.assertEqual(day["daily"]["sampled_at"], reset + 3600)
        self.assertEqual(day["weekly"]["used"], 47)   # no weekly reset that day
        self.assertIsNone(day["weekly"]["reset_at"])

    def test_reset_at_midnight_counts_on_the_new_day(self):
        d0, d1 = self.today - timedelta(days=2), self.today - timedelta(days=1)
        lo, mid, hi = self._midnight(d0), self._midnight(d1), self._midnight(self.today)
        samples = [(lo + 3600, 80, 70, mid, hi + 500000),          # reset exactly at d0's end
                   (mid + 3600, 95, 65, hi + 86400, hi + 500000)]
        days = self._run(samples, d0, d1)["days"]
        self.assertEqual(days[0]["daily"]["used"], 20)             # the reset doesn't erase d0's bar
        self.assertIsNone(days[0]["daily"]["reset_at"])
        self.assertEqual(days[1]["daily"]["used"], 5)
        self.assertEqual(days[1]["daily"]["reset_at"], mid)        # marked on the day it opened
        self.assertIsNone(days[1]["daily"]["prev_used"])

    def test_expired_sample_is_missing_not_carried(self):
        d = self.today - timedelta(days=1)
        lo, hi = self._midnight(d), self._midnight(self.today)
        samples = [(lo + 3600, 80, 55, lo + 36000, hi + 500000)]   # daily reset passed, none after
        day = self._run(samples, d, d)["days"][0]
        self.assertIsNone(day["daily"]["used"])
        self.assertIsNone(day["daily"]["sampled_at"])
        self.assertEqual(day["daily"]["observed_at"], lo + 3600)   # coverage is still reported
        self.assertEqual(day["daily"]["prev_used"], 20)
        self.assertEqual(day["daily"]["reset_at"], lo + 36000)
        self.assertEqual(day["weekly"]["used"], 45)                # weekly had no reset

    def test_zero_used_is_distinct_from_no_sample(self):
        d0, d1 = self.today - timedelta(days=2), self.today - timedelta(days=1)
        lo, hi = self._midnight(d0), self._midnight(self.today)
        samples = [(lo + 3600, 100, 100, hi + 3600, hi + 500000)]
        days = self._run(samples, d0, d1)["days"]
        self.assertEqual(days[0]["daily"]["used"], 0)              # real 0%, not missing
        self.assertIsNone(days[1]["daily"]["used"])                # nothing sampled

    def test_today_uses_only_samples_up_to_now(self):
        lo = self._midnight(self.today)
        samples = [(lo + 3600, 80, 70, lo + 90000, lo + 500000),
                   (self.now - 600, 70, 60, lo + 90000, lo + 500000),
                   (self.now + 600, 1, 1, lo + 90000, lo + 500000)]  # beyond now: not today's bar
        day = self._run(samples, self.today, self.today)["days"][0]
        self.assertEqual(day["daily"]["used"], 30)
        self.assertEqual(day["daily"]["sampled_at"], self.now - 600)

    def test_no_carry_across_unsampled_dates(self):
        d0, d1 = self.today - timedelta(days=2), self.today - timedelta(days=1)
        lo, hi = self._midnight(d0), self._midnight(self.today)
        samples = [(lo + 3600, 70, 70, hi + 50000, hi + 500000)]
        days = self._run(samples, d0, d1)["days"]
        self.assertEqual(days[0]["daily"]["used"], 30)
        self.assertIsNone(days[1]["daily"]["used"])
        self.assertIsNone(days[1]["daily"]["observed_at"])

    def test_top_up_is_not_forced_monotonic(self):
        d0, d1 = self.today - timedelta(days=2), self.today - timedelta(days=1)
        lo0, lo1, hi = self._midnight(d0), self._midnight(d1), self._midnight(self.today)
        samples = [(lo0 + 3600, 60, 60, hi + 50000, hi + 500000),
                   (lo1 + 3600, 85, 85, hi + 50000, hi + 500000)]  # remaining rose: top-up
        days = self._run(samples, d0, d1)["days"]
        self.assertEqual(days[0]["daily"]["used"], 40)
        self.assertEqual(days[1]["daily"]["used"], 15)

    def test_resetless_sample_valid_unless_a_known_reset_contradicts(self):
        d = self.today - timedelta(days=1)
        lo, hi = self._midnight(d), self._midnight(self.today)
        alone = [(lo + 3600, 70, 80, None, hi + 500000)]
        day = self._run(alone, d, d)["days"][0]
        self.assertEqual((day["daily"]["used"], day["daily"]["reset"]), (30, None))
        reset = lo + 40000
        samples = alone + [(lo + 39000, 75, 78, reset, hi + 500000),      # still pre-reset
                           (reset + 1000, 95, 77, hi + 86400, hi + 500000)]
        day = self._run(samples, d, d)["days"][0]
        self.assertEqual(day["daily"]["used"], 5)                        # resetless one superseded
        self.assertEqual(day["daily"]["prev_used"], 25)
        self.assertEqual(day["daily"]["reset_at"], reset)


if __name__ == "__main__":
    unittest.main()
