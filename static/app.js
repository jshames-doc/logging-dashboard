const $ = (id) => document.getElementById(id);
const COLS = [
  ["created", "Started"], ["last_activity", "Last activity"], ["title", "Session"], ["workspace", "Workspace"],
  ["src", "Source"], ["model", "Model"], ["messages", "Msgs"], ["tps", "TPS"], ["ttft", "TTFT"], ["input", "Input"], ["output", "Output"],
  ["cached", "Cached"], ["price", "Est. cost"], ["hit", "Cache hit"],
  ["status", "Status"], ["ondemand_usd", "Spend"], ["acus", "ACU"],
  ["quota_day", "Daily used"], ["quota_week", "Weekly used"],
];
const savedArr = (key) => { try { const v = JSON.parse(localStorage.getItem(key)); return Array.isArray(v) ? v : []; } catch { return []; } };
const savedObj = (key) => { try { const v = JSON.parse(localStorage.getItem(key)); return v && typeof v === "object" && !Array.isArray(v) ? v : {}; } catch { return {}; } };
const COL_KEYS = new Set(COLS.map(([k]) => k));
const initOrder = savedArr("ledger.colOrder").filter((k) => COL_KEYS.has(k));
initOrder.push(...COLS.map(([k]) => k).filter((k) => !initOrder.includes(k)));
const state = { rows: [], sortKey: "created", asc: false, multi: new Map(), models: new Set(), limit: 2000,
  quota: null, runway: null, runwayReceivedAt: 0, runwaySig: "",
  hiddenCols: new Set(savedArr("ledger.cols").filter((k) => COL_KEYS.has(k))), colOrder: initOrder,
  colWidths: Object.fromEntries(Object.entries(savedObj("ledger.colWidths")).filter(([k, v]) => COL_KEYS.has(k) && +v > 0)),
  widthSeeded: false };
const fmt = new Intl.NumberFormat();
const compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
const fmtPrice = (p) => p >= 1000 ? "$" + compact.format(p) : p >= 1 ? "$" + p.toFixed(2) : p >= 0.0001 ? "$" + p.toFixed(4) : p > 0 ? "<$0.0001" : "$0";
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const base = (p) => (p || "").split(/[\\/]/).filter(Boolean).pop() || p || "—";
const sameDay = (a, b) => new Date(a * 1000).toDateString() === new Date(b * 1000).toDateString();
const mdShort = (d) => d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
const dt = (s) => {
  const d = new Date(s * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getDate())}/${p(d.getMonth() + 1)}/${p(d.getFullYear() % 100)}<small>${d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}</small>`;
};
const dayStart = (v) => (v ? new Date(v + "T00:00:00").getTime() / 1000 : null);
const sessionKey = (r) => JSON.stringify([r.src || "", r.id]);
const fmtTtft = (ms) => ms == null ? "—" : ms >= 10000 ? (ms / 1000).toFixed(1) + "s" : ms >= 1000 ? (ms / 1000).toFixed(2) + "s" : Math.round(ms) + "ms";

function filtered() {
  const q = $("q").value.trim().toLowerCase();
  const ws = $("f-ws").value, hidden = $("f-hidden").checked;
  const from = dayStart($("f-from").value), to = dayStart($("f-to").value);
  return state.rows.filter((r) =>
    (hidden || !r.hidden) &&
    (!state.models.size || state.models.has(r.model)) &&
    (!ws || r.workspace === ws) &&
    (from == null || r.last_activity >= from) &&
    (to == null || r.created < to + 86400) &&
    (!q || `${r.title} ${r.id} ${r.workspace} ${r.src} ${r.model}`.toLowerCase().includes(q)));
}

const quotaUsed = (v) => v == null ? null : 100 - Math.round(Math.max(0, Math.min(100, v)));
const fmtQuota = (v) => v == null ? "—" : quotaUsed(v) + "%";
const quotaSortKeys = new Set(["quota_day", "quota_week"]);
const sortValue = (r, k) => quotaSortKeys.has(k) ? quotaUsed(r[k]) : r[k];

function sorted(rows) {
  const k = state.sortKey, dir = state.asc ? 1 : -1;
  return rows.sort((a, b) => {
    const x = sortValue(a, k), y = sortValue(b, k);
    const c = x == null ? (y == null ? 0 : 1) : y == null ? -1 : typeof x === "number" ? x - y : String(x).localeCompare(String(y));
    return (c || a.created - b.created) * dir;
  });
}

const card = (lbl, val, sub, sw = "", i = 0) =>
  `<div class="card" style="animation-delay:${i * 60}ms"><div class="lbl">${sw ? `<i class="sw ${sw}"></i>` : ""}${lbl}</div><div class="val">${val}</div>${sub ? `<div class="sub">${sub}</div>` : ""}</div>`;

function renderTotals(rows) {
  const t = rows.reduce((a, r) => ({ input: a.input + r.input, output: a.output + r.output, cached: a.cached + r.cached, messages: a.messages + r.messages, price: a.price + (r.price || 0), gen_ms: a.gen_ms + (r.gen_ms || 0), tps_output: a.tps_output + (r.tps_output || 0), ttft_sum: a.ttft_sum + (r.ttft_sum || 0), ttft_n: a.ttft_n + (r.ttft_n || 0) }),
    { input: 0, output: 0, cached: 0, messages: 0, price: 0, gen_ms: 0, tps_output: 0, ttft_sum: 0, ttft_n: 0 });
  const sessions = new Set(rows.map(sessionKey)).size;
  const hit = t.input + t.cached ? (t.cached / (t.input + t.cached)) * 100 : 0;
  $("totals").innerHTML = [
    card("Sessions", fmt.format(sessions), "", "", 0),
    card("Responses", compact.format(t.messages), "", "", 1),
    card("Input", compact.format(t.input), "", "in", 2),
    card("Output", compact.format(t.output), "", "out", 3),
    card("Avg TPS", t.gen_ms ? (t.tps_output * 1000 / t.gen_ms).toFixed(1) : "—", "", "", 4),
    card("Avg TTFT", t.ttft_n ? fmtTtft(t.ttft_sum / t.ttft_n) : "—", "", "", 4),
    card("Cached", compact.format(t.cached), "", "ca", 5),
    card("Cache hit", `${hit.toFixed(1)}%`, "", "", 6),
    card("Est. cost", t.price ? fmtPrice(t.price) : "—", "", "", 7),
  ].join("");
}

const hitPct = (r) => (r.input + r.cached ? (r.cached / (r.input + r.cached)) * 100 : null);

const CELLS = {
  created: (r) => `<td class="dt">${dt(r.created)}</td>`,
  last_activity: (r) => `<td class="dt">${dt(r.last_activity)}</td>`,
  title: (r) => `<td class="sess"><div class="t">${esc(r.title || "Untitled")}${r.hidden ? `<span class="tag">${r.src === "cloud" ? "archived" : "hidden"}</span>` : ""}</div></td>`,
  workspace: (r) => `<td class="ws" title="${esc(r.workspace)}">${esc(base(r.workspace))}</td>`,
  src: (r) => `<td class="src">${esc(r.src || "—")}</td>`,
  model: (r) => {
    const sessCreated = r.sess_created ?? r.created;
    let tag = "";
    if (r.model !== "—" && !sameDay(r.first, sessCreated)) {
      tag = `<span class="tag cont" title="Continued activity — this session began ${esc(new Date(sessCreated * 1000).toLocaleString())}">cont. from ${mdShort(new Date(sessCreated * 1000))}</span>`;
    }
    return `<td class="model" title="Used ${esc(new Date(r.first * 1000).toLocaleString())} → ${esc(new Date(r.last * 1000).toLocaleString())}">${esc(r.model)}${tag}</td>`;
  },
  messages: (r) => `<td class="num">${fmt.format(r.messages)}</td>`,
  input: (r) => `<td class="num in">${fmt.format(r.input)}</td>`,
  output: (r) => `<td class="num out">${fmt.format(r.output)}</td>`,
  tps: (r) => `<td class="num" title="Output tokens ÷ generation time (token-weighted)">${r.tps == null ? "—" : r.tps.toFixed(1)}</td>`,
  ttft: (r) => `<td class="num" title="Avg time to first token over ${fmt.format(r.ttft_n || 0)} measured request${(r.ttft_n || 0) === 1 ? "" : "s"}">${fmtTtft(r.ttft)}</td>`,
  cached: (r) => `<td class="num ca">${fmt.format(r.cached)}</td>`,
  price: (r) => `<td class="num price" title="${esc(r.price_model || "no published rate")}">${r.price == null ? "—" : fmtPrice(r.price)}</td>`,
  hit: (r) => `<td class="num">${r.hit == null ? "—" : r.hit.toFixed(1) + "%"}</td>`,
  status: (r) => {
    const v = r.status === "suspended" && r.status_detail ? `${r.status}: ${r.status_detail}` : (r.status_detail || r.status);
    if (!v) return `<td class="num">—</td>`;
    const cls = /finish/.test(v) ? "done" : /error|fail|exceed|declin|quota|credit|expired/.test(v) ? "bad" : /wait|inactiv|request|suspend/.test(v) ? "wait" : "run";
    return `<td class="stt" title="${esc(v)}"><span class="st ${cls}">${esc(v)}</span></td>`;
  },
  ondemand_usd: (r) => {
    if (r.src !== "cloud") return `<td class="num">—</td>`;
    const est = r.est_drain ? ` <span class="est" title="Estimated share of the account quota drop attributed to this session — not a bill">~${fmtPrice(r.est_drain)}</span>` : "";
    const main = r.ondemand_usd == null ? `<span title="Not reported on this plan">—</span>`
      : r.ondemand_usd === 0 ? `<span title="Fully within quota — no on-demand spend">$0</span>`
      : `<span title="On-demand USD spend (excludes child sessions)">${fmtPrice(r.ondemand_usd)}</span>`;
    return `<td class="num spend">${main}${est}</td>`;
  },
  acus: (r) => `<td class="num" title="ACUs consumed — priced per order form, no public $ rate">${r.acus == null ? "—" : fmt.format(r.acus)}</td>`,
  quota_day: (r) => `<td class="num" title="${esc(quotaTitle(r, "daily"))}">${fmtQuota(r.quota_day)}</td>`,
  quota_week: (r) => `<td class="num" title="${esc(quotaTitle(r, "weekly"))}">${fmtQuota(r.quota_week)}</td>`,
};

function quotaTitle(r, which) {
  const label = which === "daily" ? "Daily" : "Weekly";
  const v = which === "daily" ? r.quota_day : r.quota_week;
  if (v != null && r.quota_t != null)
    return `${label} quota used · sampled ${new Date(r.quota_t * 1000).toLocaleString()}`;
  if (r.quota_t != null)
    return `${label} quota unknown · the last sample before this listing ended (${new Date(r.quota_t * 1000).toLocaleString()}) predates a quota reset`;
  const q = state.quota;
  if (q && q.error) return `Quota unavailable: ${q.error}`;
  return `No ${label.toLowerCase()} quota sample at or before this listing's end`;
}

/* quota runway widget: countdowns use the server's `generated` clock plus
   elapsed client time, so a skewed client clock can't corrupt them. */
const rwDur = (s) => {
  s = Math.max(0, Math.round(s));
  if (s < 60) return "<1m";
  if (s < 3600) return `${Math.round(s / 60)}m`;
  const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
  return m >= 60 ? `${h + 1}h` : m ? `${h}h ${m}m` : `${h}h`;
};
const rwDurWords = (s) => {
  s = Math.round(s);
  if (s < 60) return "under a minute";
  if (s < 3600) { const m = Math.round(s / 60); return `${m} minute${m === 1 ? "" : "s"}`; }
  const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
  return `${h} hour${h === 1 ? "" : "s"}${m ? ` ${m} minutes` : ""}`;
};
const rwAgo = (s) => (s < 45 ? "just now" : s < 3600 ? `${Math.round(s / 60)} min ago` : `${rwDur(s)} ago`);
const rwClock = (t) => new Date(t * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
const rwNow = () => (state.runway.generated || Date.now() / 1000) + (Date.now() - state.runwayReceivedAt) / 1000;

function runwayCardHTML(name, c, now) {
  const remaining = c.remaining == null ? null : Math.round(Math.min(100, Math.max(0, c.remaining)));
  const pct = remaining == null ? null : 100 - remaining;
  const cls = remaining == null || remaining <= 0 ? "empty" : remaining < 20 ? "low" : remaining <= 50 ? "warn" : "good";
  const resetLine = c.reset == null ? "Reset time unknown"
    : c.reset <= now ? "Reset time passed — waiting for a fresh sample"
    : `Resets in ${rwDur(c.reset - now)} · ${rwClock(c.reset)}`;
  const exhaustIn = c.exhausts_at == null ? null : Math.max(0, c.exhausts_at - now);
  const aria = pct == null ? 'aria-valuetext="Quota unknown"'
    : `aria-valuenow="${pct}" aria-valuetext="${pct} percent used${c.status === "ok" && exhaustIn ? `; projected to run out in ${rwDurWords(exhaustIn)}` : ""}"`;
  return `<div class="runway-card">
    <div class="rw-top"><span class="rw-lbl">${name[0].toUpperCase() + name.slice(1)} quota used</span><span class="rw-val">${pct == null ? "—" : `${pct}%`}</span></div>
    <div class="meter ${cls}" role="meter" aria-valuemin="0" aria-valuemax="100" ${aria}><i style="width:${pct || 0}%"></i></div>
    <div class="rw-reset">${resetLine}</div>
  </div>`;
}

/* Cards are <button>s opening the quota-history dialog. Their nodes are
   built once and only their contents updated, because the ping/30s tick
   refreshes would otherwise destroy a focused trigger. The innerHTML path
   below is a fallback for the DOM-less unit-test harness. */
const rwCards = {};
let rwNoteEl = null;

function runwayCardEl(name) {
  if (rwCards[name]) return rwCards[name];
  const el = document.createElement("button");
  el.type = "button";
  el.className = "runway-card";
  el.title = "Show quota history";
  const top = document.createElement("div");
  top.className = "rw-top";
  const lbl = document.createElement("span");
  lbl.className = "rw-lbl";
  lbl.textContent = `${name[0].toUpperCase() + name.slice(1)} quota used`;
  const val = document.createElement("span");
  val.className = "rw-val";
  top.appendChild(lbl);
  top.appendChild(val);
  const meter = document.createElement("div");
  meter.className = "meter";
  meter.setAttribute("role", "meter");
  meter.setAttribute("aria-valuemin", "0");
  meter.setAttribute("aria-valuemax", "100");
  const bar = document.createElement("i");
  meter.appendChild(bar);
  const reset = document.createElement("div");
  reset.className = "rw-reset";
  el.appendChild(top);
  el.appendChild(meter);
  el.appendChild(reset);
  el.addEventListener("click", () => openQuotaHistory(name, el));
  return (rwCards[name] = { el, val, meter, bar, reset });
}

function updateRunwayCard(card, c, now) {
  const remaining = c.remaining == null ? null : Math.round(Math.min(100, Math.max(0, c.remaining)));
  const pct = remaining == null ? null : 100 - remaining;
  card.val.textContent = pct == null ? "—" : `${pct}%`;
  card.meter.className = `meter ${remaining == null || remaining <= 0 ? "empty" : remaining < 20 ? "low" : remaining <= 50 ? "warn" : "good"}`;
  card.bar.style.width = `${pct || 0}%`;
  const exhaustIn = c.exhausts_at == null ? null : Math.max(0, c.exhausts_at - now);
  if (pct == null) {
    card.meter.removeAttribute("aria-valuenow");
    card.meter.setAttribute("aria-valuetext", "Quota unknown");
  } else {
    card.meter.setAttribute("aria-valuenow", String(pct));
    card.meter.setAttribute("aria-valuetext", `${pct} percent used${c.status === "ok" && exhaustIn ? `; projected to run out in ${rwDurWords(exhaustIn)}` : ""}`);
  }
  card.reset.textContent = c.reset == null ? "Reset time unknown"
    : c.reset <= now ? "Reset time passed — waiting for a fresh sample"
    : `Resets in ${rwDur(c.reset - now)} · ${rwClock(c.reset)}`;
}

function setRunway(r) {
  if (!r || typeof r !== "object") return;
  const same = state.runway && JSON.stringify(state.runway) === JSON.stringify(r);
  state.runway = r;
  state.runwayReceivedAt = Date.now();
  if (!same) renderRunway();
}

function renderRunway() {
  const el = $("runway"), r = state.runway;
  if (!r) { el.hidden = true; return; }
  const now = rwNow();
  const counters = [["daily", r.daily], ["weekly", r.weekly]].filter(([, c]) => c && typeof c === "object");
  const usable = counters.filter(([, c]) => c.status !== "unknown");
  if (r.error && !usable.length) {
    el.innerHTML = `<div class="runway-note">Quota unavailable — ${esc(r.error)}</div>`;
    el.hidden = false;
    return;
  }
  if (!usable.length) {
    if (r.plan) {
      el.innerHTML = `<div class="runway-note">Quota is not reported on this plan.</div>`;
      el.hidden = false;
    } else {
      el.innerHTML = "";
      el.hidden = true;
    }
    return;
  }
  if (typeof document.createElement === "function") {
    const names = counters.map(([n]) => n);
    for (const n of Object.keys(rwCards))
      if (!names.includes(n)) { rwCards[n].el.remove(); delete rwCards[n]; }
    for (const [n, c] of counters) {
      const card = runwayCardEl(n);
      updateRunwayCard(card, c, now);
      el.appendChild(card.el);  // re-append keeps daily → weekly order
    }
    if (r.error) {
      if (!rwNoteEl) { rwNoteEl = document.createElement("div"); rwNoteEl.className = "runway-note"; }
      rwNoteEl.textContent = `Quota fetch failed — showing the last sample from ${r.history && r.history.newest ? rwAgo(now - r.history.newest) : "earlier"}.`;
      el.appendChild(rwNoteEl);
    } else if (rwNoteEl) rwNoteEl.remove();
  } else {
    el.innerHTML = counters.map(([n, c]) => runwayCardHTML(n, c, now)).join("") +
      (r.error ? `<div class="runway-note">Quota fetch failed — showing the last sample from ${r.history && r.history.newest ? rwAgo(now - r.history.newest) : "earlier"}.</div>` : "");
  }
  el.hidden = false;
  const sig = counters.map(([n, c]) => `${n}:${c.status}`).join(",");
  if (sig !== state.runwaySig)
    $("runway-status").textContent = counters.map(([n, c]) => `${n} quota ${c.status}`).join("; ");
  state.runwaySig = sig;
}

/* quota history dialog: per-date bars for the daily or weekly counter. The
   response carries both counters, so switching mode never refetches — only
   opening the dialog or changing the range does. */
const qh = { mode: "daily", data: null, loading: false, error: null, seq: 0, opener: null };
const qhISODate = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const qhClock = (t) => new Date(t * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
const qhDay = (s) => mdShort(new Date(s + "T00:00:00"));

function openQuotaHistory(mode, opener) {
  qh.mode = mode === "weekly" ? "weekly" : "daily";
  qh.opener = opener || null;
  const today = new Date();
  $("qh-from").value = qhISODate(new Date(today.getFullYear(), today.getMonth(), today.getDate() - 6));
  $("qh-to").value = qhISODate(today);
  if (!$("quota-history").open) $("quota-history").showModal();
  renderQuotaHistory();
  loadQuotaHistory();
}

async function loadQuotaHistory() {
  const seq = ++qh.seq;
  qh.loading = true;
  qh.error = null;
  renderQuotaHistory();
  const p = new URLSearchParams();
  if ($("qh-from").value) p.set("from", $("qh-from").value);
  if ($("qh-to").value) p.set("to", $("qh-to").value);
  try {
    const d = await (await fetch("/api/quota-history?" + p)).json();
    if (seq !== qh.seq) return;
    if (d.error) { qh.error = d.error; qh.data = null; }
    else qh.data = d;
  } catch (e) {
    if (seq !== qh.seq) return;
    qh.error = e.message || "request failed";
  } finally {
    if (seq === qh.seq) { qh.loading = false; renderQuotaHistory(); }
  }
}

function renderQuotaHistory() {
  const d = qh.data, days = d && d.days || [];
  const today = d && d.today || qhISODate(new Date());
  $("qh-daily").classList.toggle("on", qh.mode === "daily");
  $("qh-weekly").classList.toggle("on", qh.mode === "weekly");
  $("qh-title").innerHTML = `${qh.mode === "daily" ? "Daily" : "Weekly"} <em>quota used</em>`;
  $("qh-scope").textContent = qh.mode === "daily"
    ? "Last valid sample of each local date — observations, not end-of-day totals."
    : "Last valid sample of each date — the weekly counter resets on the provider's schedule, not on Monday.";
  $("qh-next").disabled = !$("qh-to").value || $("qh-to").value >= today;
  $("qh-apply").disabled = qh.loading;
  const note = $("qh-note"), plot = $("qh-plot"), x = $("qh-x"), meta = $("qh-meta");
  if (qh.loading) {
    plot.innerHTML = ""; x.innerHTML = ""; meta.textContent = "";
    note.textContent = "Loading quota history…";
    note.hidden = false;
    return;
  }
  if (qh.error) {
    plot.innerHTML = ""; x.innerHTML = ""; meta.textContent = "";
    note.textContent = `Quota history unavailable: ${qh.error}`;
    note.hidden = false;
    return;
  }
  const covered = days.filter((day) => day[qh.mode] && day[qh.mode].used != null).length;
  plot.innerHTML = days.map((day) => {
    const c = day[qh.mode] || {}, isToday = day.date === today;
    const parts = [];
    if (c.used != null) {
      parts.push(`${c.used}% used`);
      if (c.sampled_at) parts.push(`sampled ${qhClock(c.sampled_at)}`);
    } else if (c.observed_at) {
      parts.push(`no valid sample — the day's last sample ${qhClock(c.observed_at)} predates a reset`);
    } else parts.push("no sample");
    if (c.reset_at != null) parts.push(`${qh.mode} quota reset at ${qhClock(c.reset_at)}`);
    if (c.prev_used != null) parts.push(`previous cycle closed near ${c.prev_used}% used`);
    if (isToday) parts.push("today — partial day");
    const aria = `${qhDay(day.date)}: ${parts.join("; ")}`;
    const cls = `qh-col${isToday ? " today" : ""}${c.used == null ? " miss" : ""}${c.reset_at != null ? " rst" : ""}`;
    const bar = c.used == null
      ? `<span class="qh-none" aria-hidden="true">—</span>`
      : `<div class="qh-bar${c.used === 0 ? " zero" : ""}" style="height:${Math.max(0, Math.min(100, c.used))}%"></div>` +
        (c.used === 0 ? `<span class="qh-zerolab" aria-hidden="true">0%</span>` : "");
    return `<div class="${cls}" tabindex="0" role="img" title="${esc(aria)}" aria-label="${esc(aria)}">` +
      (c.reset_at != null ? `<span class="qh-rmark" aria-hidden="true">↻</span>` : "") + bar + `</div>`;
  }).join("");
  const step = Math.ceil(days.length / 12);
  x.innerHTML = days.map((day, i) =>
    `<span title="${esc(day.date)}">${day.date === today ? "today" : i % step === 0 ? esc(qhDay(day.date)) : ""}</span>`).join("");
  $("qh-legend").innerHTML =
    `<span class="lg"><i class="qh-sw"></i>% used</span>` +
    `<span class="lg"><i class="qh-sw miss"></i>no sample</span>` +
    `<span class="lg"><span class="qh-rmark">↻</span> reset day</span>`;
  const cov = d && d.coverage || {};
  meta.textContent = days.length
    ? `${cov.samples || 0} samples recorded${cov.first && cov.last ? ` · ${mdShort(new Date(cov.first * 1000))} → ${mdShort(new Date(cov.last * 1000))}` : ""}`
    : "";
  if (!days.length) {
    note.textContent = "No quota history yet — samples accrue while the dashboard is open and from the scheduled sampler.";
    note.hidden = false;
  } else if (!covered) {
    note.textContent = `No valid ${qh.mode} samples in this range — bars show observations only; widen the dates or wait for more usage.`;
    note.hidden = false;
  } else note.hidden = true;
}

function qhShiftRange(n) {
  const parse = (v) => (v ? new Date(v + "T00:00:00") : null);
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  let f = parse($("qh-from").value) || new Date(today.getFullYear(), today.getMonth(), today.getDate() - 6);
  let t = parse($("qh-to").value) || today;
  const span = t - f;
  f = new Date(f.getFullYear(), f.getMonth(), f.getDate() + n);
  t = new Date(t.getFullYear(), t.getMonth(), t.getDate() + n);
  if (t > today) { t = today; f = new Date(t.getTime() - span); }
  $("qh-from").value = qhISODate(f);
  $("qh-to").value = qhISODate(t);
  loadQuotaHistory();
}

[["qh-daily", "daily"], ["qh-weekly", "weekly"]].forEach(([id, m]) =>
  $(id).addEventListener("click", () => { if (qh.mode !== m) { qh.mode = m; renderQuotaHistory(); } }));
$("qh-apply").addEventListener("click", () => loadQuotaHistory());
["qh-from", "qh-to"].forEach((id) => $(id).addEventListener("keydown", (e) => { if (e.key === "Enter") loadQuotaHistory(); }));
$("qh-prev").addEventListener("click", () => qhShiftRange(-7));
$("qh-next").addEventListener("click", () => qhShiftRange(7));
$("qh-last7").addEventListener("click", () => {
  const today = new Date();
  $("qh-from").value = qhISODate(new Date(today.getFullYear(), today.getMonth(), today.getDate() - 6));
  $("qh-to").value = qhISODate(today);
  loadQuotaHistory();
});
$("qh-close").addEventListener("click", () => $("quota-history").close());
$("quota-history").addEventListener("click", (e) => e.target === $("quota-history") && $("quota-history").close());
$("quota-history").addEventListener("close", () => {
  if (qh.opener) qh.opener.focus();
  qh.opener = null;
});

/* Clear lives in the header actions; show it only while a filter is active */
function filtersActive() {
  return Boolean($("q").value.trim() || state.models.size || $("f-ws").value ||
    $("f-from").value || $("f-to").value || $("f-hidden").checked);
}
function updateClearBtn() { $("clear").hidden = !filtersActive(); }

function render() {
  const rows = sorted(filtered());
  updateClearBtn();
  renderTotals(rows);
  $("empty").hidden = rows.length > 0;
  const shown = rows.slice(0, state.limit);
  const cols = state.colOrder.filter((k) => !state.hiddenCols.has(k));
  stampCols();
  $("rows").innerHTML = shown.map((r, i) => {
    const n = state.multi.get(sessionKey(r));
    return `
    <tr data-session-id="${esc(r.id)}" data-session-src="${esc(r.src || "")}" tabindex="0" aria-haspopup="dialog" title="${n ? `One of ${n} listings for this session — ` : ""}Double-click or press Enter to view session details" class="${r.hidden ? "hidden-row" : ""} ${n ? "multi" : ""}" style="animation-delay:${Math.min(i, 30) * 12}ms">${cols.map((k) => CELLS[k](r)).join("")}</tr>`;
  }).join("");
  const rest = rows.length - shown.length;
  $("more").hidden = !rest;
  if (rest)
    $("more").textContent = `Showing first ${fmt.format(shown.length)} of ${fmt.format(rows.length)} rows — click to show ${fmt.format(Math.min(state.limit, rest))} more, or narrow the filters`;
  document.querySelectorAll("thead th[data-k]").forEach((th) => {
    th.classList.toggle("sorted", th.dataset.k === state.sortKey);
    th.classList.toggle("asc", th.dataset.k === state.sortKey && state.asc);
  });
  // freeze the natural auto-layout widths once, then switch to fixed layout so
  // columns can be drag-resized; "title" stays widthless to absorb leftover space
  if (!state.widthSeeded && shown.length) {
    state.widthSeeded = true;
    if (!Object.keys(state.colWidths).length) {
      document.querySelectorAll("#tbl thead th[data-k]").forEach((th) => {
        if (!th.hidden && th.dataset.k !== "title") state.colWidths[th.dataset.k] = Math.round(th.getBoundingClientRect().width);
      });
      stampCols();
    }
  }
  saveView();
}

/* table filters + sort persist in the URL hash so views survive reload and can be bookmarked;
   sort additionally persists in localStorage so it sticks across sessions with no hash */
function saveView() {
  try { localStorage.setItem("ledger.sort", JSON.stringify({ k: state.sortKey, asc: state.asc })); } catch {}
  try {
    const p = [];
    const put = (k, v) => p.push(`${k}=${encodeURIComponent(v)}`);
    if ($("q").value.trim()) put("q", $("q").value.trim());
    if (state.models.size) put("models", JSON.stringify([...state.models]));
    if ($("f-ws").value) put("ws", $("f-ws").value);
    if ($("f-from").value) put("from", $("f-from").value);
    if ($("f-to").value) put("to", $("f-to").value);
    if ($("f-hidden").checked) put("hidden", "1");
    if (state.sortKey !== "created" || state.asc) {
      put("sort", state.sortKey);
      if (state.asc) put("asc", "1");
    }
    history.replaceState(null, "", p.length ? "#" + p.join("&") : location.pathname + location.search);
  } catch {}
}

let viewLoaded = false;

function applyView() {
  let h;
  try { h = location.hash.slice(1); } catch { h = ""; }
  const p = {};
  for (const kv of h.split("&")) {
    const i = kv.indexOf("=");
    if (i < 1) continue;
    try { p[kv.slice(0, i)] = decodeURIComponent(kv.slice(i + 1)); } catch {}
  }
  if (p.q != null) $("q").value = p.q;
  if (p.from) $("f-from").value = p.from;
  if (p.to) $("f-to").value = p.to;
  $("f-hidden").checked = p.hidden === "1";
  if (p.models) {
    try {
      const avail = new Set(state.rows.map((r) => r.model));
      state.models = new Set(JSON.parse(p.models).filter((m) => avail.has(m)));
      updateModelFilter();
    } catch {}
  }
  if (p.ws) {
    $("f-ws").value = p.ws;
    if ($("f-ws").value !== p.ws) $("f-ws").value = "";  // workspace no longer in the data
  }
  if (p.sort && COLS.some(([k]) => k === p.sort)) {
    state.sortKey = p.sort;
    state.asc = p.asc === "1";
  } else {
    try {
      const s = JSON.parse(localStorage.getItem("ledger.sort"));
      if (s && COLS.some(([k]) => k === s.k)) { state.sortKey = s.k; state.asc = !!s.asc; }
    } catch {}
  }
}

let sessionOpener = null;
const xray = { key: null, id: "", src: "", turns: null, error: null, loading: false, view: "summary",
  seq: 0, expanded: new Set(), cloud: false };

const detail = (label, value, cls = "") => `<div class="${cls}"><dt>${label}</dt><dd>${value}</dd></div>`;
const stat = (label, value, cls = "", title = "") =>
  `<div class="session-stat ${cls}"${title ? ` title="${esc(title)}"` : ""}><div class="lbl">${label}</div><div class="val">${value}</div></div>`;

function openSessionDetails(opener) {
  sessionOpener = opener;
  if (opener) opener.focus();
  if (!$("session-details").open) $("session-details").showModal();
}

/* Cloud sessions have no token metrics, so the dialog swaps the model/token
   stats for API-reported status, PRs, on-demand spend, ACUs and the ~est.
   quota-drain attribution. */
function showCloudSession(session, opener) {
  xray.cloud = true;
  xray.key = null;
  xray.turns = null;
  xray.error = null;
  xray.loading = false;
  xray.seq++;
  $("session-views").hidden = true;
  setSessionView("summary");
  const status = [session.status, session.status_detail].filter(Boolean).join(" · ") || "—";
  const prs = (session.pull_requests || []).filter((p) => p && p.pr_url).map((p) =>
    `<a href="${esc(p.pr_url)}" target="_blank" rel="noopener">${esc(p.pr_url.replace(/^https?:\/\//, ""))}</a>${p.pr_state ? ` <span class="tag">${esc(p.pr_state)}</span>` : ""}`);
  $("session-title").textContent = session.title || "Untitled";
  $("session-scope").textContent = "Devin Cloud session — status and spend reported by the v3 API; no token metrics exist, so usage can't be priced.";
  $("session-meta").innerHTML = [
    detail("Session ID", esc(session.id)),
    detail("Status", esc(status)),
    detail("Visibility", session.hidden ? "Archived" : "Visible"),
    detail("Source", "cloud"),
    detail("Created", dt(session.sess_created ?? session.created), "dt"),
    detail("Last activity", dt(session.sess_last ?? session.last_activity), "dt"),
    detail("Repository", esc(session.workspace || "—"), "wide"),
    detail("Devin", session.url ? `<a href="${esc(session.url)}" target="_blank" rel="noopener">Open in app.devin.ai</a>` : "—"),
    detail("Origin", esc(session.origin || "—")),
    detail("Mode", esc(session.devin_mode || "—")),
    ...(session.parent_session_id ? [detail("Parent session", esc(session.parent_session_id))] : []),
    ...(prs.length ? [detail("Pull requests", prs.join("<br>"), "wide")] : []),
  ].join("");
  $("session-stats").innerHTML = [
    stat("On-demand spend", session.ondemand_usd == null ? "—" : fmtPrice(session.ondemand_usd), "",
         session.ondemand_usd == null ? "Not reported on this plan" : "USD overage excluding child sessions"),
    stat("Est. quota drain", session.est_drain ? "~" + fmtPrice(session.est_drain) : "—", "",
         "Share of the account quota drop attributed to this session — estimate, not a bill"),
    stat("ACUs", session.acus == null ? "—" : fmt.format(session.acus), "ca",
         "Agent Compute Units — priced per order form, no public $ rate"),
    stat("Devin messages", session.num_devin_messages == null ? "—" : fmt.format(session.num_devin_messages)),
    stat("User messages", session.num_user_messages == null ? "—" : fmt.format(session.num_user_messages)),
    stat("Session size", esc(session.session_size || "—")),
    stat("Daily quota used", fmtQuota(session.quota_day), "", quotaTitle(session, "daily")),
    stat("Weekly quota used", fmtQuota(session.quota_week), "", quotaTitle(session, "weekly")),
  ].join("");
  $("session-breakdown").hidden = true;
  $("session-token-note").hidden = true;
  $("session-cost-note").textContent = "Cloud usage can't be priced — no token metrics are exposed by the API. On-demand spend is API-reported USD overage; ~est. drain is a quota-residual attribution and is never added to totals.";
  openSessionDetails(opener);
}

function showSession(id, src = "", opener = null) {
  const models = state.rows.filter((r) => r.id === id && (r.src || "") === src).sort((a, b) => a.first - b.first);
  if (!models.length) return;
  const session = models[0];
  if (session.src === "cloud") return showCloudSession(session, opener);
  xray.cloud = false;
  xray.key = JSON.stringify([src || "", id]);
  xray.id = id;
  xray.src = src || "";
  xray.turns = null;
  xray.error = null;
  xray.loading = false;
  xray.expanded = new Set();
  xray.seq++;
  $("session-views").hidden = false;
  setSessionView("summary");
  const latest = models.reduce((a, b) => (b.last > a.last ? b : a), models[0]);
  const totals = models.reduce((a, r) => ({
    messages: a.messages + r.messages, input: a.input + r.input,
    output: a.output + r.output, cached: a.cached + r.cached, gen_ms: a.gen_ms + (r.gen_ms || 0),
    tps_output: a.tps_output + (r.tps_output || 0), ttft_sum: a.ttft_sum + (r.ttft_sum || 0),
    ttft_n: a.ttft_n + (r.ttft_n || 0),
    price: a.price + (r.price ?? 0), priced: a.priced + (r.price != null ? 1 : 0),
  }), { messages: 0, input: 0, output: 0, cached: 0, gen_ms: 0, tps_output: 0, ttft_sum: 0, ttft_n: 0, price: 0, priced: 0 });
  const hit = totals.input + totals.cached ? totals.cached / (totals.input + totals.cached) * 100 : 0;
  const unpriced = models.length - totals.priced;
  $("session-breakdown").hidden = false;
  $("session-token-note").hidden = false;
  $("session-scope").textContent = "Full session usage across all models, regardless of table filters.";
  $("session-title").textContent = session.title || "Untitled";
  $("session-meta").innerHTML = [
    detail("Session ID", esc(session.id)),
    detail("Visibility", session.hidden ? "Hidden" : "Visible"),
    detail("Workspace", esc(session.workspace || "—"), "wide"),
    detail("Source", esc(session.src || "—")),
    detail("Created", dt(session.sess_created ?? session.created), "dt"),
    detail("Last activity", dt(session.sess_last ?? session.last_activity), "dt"),
  ].join("");
  $("session-stats").innerHTML = [
    stat("Responses", fmt.format(totals.messages)),
    stat("Input · includes cache write", fmt.format(totals.input), "in"),
    stat("Output", fmt.format(totals.output), "out"),
    stat("Avg TPS", totals.gen_ms ? (totals.tps_output * 1000 / totals.gen_ms).toFixed(1) : "—"),
    stat("Avg TTFT", totals.ttft_n ? fmtTtft(totals.ttft_sum / totals.ttft_n) : "—"),
    stat("Cached", fmt.format(totals.cached), "ca"),
    stat("Cache hit", `${hit.toFixed(1)}%`),
    stat("Daily quota used", fmtQuota(latest.quota_day), "", quotaTitle(latest, "daily")),
    stat("Weekly quota used", fmtQuota(latest.quota_week), "", quotaTitle(latest, "weekly")),
    stat(unpriced && totals.priced ? "Est. cost · partial" : "Est. cost", totals.priced ? fmtPrice(totals.price) : "—"),
  ].join("");
  $("session-models").innerHTML = models.map((r) => `
    <tr>
      <td>${esc(r.model)}</td>
      <td class="num">${fmt.format(r.messages)}</td>
      <td class="num in">${fmt.format(r.input)}</td>
      <td class="num">${fmt.format(r.cache_write || 0)}</td>
      <td class="num out">${fmt.format(r.output)}</td>
      <td class="num" title="Output tokens ÷ generation time (token-weighted)">${r.tps == null ? "—" : r.tps.toFixed(1)}</td>
      <td class="num" title="Avg time to first token">${fmtTtft(r.ttft)}</td>
      <td class="num ca">${fmt.format(r.cached)}</td>
      <td class="num price" title="${esc(r.price_model || "no published rate")}">${r.price == null ? "—" : fmtPrice(r.price)}</td>
      <td class="dt">${dt(r.first)}</td>
      <td class="dt">${dt(r.last)}</td>
    </tr>`).join("");
  $("session-cost-note").textContent = !totals.priced ? "No published rates for this session's models; cost is unavailable."
    : `${unpriced ? `Partial estimate: ${unpriced} model${unpriced === 1 ? "" : "s"} without published rates excluded. ` : ""}Estimated USD at configured model rates; not an invoice.`;
  openSessionDetails(opener);
}

function setSessionView(view) {
  const isXray = view === "xray" && !xray.cloud;
  xray.view = isXray ? "xray" : "summary";
  $("sx-summary").classList.toggle("on", !isXray);
  $("sx-xray").classList.toggle("on", isXray);
  $("session-meta").hidden = isXray;
  $("session-stats").hidden = isXray;
  $("session-breakdown").hidden = xray.cloud || isXray;
  $("session-xray").hidden = !isXray;
  if (isXray) loadXray();
}

async function loadXray() {
  if (!xray.key || xray.turns || xray.loading) return;
  const seq = ++xray.seq;
  xray.loading = true;
  xray.error = null;
  renderXray();
  try {
    const p = new URLSearchParams({ id: xray.id });
    if (xray.src) p.set("src", xray.src);
    const d = await (await fetch("/api/session?" + p)).json();
    if (seq !== xray.seq) return;
    if (d.error) { xray.error = d.error; xray.turns = null; }
    else xray.turns = Array.isArray(d.turns) ? d.turns : [];
  } catch (e) {
    if (seq !== xray.seq) return;
    xray.error = e.message || "request failed";
  } finally {
    if (seq === xray.seq) { xray.loading = false; renderXray(); }
  }
}

function xrayTurnRow(r, costliest) {
  const open = xray.expanded.has(r.n);
  const tags = [
    r.cache_break ? `<span class="tag brk" title="Cache read fell below half the previous same-model turn — invalidation or compaction re-wrote the prompt">cache break</span>` : "",
    r.long ? `<span class="tag lng" title="Prompt over 100K tokens — long-prompt pricing tier where the model has one">long</span>` : "",
    costliest && r.n === costliest.n ? `<span class="tag hot" title="Costliest turn in this session">top</span>` : "",
  ].join("");
  const t = new Date(r.at * 1000);
  const time = t.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const row = `<tr class="xray-row${open ? " open" : ""}" data-n="${r.n}" tabindex="0" aria-expanded="${open}">
    <td class="num">${r.n}${tags}</td>
    <td class="dt" title="${esc(t.toLocaleString())}">${esc(time)}</td>
    <td class="model">${esc(r.model)}</td>
    <td class="num in">${fmt.format(r.prompt)}</td>
    <td class="num ca">${r.hit == null ? "—" : r.hit.toFixed(1) + "%"}</td>
    <td class="num out">${fmt.format(r.output)}</td>
    <td class="num">${fmtTtft(r.ttft)}</td>
    <td class="num">${r.tps == null ? "—" : r.tps.toFixed(1)}</td>
    <td class="num price" title="${esc(r.price_model || "no published rate")}">${r.price == null ? "—" : fmtPrice(r.price)}</td>
    <td class="num price">${fmtPrice(r.cum)}</td>
  </tr>`;
  if (!open) return row;
  const metric = (label, value) => `<div><dt>${label}</dt><dd>${value}</dd></div>`;
  return row + `<tr class="xray-detail"><td colspan="10"><dl class="xray-metrics">
    ${metric("Request", esc(r.request_id || "—"))}
    ${metric("Input (non-cached)", fmt.format(r.input - r.cache_write))}
    ${metric("Cache write", fmt.format(r.cache_write))}
    ${metric("Cache read", fmt.format(r.cached))}
    ${metric("Output", fmt.format(r.output))}
    ${metric("TTFT", r.ttft == null ? "—" : fmt.format(r.ttft) + " ms")}
    ${metric("Total time", r.total == null ? "—" : fmt.format(r.total) + " ms")}
    ${metric("Generation time", r.gen_ms == null ? "—" : fmt.format(r.gen_ms) + " ms")}
    ${metric("Pricing", r.price_model ? `${r.long ? "long-prompt tier" : "base rates"} · ${esc(r.price_model)}` : "unpriced model")}
  </dl></td></tr>`;
}

function renderXray() {
  const note = $("xray-note"), chart = $("xray-chart");
  if (xray.loading) {
    $("xray-stats").innerHTML = "";
    $("xray-rows").innerHTML = "";
    chart.hidden = true;
    note.textContent = "Loading request timeline…";
    note.hidden = false;
    return;
  }
  const showMsg = (msg) => {
    $("xray-stats").innerHTML = "";
    $("xray-rows").innerHTML = "";
    chart.hidden = true;
    note.textContent = msg;
    note.hidden = false;
  };
  if (xray.error) return showMsg(`Request timeline unavailable: ${xray.error}`);
  const turns = xray.turns || [];
  if (!turns.length) return showMsg("No per-request metrics recorded for this session.");
  let cum = 0, unpriced = 0;
  const rows = turns.map((t, i) => {
    const prompt = t.input + t.cached;
    if (t.price == null) unpriced++;
    else cum += t.price;
    return { ...t, n: i + 1, prompt, hit: prompt ? (t.cached / prompt) * 100 : null, cum };
  });
  const priced = rows.filter((r) => r.price != null);
  const costliest = priced.length ? priced.reduce((a, b) => (b.price > a.price ? b : a)) : null;
  const breaks = rows.filter((r) => r.cache_break);
  const breakCost = breaks.reduce((a, r) => a + (r.price || 0), 0);
  const longs = rows.filter((r) => r.long);
  const maxPrompt = rows.reduce((m, r) => Math.max(m, r.prompt), 0);
  $("xray-stats").innerHTML = [
    stat("Turns", fmt.format(rows.length), "", "Deduplicated assistant requests in chronological order"),
    stat(unpriced && priced.length ? "Est. cost · partial" : "Est. cost", priced.length ? fmtPrice(cum) : "—", "",
         unpriced ? `${unpriced} unpriced turn${unpriced === 1 ? "" : "s"} excluded` : "Estimated USD at configured model rates; not an invoice"),
    stat(costliest ? `Costliest turn · #${costliest.n}` : "Costliest turn", costliest ? fmtPrice(costliest.price) : "—", "",
         costliest ? `${costliest.model} · ${new Date(costliest.at * 1000).toLocaleString()}` : "No priced turns"),
    stat("Cache breaks", fmt.format(breaks.length), "", breaks.length
      ? `Cache read fell below half the previous same-model turn. Est. cost on those turns: ${fmtPrice(breakCost)}`
      : "No cache invalidation detected"),
    stat("Long-prompt turns", fmt.format(longs.length), "", "Prompt over 100K tokens — billed at long-prompt rates where the model has one"),
    stat("Peak prompt", compact.format(maxPrompt), "", "Largest prompt in the session (input + cache write + cache read)"),
  ].join("");
  if (unpriced) {
    note.textContent = `${unpriced} of ${rows.length} turns use models without published rates and are excluded from cost.`;
    note.hidden = false;
  } else note.hidden = true;
  chart.hidden = false;
  $("xray-legend").innerHTML =
    `<span class="lg"><i style="background:var(--ca)"></i>cached</span>` +
    `<span class="lg"><i style="background:var(--in)"></i>new input</span>` +
    `<span class="lg"><i style="background:var(--out)"></i>cache break</span>` +
    `<span class="lg"><i class="thr"></i>100K long-prompt line</span>`;
  $("xray-chart-meta").textContent = `Prompt tokens per turn · peak ${compact.format(maxPrompt)}`;
  const thresh = maxPrompt > 100000 ? `<div class="xray-thresh" style="bottom:${100000 / maxPrompt * 100}%"><span>100K</span></div>` : "";
  $("xray-plot").innerHTML = thresh + rows.map((r) => {
    const h = maxPrompt ? r.prompt / maxPrompt * 100 : 0;
    const cachedH = r.prompt ? r.cached / r.prompt * 100 : 0;
    const title = `#${r.n} · ${r.model} · prompt ${fmt.format(r.prompt)} (hit ${r.hit == null ? "—" : r.hit.toFixed(1) + "%"}) · out ${fmt.format(r.output)} · ${r.price == null ? "—" : fmtPrice(r.price)}`;
    return `<div class="xray-col${r.long ? " long" : ""}" title="${esc(title)}">
      <div class="xray-bar" style="height:${h.toFixed(2)}%">
        <div class="xray-seg ca" style="height:${cachedH.toFixed(2)}%"></div>
        <div class="xray-seg in" style="height:${(100 - cachedH).toFixed(2)}%"></div>
      </div>${r.cache_break ? `<span class="xray-mark break"></span>` : ""}
    </div>`;
  }).join("");
  const step = Math.ceil(rows.length / 12);
  $("xray-x").innerHTML = rows.map((r, i) => `<span>${i % step === 0 ? "#" + r.n : ""}</span>`).join("");
  $("xray-rows").innerHTML = rows.map((r) => xrayTurnRow(r, costliest)).join("");
}

function toggleXrayTurn(n) {
  xray.expanded.has(n) ? xray.expanded.delete(n) : xray.expanded.add(n);
  renderXray();
}
$("xray-rows").addEventListener("click", (e) => {
  const row = e.target.closest("tr.xray-row");
  if (row) toggleXrayTurn(+row.dataset.n);
});
$("xray-rows").addEventListener("keydown", (e) => {
  if (e.key !== "Enter" && e.key !== " ") return;
  const row = e.target.closest("tr.xray-row");
  if (!row) return;
  e.preventDefault();
  toggleXrayTurn(+row.dataset.n);
});
$("sx-summary").addEventListener("click", () => setSessionView("summary"));
$("sx-xray").addEventListener("click", () => setSessionView("xray"));

$("rows").addEventListener("dblclick", (e) => {
  const row = e.target.closest("tr[data-session-id]");
  if (row) showSession(row.dataset.sessionId, row.dataset.sessionSrc, row);
});
$("rows").addEventListener("keydown", (e) => {
  if (e.key !== "Enter" && e.key !== " ") return;
  const row = e.target.closest("tr[data-session-id]");
  if (!row) return;
  e.preventDefault();
  showSession(row.dataset.sessionId, row.dataset.sessionSrc, row);
});
$("session-close").addEventListener("click", () => $("session-details").close());
$("session-details").addEventListener("click", (e) => {
  if (e.target !== $("session-details")) return;
  const rect = $("session-details").getBoundingClientRect();
  if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) $("session-details").close();
});
$("session-details").addEventListener("close", () => {
  if (sessionOpener) sessionOpener.focus();
  sessionOpener = null;
});

function fillSelect(el, values, label) {
  const cur = el.value;
  el.innerHTML = `<option value="">${label}</option>` + values.map((v) => `<option value="${esc(v)}">${esc(label.includes("workspace") ? base(v) + "  —  " + v : v)}</option>`).join("");
  el.value = values.includes(cur) ? cur : "";
}

function updateModelFilter() {
  const models = [...state.models];
  $("f-model-label").textContent = models.length === 1 ? models[0] : models.length ? `${models.length} models selected` : "All models";
  $("f-model-label").title = models.length ? models.join(", ") : "All models";
  $("f-model-options").querySelectorAll("input").forEach((input) => (input.checked = state.models.has(input.value)));
}

function fillModels(values) {
  state.models = new Set([...state.models].filter((model) => values.includes(model)));
  $("f-model-options").innerHTML = values.map((model) => `<label class="model-option"><input type="checkbox" value="${esc(model)}"${state.models.has(model) ? " checked" : ""}><span>${esc(model)}</span></label>`).join("");
  updateModelFilter();
}

const saveCols = () => { try { localStorage.setItem("ledger.cols", JSON.stringify([...state.hiddenCols])); } catch {} };
const saveLayout = () => {
  try {
    localStorage.setItem("ledger.colOrder", JSON.stringify(state.colOrder));
    localStorage.setItem("ledger.colWidths", JSON.stringify(state.colWidths));
  } catch {}
};

/* paint per-column widths through <colgroup> under table-layout: fixed; a
   widthless column ("title" by default) absorbs the leftover table width */
function stampCols() {
  const widths = state.colWidths;
  $("tbl").classList.toggle("sized", Object.keys(widths).length > 0);
  $("colg").innerHTML = state.colOrder.filter((k) => !state.hiddenCols.has(k))
    .map((k) => `<col${widths[k] ? ` style="width:${Math.round(widths[k])}px"` : ""}>`).join("");
}

/* re-append header cells in colOrder; body cells follow via render() */
function applyOrder() {
  if (typeof document.querySelector !== "function") return;
  const tr = document.querySelector("#tbl thead tr");
  if (!tr) return;
  for (const k of state.colOrder) {
    const th = tr.querySelector(`th[data-k="${k}"]`);
    if (th) tr.appendChild(th);
  }
}

/* drag handle on each header's right edge resizes its column */
function initColResize() {
  document.querySelectorAll("#tbl thead th[data-k]").forEach((th) => {
    const grip = document.createElement("span");
    grip.className = "rsz";
    grip.title = "Drag to resize";
    th.appendChild(grip);
    grip.addEventListener("click", (e) => e.stopPropagation());
    grip.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      const k = th.dataset.k, startX = e.clientX;
      const startW = th.getBoundingClientRect().width;
      const visible = () => state.colOrder.filter((c) => !state.hiddenCols.has(c));
      const colEl = () => document.querySelectorAll("#colg col")[visible().indexOf(k)];
      grip.setPointerCapture(e.pointerId);
      th.classList.add("resizing");
      const move = (ev) => {
        state.colWidths[k] = Math.max(48, Math.round(startW + ev.clientX - startX));
        const c = colEl();
        if (c) c.style.width = state.colWidths[k] + "px";
      };
      const up = () => {
        grip.removeEventListener("pointermove", move);
        th.classList.remove("resizing");
        saveLayout();
      };
      grip.addEventListener("pointermove", move);
      grip.addEventListener("pointerup", up, { once: true });
      grip.addEventListener("pointercancel", up, { once: true });
    });
  });
}

function applyCols() {
  document.querySelectorAll("#tbl thead th").forEach((th) => (th.hidden = state.hiddenCols.has(th.dataset.k || th.dataset.col)));
}

function updateCols() {
  const shown = COLS.length - state.hiddenCols.size;
  $("f-cols-label").textContent = state.hiddenCols.size ? `${shown} of ${COLS.length} columns` : "Columns";
  $("f-cols-options").querySelectorAll("input").forEach((input) => (input.checked = !state.hiddenCols.has(input.value)));
}

function fillCols() {
  const label = new Map(COLS);
  $("f-cols-options").innerHTML = state.colOrder.map((k) =>
    `<label class="model-option col-opt" draggable="true" data-k="${k}"><i class="grip" title="Drag to reorder"></i><input type="checkbox" value="${k}"${state.hiddenCols.has(k) ? "" : " checked"}><span>${label.get(k)}</span></label>`).join("");
  updateCols();
  applyCols();
}

function setData(data) {
  state.quota = data.quota || null;
  const cl = data.cloud, line = $("cloud-line");
  if (cl && cl.enabled) {
    line.hidden = false;
    $("cloud-dot").className = "dot " + (cl.error ? "err" : "live");
    $("cloud-text").textContent = cl.error ? "Cloud sync error"
      : cl.last_sync ? `Cloud synced ${new Date(cl.last_sync * 1000).toLocaleTimeString()}` : "Cloud sync pending";
    line.title = cl.error ? `Cloud sync error: ${cl.error}`
      : cl.last_sync ? `Devin Cloud sessions synced ${new Date(cl.last_sync * 1000).toLocaleString()} · ${cl.sessions ?? "?"} sessions` : "";
  } else line.hidden = true;
  if (data.runway) setRunway(data.runway);
  state.rows = data.rows.map((r) => ({ ...r, hit: hitPct(r) }));
  state.limit = 2000;
  const counts = {};
  data.rows.forEach((r) => { const k = sessionKey(r); counts[k] = (counts[k] || 0) + 1; });
  state.multi = new Map(Object.entries(counts).filter(([, c]) => c > 1));
  $("dbpath").textContent = data.db;
  $("appver").textContent = data.version ? `v${data.version}` : "";
  fillModels([...new Set(data.rows.map((r) => r.model))].sort());
  fillSelect($("f-ws"), [...new Set(data.rows.map((r) => r.workspace))].sort((a, b) => base(a).localeCompare(base(b))), "All workspaces");
  if (!viewLoaded) { viewLoaded = true; applyView(); }
  render();
}

function setStatus(s) {
  const dot = $("sync-dot"), txt = $("sync-text");
  $("refresh").disabled = s.running;
  dot.className = "dot " + (s.error ? "err" : s.running ? "busy" : "live");
  $("progress").style.width = s.running && s.total ? `${(s.done / s.total) * 100}%` : "0";
  if (s.error) txt.textContent = `Error: ${s.error}`;
  else if (s.running) txt.textContent = s.total ? `Scanning sessions ${s.done}/${s.total}…` : "Opening database…";
  else txt.textContent = s.updated ? `Synced ${new Date(s.updated * 1000).toLocaleTimeString()}` : "Idle";
}

async function load() {
  const data = await (await fetch("/api/data")).json();
  setData(data);
  setStatus(data.status);
  if (data.status.running) poll();
}

async function poll() {
  const s = await (await fetch("/api/status")).json();
  setStatus(s);
  if (s.running) setTimeout(poll, 800);
  else load();
}

document.querySelectorAll("thead th[data-k]").forEach((th) =>
  th.addEventListener("click", () => {
    const k = th.dataset.k;
    state.asc = state.sortKey === k ? !state.asc : ["title", "workspace", "model"].includes(k);
    state.sortKey = k;
    render();
  }));
const refilter = () => { state.limit = 2000; render(); };
$("more").addEventListener("click", () => { state.limit += 2000; render(); });
["q", "f-ws", "f-from", "f-to", "f-hidden"].forEach((id) => $(id).addEventListener("input", refilter));
$("f-model-options").addEventListener("change", (e) => {
  if (e.target.type !== "checkbox") return;
  if (e.target.checked) state.models.add(e.target.value);
  else state.models.delete(e.target.value);
  updateModelFilter();
  refilter();
});
$("f-model-all").addEventListener("click", () => {
  state.models.clear();
  updateModelFilter();
  refilter();
});
$("f-cols-options").addEventListener("change", (e) => {
  if (e.target.type !== "checkbox") return;
  if (e.target.checked) {
    state.hiddenCols.delete(e.target.value);
    // a column with no stored width in a sized table gets a fallback so it
    // doesn't share the flexible leftover space with "title"
    if (Object.keys(state.colWidths).length && e.target.value !== "title" && !state.colWidths[e.target.value])
      state.colWidths[e.target.value] = 150;
  } else if (state.hiddenCols.size < COLS.length - 1) state.hiddenCols.add(e.target.value);
  else { e.target.checked = true; return; }
  saveCols();
  saveLayout();
  updateCols();
  applyCols();
  render();
});
$("f-cols-all").addEventListener("click", () => {
  state.hiddenCols.clear();
  saveCols();
  updateCols();
  applyCols();
  render();
});
$("f-cols-reset").addEventListener("click", () => {
  state.colOrder = COLS.map(([k]) => k);
  state.colWidths = {};
  state.widthSeeded = false;
  saveLayout();
  fillCols();
  applyOrder();
  render();
});

/* reorder columns by dragging rows inside the Columns dropdown */
let colDrag = null;
const clearDropMarks = () => $("f-cols-options").querySelectorAll(".col-opt").forEach((o) => o.classList.remove("drop-above", "drop-below"));
$("f-cols-options").addEventListener("dragstart", (e) => {
  const opt = e.target.closest && e.target.closest(".col-opt");
  if (!opt) { e.preventDefault(); return; }
  colDrag = opt.dataset.k;
  if (e.dataTransfer) {
    e.dataTransfer.effectAllowed = "move";
    try { e.dataTransfer.setData("text/plain", colDrag); } catch {}
  }
  opt.classList.add("dragging");
});
$("f-cols-options").addEventListener("dragover", (e) => {
  if (!colDrag) return;
  e.preventDefault();
  if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
  clearDropMarks();
  const over = e.target.closest && e.target.closest(".col-opt");
  if (over && over.dataset.k !== colDrag) {
    const r = over.getBoundingClientRect();
    over.classList.add(e.clientY > r.top + r.height / 2 ? "drop-below" : "drop-above");
  }
});
$("f-cols-options").addEventListener("drop", (e) => {
  if (!colDrag) return;
  e.preventDefault();
  const over = e.target.closest && e.target.closest(".col-opt");
  const from = state.colOrder.indexOf(colDrag);
  if (from < 0) return;
  state.colOrder.splice(from, 1);
  let to = state.colOrder.length;
  if (over && over.dataset.k !== colDrag) {
    const r = over.getBoundingClientRect();
    to = state.colOrder.indexOf(over.dataset.k) + (e.clientY > r.top + r.height / 2 ? 1 : 0);
  }
  state.colOrder.splice(to, 0, colDrag);
  colDrag = null;
  saveLayout();
  fillCols();
  applyOrder();
  render();
});
$("f-cols-options").addEventListener("dragend", () => { colDrag = null; clearDropMarks(); });
document.addEventListener("click", (e) => {
  if (!$("f-model").contains(e.target)) $("f-model").open = false;
  if (!$("f-cols").contains(e.target)) $("f-cols").open = false;
  if (!$("report-models").contains(e.target)) $("report-models").open = false;
});

/* keep open dropdown menus inside the viewport: #f-cols is right-aligned, so
   when the wrapped filter bar puts it near the left edge it would overflow */
function clampMenu(d) {
  const menu = d.querySelector && d.querySelector(".model-menu");
  if (!menu) return;
  menu.style.transform = "";
  if (!d.open) return;
  const r = menu.getBoundingClientRect();
  const vw = globalThis.innerWidth || 1e9;
  const shift = r.left < 8 ? 8 - r.left : r.right > vw - 8 ? vw - 8 - r.right : 0;
  if (shift) menu.style.transform = `translateX(${shift}px)`;
}
["f-model", "f-cols", "report-models"].forEach((id) => $(id).addEventListener("toggle", () => clampMenu($(id))));
if (typeof globalThis.addEventListener === "function")
  globalThis.addEventListener("resize", () => ["f-model", "f-cols", "report-models"].forEach((id) => clampMenu($(id))));
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  [["f-model", "f-model-label"], ["f-cols", "f-cols-label"]].forEach(([d, lbl]) => {
    if ($(d).open) { $(d).open = false; $(lbl).focus(); }
  });
});
$("clear").addEventListener("click", () => {
  ["q", "f-ws", "f-from", "f-to"].forEach((id) => ($(id).value = ""));
  $("f-hidden").checked = false;
  state.models.clear();
  updateModelFilter();
  $("f-model").open = false;
  refilter();
});
$("refresh").addEventListener("click", async () => {
  setStatus(await (await fetch("/api/refresh", { method: "POST" })).json());
  poll();
});

const prices = { data: null, key: "label", asc: true };
const rate = (v) => (v ? "$" + (v < 0.1 ? v.toFixed(3) : v.toFixed(2)) : "—");
const RATE_KEYS = ["input", "output", "cache_write", "cache_read"];

function provTitle(m) {
  const rs = m.rate_sources;
  if (!rs) return "";
  return "\n" + RATE_KEYS.map((k) => {
    const s = rs[k];
    if (!s || !s.kind) return `${k.replace("_", " ")}: unknown source`;
    const where = s.kind === "catalog" ? (s.src || "GetCliModelConfigs")
      : s.kind === "docs" ? `docs page (${s.tier || "?"})`
      : s.kind === "manual" ? "pricing_manual.json"
      : s.kind === "est" ? "estimated at the input rate" : s.kind;
    return `${k.replace("_", " ")}: ${where}, observed ${s.date || "?"}`;
  }).join("\n");
}

/* Source text: linked only when it is an http(s) URL (RPC identifiers are plain text). */
const srcLink = (src) => (/^https?:\/\//.test(src)
  ? `<a href="${esc(src)}" target="_blank" rel="noopener">${esc(src.replace(/^https?:\/\//, ""))}</a>`
  : esc(src));

function renderPrices() {
  if (!prices.data) return;
  const q = $("pq").value.trim().toLowerCase(), usedOnly = $("p-used").checked;
  const used = new Set(state.rows.map((r) => r.price_model).filter(Boolean));
  const k = prices.key, dir = prices.asc ? 1 : -1;
  const list = prices.data.models
    .filter((m) => (!q || m.label.toLowerCase().includes(q)) && (!usedOnly || used.has(m.label)))
    .sort((a, b) => (k === "label" ? a.label.localeCompare(b.label) : a[k] - b[k] || a.label.localeCompare(b.label)) * dir);
  $("prices-rows").innerHTML = list.map((m) => `
    <tr class="${used.has(m.label) ? "used" : ""}">
      <td title="${esc((m.uids || [m.uid]).join(", "))}${esc(provTitle(m))}">${esc(m.label)}${m.tier && m.tier !== prices.data.tier ? `<span class="tag" title="${m.tier === "Manual" ? `Not published by Devin; entered in pricing_manual.json from ${esc(m.source || "?")}` : m.rate_sources ? esc(provTitle(m).trim()) : `Not published for ${esc(prices.data.tier)}; using ${esc(m.tier)} rate`}">${esc(m.tier)}</span>` : ""}${m.long_prompt ? `<span class="tag" title="Requests with prompts over 100K tokens: ${["input", "output", "cache_write", "cache_read"].map((c) => `${c.replace("_", " ")} ${rate(m.long_prompt[c])}`).join(" · ")}">&gt;100K tier</span>` : ""}</td>
      <td class="num">${rate(m.input)}</td>
      <td class="num">${rate(m.output)}</td>
      <td class="num">${rate(m.cache_write)}</td>
      <td class="num">${rate(m.cache_read)}</td>
    </tr>`).join("");
  $("prices-count").textContent = `${list.length} of ${prices.data.models.length}`;
  document.querySelectorAll("#prices th[data-pk]").forEach((th) => {
    th.classList.toggle("sorted", th.dataset.pk === k);
    th.classList.toggle("asc", th.dataset.pk === k && prices.asc);
  });
}

$("prices-btn").addEventListener("click", async () => {
  prices.data = await (await fetch("/api/pricing")).json();
  const src = prices.data.source || "";
  $("prices-src").innerHTML = `${esc(prices.data.tier)} rates · snapshot ${esc(prices.data.fetched)} · ${srcLink(src)} · update with update_prices.bat`;
  renderPrices();
  $("prices").showModal();
  $("pq").focus();
});
$("prices-close").addEventListener("click", () => $("prices").close());
$("prices").addEventListener("click", (e) => e.target === $("prices") && $("prices").close());
["pq", "p-used"].forEach((id) => $(id).addEventListener("input", renderPrices));
document.querySelectorAll("#prices th[data-pk]").forEach((th) =>
  th.addEventListener("click", () => {
    const k = th.dataset.pk;
    prices.asc = prices.key === k ? !prices.asc : k === "label";
    prices.key = k;
    renderPrices();
  }));

/* report maker */
const savedReportView = () => { try { return localStorage.getItem("ledger.reportView") === "list" ? "list" : "chart"; } catch { return "chart"; } };
const report = { models: [], excluded: new Set(), rows: [], totals: null, group: "model", sortKey: "price", asc: false,
                 chartMetric: "price", view: savedReportView() };
const GROUP_LABEL = { model: "Model", workspace: "Workspace", day: "Day", week: "Week", month: "Month" };
const TIME_GROUPS = new Set(["day", "week", "month"]);
const CHART_COLORS = ["#e8a33d", "#d4573b", "#6fa89a", "#8f7ab8", "#5b8dc9", "#a8b56f", "#c96f9a"];
const OTHER_COLOR = "#6e6759", OTHER_KEY = "·other·";

function fillReportModels() {
  report.models = [...new Set(state.rows.map((r) => r.model).filter((m) => m !== "—"))].sort();
  report.excluded = new Set([...report.excluded].filter((m) => report.models.includes(m)));
  $("report-model-options").innerHTML = report.models.map((m) =>
    `<label class="model-option"><input type="checkbox" value="${esc(m)}"${report.excluded.has(m) ? "" : " checked"}><span>${esc(m)}</span></label>`).join("");
  updateReportModels();
}

function updateReportModels() {
  const n = report.models.length - report.excluded.size;
  $("report-model-label").textContent = report.excluded.size ? `${n} of ${report.models.length} models` : "All models";
  $("report-model-label").title = report.excluded.size ? `Excluded: ${[...report.excluded].join(", ")}` : "All models";
  const all = $("report-models-all");
  all.checked = report.excluded.size === 0;
  all.indeterminate = report.excluded.size > 0 && n > 0;
}

function reportCols() {
  const cols = [["key", GROUP_LABEL[report.group]], ["sessions", "Sessions"]];
  if (report.group !== "model") cols.push(["models", "Models"]);
  return cols.concat([["messages", "Responses"], ["input", "Input"], ["output", "Output"], ["tps", "TPS"], ["ttft", "TTFT"], ["cached", "Cached"], ["price", "Est. cost"]]);
}

function sortedReport() {
  const k = report.sortKey, dir = report.asc ? 1 : -1;
  return [...report.rows].sort((a, b) => {
    const x = a[k], y = b[k];
    if (x == null || y == null) return x == null ? (y == null ? 0 : 1) : -1;
    return (typeof x === "number" ? x - y : String(x).localeCompare(String(y))) * dir;
  });
}

function renderReport() {
  $("report-hint").hidden = true;
  $("allowance-note").hidden = true;
  const cols = reportCols();
  $("report-head").innerHTML = cols.map(([k, l], i) => `<th data-rk="${k}"${i ? ' class="num"' : ""}>${l}</th>`).join("");
  document.querySelectorAll("#report-head th[data-rk]").forEach((th) => {
    th.classList.toggle("sorted", th.dataset.rk === report.sortKey);
    th.classList.toggle("asc", th.dataset.rk === report.sortKey && report.asc);
  });
  const rows = sortedReport();
  $("report-empty").hidden = rows.length > 0;
  $("report-rows").innerHTML = rows.map((r) => `
    <tr>
      <td${report.group === "model" ? ` class="model" title="${esc(r.price_model || "no published rate")}"` : report.group === "workspace" ? ` class="ws" title="${esc(r.label)}"` : ""}>${esc(report.group === "workspace" ? base(r.label) : r.label)}</td>
      <td class="num">${fmt.format(r.sessions)}</td>
      ${report.group !== "model" ? `<td class="num">${fmt.format(r.models)}</td>` : ""}
      <td class="num">${fmt.format(r.messages)}</td>
      <td class="num in">${fmt.format(r.input)}</td>
      <td class="num out">${fmt.format(r.output)}</td>
      <td class="num" title="Output tokens ÷ generation time (token-weighted)">${r.tps == null ? "—" : r.tps.toFixed(1)}</td>
      <td class="num" title="Avg time to first token">${fmtTtft(r.ttft)}</td>
      <td class="num ca">${fmt.format(r.cached)}</td>
      <td class="num price"${r.unpriced ? ` title="excludes ${r.unpriced} unpriced model${r.unpriced === 1 ? "" : "s"}"` : ""}>${r.price == null ? "—" : fmtPrice(r.price)}</td>
    </tr>`).join("");
  renderChart();
  const t = report.totals;
  if (t) {
    const hit = t.input + t.cached ? (t.cached / (t.input + t.cached)) * 100 : 0;
    $("report-totals").innerHTML = [
      card("Sessions", fmt.format(t.sessions), `${fmt.format(t.models)} models`, "", 0),
      card("Responses", compact.format(t.messages), fmt.format(t.messages), "", 1),
      card("Input", compact.format(t.input), fmt.format(t.input), "in", 2),
      card("Output", compact.format(t.output), fmt.format(t.output), "out", 3),
      card("Avg TPS", t.tps == null ? "—" : t.tps.toFixed(1), "output ÷ generation time", "", 4),
      card("Avg TTFT", t.ttft == null ? "—" : fmtTtft(t.ttft), "time to first token", "", 4),
      card("Cached", compact.format(t.cached), fmt.format(t.cached), "ca", 5),
      card("Cache hit", `${hit.toFixed(1)}%`, "", "", 6),
      card("Est. cost", t.price ? fmtPrice(t.price) : "—", t.unpriced ? `${t.unpriced} unpriced model${t.unpriced === 1 ? "" : "s"}` : "", "", 7),
    ].join("");
  }
}

async function runReport() {
  const p = new URLSearchParams({ group: $("r-group").value });
  if ($("r-from").value) p.set("from", $("r-from").value);
  if ($("r-to").value) p.set("to", $("r-to").value);
  if ($("r-hidden").checked) p.set("hidden", "1");
  if (report.excluded.size) p.set("exc", [...report.excluded].join(","));
  $("r-run").disabled = true;
  try {
    const data = await (await fetch("/api/report?" + p)).json();
    report.group = data.group;
    report.rows = data.rows || [];
    report.totals = data.totals;
    const costGroup = data.group === "model" || data.group === "workspace";
    report.sortKey = costGroup ? "price" : "key";
    report.asc = !costGroup;
    renderReport();
    $("r-csv").disabled = !report.rows.length;
  } finally {
    $("r-run").disabled = false;
  }
}

/* stacked usage-over-time chart for day/week/month reports; the View toggle
   switches between it and the sortable list. Rows are ordered by period key
   (chronological), not by the table sort. */
function renderChart() {
  const el = $("report-chart");
  const time = TIME_GROUPS.has(report.group) && report.rows.length > 0;
  const show = time && report.view === "chart";
  $("report-view").hidden = !time;
  $("rv-chart").classList.toggle("on", report.view !== "list");
  $("rv-list").classList.toggle("on", report.view === "list");
  $("report-body").hidden = show;
  el.hidden = !show;
  if (!show) return;
  const rows = [...report.rows].sort((a, b) => String(a.key).localeCompare(String(b.key)));
  const per = new Map();  // model -> {price, tokens} across all periods
  for (const r of rows)
    for (const s of r.series || []) {
      const t = per.get(s.model) || { price: 0, tokens: 0 };
      t.price += s.price || 0;
      t.tokens += s.tokens;
      per.set(s.model, t);
    }
  const hasCost = [...per.values()].some((t) => t.price > 0);
  const metric = report.chartMetric === "price" && hasCost ? "price" : "tokens";
  const order = [...per].sort((a, b) => b[1][metric] - a[1][metric]).map(([k]) => k);
  const named = new Set(order.slice(0, CHART_COLORS.length));
  const keys = [...named, ...(order.length > named.size ? [OTHER_KEY] : [])];
  const color = new Map(keys.map((k, i) => [k, k === OTHER_KEY ? OTHER_COLOR : CHART_COLORS[i]]));
  const segOf = (r, k) => {
    const t = { price: 0, tokens: 0 };
    for (const s of r.series || [])
      if (k === OTHER_KEY ? !named.has(s.model) : s.model === k) {
        t.price += s.price || 0;
        t.tokens += s.tokens;
      }
    return t;
  };
  const cols = rows.map((r) => keys.map((k) => ({ k, ...segOf(r, k) })));
  const totals = cols.map((cs) => cs.reduce((a, s) => a + (metric === "price" ? s.price : s.tokens), 0));
  const max = Math.max(0, ...totals);
  const fmtTotal = (v) => (metric === "price" ? fmtPrice(v) : compact.format(v) + " tok");
  $("chart-legend").innerHTML = keys.map((k) =>
    `<span class="lg"><i style="background:${color.get(k)}"></i>${esc(k === OTHER_KEY ? "other" : k)}</span>`).join("");
  $("chart-plot").innerHTML = cols.map((cs, i) =>
    `<div class="chart-col" title="${esc(rows[i].label)} · ${fmtTotal(totals[i])}">` +
    cs.filter((s) => (metric === "price" ? s.price : s.tokens) > 0).map((s) =>
      `<div class="chart-seg" style="height:${max ? (metric === "price" ? s.price : s.tokens) / max * 100 : 0}%;background:${color.get(s.k)}" title="${esc((s.k === OTHER_KEY ? "other" : s.k) + ": " + (s.price ? fmtPrice(s.price) : "—") + " · " + compact.format(s.tokens) + " tok")}"></div>`).join("") +
    `</div>`).join("");
  const step = Math.ceil(rows.length / 12);
  const short = (l) => l.replace(/, \d{4}$/, "");
  $("chart-x").innerHTML = rows.map((r, i) =>
    `<span title="${esc(r.label)}">${i % step === 0 ? esc(short(r.label)) : ""}</span>`).join("");
  $("chart-m-cost").disabled = !hasCost;
  $("chart-m-cost").classList.toggle("on", metric === "price");
  $("chart-m-tok").classList.toggle("on", metric === "tokens");
}

[["chart-m-cost", "price"], ["chart-m-tok", "tokens"]].forEach(([id, m]) =>
  $(id).addEventListener("click", () => { report.chartMetric = m; renderChart(); }));
[["rv-chart", "chart"], ["rv-list", "list"]].forEach(([id, v]) =>
  $(id).addEventListener("click", () => {
    report.view = v;
    try { localStorage.setItem("ledger.reportView", v); } catch {}
    renderChart();
  }));

async function runAllowance() {
  const p = new URLSearchParams();
  if ($("r-from").value) p.set("from", $("r-from").value);
  if ($("r-to").value) p.set("to", $("r-to").value);
  if ($("r-hidden").checked) p.set("hidden", "1");
  $("r-allow").disabled = true;
  try {
    const d = await (await fetch("/api/allowance?" + p)).json();
    $("report-hint").hidden = true;
    $("report-empty").hidden = true;
    $("report-chart").hidden = true;
    $("report-view").hidden = true;
    $("report-body").hidden = false;
    $("report-head").innerHTML = "";
    $("report-rows").innerHTML = "";
    $("r-csv").disabled = true;
    const ok = d.weekly_usd != null;
    $("report-totals").innerHTML = [
      card("Weekly quota used", `${d.weekly_delta}%`, `${d.windows} sample windows · ${d.samples_in_range} samples in range`, "", 0),
      card("Est. cost in windows", d.cost ? fmtPrice(d.cost) : "—", `${d.measured_hours}h measured of ${d.from && d.to ? `${d.from} → ${d.to}` : "open range"}`, "", 1),
      card("Weekly allowance ≈", ok ? fmtPrice(d.weekly_usd) : "—", "est. cost ÷ weekly % used", "", 2),
      card("Monthly allowance ≈", ok ? fmtPrice(d.monthly_usd) : "—", "weekly × 4.33", "", 3),
    ].join("");
    const notes = [];
    if (!ok)
      notes.push(d.samples_in_range < 2
        ? "Not enough quota samples in this range — history accrues while the dashboard is open."
        : "No measurable weekly-quota drop within a known reset cycle in this range — widen the dates or wait for more usage.");
    if (d.unpriced) notes.push(`${d.unpriced} model${d.unpriced === 1 ? "" : "s"} without published rates excluded from cost.`);
    if (d.cloud)
      notes.push(d.cloud.cloud_pct
        ? `Excluded ~${d.cloud.cloud_pct}% est. cloud-session drain from the weekly-% drop (${d.cloud.method} attribution over ${d.cloud.sessions} session${d.cloud.sessions === 1 ? "" : "s"}, ~${fmtPrice(d.cloud.residual_usd)} est.).`
        : "Cloud-session quota drain can't be separated — no local-free sample window to calibrate %/ACU, so it stays in the weekly-% denominator.");
    notes.push(`Quota is account-wide: all models are costed${report.excluded.size ? " (the model filter doesn't apply)" : ""}, and usage outside these sessions still counts toward the %.`);
    const note = $("allowance-note");
    note.textContent = notes.join(" ");
    note.hidden = false;
  } finally {
    $("r-allow").disabled = false;
  }
}

$("r-allow").addEventListener("click", () => runAllowance().catch((e) => setStatus({ error: e.message })));

const csvCell = (v) => /[",\n]/.test(v = String(v ?? "")) ? `"${v.replace(/"/g, '""')}"` : v;

$("report-btn").addEventListener("click", () => {
  fillReportModels();
  $("report").showModal();
});
$("report-close").addEventListener("click", () => $("report").close());
$("report").addEventListener("click", (e) => e.target === $("report") && $("report").close());
$("report").addEventListener("cancel", (e) => {
  if ($("report-models").open) {
    e.preventDefault();
    $("report-models").open = false;
  }
});
$("report-models").addEventListener("change", (e) => {
  const t = e.target;
  if (t.type !== "checkbox") return;
  if (t.id === "report-models-all") {
    report.excluded = t.checked ? new Set() : new Set(report.models);
    fillReportModels();
    return;
  }
  t.checked ? report.excluded.delete(t.value) : report.excluded.add(t.value);
  updateReportModels();
});
$("r-run").addEventListener("click", () => runReport().catch((e) => setStatus({ error: e.message })));
$("r-clear").addEventListener("click", () => {
  ["r-from", "r-to"].forEach((id) => ($(id).value = ""));
  $("r-group").value = "model";
  $("r-hidden").checked = false;
  report.excluded.clear();
  fillReportModels();
  $("report-models").open = false;
  runReport().catch((e) => setStatus({ error: e.message }));
});
$("report-head").addEventListener("click", (e) => {
  const th = e.target.closest("th[data-rk]");
  if (!th) return;
  const k = th.dataset.rk;
  report.asc = report.sortKey === k ? !report.asc : k === "key";
  report.sortKey = k;
  renderReport();
});
$("r-csv").addEventListener("click", () => {
  const cols = reportCols();
  const lines = [cols.map(([, l]) => csvCell(l)).join(",")];
  for (const r of sortedReport())
    lines.push(cols.map(([k]) => csvCell(k === "key" ? r.label : k === "price" ? (r.price == null ? "" : r.price.toFixed(6)) : r[k])).join(","));
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([lines.join("\n") + "\n"], { type: "text/csv" }));
  a.download = `session-report-${report.group}-${new Date().toISOString().slice(0, 10)}.csv`;
  a.click();
  URL.revokeObjectURL(a.href);
});

const ping = async () => {
  try {
    const res = await fetch("/api/ping");
    if (!res.ok) return;
    const data = await res.json();
    if (data.runway) setRunway(data.runway);
  } catch {}
};
setInterval(ping, 20000);
addEventListener("visibilitychange", () => { if (!document.hidden) ping(); });
addEventListener("pageshow", ping);
addEventListener("pagehide", () => { try { navigator.sendBeacon("/api/bye"); } catch {} });
new EventSource("/api/presence");  // held open for the page's lifetime; the server watches the socket, not JS timers
setInterval(() => { if (state.runway) renderRunway(); }, 30000);  // countdowns tick between pings
setInterval(async () => {
  try {
    if ((await (await fetch("/api/status")).json()).running) return;
    await fetch("/api/refresh", { method: "POST" });
    poll();
  } catch {}
}, 60000);
fillCols();
applyOrder();
initColResize();
load().catch((e) => setStatus({ error: e.message }));
