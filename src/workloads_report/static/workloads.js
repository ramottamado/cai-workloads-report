// Workloads report: every session, application, job, model, spark executor and worker, from the
// app's store of CAI's workloads (api/workloads*). The table pages by number, newest first.
// Shared helpers are in common.js.
"use strict";

const FILTER_KEYS = ["from", "to", "type", "status", "user", "project", "name"]; // from/to: days in TZ, either may be empty
const DEFAULT_TYPE = "all"; // every workload type
const state = { size: 50, page: 1, pages: 1, filters: new URLSearchParams(), measure: "count", summary: null };
const MEASURES = { count: "Workloads", cpu_hours: "vCPU-hours", memory_gb_hours: "Memory GiB-hours" };
// the viewer's time zone: every API call sends it, so months and days are cut in it (the store keeps UTC)
const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
function api(path, params) {
  const p = new URLSearchParams(params);
  p.set("tz", TZ);
  return getJson(`${path}?${p}`);
}

// colour follows the entity, never its rank: fixed slots for known values, a stable hash otherwise
function hashSlot(name, from) {
  let h = 0;
  for (const ch of String(name)) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return CATEGORICAL[from + (h % (CATEGORICAL.length - from))];
}
const TYPE_SLOTS = { session: 0, job: 1, application: 2, model: 3, "spark executor": 4, worker: 5 };
function typeHex(name) {
  const slot = TYPE_SLOTS[String(name).toLowerCase()];
  return slot === undefined ? hashSlot(name, 6) : CATEGORICAL[slot];
}
function statusKind(name) {
  const s = String(name).toLowerCase();
  if (/timed?out/.test(s)) return "serious";
  if (/fail|error|kill|crash|oom/.test(s)) return "critical";
  if (/succeed|success|complete|finish/.test(s)) return "good";
  if (/start|schedul|pend|queue|stopping|init|creat/.test(s)) return "warning";
  if (/running|deployed/.test(s)) return "running";
  if (/stop/.test(s)) return "neutral";
  return "other";
}
function statusHex(name) {
  const k = statusKind(name);
  if (k === "running") return SERIES;
  return STATUS_HEX[k] ?? hashSlot(name, 1);
}
// pies of many changing names (applications, projects): slots by size, so the 5 slices are always distinct
const rankHex = (name, i) => CATEGORICAL[i % CATEGORICAL.length];
const STATUS_BADGE = { critical: "text-bg-danger", serious: "text-bg-warning", good: "text-bg-success", warning: "text-bg-warning",
  running: "text-bg-primary", neutral: "text-bg-secondary", other: "text-bg-light border" };

function fmtDuration(sec) {
  if (sec === null || sec === undefined) return "—";
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}
function fmtNum(v, digits = 1) {
  return typeof v === "number" ? v.toLocaleString(undefined, { maximumFractionDigits: digits }) : "—";
}
// "2026-12-17 18:12:33" in the viewer's time zone
function fmtTime(iso) {
  const t = typeof iso === "string" ? new Date(iso) : null;
  if (!t || isNaN(t)) return "—";
  const two = (n) => String(n).padStart(2, "0");
  return `${t.getFullYear()}-${two(t.getMonth() + 1)}-${two(t.getDate())} ` +
    `${two(t.getHours())}:${two(t.getMinutes())}:${two(t.getSeconds())}`;
}

// ---- filters <-> URL ---------------------------------------------------------------------------
function syncUrl() {
  const p = new URLSearchParams(state.filters);
  if (p.get("type") === DEFAULT_TYPE) p.delete("type");
  if (state.size !== 50) p.set("size", state.size);
  replaceUrl(p);
}

function writeSessionForm(p) {
  writeForm(p, FILTER_KEYS);
  if (!p.get("type")) $("f-type").value = DEFAULT_TYPE;
  syncMonthPick();
}

// ---- dates: From/To, with the month dropdown as a shortcut that fills them ----------------------
const MONTH_RE = /^\d{4}-\d{2}$/;
const pad2 = (n) => String(n).padStart(2, "0");
function monthBounds(month) {
  const [y, m] = month.split("-").map(Number);
  return [`${month}-01`, `${month}-${pad2(new Date(y, m, 0).getDate())}`];
}

// "2026-12" when from/to are exactly one whole month, else null
function monthOf(from, to) {
  if (!from || !to || from.slice(0, 7) !== to.slice(0, 7)) return null;
  const [first, last] = monthBounds(from.slice(0, 7));
  return from === first && to === last ? from.slice(0, 7) : null;
}

function setRange(from, to) {
  $("f-from").value = from || "";
  $("f-to").value = to || "";
  syncMonthPick();
}

// the dropdown shows the month the dates span, "All months" when there are none, else "Custom range"
function syncMonthPick() {
  const from = $("f-from").value, to = $("f-to").value;
  const sel = $("f-month");
  const month = monthOf(from, to);
  if (month) ensureOption(sel, month);
  if (!month && (from || to)) ensureOption(sel, "custom", "Custom range");
  sel.value = month || (from || to ? "custom" : "");
}

// "2026-12", "2026-12-01 → 2026-12-10", "since 2026-12-01", "until …", or null for all time
function rangeText(p, since = "since ", until = "until ") {
  const from = p.get("from"), to = p.get("to");
  const month = monthOf(from, to);
  if (month) return month;
  if (from && to) return `${from} → ${to}`;
  if (from) return since + from;
  if (to) return until + to;
  return null;
}

// ---- data --------------------------------------------------------------------------------------
async function loadAll() {
  showError("");
  state.filters = readForm(FILTER_KEYS);
  state.page = 1;
  syncUrl();
  await Promise.all([loadSummary(), loadPage(), loadAllocated(), loadProjects()]);
}

async function loadAllocated() {
  try {
    renderAllocated(await api("api/workloads/allocated", state.filters));
  } catch (e) {
    $("alloc-label").textContent = "Running now: could not load: " + e.message;
  }
}

async function loadProjects() {
  const filters = String(state.filters);
  try {
    const o = await api("api/workloads/projects", filters);
    if (filters === String(state.filters)) renderProjects(o); // drop an answer for filters since changed
  } catch (e) {
    $("k-projects").textContent = "–";
    const tbody = $("language-table");
    tbody.replaceChildren();
    emptyRow(tbody, 2, "Could not load: " + e.message);
  }
}

async function loadPage() {
  const p = new URLSearchParams(state.filters);
  p.set("size", state.size);
  p.set("page", state.page);
  $("loading").hidden = false;
  try {
    renderRows(await api("api/workloads", p));
  } catch (e) {
    showError("Could not load workloads: " + e.message);
    $("rows").replaceChildren();
    $("page-info").textContent = "";
  } finally {
    $("loading").hidden = true;
  }
}

async function loadSummary() {
  for (const id of ["k-total", "k-cpu", "k-mem", "k-gpu", "k-oom"]) $(id).textContent = "…";
  try {
    renderSummary(await api("api/workloads/summary", state.filters));
  } catch (e) {
    for (const id of ["k-total", "k-cpu", "k-mem", "k-gpu", "k-oom"]) $(id).textContent = "–";
    showError("Could not load the summary: " + e.message);
  }
}

async function loadOptions() {
  try {
    const o = await api("api/workloads/options");
    const fill = (sel, values, firstValue, firstLabel) => {
      const current = sel.value;
      const first = el("option", { text: firstLabel });
      first.value = firstValue;
      sel.replaceChildren(first);
      for (const v of values) { const opt = el("option", { text: v }); opt.value = v; sel.append(opt); }
      ensureOption(sel, current);
      sel.value = current;
    };
    fill($("f-type"), o.types, "all", "All types");
    fill($("f-status"), o.statuses, "", "Any status");
    fill($("f-month"), o.months, "", "All months");
    syncMonthPick();
  } catch { /* the dropdowns keep what they have; the table shows the real error */ }
}

// ---- rendering ---------------------------------------------------------------------------------
function renderRows(data) {
  const tbody = $("rows");
  tbody.replaceChildren();
  if (!data.rows.length) emptyRow(tbody, 11, "No workloads match these filters.");
  for (const r of data.rows) {
    const kind = statusKind(r.status);
    const details = el("td", { className: "col-desc small" });
    if (r.oom_killed) details.append(el("span", { className: "badge text-bg-danger me-1", text: "OOM killed" }));
    if (r.message) details.append(el("div", { text: r.message }));
    const running = kind === "running";
    tbody.append(el("tr", {},
      el("td", { text: fmtTime(r.created_at), title: `${r.created_at ?? ""} (UTC) · id ${r.id ?? ""}` }),
      el("td", { className: "col-ua", text: r.name || "(unnamed)" }),
      el("td", {}, el("span", { className: "badge text-bg-light border fw-normal", text: r.type || "—" })),
      el("td", {}, el("span", { className: `badge fw-normal ${STATUS_BADGE[kind]}`, text: r.status || "—" })),
      el("td", { text: r.creator || "—" }),
      el("td", { text: r.project || "—", title: r.owner ? `owner: ${r.owner}` : "" }),
      el("td", { className: "text-end json-num", text: fmtNum(r.cpu, 2) }),
      el("td", { className: "text-end json-num", text: fmtNum(r.memory, 2) }),
      el("td", { className: "text-end json-num", text: fmtNum(r.gpu, 0) }),
      el("td", { className: "text-end json-num", text: (running ? "running " : "") + fmtDuration(r.seconds),
        title: running ? "Still running: time since it started" : "" }),
      details));
  }
  const first = data.rows.length ? (data.page - 1) * data.size + 1 : 0;
  const last = (data.page - 1) * data.size + data.rows.length;
  state.pages = Math.max(1, Math.ceil(data.total / data.size));
  $("page-info").textContent =
    `${first.toLocaleString()}–${last.toLocaleString()} of ${data.total.toLocaleString()} · page ${data.page} of ${state.pages.toLocaleString()}`;
  $("prev").disabled = data.page <= 1;
  $("next").disabled = data.page >= state.pages;
}

// monthly bars for all time or a long range (click one to drill into its days), else daily bars
function renderTimeline() {
  const s = state.summary;
  if (!s) return;
  const t = s.timeline;
  const monthly = t.bucket === "month";
  const range = rangeText(state.filters);
  $("timeline-title").textContent = `${MEASURES[state.measure]} per ${monthly ? "month" : "day"}`;
  $("range-label").textContent = range ? range : (t.from ? `all months (${t.from.slice(0, 7)} → ${t.to.slice(0, 7)})` : "no workloads");
  $("all-months").hidden = !range;
  $("drill-hint").hidden = !monthly || !t.points.length;
  const longDays = !monthly && t.points.length && t.from.slice(0, 7) !== t.to.slice(0, 7);
  const labels = t.points.map((p) => (monthly ? p.period : longDays ? p.period.slice(5) : p.period.slice(8)));
  const values = t.points.map((p) => p[state.measure]);
  barChart("chart-days", labels, values, false, MEASURES[state.measure],
    monthly ? (i) => drillInto(t.points[i].period) : null);
}

// a month's days, kept inside the range the dates already give
function drillInto(month) {
  let [from, to] = monthBounds(month);
  const f = state.filters.get("from"), t = state.filters.get("to");
  if (f && f > from) from = f;
  if (t && t < to) to = t;
  setRange(from, to);
  loadAll();
}

function showFetchedAt(iso) {
  if (!iso) return;
  const t = new Date(iso);
  $("fetched-at").textContent = "Data as of " +
    t.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false, timeZoneName: "short" });
  $("fetched-at").dataset.iso = iso;
}

// "Refresh data" fetches what is new; "Fetch all" (all=1) reads everything again, after a confirm
async function refreshData(all) {
  if (all && !confirm("Fetch every workload again from CAI? On a large site this takes a while; " +
    "the page keeps showing the current data meanwhile.")) return;
  const spin = $(all ? "fetch-all-spin" : "refresh-spin");
  $("refresh").disabled = $("fetch-all").disabled = true;
  spin.hidden = false;
  showError("");
  try {
    const res = await fetch("api/workloads/refresh" + (all ? "?all=1" : ""),
      { method: "POST", headers: { Accept: "application/json" } });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.error || `${res.status} ${res.statusText}`);
    loadOptions();
    await loadAll();
    if (body.skipped) $("fetched-at").textContent += " (already up to date)";
  } catch (e) {
    showError((all ? "Could not fetch everything: " : "Could not refresh: ") + e.message);
  } finally {
    spin.hidden = true;
    $("refresh").disabled = $("fetch-all").disabled = false;
  }
}

function renderSummary(s) {
  showFetchedAt(s.fetched_at);
  $("k-total").textContent = s.total.toLocaleString();
  $("k-cpu").textContent = fmtNum(s.cpu_hours);
  $("k-mem").textContent = fmtNum(s.memory_gb_hours);
  $("k-gpu").textContent = fmtNum(s.gpu_hours);
  $("k-oom").textContent = s.oom_killed.toLocaleString();
  state.summary = s;
  renderTimeline();
  doughnutChart("chart-status", "legend-status", s.by_status, statusHex);
  doughnutChart("chart-type", "legend-type", s.by_type, typeHex);
  renderStatusTable(s.by_status);
  // 12 donuts: CPU-, memory and GPU-hours, each per application, project, user and workload type
  const hoursBy = s.hours_by || {};
  for (const m of ["cpu", "memory", "gpu"]) {
    for (const b of ["application", "project", "user", "type"]) {
      doughnutChart(`chart-${m}-${b}`, `legend-${m}-${b}`, (hoursBy[b] || {})[m] || [], b === "type" ? typeHex : rankHex,
        m === "gpu" ? "No GPU-hours for these filters" : "No data");
    }
  }
  requestedChart(s);
  barChart("chart-users", s.top_users.map((x) => x.name), s.top_users.map((x) => x.count), true, "Workloads");
  barChart("chart-projects", s.top_projects.map((x) => x.name), s.top_projects.map((x) => x.count), true, "Workloads");
}

// a count table with a Totals row on top, like the rest of the dashboard's tables
function countTable(tbody, items, total, emptyText) {
  tbody.replaceChildren();
  if (!items.length) { emptyRow(tbody, 2, emptyText); return; }
  tbody.append(el("tr", { className: "table-total" }, el("td", { className: "ps-3", text: "Totals" }),
    el("td", { className: "text-end pe-3 json-num", text: total.toLocaleString() })));
  for (const x of items) {
    tbody.append(el("tr", {}, el("td", { className: "ps-3", text: x.name }),
      el("td", { className: "text-end pe-3 json-num", text: x.count.toLocaleString() })));
  }
}

function renderStatusTable(byStatus) {
  countTable($("status-table"), byStatus, byStatus.reduce((a, x) => a + x.count, 0), "No workloads");
}

function renderAllocated(a) {
  $("alloc-label").textContent = `Running now (whatever the dates): ${a.running.toLocaleString()} workloads hold ` +
    `${fmtNum(a.cpu, 2)} vCPU and ${fmtNum(a.memory, 2)} GiB across ${a.users.toLocaleString()} users.`;
}

// vCPU and memory GiB requested by every workload matching the filters, summed per user: one stacked
// bar per user, vCPU below and memory above, each amount written in its segment (the user's choice,
// 2026-12-16). The two units share one axis, so a bar's height is vCPU + GiB, mostly memory; the
// labels and the tooltip carry the real amounts. Bars keep the reference's spacing (about 44 px a
// user) instead of spreading a few users across the whole card.
function requestedChart(s) {
  const users = s.requested_by_user || []; // largest first
  const shown = users.length < (s.users ?? 0) ? ` (top ${users.length} of ${s.users.toLocaleString()} users)` : "";
  $("requested-label").textContent = `every workload ${filterScope()}, by what it asked for${shown}`;
  $("requested-box").style.maxWidth = 90 + Math.max(users.length, 4) * 44 + "px";
  const series = [
    { label: "vCPU", key: "cpu", unit: "vCPU", color: CATEGORICAL[0], ink: "#ffffff" },
    { label: "Memory (GiB)", key: "memory", unit: "GiB", color: CATEGORICAL[1], ink: "#1a1a1a" },
  ];
  drawChart("chart-requested", {
    type: "bar",
    data: {
      labels: users.map((u) => u.name),
      datasets: series.map((s) => ({
        label: s.label, data: users.map((u) => u[s.key]), backgroundColor: s.color,
        borderColor: "#ffffff", borderWidth: { top: 1 }, maxBarThickness: 32, categoryPercentage: 0.9, barPercentage: 0.8,
      })),
    },
    options: {
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false }, // hover a user: both amounts in one tooltip
      plugins: {
        legend: { position: "top", align: "start", labels: { boxWidth: 12, boxHeight: 12 } },
        tooltip: {
          callbacks: {
            title: (items) => {
              const u = users[items[0].dataIndex];
              return `${u.name} · ${u.workloads.toLocaleString()} workload${u.workloads === 1 ? "" : "s"}`;
            },
            label: (item) => ` ${series[item.datasetIndex].label}: ${fmtNum(item.raw, 2)}`,
          },
        },
      },
      scales: {
        x: { stacked: true, grid: { display: false }, ticks: { autoSkip: false, maxRotation: 45 } },
        y: { stacked: true, beginAtZero: true, grid: { color: "rgba(0,0,0,.08)" },
             title: { display: true, text: "vCPU and memory GiB requested" } },
      },
    },
    plugins: [segmentLabels(series)],
  });
}

// writes each segment's value inside it: across when it fits, else up the bar; none in a segment under 14 px
function segmentLabels(series) {
  return {
    id: "segmentLabels",
    afterDatasetsDraw(chart) {
      const ctx = chart.ctx;
      ctx.save();
      ctx.font = "11px system-ui, sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      chart.data.datasets.forEach((ds, di) => {
        ctx.fillStyle = series[di].ink;
        chart.getDatasetMeta(di).data.forEach((bar, i) => {
          const v = ds.data[i];
          if (!v) return;
          const text = compact(v);
          const { x, y, base, width } = bar.getProps(["x", "y", "base", "width"], true);
          const h = Math.abs(base - y);
          const w = ctx.measureText(text).width;
          const mid = (y + base) / 2;
          if (h < 14) return; // too short for text: the tooltip has it
          if (w + 6 <= width) {
            ctx.fillText(text, x, mid);
          } else if (w + 6 <= h && width >= 14) { // too wide: up the bar, as in a narrow window
            ctx.save();
            ctx.translate(x, mid);
            ctx.rotate(-Math.PI / 2);
            ctx.fillText(text, 0, 0);
            ctx.restore();
          }
        });
      });
      ctx.restore();
    },
  };
}

// 2940 -> "2.94k", 12.5 -> "12.5"
function compact(v) {
  if (Math.abs(v) >= 1000) return (v / 1000).toLocaleString(undefined, { maximumFractionDigits: 2 }) + "k";
  return v.toLocaleString(undefined, { maximumFractionDigits: 1 });
}

// "in 2026-12", "since 2026-12-01" or "ever", and whether other filters narrow it
function filterScope() {
  const p = new URLSearchParams(state.filters);
  const range = rangeText(p);
  const scope = !range ? "ever" : MONTH_RE.test(range) ? "in " + range : (p.get("from") && p.get("to") ? "in " : "") + range;
  const others = [...p.entries()].some(([k, v]) => k !== "from" && k !== "to" && v && !(k === "type" && v === "all"));
  return scope + (others ? " (filtered)" : "");
}

function renderProjects(o) {
  const scope = filterScope();
  // the projects in CAI (API v2), and as its subtitle those with workloads matching the filters
  $("k-projects").textContent = o.all_projects.toLocaleString();
  $("k-projects-note").textContent = `${o.projects.toLocaleString()} with workloads ${scope}`;
  // a project using several languages counts under each, so Totals is the number of distinct projects
  countTable($("language-table"), o.languages, o.with_runtime, "No runtimes found");
  const none = o.projects - o.with_runtime;
  $("language-source").textContent = `projects with workloads ${scope}, by the runtimes those workloads ran on`;
  $("language-note").textContent = "A project counts under every language it uses." + (!none ? ""
    : ` ${none.toLocaleString()} of these projects ran only workloads without a runtime (models).`);
}

// ---- wiring ------------------------------------------------------------------------------------
async function init() {
  const p = new URLSearchParams(location.search);
  for (const id of ["month-label", "from-label", "to-label", "started-label"]) $(id).title = `In your time zone, ${TZ}`;
  $("month-label").textContent = `Month (${TZ})`;
  if (MONTH_RE.test(p.get("month") || "") && !p.get("from") && !p.get("to")) { // an old ?month= link
    const [from, to] = monthBounds(p.get("month"));
    p.delete("month"); p.set("from", from); p.set("to", to);
  }
  writeSessionForm(p);
  const size = parseInt(p.get("size"), 10);
  if (PAGE_SIZES.includes(size)) state.size = size;
  $("size").value = String(state.size);

  $("f-month").addEventListener("change", () => {
    const m = $("f-month").value;
    if (m === "custom") return; // nothing to fill: the dates are already set
    setRange(...(m ? monthBounds(m) : ["", ""]));
    loadAll();
  });
  for (const id of ["f-from", "f-to"]) $(id).addEventListener("change", syncMonthPick); // Apply loads them
  $("refresh").addEventListener("click", () => refreshData(false));
  $("fetch-all").addEventListener("click", () => refreshData(true));
  $("all-months").addEventListener("click", () => { setRange("", ""); loadAll(); });
  for (const r of document.querySelectorAll("input[name=measure]")) {
    r.addEventListener("change", () => { state.measure = r.value; renderTimeline(); });
  }
  $("filters").addEventListener("submit", (ev) => { ev.preventDefault(); loadAll(); });
  $("reset").addEventListener("click", () => { writeSessionForm(new URLSearchParams()); loadAll(); });
  $("size").addEventListener("change", () => {
    state.size = parseInt($("size").value, 10); state.page = 1; syncUrl(); loadPage();
  });
  $("prev").addEventListener("click", () => { if (state.page > 1) { state.page--; loadPage(); } });
  $("next").addEventListener("click", () => { if (state.page < state.pages) { state.page++; loadPage(); } });

  const c = await loadWhoami();
  if (c && !c.cai_api) {
    $("nokey").hidden = false;
    return;
  }
  loadOptions();
  loadAll();
}

init();
