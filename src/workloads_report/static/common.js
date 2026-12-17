// Shared by every page. Relative URLs only (CAI serves the app under its own host).
// Every value from the database or the CAI API is written with textContent, never innerHTML.
"use strict";

const $ = (id) => document.getElementById(id);
// dataviz reference palette (light): categorical slots in fixed order, and the reserved status colours
const SERIES = "#257de0";
const CATEGORICAL = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
const STATUS_HEX = { good: "#0aac23", warning: "#fbb315", serious: "#f18a59", critical: "#dc3c3d", neutral: "#9c9c9c" };
const OTHER_HEX = "#c4c4c4";
const PAGE_SIZES = [25, 50, 100, 200];
const charts = {};

function el(tag, opts = {}, ...children) {
  const node = document.createElement(tag);
  if (opts.className) node.className = opts.className;
  if (opts.title) node.title = opts.title;
  if (opts.text !== undefined && opts.text !== null) node.textContent = String(opts.text);
  for (const c of children) if (c) node.append(c);
  return node;
}

// a link only for http(s) URLs; anything else becomes plain text
function link(text, url, className) {
  if (typeof url !== "string" || !/^https?:\/\//i.test(url)) return el("span", { className, text });
  const a = el("a", { className, text });
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}

function emptyRow(tbody, cols, text) {
  const td = el("td", { className: "text-center text-body-secondary py-4", text });
  td.colSpan = cols;
  tbody.append(el("tr", {}, td));
}

async function getJson(url) {
  const res = await fetch(url, { headers: { Accept: "application/json" } });
  let body = null;
  try { body = await res.json(); } catch { /* not JSON */ }
  if (!res.ok) throw new Error((body && body.error) || `${res.status} ${res.statusText}`);
  return body;
}

function showError(msg) {
  $("error").textContent = msg || "";
  $("error").hidden = !msg;
}

async function loadWhoami() {
  try {
    const c = await getJson("api/config");
    $("whoami").textContent = c.user ? "Signed in as " + c.user : "";
    return c;
  } catch {
    return null; // cosmetic only
  }
}

// ---- filter form <-> URL (inputs are #f-<key>; #f-all is the "All time" switch) -----------------
function readForm(keys) {
  const p = new URLSearchParams();
  const all = $("f-all") ? $("f-all").checked : false;
  for (const k of keys) {
    if (all && (k === "from" || k === "to")) continue; // all time: no date range
    const v = $("f-" + k).value.trim();
    if (v) p.set(k, v);
  }
  if (all) p.set("all", "1");
  return p;
}

function syncAllToggle() {
  if (!$("f-all")) return;
  const all = $("f-all").checked;
  $("f-from").disabled = all;
  $("f-to").disabled = all;
}

// make sure a <select> can show a value from the URL before its options have loaded
function ensureOption(sel, value, label) {
  if (value && ![...sel.options].some((o) => o.value === value)) {
    const o = el("option", { text: label ?? value });
    o.value = value;
    sel.append(o);
  }
}

function writeForm(p, keys) {
  for (const k of keys) {
    const input = $("f-" + k);
    if (input.tagName === "SELECT") ensureOption(input, p.get(k));
    input.value = p.get(k) || "";
  }
  if ($("f-all")) $("f-all").checked = p.get("all") === "1";
  syncAllToggle();
}

function replaceUrl(p) {
  const qs = p.toString();
  history.replaceState(null, "", qs ? "?" + qs : location.pathname);
}

// ---- charts ------------------------------------------------------------------------------------
function drawChart(canvasId, cfg) {
  if (typeof Chart === "undefined") return;
  if (charts[canvasId]) charts[canvasId].destroy();
  charts[canvasId] = new Chart($(canvasId), cfg);
}

// single-series bar chart: one hue, no legend, tooltip on hover. onClick(index) makes the bars clickable.
function barChart(canvasId, labels, values, horizontal, seriesLabel = "Count", onClick = null) {
  const grid = "rgba(0,0,0,.08)";
  drawChart(canvasId, {
    type: "bar",
    data: { labels, datasets: [{ label: seriesLabel, data: values, backgroundColor: SERIES,
      borderRadius: 4, borderSkipped: "start", maxBarThickness: horizontal ? 16 : 28,
      categoryPercentage: 0.9, barPercentage: 0.9 }] },
    options: {
      indexAxis: horizontal ? "y" : "x",
      maintainAspectRatio: false,
      animation: false,
      plugins: { legend: { display: false }, tooltip: { displayColors: false } },
      onClick: onClick ? (_e, els) => { if (els.length) onClick(els[0].index); } : undefined,
      onHover: onClick ? (e, els) => { e.native.target.style.cursor = els.length ? "pointer" : "default"; } : undefined,
      scales: {
        x: horizontal ? { beginAtZero: true, ticks: { precision: 0 }, grid: { color: grid } } : { grid: { display: false } },
        y: horizontal ? { grid: { display: false }, ticks: { autoSkip: false } } : { beginAtZero: true, ticks: { precision: 0 }, grid: { color: grid } },
      },
    },
  });
}

// part-to-whole doughnut: <= 6 slices (the tail folds into "Other"), 2px surface gap between
// slices, and an HTML legend that gives every slice's name, count and share in text
function doughnutChart(canvasId, legendId, items, colorOf, emptyText = "No data") {
  const MAX = 6;
  const sorted = [...items].sort((a, b) => b.count - a.count);
  let parts = sorted;
  if (sorted.length > MAX) {
    const rest = sorted.slice(MAX - 1).reduce((a, x) => a + x.count, 0);
    parts = [...sorted.slice(0, MAX - 1), { name: "Other", count: rest, other: true }];
  }
  const total = parts.reduce((a, x) => a + x.count, 0);
  const colors = parts.map((x, i) => (x.other ? OTHER_HEX : colorOf(x.name, i)));
  drawChart(canvasId, {
    type: "doughnut",
    data: { labels: parts.map((x) => x.name), datasets: [{ data: parts.map((x) => x.count), backgroundColor: colors,
      borderColor: "#ffffff", borderWidth: 2, hoverOffset: 4 }] },
    options: {
      maintainAspectRatio: false, animation: false, cutout: "62%",
      plugins: { legend: { display: false }, tooltip: { callbacks: {
        label: (c) => ` ${c.parsed.toLocaleString()} (${total ? Math.round((c.parsed / total) * 100) : 0}%)` } } },
    },
  });
  const legend = $(legendId);
  legend.replaceChildren();
  parts.forEach((x, i) => {
    const sw = el("span", { className: "legend-swatch" });
    sw.style.background = colors[i];
    legend.append(el("li", { className: "d-flex align-items-center gap-2" }, sw,
      el("span", { className: "flex-grow-1 text-truncate", text: x.name, title: x.name }),
      el("span", { className: "json-num fw-semibold", text: x.count.toLocaleString() }),
      el("span", { className: "json-num text-body-secondary legend-pct",
        text: total ? Math.round((x.count / total) * 100) + "%" : "–" })));
  });
  if (!parts.length) legend.append(el("li", { className: "text-body-secondary", text: emptyText }));
}

// timeline from the API ({from, to, bucket, points}) as a bar chart; returns the range label
function timelineChart(canvasId, titleId, t, noun, allTime) {
  $(titleId).textContent = `${noun} per ${t.bucket === "month" ? "month" : "day"}`;
  // days within one year read fine as MM-DD; across years keep the year
  const sameYear = t.from && t.from.slice(0, 4) === t.to.slice(0, 4);
  const label = (p) => (t.bucket === "day" && sameYear ? p.slice(5) : p);
  barChart(canvasId, t.points.map((d) => label(d.period)), t.points.map((d) => d.count), false, noun);
  const range = t.from ? `${t.from} → ${t.to}` : "nothing in range";
  return allTime ? `All time (${range})` : range;
}
