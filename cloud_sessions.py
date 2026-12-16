"""Devin Cloud sessions via the v3 API as a third dashboard source (`src: "cloud"`).

`GET /v3/organizations/{org_id}/sessions/insights` returns the full session list
(status, PRs, on-demand USD, cumulative ACUs, message counts) in one paginated
call — no per-session detail fetches. Auth is a Personal Access Token
(`cog_…`) from Settings -> Devin API plus the org id (`org-…`).

Config: env vars DEVIN_API_TOKEN / DEVIN_ORG_ID (optional DEVIN_API_BASE), or a
gitignored `cloud_config.json` {"token", "org_id", "api_base"} for run.bat
users. Unconfigured -> the source is silently disabled and the dashboard
behaves exactly as before.

The API exposes no token metrics for cloud sessions, so their cost can never
be priced: normalized entries keep `models`/`daily` empty (they never enter
reports or the allowance's local cost) and flatten forces `price` to null.
Cloud quota drain is accounted separately by `drain_estimates` — labeled
`~est.` everywhere, never merged into dollar totals.
"""

import bisect
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CLOUD_CACHE_PATH = ROOT / ".cache" / "cloud_sessions.json"
CONFIG_PATH = ROOT / "cloud_config.json"  # gitignored: {"token": "cog_…", "org_id": "org-…", "api_base": "…"}
DEFAULT_API_BASE = "https://api.devin.ai"
SYNC_TTL = 300  # seconds between upstream fetches (matches QUOTA_TTL)
MAX_SNAPSHOTS = 240  # per-session [t, acus] history kept for drain attribution

_lock = threading.RLock()  # sync() calls status() under the same lock
_mem = {"sessions": None, "last_sync": None, "error": None, "last_attempt": 0.0}


def _file_config(path=CONFIG_PATH):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def config(path=CONFIG_PATH):
    """(token, org_id, api_base) or None when the cloud source isn't configured.

    Env vars take precedence; cloud_config.json fills in missing values."""
    cfg = _file_config(path)
    token = os.environ.get("DEVIN_API_TOKEN", "").strip() or str(cfg.get("token") or "").strip()
    org = os.environ.get("DEVIN_ORG_ID", "").strip() or str(cfg.get("org_id") or "").strip()
    base = (os.environ.get("DEVIN_API_BASE", "").strip() or str(cfg.get("api_base") or "").strip()
            or DEFAULT_API_BASE)
    return (token, org, base.rstrip("/")) if token and org else None


def configured(path=CONFIG_PATH):
    return config(path) is not None


def _http_get(url, token, timeout=15, retries=3):
    """GET JSON with Bearer auth; backs off on 429/5xx (honors Retry-After)."""
    delay = 1.0
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                                   "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if (e.code == 429 or e.code >= 500) and attempt < retries - 1:
                try:
                    wait = float(e.headers.get("Retry-After")) if e.headers else 0.0
                except (TypeError, ValueError):
                    wait = 0.0
                time.sleep(min(max(wait, delay), 30))  # floor: Retry-After: 0 still backs off
                delay *= 2
                continue
            raise
    raise RuntimeError("unreachable")


def fetch_insights(cfg, page_size=200, max_pages=50):
    """All SessionInsightsResponse items, following `end_cursor` while
    `has_next_page` (`first` max is 200). `max_pages` and a repeated-cursor
    break bound the loop if the API misbehaves."""
    token, org, base = cfg
    items, after = [], None
    for _ in range(max_pages):
        url = f"{base}/v3/organizations/{org}/sessions/insights?first={page_size}"
        if after:
            url += "&after=" + urllib.parse.quote(after, safe="")
        data = _http_get(url, token)
        items.extend(data.get("items") or [])
        nxt = data.get("end_cursor") if data.get("has_next_page") else None
        if not nxt or nxt == after:
            return items
        after = nxt
    return items


_REPO = re.compile(r"github\.com[/:]([^/\s]+)/([^/#?\s]+)")


def _repo(prs):
    """owner/repo from the first GitHub PR url, else "" (renders as —)."""
    for pr in prs or []:
        m = _REPO.search(str((pr or {}).get("pr_url") or ""))
        if m:
            repo = m.group(2)
            return f"{m.group(1)}/{repo[:-4] if repo.endswith('.git') else repo}"
    return ""


def _int(v, fallback):
    try:
        return int(v)
    except (TypeError, ValueError):
        return fallback


def _num(v):
    """Float when the field is reported, None when absent/malformed — 'omitted'
    (plan-dependent) must not render as $0."""
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def normalize(item, prev=None, now=None):
    """SessionInsightsResponse -> the cache-entry shape flatten/report/allowance
    read. `models`/`daily` are empty by construction (no token metrics exist for
    cloud sessions). `acus_snap` accumulates [t, cumulative_acus] across syncs for
    drain attribution; `prev` is the previous normalized entry or None."""
    prev = prev or {}
    now = int(time.time()) if now is None else int(now)
    http = lambda u: str(u or "").startswith(("http://", "https://"))  # rendered into href later
    prs = [{"pr_url": p.get("pr_url"), "pr_state": p.get("pr_state")}
           for p in item.get("pull_requests") or []
           if isinstance(p, dict) and http(p.get("pr_url"))]
    acus = _num(item.get("acus_consumed"))
    if acus is None:
        acus = prev.get("acus", 0.0)  # field omitted: keep last-known, not a bogus drop to 0
    snap = [list(p) for p in prev.get("acus_snap") or []
            if isinstance(p, (list, tuple)) and len(p) >= 2]
    if not snap or snap[-1][1] != acus:
        snap = (snap + [[now, acus]])[-MAX_SNAPSHOTS:]
    created = _int(item.get("created_at"), now)
    return {
        "id": str(item.get("session_id") or ""),
        "src": "cloud",
        "title": item.get("title") or "",
        "workspace": _repo(item.get("pull_requests")),
        "created": created,
        "last_activity": _int(item.get("updated_at"), created),
        "hidden": bool(item.get("is_archived")),
        "models": [],
        "daily": [],
        "status": item.get("status"),
        "status_detail": item.get("status_detail"),
        "pull_requests": prs,
        "ondemand_usd": _num(item.get("on_demand_usage")),
        "acus": acus,
        "acus_snap": snap,
        "num_devin_messages": _int(item.get("num_devin_messages"), None),
        "num_user_messages": _int(item.get("num_user_messages"), None),
        "session_size": item.get("session_size"),
        "devin_mode": item.get("devin_mode"),
        "url": item.get("url") if http(item.get("url")) else None,
        "origin": item.get("origin"),
        "parent_session_id": item.get("parent_session_id"),
        "child_session_ids": [c for c in item.get("child_session_ids") or [] if isinstance(c, str)],
        "tags": [t for t in item.get("tags") or [] if isinstance(t, str)],
    }


def load(path=CLOUD_CACHE_PATH):
    """(sessions by id, last_sync, error) from .cache/cloud_sessions.json."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        sessions = {str(k): v for k, v in (data.get("sessions") or {}).items()
                    if isinstance(v, dict)}
        return sessions, data.get("last_sync"), data.get("error")
    except (OSError, ValueError, AttributeError):
        return {}, None, None


def _lock_file(fd):
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _save_sync(path, items, error, lock_timeout=5.0):
    """Apply a fetch under _lock, serializing disk read/modify/write with the sampler."""
    path = Path(path)
    lock = path.with_suffix(".lock")
    deadline = time.monotonic() + lock_timeout
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        fd = None
    ok, locked = False, False
    try:
        while fd is not None:
            try:
                _lock_file(fd)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        if locked:
            # Another process may have recorded ACUs since our last fetch.
            # Even a failed fetch must preserve its last-good session list.
            sessions, stamp, _ = load(path)
            if stamp is not None and stamp >= (_mem["last_sync"] or 0):
                _mem.update(sessions=sessions, last_sync=stamp)
        # Keep serving fresh results in memory even if persistence is unavailable.
        if error is None:
            stamp = int(time.time())
            prev = _mem["sessions"]
            _mem["sessions"] = {
                str(i["session_id"]): normalize(i, prev.get(str(i["session_id"])), stamp)
                for i in items if isinstance(i, dict) and i.get("session_id")}
            _mem["last_sync"] = stamp
        _mem["error"] = error
        if locked:
            payload = {k: _mem[k] for k in ("last_sync", "error", "sessions")}
            try:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(payload), encoding="utf-8")
                tmp.replace(path)
                ok = True
            except OSError:
                pass
    finally:
        if fd is not None:
            os.close(fd)
    if not ok:
        try:
            print(f"cloud_sessions: could not save {path}", file=sys.stderr)
        except Exception:
            pass
    return ok


def status():
    """Sync-state for the /api/data `cloud` field and the header badge."""
    with _lock:
        return {"enabled": configured(), "last_sync": _mem["last_sync"],
                "error": _mem["error"], "sessions": len(_mem["sessions"] or {})}


def entries(path=CLOUD_CACHE_PATH):
    """{'cloud:<sid>': entry} for merging into the sessions dict — keys are
    src-prefixed like the local sources so ids can't collide."""
    with _lock:
        if _mem["sessions"] is None:
            _mem["sessions"], _mem["last_sync"], _mem["error"] = load(path)
        return {f"cloud:{sid}": s for sid, s in _mem["sessions"].items()}


def sync(path=CLOUD_CACHE_PATH, force=False):
    """Fetch and persist cloud sessions, at most once per SYNC_TTL unless forced.
    A failed fetch keeps the last-good sessions and records the error instead.
    Never raises — callers get the status dict. The network fetch runs outside
    _lock so /api/data (status()) never stalls on a slow API; last_attempt is
    stamped up front so a second caller doesn't double-fetch in parallel."""
    with _lock:
        if _mem["sessions"] is None:
            _mem["sessions"], _mem["last_sync"], _mem["error"] = load(path)
        cfg = config()
        if not cfg:
            return status()
        now = time.time()
        if not force and _mem["last_sync"] and now - _mem["last_attempt"] < SYNC_TTL:
            return status()
        _mem["last_attempt"] = now
    error = None
    try:
        items = fetch_insights(cfg)
    except Exception as e:  # surfaced via cloud.error; last-good sessions stay
        items, error = None, str(e)
    with _lock:
        _save_sync(path, items, error)
        return status()


def _acu_at(snap, t):
    """Cumulative ACUs at t from sorted [t, acus] snapshots (step function).
    Before the first snapshot the earliest observed value is used, so deltas
    only count growth between observations — nothing is invented."""
    i = bisect.bisect_right([p[0] for p in snap], t) - 1
    return snap[i][1] if i >= 0 else snap[0][1]


def drain_estimates(samples, sessions, cost_fn, from_day=None, to_day=None, hidden=False):
    """Estimate cloud sessions' share of account-wide quota drain.

    Quota-% drops are account-wide while priced cost is local-only, so
    `server.allowance`'s denominator silently includes cloud drain. This mirrors
    its window rules and computes:

    - pct_per_acu: an empirical %-per-ACU rate, calibrated from windows with zero
      local cost (their whole drop is unattributed to local usage). None when no
      such window exists — cloud drain then can't be separated.
    - cloud_pct / adjusted_delta: the estimated cloud share of the weekly-% drop,
      and the delta minus it — used to exclude non-local drain from the
      allowance's denominator (local cost stays the numerator, so only spend
      attributable to local usage is priced).
    - per_session est_usd: when calibrated, ACU share of each capped cloud drop × implied $/%;
      otherwise the plan's fallback — each window's residual ($ value of the drop
      beyond local cost) split across cloud sessions ∝ ΔACU. Estimate only.

    Local cost follows the `hidden` flag; archived cloud sessions still count
    toward ΔACU (their drain is real)."""
    lo = int(datetime.fromisoformat(from_day).timestamp()) if from_day else None
    hi = int((datetime.fromisoformat(to_day) + timedelta(days=1)).timestamp()) if to_day else None
    ss = []
    for s in samples or []:
        row = (list(s) + [None] * 5)[:5]
        if isinstance(row[0], int) and (lo is None or row[0] >= lo) and (hi is None or row[0] < hi):
            ss.append(row)
    windows = []  # (t0, t1, weekly drop) — same rules as server.allowance
    for a, b in zip(ss, ss[1:]):
        if (a[2] is None or b[2] is None or a[4] is None or b[4] is None or a[4] != b[4]
                or not a[0] < b[0] < a[4] or a[2] - b[2] < 0):
            continue
        windows.append((a[0], b[0], a[2] - b[2]))
    out = {"windows": len(windows), "delta": 0, "local_cost": 0.0, "pct_per_acu": None,
           "cloud_pct": 0.0, "adjusted_delta": 0.0, "per_session": {},
           "residual_usd": 0.0, "unpriced_usage": 0, "method": None}
    if not windows:
        return out
    ends = [w[1] for w in windows]
    local, unpriced, dacu = [0.0] * len(windows), [0] * len(windows), {}
    for s in sessions.values():
        if s.get("src") == "cloud":
            snap = sorted((p for p in (s.get("acus_snap") or [])
                           if isinstance(p, (list, tuple)) and len(p) >= 2), key=lambda p: p[0])
            if snap:
                dacu[s["id"]] = [max(0.0, _acu_at(snap, t1) - _acu_at(snap, t0))
                                 for t0, t1, _ in windows]
            continue
        if s.get("hidden") and not hidden:
            continue
        for b in s.get("daily") or []:
            for u in b.get("usage") or []:
                at = u.get("at")
                i = bisect.bisect_left(ends, at) if isinstance(at, (int, float)) else len(windows)
                if i == len(windows) or not windows[i][0] < at:
                    continue
                _, usd = cost_fn(b["model"], u, u.get("long"))
                if usd is not None:
                    local[i] += usd
                else:
                    unpriced[i] += 1
    used, delta = sum(local), sum(w[2] for w in windows)
    implied = used / delta if delta else None  # $ per 1% drain (the allowance assumption)
    tot = [sum(ds[i] for ds in dacu.values()) for i in range(len(windows))]
    # Calibration needs a drain that is 100% unexplained by local usage — a window
    # with unpriced local requests can't certify that, so it must not calibrate
    # (its drain might be local, not cloud; counting it as cloud inflates ppa
    # and would bias the allowance value HIGH).
    cal = [(windows[i][2], tot[i]) for i in range(len(windows))
           if local[i] == 0 and unpriced[i] == 0 and tot[i] > 0]
    cal_acu = sum(t for _, t in cal)
    ppa = sum(d for d, _ in cal) / cal_acu if cal_acu > 0 else None
    cloud_pct_w = [min(windows[i][2], tot[i] * ppa) if ppa else 0.0 for i in range(len(windows))]
    cloud_pct = sum(cloud_pct_w)
    adjusted = delta - cloud_pct
    implied_adj = used / adjusted if adjusted > 0 else implied
    per_session, residual = {}, 0.0
    for sid, ds in dacu.items():
        est = pct = 0.0
        for i, w in enumerate(windows):
            if ds[i] <= 0 or tot[i] <= 0:
                continue
            if ppa:
                share = cloud_pct_w[i] * ds[i] / tot[i]
                est += share * (implied_adj or 0)
                pct += share
            elif implied:
                est += max(0.0, w[2] * implied - local[i]) * ds[i] / tot[i]
        if any(ds):
            per_session[sid] = {"dacu": round(sum(ds), 4),
                                "pct": round(pct, 4) if ppa else None,
                                "est_usd": round(est, 4)}
            residual += est
    out.update(delta=delta, local_cost=used, pct_per_acu=ppa,
               cloud_pct=round(cloud_pct, 4), adjusted_delta=round(adjusted, 4),
               per_session=per_session, residual_usd=round(residual, 4),
               unpriced_usage=sum(unpriced),
               method="empirical" if ppa else ("residual" if implied else None))
    return out
