"use strict";
(() => {
  // ---------------------------------------------------------------- Token + routing
  // The server prints a URL like /#token=…; the token moves to sessionStorage and the hash becomes a route.
  const initial = new URLSearchParams(location.hash.startsWith("#token=") || location.hash.includes("&token=") ? location.hash.slice(1) : "");
  const token = initial.get("token") || sessionStorage.getItem("nc-token") || "";
  if (initial.get("token")) {
    sessionStorage.setItem("nc-token", initial.get("token"));
    const job = initial.get("job"), page = initial.get("page");
    history.replaceState(null, "", location.pathname + (job ? "#/jobs/" + encodeURIComponent(job) : "#/" + (page || "overview")));
  }

  // Optional children are written as `cond ? node : null`; drop them instead of rendering "null".
  const nativeReplace = Element.prototype.replaceChildren;
  Element.prototype.replaceChildren = function (...kids) {
    return nativeReplace.apply(this, kids.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  };
  const $ = (id) => document.getElementById(id);
  const el = (tag, props = {}, ...children) => {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "style") node.setAttribute("style", v);
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat(Infinity)) if (c !== null && c !== undefined && c !== false) node.append(c.nodeType ? c : document.createTextNode(String(c)));
    return node;
  };
  const svgEl = (tag, attrs = {}) => {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    return node;
  };
  const svgText = (attrs, text) => { const t = svgEl("text", attrs); t.textContent = text; return t; };
  const icon = (markup, cls = "") => { const s = svgEl("svg", { viewBox: "0 0 24 24", "aria-hidden": "true", class: cls }); s.innerHTML = markup; return s; };  // static markup only

  class ApiError extends Error { constructor(message, status) { super(message); this.status = status; } }
  async function api(path, options = {}) {
    let res;
    try {
      res = await fetch("/api/" + path, { ...options, headers: { "X-Neocompute-Token": token } });
    } catch (e) {
      throw new ApiError("the dashboard server is not answering (is `ncpt dashboard` still running?)", 0);
    }
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new ApiError(body.error || res.statusText, res.status);
    return body;
  }

  // ---------------------------------------------------------------- Formatting
  const compact = (n) => n == null ? "–" : n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e4 ? (n / 1e3).toFixed(1) + "K" : Math.round(n).toLocaleString();
  const usd = (n, { exact = false } = {}) => {
    if (n == null) return "–";
    if (n === 0) return "$0";
    if (n < 0.01) return exact ? "$" + n.toFixed(4) : "<$0.01";
    if (n < 1 && exact) return "$" + n.toFixed(3);
    if (n < 1000) return "$" + n.toFixed(2);
    return "$" + Math.round(n).toLocaleString();
  };
  const rate = (n) => n == null ? "unknown" : n === 0 ? "free" : usd(n, { exact: true }) + "/h";
  const hrs = (v) => v == null ? "–" : v >= 100 ? Math.round(v).toLocaleString() + " h" : v >= 10 ? v.toFixed(0) + " h" : v >= 1 ? v.toFixed(1) + " h" : v * 60 >= 1 ? Math.round(v * 60) + " min" : v > 0 ? "<1 min" : "0 h";
  const duration = (s) => {
    if (s == null) return "–";
    s = Math.max(0, Math.round(s));
    if (s < 60) return s + "s";
    if (s < 3600) return Math.floor(s / 60) + "m " + String(s % 60).padStart(2, "0") + "s";
    if (s < 86400) return Math.floor(s / 3600) + "h" + (s % 3600 >= 60 ? " " + String(Math.floor(s % 3600 / 60)).padStart(2, "0") + "m" : "");
    return Math.floor(s / 86400) + "d" + (s % 86400 >= 3600 ? " " + Math.floor(s % 86400 / 3600) + "h" : "");
  };
  const ago = (iso) => {
    if (!iso) return "–";
    const s = (Date.now() - new Date(iso).getTime()) / 1000;
    if (s < 45) return "just now";
    if (s < 3600) return Math.max(1, Math.round(s / 60)) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    if (s < 86400 * 30) return Math.floor(s / 86400) + "d ago";
    return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  };
  const fullTime = (iso) => iso ? new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "medium" }) : "–";
  const shortDay = (d) => new Date(d + "T00:00:00").toLocaleDateString(undefined, { month: "short", day: "numeric" });
  const longDay = (d) => new Date(d + "T00:00:00").toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  const pct = (v) => v == null ? "–" : (v * 100 >= 99.95 || v === 0 ? (v * 100).toFixed(0) : (v * 100).toFixed(1)) + "%";
  const bytes = (b) => b < 1e3 ? b + " B" : b < 1e6 ? (b / 1e3).toFixed(1) + " KB" : b < 1e9 ? (b / 1e6).toFixed(1) + " MB" : (b / 1e9).toFixed(2) + " GB";

  const ICONS = {
    succeeded: '<circle cx="12" cy="12" r="10" fill="currentColor"/><path d="M7.5 12.5l3 3 6-6.5" stroke="#fff" stroke-width="2.2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
    failed: '<circle cx="12" cy="12" r="10" fill="currentColor"/><path d="M8.5 8.5l7 7M15.5 8.5l-7 7" stroke="#fff" stroke-width="2.2" stroke-linecap="round"/>',
    cancelled: '<circle cx="12" cy="12" r="10" fill="currentColor"/><path d="M7.5 12h9" stroke="#fff" stroke-width="2.4" stroke-linecap="round"/>',
    running: '<circle cx="12" cy="12" r="9" stroke="currentColor" stroke-opacity=".25" stroke-width="3" fill="none"/><path class="spin" d="M12 3a9 9 0 0 1 9 9" stroke="currentColor" stroke-width="3" fill="none" stroke-linecap="round"/>',
    pending: '<circle cx="12" cy="12" r="9" stroke="currentColor" stroke-width="2.2" fill="none" stroke-dasharray="3 3.2"/>',
    copy: '<rect x="9" y="9" width="11" height="11" rx="2" fill="none" stroke="currentColor" stroke-width="2"/><path d="M5 15V5a2 2 0 0 1 2-2h8" fill="none" stroke="currentColor" stroke-width="2"/>',
  };
  ICONS.submitting = ICONS.pending;
  const isActive = (j) => ["submitting", "pending", "running"].includes(j.state);
  const isPreempted = (j) => j.state === "failed" && j.failure === "preempted";
  function badge(job) {
    if (isPreempted(job)) return el("span", { class: "badge pending", title: "its spot machine was taken back; the call moves on to another" }, icon(ICONS.pending), el("span", { text: "preempted" }));
    const label = job.state === "failed" && job.failure && job.failure !== "application"
      ? el("span", {}, "failed ", el("span", { class: "why", text: "· " + job.failure }))
      : el("span", { text: job.state });
    return el("span", { class: "badge " + job.state }, icon(ICONS[job.state] || ICONS.pending), label);
  }
  const jobDuration = (j) => j.queued_seconds != null ? "queued " + duration(j.queued_seconds) : duration(j.duration_seconds);
  const jobPrice = (j) => rate(j.price_per_hour);
  function copyButton(text, label = text) {
    return el("button", { class: "copy", title: "Copy " + text, onclick: (e) => { e.stopPropagation(); copy(text); } }, label, icon(ICONS.copy));
  }
  async function copy(text) {
    try { await navigator.clipboard.writeText(text); toast("Copied"); } catch { toast("Could not copy"); }
  }
  function toast(message) {
    const t = $("toast");
    t.textContent = message;
    t.classList.add("show");
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => t.classList.remove("show"), 2600);
  }
  function confirmDialog(title, text, ok = "OK") {
    const d = $("confirm");
    $("confirm-title").textContent = title;
    $("confirm-text").textContent = text;
    $("confirm-yes").textContent = ok;
    return new Promise((resolve) => {
      const done = (v) => { d.close(); resolve(v); };
      $("confirm-yes").onclick = () => done(true);
      $("confirm-no").onclick = () => done(false);
      d.oncancel = () => resolve(false);
      d.showModal();
    });
  }
  // Provider reasons quote commands in backticks: show those as code.
  const withCode = (text) => String(text).split("`").map((part, i) => i % 2 ? el("code", { text: part }) : part);
  const empty = (title, ...rest) => el("div", { class: "empty" }, el("div", { class: "big", text: title }), ...rest);

  // ---------------------------------------------------------------- Theme
  const root = document.documentElement;
  const prefersDark = matchMedia("(prefers-color-scheme: dark)");
  const applyTheme = () => root.setAttribute("data-theme", localStorage.getItem("nc-theme") || (prefersDark.matches ? "dark" : "light"));
  applyTheme();
  prefersDark.addEventListener("change", () => { applyTheme(); redrawCharts(); });
  $("theme").addEventListener("click", () => {
    localStorage.setItem("nc-theme", root.getAttribute("data-theme") === "dark" ? "light" : "dark");
    applyTheme();
    redrawCharts();
  });
  const css = (name) => getComputedStyle(root).getPropertyValue(name).trim();

  // ---------------------------------------------------------------- State
  const saved = JSON.parse(localStorage.getItem("nc-prefs") || "{}");
  const state = {
    page: "overview",
    summary: null, spend: null, credits: null, jobs: [], providers: null, volumes: null, config: null, prices: null,
    range: saved.range || 14,
    metric: ["jobs", "gpu_hours", "hours", "usd"].includes(saved.metric) ? saved.metric : "jobs",
    spendDays: saved.spendDays || 30, spendBy: saved.spendBy || "provider",
    filter: "all", provider: "", fn: "", search: "",
    sort: { key: "created_at", dir: -1 }, pageNo: 0, pageSize: 50,
    dense: Boolean(saved.dense),
    open: null, tab: "output", detail: null, logs: "",
    priceQuery: { gpu: saved.gpu || "", count: 0, cpu: "", memory: "", hours: 10, metric: "", all: false },
    provFilter: "all",
    lastUpdate: 0, online: true,
  };
  const savePrefs = () => localStorage.setItem("nc-prefs", JSON.stringify({ range: state.range, metric: state.metric, spendDays: state.spendDays, spendBy: state.spendBy, dense: state.dense, gpu: state.priceQuery.gpu }));

  // ---------------------------------------------------------------- Navigation
  const PAGES = [
    ["overview", "Overview", '<path d="M3 13h8V3H3zM13 21h8V11h-8zM3 21h8v-6H3zM13 3v6h8V3z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>'],
    ["jobs", "Jobs", '<path d="M4 6h16M4 12h16M4 18h10" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>'],
    ["spend", "Spend", '<circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="2"/><path d="M14.8 9.2c-.5-.9-1.5-1.4-2.8-1.4-1.6 0-2.8.8-2.8 2s1 1.8 2.8 2.2 2.9 1 2.9 2.2-1.2 2.1-2.9 2.1c-1.4 0-2.5-.6-3-1.6M12 6v1.8M12 16.3V18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>'],
    ["prices", "Prices", '<path d="M4 20V10M10 20V4M16 20v-7M22 20H2" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>'],
    ["providers", "Providers", '<rect x="3" y="4" width="18" height="7" rx="2" fill="none" stroke="currentColor" stroke-width="2"/><rect x="3" y="13" width="18" height="7" rx="2" fill="none" stroke="currentColor" stroke-width="2"/><path d="M7 7.5h.01M7 16.5h.01" stroke="currentColor" stroke-width="3" stroke-linecap="round"/>'],
    ["volumes", "Volumes", '<ellipse cx="12" cy="6" rx="8" ry="3" fill="none" stroke="currentColor" stroke-width="2"/><path d="M4 6v12c0 1.66 3.58 3 8 3s8-1.34 8-3V6M4 12c0 1.66 3.58 3 8 3s8-1.34 8-3" fill="none" stroke="currentColor" stroke-width="2"/>'],
    ["settings", "Settings", '<circle cx="12" cy="12" r="3" fill="none" stroke="currentColor" stroke-width="2"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" fill="none" stroke="currentColor" stroke-width="1.6"/>'],
  ];
  $("nav").replaceChildren(...PAGES.map(([key, label, svg]) =>
    el("a", { href: "#/" + key, "data-nav": key }, icon(svg), label, key === "jobs" ? el("span", { class: "count", id: "nav-running", title: "running or pending" }) : null)));
  $("menu").addEventListener("click", () => $("side").classList.toggle("open"));

  function parseRoute() {
    const raw = location.hash.replace(/^#\/?/, "");
    const [path, qs] = raw.split("?");
    const parts = path.split("/").filter(Boolean).map(decodeURIComponent);
    return { page: PAGES.some(([k]) => k === parts[0]) ? parts[0] : "overview", rest: parts.slice(1), query: new URLSearchParams(qs || "") };
  }
  function route() {
    const { page, rest, query } = parseRoute();
    const changed = page !== state.page;
    state.page = page;
    document.querySelectorAll(".page").forEach((p) => p.classList.toggle("active", p.dataset.page === page));
    document.querySelectorAll("[data-nav]").forEach((a) => {
      if (a.dataset.nav === page) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    });
    const meta = PAGES.find(([k]) => k === page);
    $("page-title").textContent = meta[1];
    document.title = meta[1] + " · NeoCompute";
    $("side").classList.remove("open");
    if (page === "jobs" && rest[0]) openJob(rest[0], false);
    else if (state.open) closeJob(false);
    if (page === "prices") {
      for (const k of ["gpu", "count", "cpu", "memory", "hours", "metric"]) if (query.has(k)) state.priceQuery[k] = k === "count" ? Number(query.get(k)) || 0 : query.get(k);
      if (query.has("all")) state.priceQuery.all = query.get("all") === "1";
      syncPriceInputs();
    }
    if (changed) { window.scrollTo(0, 0); loadPage(true); }
  }
  window.addEventListener("hashchange", route);

  // ---------------------------------------------------------------- Connection + freshness
  function setOnline(ok, message) {
    state.online = ok;
    $("conn").classList.toggle("down", !ok);
    $("conn").lastChild.textContent = ok ? "connected" : "disconnected";
    $("banner").classList.toggle("show", !ok);
    if (!ok) $("banner-text").textContent = message;
  }
  function handleError(e) {
    if (e.status === 401) setOnline(false, "This page needs the link printed by `ncpt dashboard`: it carries an access token. Open that link again.");
    else if (e.status === 0 || e.status === undefined) setOnline(false, "Lost contact with the dashboard server: " + e.message);
    else toast(e.message);
  }
  function markUpdated() { state.lastUpdate = Date.now(); tickUpdated(); }
  function tickUpdated() {
    if (!state.lastUpdate) return;
    const s = Math.round((Date.now() - state.lastUpdate) / 1000);
    $("updated").textContent = s < 5 ? "Updated just now" : "Updated " + (s < 60 ? s + "s" : Math.floor(s / 60) + "m") + " ago";
  }
  setInterval(tickUpdated, 1000);
  $("banner-retry").addEventListener("click", () => loadPage(true));

  // ---------------------------------------------------------------- Charts: shared
  const tipFor = (wrap) => wrap.querySelector(".tooltip") || wrap.appendChild(el("div", { class: "tooltip", role: "tooltip" }));
  function placeTip(wrap, tip, x, y) {
    const w = wrap.clientWidth, tw = tip.offsetWidth, th = tip.offsetHeight;
    let left = x + 14, top = y - th - 10;
    if (left + tw > w) left = x - tw - 14;
    if (top < 0) top = y + 14;
    tip.style.transform = `translate(${Math.max(0, left)}px, ${top}px)`;
  }
  function niceScale(max, ticks = 4) {
    if (!(max > 0)) return { max: ticks, step: 1 };
    const raw = max / ticks;
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
    return { max: step * ticks, step };
  }
  const tickLabel = (v, unit) => unit === "usd" ? (v === 0 ? "$0" : v < 1 ? "$" + v.toFixed(2) : v < 10 ? "$" + (Number.isInteger(v) ? v : v.toFixed(1)) : "$" + compact(v)) : unit === "h" ? (Number.isInteger(v) ? v : v.toFixed(1)) + "h" : (Number.isInteger(v) ? compact(v) : v.toFixed(1));
  function roundedTop(x, y0, w, h, r) {
    r = Math.min(r, h, w / 2);
    if (h <= 0) return "";
    return `M${x},${y0 + h} L${x},${y0 + r} Q${x},${y0} ${x + r},${y0} L${x + w - r},${y0} Q${x + w},${y0} ${x + w},${y0 + r} L${x + w},${y0 + h} Z`;
  }
  function roundedEnd(x, y, w, h, r) {
    r = Math.min(r, w, h / 2);
    if (w <= 0) return "";
    return `M${x},${y} L${x + w - r},${y} Q${x + w},${y} ${x + w},${y + r} L${x + w},${y + h - r} Q${x + w},${y + h} ${x + w - r},${y + h} L${x},${y + h} Z`;
  }
  function redrawCharts() {
    if (state.spend && state.page === "overview") renderActivity();
    if (state.spend && state.page === "spend") renderSpendChart();
    if (state.prices && state.page === "prices") renderPriceChart();
  }
  let resizeTimer;
  new ResizeObserver(() => { clearTimeout(resizeTimer); resizeTimer = setTimeout(redrawCharts, 80); }).observe(document.querySelector(".content"));

  // ---------------------------------------------------------------- Overview
  const RANGES = [[7, "7 days"], [14, "14 days"], [30, "30 days"], [90, "90 days"]];
  function renderRange() {
    $("range").replaceChildren(...RANGES.map(([d, label]) => el("button", { class: state.range === d ? "on" : "", "aria-pressed": String(state.range === d), onclick: () => {
      state.range = d; savePrefs(); renderRange(); $("tiles").classList.add("loading"); loadOverview(false);
    } }, label)));
  }
  function tile(label, value, note, title) {
    return el("div", { class: "card tile", title }, el("div", { class: "label", text: label }), el("div", { class: "value" }, value), el("div", { class: "note" }, note || ""));
  }
  const creditRows = () => (state.credits || []).flatMap((p) => p.credits.filter((q) => !creditsCover(p, q)));
  function renderTiles() {
    const s = state.summary, { totals: t, daily, now } = state.spend;
    const lowest = creditRows().filter((q) => q.limit > 0).sort((a, b) => a.remaining / a.limit - b.remaining / b.limit)[0];
    $("tiles").replaceChildren(
      tile("Jobs", compact(t.jobs), t.jobs ? [el("b", { text: compact(t.active) }), " active · ", el("b", { text: compact(t.cancelled) }), " cancelled"] : "none in this range"),
      tile("Success rate", pct(t.success_rate), t.succeeded + t.failed ? [el("b", { text: compact(t.failed) }), ` failed of ${compact(t.succeeded + t.failed)} finished`] : "nothing finished yet",
        "succeeded ÷ (succeeded + failed); cancelled and preempted jobs don't count"),
      tile("Compute", [hrs(t.gpu_hours).replace(" h", ""), el("small", { text: t.gpu_hours >= 1 || t.gpu_hours === 0 ? "GPU h" : "" })], [el("b", { text: hrs(t.hours) }), " total runtime"]),
      tile("You paid", usd(t.paid_usd), [el("b", { text: usd(t.credits_usd) }), " covered by credits"], unknownNote(t)),
      tile("Running now", compact(s.running), now.usd_per_hour ? [el("b", { text: rate(now.usd_per_hour) }), " at list price"] : s.running ? "pending or running" : "idle"),
      lowest ? tile("Least credit left", pct(lowest.remaining / lowest.limit), [el("b", { text: lowest.provider }), ` · ${usd(lowest.remaining)} of ${usd(lowest.limit)}`]) : null,
    );
    $("tiles").classList.remove("loading");
    $("range-note").textContent = `since ${shortDay(daily[0].date)}`;
    renderSummaryBits();
  }
  const unknownNote = (t) => t.unknown_cost_jobs ? `${plural(t.unknown_cost_jobs, "job")} with an unknown price not counted` : undefined;
  function renderSummaryBits() {
    $("nav-running").textContent = state.summary.running ? String(state.summary.running) : "";
    $("version").textContent = "v" + state.summary.version;
  }

  const OUTCOMES = [
    { key: "succeeded", label: "Succeeded", color: "--series-1" },
    { key: "failed", label: "Failed", color: "--series-2" },
    { key: "other", label: "Other", color: "--series-3" },
  ];
  const METRICS = [["jobs", "Jobs"], ["gpu_hours", "GPU hours"], ["hours", "Hours"], ["usd", "Cost"]];
  function renderActivityControls() {
    $("activity-metric").replaceChildren(...METRICS.map(([k, label]) => el("button", { class: state.metric === k ? "on" : "", "aria-pressed": String(state.metric === k), onclick: () => {
      state.metric = k; savePrefs(); renderActivityControls(); renderActivity();
    } }, label)));
    $("activity-legend").replaceChildren(...(state.metric === "jobs" ? OUTCOMES.map((s) => el("span", {}, el("i", { style: `background: var(${s.color})` }), s.label)) : []));
    $("activity-title").textContent = { jobs: "Jobs per day", gpu_hours: "GPU hours per day", hours: "Hours per day", usd: "Cost per day, at list price" }[state.metric];
  }
  function renderActivity() {
    const daily = state.spend.daily.map((d) => ({ ...d, other: d.active + d.cancelled + d.preempted }));
    const metric = state.metric, [, name] = METRICS.find(([k]) => k === metric);
    columnChart($("activity"), {
      daily, unit: metric === "usd" ? "usd" : metric === "jobs" ? "" : "h", floor: metric === "jobs" ? 4 : 0,
      label: `${$("activity-title").textContent}, last ${daily.length} days`,
      series: metric === "jobs" ? OUTCOMES.map((s) => ({ label: s.label, color: s.color, of: (d) => d[s.key], always: true })) : [{ label: name, color: "--series-1", of: (d) => d[metric], always: true }],
      value: (v) => metric === "jobs" ? v : metric === "usd" ? usd(v, { exact: true }) : hrs(v),
      note: (d) => `${plural(d.jobs, "job")} · ${hrs(d.gpu_hours)} GPU · ${usd(d.usd)}`,
      nothing: ["Nothing in this range", "Call ", el("code", { text: "fn.remote()" }), " or ", el("code", { text: "fn.spawn()" }), " and jobs show up here."],
    });
  }
  // One column per day, stacked by series. `always`: keep the series in the tooltip when it is zero.
  function columnChart(wrap, { daily, series, unit, floor = 0, label, value, note, nothing }) {
    const width = Math.max(wrap.clientWidth, 300), height = 240;
    const totalOf = (d) => series.reduce((sum, s) => sum + s.of(d), 0);
    const peak = Math.max(0, ...daily.map(totalOf));
    const scale = niceScale(Math.max(floor, peak) || 1);
    const pad = { l: 46, r: 4, t: 8, b: 24 };
    const innerW = width - pad.l - pad.r, innerH = height - pad.t - pad.b;
    const band = innerW / daily.length;
    const barW = Math.max(2, Math.min(28, band - Math.max(2, band * 0.32)));
    const y = (v) => pad.t + innerH - (v / scale.max) * innerH;
    const svg = svgEl("svg", { viewBox: `0 0 ${width} ${height}`, height, role: "img", "aria-label": label });
    for (let v = 0; v <= scale.max + 1e-9; v += scale.step) {
      const yy = y(v);
      svg.append(svgEl("line", { x1: pad.l, x2: width - pad.r, y1: yy, y2: yy, stroke: css(v === 0 ? "--axis" : "--grid"), "stroke-width": 1 }));
      svg.append(svgText({ x: pad.l - 8, y: yy + 3.5, "text-anchor": "end", class: "axis-text" }, tickLabel(v, unit)));
    }
    const labelEvery = Math.ceil(daily.length / Math.max(2, Math.floor(innerW / 64)));
    const tip = tipFor(wrap);
    const cols = daily.map((d, i) => {
      const cx = pad.l + band * i + band / 2;
      const g = svgEl("g", { class: "col" });
      let base = 0;
      const parts = series.filter((s) => s.of(d) > 0);
      parts.forEach((s, j) => {
        const v = s.of(d), top = y(base + v), last = j === parts.length - 1;
        const h = Math.max(last ? 1 : 0, y(base) - (j > 0 ? 2 : 0) - top);  // 2px of surface between segments
        if (h > 0) g.append(svgEl("path", { d: last ? roundedTop(cx - barW / 2, top, barW, h, 4) : `M${cx - barW / 2},${top} h${barW} v${h} h${-barW} Z`, fill: css(s.color), class: "mark" }));
        base += v;
      });
      if ((daily.length - 1 - i) % labelEvery === 0) svg.append(svgText({ x: cx, y: height - 6, "text-anchor": "middle", class: "axis-text" }, shortDay(d.date)));
      svg.append(g);
      return { g, cx, d };
    });
    const hit = svgEl("rect", { x: pad.l, y: pad.t, width: innerW, height: innerH, fill: "transparent", tabindex: 0, "aria-label": "Hover or use arrow keys for daily values" });
    let current = -1;
    const show = (i, px, py) => {
      if (i < 0 || i >= cols.length) return;
      if (current !== i) { cols.forEach((c, j) => c.g.classList.toggle("hovered", j === i)); current = i; }
      const { d, cx } = cols[i];
      tip.replaceChildren(
        el("div", { class: "t-title", text: longDay(d.date) }),
        ...series.filter((s) => s.always || s.of(d) > 0).map((s) => el("div", { class: "t-row" }, el("i", { class: "key", style: `background: var(${s.color})` }), el("b", { text: value(s.of(d)) }), el("span", { text: s.label }))),
        el("div", { class: "t-note", text: note(d) }),
      );
      tip.classList.add("show");
      placeTip(wrap, tip, px ?? cx, py ?? y(totalOf(d)));
    };
    const hide = () => { cols.forEach((c) => c.g.classList.remove("hovered")); tip.classList.remove("show"); current = -1; };
    hit.addEventListener("pointermove", (e) => {
      const r = svg.getBoundingClientRect();
      const x = (e.clientX - r.left) * (width / r.width);
      show(Math.floor((x - pad.l) / band), x, (e.clientY - r.top) * (height / r.height));
    });
    hit.addEventListener("pointerleave", hide);
    hit.addEventListener("blur", hide);
    hit.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
        e.preventDefault();
        show(Math.min(cols.length - 1, Math.max(0, (current < 0 ? cols.length - 1 : current) + (e.key === "ArrowRight" ? 1 : -1))));
      }
    });
    svg.append(hit);
    wrap.replaceChildren(svg, tip);
    if (!peak) {
      const [title, ...rest] = nothing;
      wrap.append(el("div", { class: "empty", style: "position:absolute; inset:0; display:grid; place-items:center; pointer-events:none" },
        el("div", {}, el("div", { class: "big", text: title }), ...rest)));
    }
  }

  const quotaWhen = (q) => q.expires_at ? "expires " + new Date(q.expires_at).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" })
    : q.resets_at ? "resets " + new Date(q.resets_at).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" })
    : "doesn't refill";
  const quotaLabel = (q) => q.name.replace(new RegExp("^" + q.provider + "_"), "").replace(/_/g, " ");
  function quotaMeter(q, { showProvider = false } = {}) {
    const usedPct = q.limit ? Math.min(100, (100 * q.used) / q.limit) : 100;
    const heldPct = q.limit ? Math.min(100 - usedPct, (100 * q.reserved) / q.limit) : 0;
    const level = usedPct + heldPct >= 90 ? "crit" : usedPct + heldPct >= 75 ? "warn" : "";
    const detail = `${usd(q.used)} used${q.source === "provider" ? " (reported by " + q.provider + ")" : " by neocompute jobs"}` +
      (q.reserved ? `, ${usd(q.reserved)} held by running jobs` : "");
    return el("div", { class: "meter-row", title: detail },
      el("div", { class: "top-line" },
        el("div", { class: "name" }, showProvider ? [el("b", { text: q.provider }), " "] : null, el("span", { text: quotaLabel(q) })),
        el("div", { class: "fig" }, el("b", { text: usd(q.remaining) }), " left of " + usd(q.limit))),
      el("div", { class: "meter " + level, role: "meter", "aria-valuemin": 0, "aria-valuemax": q.limit, "aria-valuenow": q.used + q.reserved, "aria-label": `${q.provider} ${quotaLabel(q)}` },
        el("div", { class: "used", style: `width: ${usedPct}%` }),
        heldPct > 0 ? el("div", { class: "held", style: `width: ${heldPct}%` }) : null),
      el("div", { class: "foot" }, el("span", { text: quotaWhen(q) }), el("span", { text: q.reserved ? usd(q.reserved) + " held" : q.source === "provider" ? "from " + q.provider : "tracked locally" })));
  }
  // Credits still cover the whole bill: the provider doesn't report what's left, so show what they covered.
  function creditLine(p, q) {
    const b = p.billing;
    return el("div", { class: "meter-row", title: `${usd(b.used_usd)} used this period, $0 billed. free_only counts ${usd(q.limit)} of credit; set monthly_credits_usd to your full credit to use the rest.` },
      el("div", { class: "top-line" }, el("div", { class: "name" }, el("b", { text: p.provider }), " ", el("span", { text: "covered by credits" })),
        el("div", { class: "fig" }, el("b", { text: usd(b.credits_usd) }), " this month")),
      el("div", { class: "meter full" }, el("div", { class: "used", style: "width: 100%" })),
      el("div", { class: "foot" }, el("span", { text: quotaWhen(q) }), el("span", { text: "$0 billed" })));
  }
  function creditsCover(p, q) {
    const b = p.billing;
    return Boolean(b && b.billed_usd <= 0.005 && b.credits_usd > 0 && q.source === "provider" && q.used > q.limit);
  }
  function providerMeters(p, showProvider) {
    return p.credits.map((q) => creditsCover(p, q) ? creditLine(p, q) : quotaMeter(q, { showProvider }));
  }
  function renderCredits() {
    const box = $("allowances");
    const shown = state.credits.filter((p) => p.credits.length || p.error);
    if (!shown.length) {
      box.replaceChildren(empty("No free credits set up", "Modal's monthly credit and others show here once you ", el("code", { text: "ncpt login" }), "."));
      return;
    }
    box.replaceChildren(...shown.flatMap((p) => [
      ...providerMeters(p, true),
      p.error ? el("div", { class: "faint", style: "font-size:12px", text: `${p.provider}: couldn't read credits (${p.error})` }) : null,
    ]).filter(Boolean));
  }
  function showProviderJobs(name) { state.provider = name; state.filter = "all"; state.fn = ""; location.hash = "#/jobs"; }
  function renderUsageTable() {
    const { days, groups, totals } = state.spend, rows = groups.provider;
    $("usage-sub").textContent = `last ${days} days`;
    if (!rows.length) { $("usage-table").replaceChildren(empty("Nothing in this range")); return; }
    $("usage-table").replaceChildren(spendTable(rows, totals, "Provider", (r) => showProviderJobs(r.name)));
  }

  // ---------------------------------------------------------------- Spend
  // A provider keeps its colour whatever else is on the page. Those not listed never cost anything.
  const PROVIDER_COLORS = ["modal", "huggingface", "runpod", "vast", "gcp", "lightning", "thunder", "colab"];
  const providerColor = (name) => PROVIDER_COLORS.includes(name) ? `--p${PROVIDER_COLORS.indexOf(name) + 1}` : "--muted-mark";
  const SPEND_BY = [["provider", "Provider"], ["function", "Function"], ["gpu", "GPU"]];
  function spendTable(rows, totals, label, onRow) {
    const peak = Math.max(...rows.map((r) => r.usd), 0);
    const cost = (r) => !r.usd && !r.unknown_cost_jobs ? "free" : usd(r.usd) + (r.unknown_cost_jobs ? "+" : "");
    const cells = (r) => [
      el("td", { class: "num", text: compact(r.jobs) }),
      el("td", { class: "num" + (r.failed ? "" : " faint"), text: compact(r.failed) }),
      el("td", { class: "num", text: hrs(r.hours) }),
      el("td", { class: "num", text: r.gpu_hours ? hrs(r.gpu_hours) : "–" }),
    ];
    const money = (r) => [
      el("td", { class: "num" + (r.credits_usd > 0 ? "" : " faint"), text: usd(r.credits_usd) }),
      el("td", { class: "num" + (r.paid_usd > 0 ? "" : " faint") }, el("b", { style: "font-weight:600", text: usd(r.paid_usd) })),
    ];
    return el("table", {},
      el("thead", {}, el("tr", {}, ...[label, "Jobs", "Failed", "Hours", "GPU h", "Cost", "Credits", "You paid"].map((h, i) => el("th", { class: i ? "num" : "", text: h })))),
      el("tbody", {}, ...rows.map((r) => el("tr", { class: "clickable", tabindex: 0, onclick: () => onRow(r), onkeydown: (e) => { if (e.key === "Enter") onRow(r); } },
        el("td", { style: "white-space:nowrap" }, label === "Provider" ? el("i", { class: "swatch", style: `background: var(${providerColor(r.name)})` }) : null, el("b", { style: "font-weight:560", text: r.name }), r.active ? el("span", { class: "tag info", style: "margin-left:8px", text: r.active + " active" }) : null),
        ...cells(r),
        el("td", { class: "num", title: unknownNote(r) }, el("span", { style: "display:inline-flex; align-items:center; gap:8px; justify-content:flex-end" },
          r.usd > 0 ? el("span", { style: `display:inline-block; height:6px; border-radius:3px; background: var(--series-1); width:${Math.max(2, 48 * r.usd / peak)}px` }) : null, cost(r))),
        ...money(r)))),
      rows.length > 1 ? el("tfoot", {}, el("tr", {}, el("td", {}, el("b", { text: "Total" })), ...cells(totals), el("td", { class: "num", text: cost(totals) }), ...money(totals))) : null);
  }
  function renderSpendRange() {
    $("spend-range").replaceChildren(...RANGES.map(([d, label]) => el("button", { class: state.spendDays === d ? "on" : "", "aria-pressed": String(state.spendDays === d), onclick: () => {
      state.spendDays = d; savePrefs(); renderSpendRange(); loadSpend();
    } }, label)));
    $("spend-by").replaceChildren(...SPEND_BY.map(([k, label]) => el("button", { class: state.spendBy === k ? "on" : "", "aria-pressed": String(state.spendBy === k), onclick: () => {
      state.spendBy = k; savePrefs(); renderSpendRange(); renderSpendTables();
    } }, label)));
  }
  function renderSpend() {
    const { totals: t, month, now, daily } = state.spend;
    $("spend-note").textContent = `since ${shortDay(daily[0].date)}`;
    $("spend-tiles").replaceChildren(
      tile("You paid this month", usd(month.paid_usd), `${plural(month.jobs, "job")} this month`),
      tile("Covered by credits", usd(month.credits_usd), "this month"),
      tile("Running now", now.running ? rate(now.usd_per_hour) : "–", now.running ? [el("b", { text: rate(now.paid_usd_per_hour) === "free" ? "$0/h" : rate(now.paid_usd_per_hour) }), ` yours · ${plural(now.running, "job")}`] : "nothing running"),
      tile(`Cost, ${state.spend.days} days`, usd(t.usd), [el("b", { text: usd(t.paid_usd) }), " paid by you"], unknownNote(t)),
      tile("Per GPU hour", t.gpu_hours > 0 ? usd(t.usd / t.gpu_hours, { exact: true }) : "–", t.gpu_hours > 0 ? `over ${hrs(t.gpu_hours)}` : "no GPU jobs", "all cost in this range divided by its GPU hours, free hardware included"),
    );
    renderSpendChart();
    renderSpendTables();
  }
  function renderSpendTables() {
    const { groups, totals, calls } = state.spend, by = state.spendBy;
    const label = SPEND_BY.find(([k]) => k === by)[1];
    const open = (r) => {
      if (by === "provider") return showProviderJobs(r.name);
      state.provider = ""; state.filter = "all"; state.fn = by === "function" ? r.name : "";
      location.hash = "#/jobs";
    };
    $("spend-table").replaceChildren(groups[by].length ? spendTable(groups[by], totals, label, open) : empty("No jobs in this range"));
    $("spend-calls").replaceChildren(!calls.length ? empty("Nothing has cost anything in this range") : el("table", {},
      el("thead", {}, el("tr", {}, ...["Function", "Where", "Attempts", "Hours", "Cost", "Started"].map((h, i) => el("th", { class: i > 1 ? "num" : "", text: h })))),
      el("tbody", {}, ...calls.map((c) => el("tr", { class: "clickable", tabindex: 0, onclick: () => goJob(c.job_id), onkeydown: (e) => { if (e.key === "Enter") goJob(c.job_id); } },
        el("td", {}, el("span", { class: "fn", text: c.function || "–" })),
        el("td", { text: c.providers.join(" → ") }),
        el("td", { class: "num", text: c.jobs }),
        el("td", { class: "num", text: hrs(c.hours) }),
        el("td", { class: "num" }, el("b", { style: "font-weight:600", text: usd(c.usd) })),
        el("td", { class: "num muted", title: fullTime(c.created_at), text: ago(c.created_at) }))))));
  }
  function renderSpendChart() {
    const daily = state.spend.daily;
    const names = [...new Set(daily.flatMap((d) => Object.keys(d.by_provider)))];
    const series = [...PROVIDER_COLORS.filter((p) => names.includes(p)).map((p) => ({ label: p, color: providerColor(p), of: (d) => d.by_provider[p] || 0 })),
      ...(names.some((n) => !PROVIDER_COLORS.includes(n)) ? [{ label: "other", color: "--muted-mark", of: (d) => Object.entries(d.by_provider).reduce((s, [k, v]) => s + (PROVIDER_COLORS.includes(k) ? 0 : v), 0) }] : [])];
    $("spend-legend").replaceChildren(...(series.length > 1 ? series.map((s) => el("span", {}, el("i", { style: `background: var(${s.color})` }), s.label)) : []));
    columnChart($("spend-chart"), {
      daily, series, unit: "usd", label: `Cost per day, last ${daily.length} days`, value: (v) => usd(v, { exact: true }),
      note: (d) => `${usd(d.usd)} in all · ${usd(d.paid_usd)} paid by you · ${plural(d.jobs, "job")}`,
      nothing: ["Nothing spent in this range", "Jobs that cost something show up here, free credits included."],
    });
  }
  async function loadSpend() {
    try {
      const days = state.spendDays;
      const [summary, spend] = await Promise.all([api("summary"), api("spend?days=" + days)]);
      if (days !== state.spendDays || state.page !== "spend") return;
      state.summary = summary; state.spend = spend;
      setOnline(true);
      renderSummaryBits(); renderSpend(); markUpdated();
    } catch (e) { handleError(e); }
  }

  function renderAttention() {
    const active = state.jobs.filter(isActive);
    const day = Date.now() - 86400000 * Math.max(1, Math.min(state.range, 7));
    const failed = state.jobs.filter((j) => j.state === "failed" && !isPreempted(j) && new Date(j.created_at).getTime() >= day).slice(0, 8);
    const items = [...active.slice(0, 8), ...failed];
    if (!items.length) {
      $("attention").replaceChildren(empty("All clear", "No running jobs and no recent failures."));
      return;
    }
    $("attention").replaceChildren(...items.map((j) => el("div", { class: "list-item", tabindex: 0, onclick: () => goJob(j.job_id), onkeydown: (e) => { if (e.key === "Enter") goJob(j.job_id); } },
      el("span", { class: "badge " + j.state, title: j.state }, icon(ICONS[j.state] || ICONS.pending)),
      el("div", { style: "min-width:0" }, el("div", { class: "t1", text: j.function || j.job_id }),
        el("div", { class: "t2", text: isActive(j) ? `${j.state} on ${j.provider}${j.offer ? "/" + j.offer : ""}` : (j.message || j.failure || "failed") })),
      el("div", { class: "r" }, el("div", { text: isActive(j) ? jobDuration(j) : ago(j.created_at) }), j.cost_usd ? el("div", { class: "faint", text: usd(j.cost_usd) }) : null))));
  }

  async function loadOverview(force) {
    const days = state.range;
    try {
      const [summary, spend, jobs] = await Promise.all([api("summary"), api("spend?days=" + days), api("jobs?limit=1000")]);
      if (days !== state.range || state.page !== "overview") return;
      state.summary = summary; state.spend = spend; state.jobs = jobs;
      setOnline(true);
      renderTiles(); renderActivity(); renderUsageTable(); renderAttention();
      markUpdated();
    } catch (e) { handleError(e); return; }
    if (state.credits && !force && Date.now() - (loadOverview.creditsAt || 0) < 60000) return;
    try {
      state.credits = await api("credits" + (force ? "?refresh=1" : ""));
      loadOverview.creditsAt = Date.now();
      renderCredits();
      if (state.page === "overview") renderTiles();
    } catch (e) {
      $("allowances").replaceChildren(empty("Couldn't load credits", e.message));
    }
  }

  // ---------------------------------------------------------------- Jobs
  const FILTERS = [["all", "All"], ["active", "Active"], ["succeeded", "Succeeded"], ["failed", "Failed"], ["cancelled", "Cancelled"]];
  const COLUMNS = [
    { key: "function", label: "Function", get: (j) => (j.function || "").toLowerCase() },
    { key: "state", label: "State", get: (j) => j.state },
    { key: "provider", label: "Where", get: (j) => j.provider + "/" + (j.offer || "") },
    { key: "duration_seconds", label: "Duration", num: true, get: (j) => j.duration_seconds ?? -1 },
    { key: "cost_usd", label: "Cost", num: true, get: (j) => j.cost_usd ?? -1 },
    { key: "price_per_hour", label: "Rate", num: true, get: (j) => j.price_per_hour ?? -1 },
    { key: "created_at", label: "Started", num: true, get: (j) => j.created_at },
    { key: "job_id", label: "Job", get: (j) => j.job_id },
  ];
  function filteredJobs() {
    const q = state.search.trim().toLowerCase();
    const rows = state.jobs.filter((j) =>
      (state.filter === "all" || (state.filter === "active" ? isActive(j) : j.state === state.filter)) &&
      (!state.provider || j.provider === state.provider) &&
      (!state.fn || j.function === state.fn) &&
      (!q || (j.function || "").toLowerCase().includes(q) || j.job_id.toLowerCase().includes(q) || j.call_id.toLowerCase().includes(q) || (j.message || "").toLowerCase().includes(q)));
    const col = COLUMNS.find((c) => c.key === state.sort.key) || COLUMNS[6];
    return rows.sort((a, b) => { const x = col.get(a), y = col.get(b); return (x < y ? -1 : x > y ? 1 : 0) * state.sort.dir; });
  }
  function renderJobFilters() {
    const counts = { all: state.jobs.length, active: state.jobs.filter(isActive).length };
    for (const s of ["succeeded", "failed", "cancelled"]) counts[s] = state.jobs.filter((j) => j.state === s).length;
    $("state-filter").replaceChildren(...FILTERS.map(([key, label]) =>
      el("button", { class: state.filter === key ? "on" : "", "aria-pressed": String(state.filter === key), onclick: () => { state.filter = key; state.pageNo = 0; renderJobs(); } },
        label, el("span", { class: "n", text: compact(counts[key]) }))));
    const fill = (select, values, all, current) => {
      select.replaceChildren(el("option", { value: "", text: all }), ...values.map((v) => el("option", { value: v, text: v })));
      select.value = values.includes(current) ? current : "";
      return select.value;
    };
    state.provider = fill($("provider-filter"), [...new Set(state.jobs.map((j) => j.provider))].sort(), "All providers", state.provider);
    state.fn = fill($("function-filter"), [...new Set(state.jobs.map((j) => j.function).filter(Boolean))].sort(), "All functions", state.fn);
  }
  function renderJobsHead() {
    $("jobs-head").replaceChildren(...COLUMNS.map((c) => {
      const on = state.sort.key === c.key;
      return el("th", { class: "sortable" + (c.num ? " num" : ""), "aria-sort": on ? (state.sort.dir > 0 ? "ascending" : "descending") : "none", tabindex: 0,
        onclick: () => sortBy(c.key), onkeydown: (e) => { if (e.key === "Enter") sortBy(c.key); } },
        c.label, el("span", { class: "arrow", text: on ? (state.sort.dir > 0 ? "↑" : "↓") : "" }));
    }));
  }
  function sortBy(key) {
    state.sort = state.sort.key === key ? { key, dir: -state.sort.dir } : { key, dir: key === "function" || key === "provider" || key === "state" ? 1 : -1 };
    renderJobs();
  }
  function renderJobs() {
    renderJobFilters();
    renderJobsHead();
    const rows = filteredJobs();
    const pages = Math.max(1, Math.ceil(rows.length / state.pageSize));
    state.pageNo = Math.min(state.pageNo, pages - 1);
    const slice = rows.slice(state.pageNo * state.pageSize, (state.pageNo + 1) * state.pageSize);
    $("jobs-table").classList.toggle("dense", state.dense);
    $("jobs").replaceChildren(...slice.map((j) => el("tr", { class: "clickable" + (state.open === j.job_id ? " selected" : ""), tabindex: 0, "data-id": j.job_id,
        onclick: () => goJob(j.job_id), onkeydown: (e) => { if (e.key === "Enter") goJob(j.job_id); } },
      el("td", {}, el("span", { class: "fn", text: j.function || "–" }), j.attempt > 1 ? el("span", { class: "attempt-tag", title: "failover attempt", text: "attempt " + j.attempt }) : null),
      el("td", { title: j.message || null }, badge(j)),
      el("td", { class: "where" }, el("b", { text: j.provider }), el("span", { text: (j.offer ? " / " + j.offer : "") + (j.gpu ? " · " + j.gpu : "") })),
      el("td", { class: "num" + (j.queued_seconds != null ? " muted" : ""), title: j.queued_seconds != null ? "waiting in the provider's queue; not counted as usage" : null, text: jobDuration(j) }),
      el("td", { class: "num", text: j.cost_usd == null ? "–" : j.cost_usd === 0 ? "free" : usd(j.cost_usd) }),
      el("td", { class: "num muted", text: jobPrice(j) }),
      el("td", { class: "num muted", title: fullTime(j.created_at), text: ago(j.created_at) }),
      el("td", { class: "mono muted", title: j.job_id, text: j.job_id.replace(/^job-/, "").slice(0, 10) }))));
    const box = $("jobs-empty");
    box.hidden = slice.length > 0;
    if (!state.jobs.length) box.replaceChildren(el("div", { class: "big", text: "No jobs yet" }), "Call ", el("code", { text: "fn.remote()" }), " or ", el("code", { text: "fn.spawn()" }), " and they show up here.");
    else if (!rows.length) box.replaceChildren(el("div", { class: "big", text: "No jobs match" }), el("button", { class: "link-btn", onclick: clearFilters, text: "Clear filters" }));
    const from = rows.length ? state.pageNo * state.pageSize + 1 : 0;
    $("pager").replaceChildren(
      el("span", { text: `${compact(from)}–${compact(Math.min(rows.length, (state.pageNo + 1) * state.pageSize))} of ${compact(rows.length)}${rows.length !== state.jobs.length ? ` (filtered from ${compact(state.jobs.length)})` : ""}` }),
      el("span", { class: "toolbar" },
        el("select", { "aria-label": "Rows per page", onchange: (e) => { state.pageSize = Number(e.target.value); state.pageNo = 0; renderJobs(); } },
          ...[25, 50, 100, 250].map((n) => el("option", { value: n, selected: n === state.pageSize, text: n + " per page" }))),
        el("button", { class: "btn", disabled: state.pageNo === 0, onclick: () => { state.pageNo--; renderJobs(); } }, "Previous"),
        el("button", { class: "btn", disabled: state.pageNo >= pages - 1, onclick: () => { state.pageNo++; renderJobs(); } }, "Next")));
    $("pager").hidden = rows.length <= 25;
  }
  function clearFilters() {
    state.filter = "all"; state.provider = ""; state.fn = ""; state.search = ""; $("search").value = "";
    renderJobs();
  }
  $("provider-filter").addEventListener("change", (e) => { state.provider = e.target.value; state.pageNo = 0; renderJobs(); });
  $("function-filter").addEventListener("change", (e) => { state.fn = e.target.value; state.pageNo = 0; renderJobs(); });
  $("search").addEventListener("input", (e) => { state.search = e.target.value; state.pageNo = 0; renderJobs(); });
  $("dense").checked = state.dense;
  $("dense").addEventListener("change", (e) => { state.dense = e.target.checked; savePrefs(); renderJobs(); });
  async function loadJobs() {
    try {
      const [jobs, summary] = await Promise.all([api("jobs?limit=5000"), api("summary")]);
      state.jobs = jobs; state.summary = summary;
      $("nav-running").textContent = summary.running ? String(summary.running) : "";
      setOnline(true);
      renderJobs();
      markUpdated();
    } catch (e) { handleError(e); }
  }

  // ---------------------------------------------------------------- Job drawer
  const goJob = (id) => { location.hash = "#/jobs/" + encodeURIComponent(id); };
  async function openJob(id, push = true) {
    if (push) { goJob(id); return; }
    const fresh = state.open !== id;
    state.open = id;
    $("drawer").classList.add("open");
    $("drawer").setAttribute("aria-hidden", "false");
    $("scrim").classList.add("open");
    if (fresh) {
      state.detail = null; state.logs = ""; state.tab = "output";
      $("d-title").replaceChildren(el("span", { class: "skeleton", text: "Loading…" }));
      $("d-ids").replaceChildren();
      $("d-logs").textContent = "Loading…";
      renderTabs();
      document.querySelectorAll("#jobs tr").forEach((tr) => tr.classList.toggle("selected", tr.dataset.id === id));
    }
    await refreshDrawer(fresh);
  }
  function closeJob(push = true) {
    state.open = null;
    $("drawer").classList.remove("open");
    $("drawer").setAttribute("aria-hidden", "true");
    $("scrim").classList.remove("open");
    document.querySelectorAll("#jobs tr.selected").forEach((tr) => tr.classList.remove("selected"));
    if (push && location.hash.startsWith("#/jobs/")) history.pushState(null, "", "#/jobs");
  }
  function renderTabs() {
    const d = state.detail;
    const tabs = [["output", "Output"], ["details", "Details"]];
    if (d && d.attempts.length > 1) tabs.push(["attempts", "Attempts", d.attempts.length]);
    if (d && d.started.length) tabs.push(["started", "Jobs it started", d.started.length]);
    if (d && d.error) tabs.push(["error", "Error"]);
    if (!tabs.some(([k]) => k === state.tab)) state.tab = "output";
    $("d-tabs").replaceChildren(...tabs.map(([k, label, n]) => el("button", { role: "tab", class: state.tab === k ? "on" : "", "aria-selected": String(state.tab === k),
      onclick: () => { state.tab = k; renderTabs(); } }, label, n ? el("span", { class: "n", text: n }) : null)));
    document.querySelectorAll(".pane").forEach((p) => p.classList.toggle("on", p.dataset.pane === state.tab));
  }
  async function refreshDrawer(first = false) {
    const id = state.open;
    if (!id) return;
    let d;
    try {
      d = await api("jobs/" + encodeURIComponent(id));
    } catch (e) {
      if (state.open !== id) return;
      if (e.status === 404) { $("d-title").textContent = "Job not found"; $("d-ids").textContent = id; $("d-logs").textContent = "No job or call with this id on this machine."; return; }
      $("d-logs").textContent = "Could not load: " + e.message;
      return;
    }
    if (state.open !== id) return;
    const hadError = state.detail && state.detail.error;
    state.detail = d;
    if (first && d.error) state.tab = "error";
    else if (!hadError && d.error && state.tab === "output" && !first) { /* keep the viewer where they are */ }
    $("d-title").replaceChildren(el("span", { text: d.function || "job" }), badge(d));
    $("d-ids").replaceChildren(copyButton(d.job_id), d.call_id !== d.job_id ? [el("span", { class: "faint", text: "·" }), copyButton(d.call_id)] : null);
    const facts = [
      ["Provider", `${d.provider}${d.offer ? " / " + d.offer : ""}`],
      d.gpu ? ["GPU", d.gpu] : null,
      ["Rate", rate(d.price_per_hour)],
      ["Cost so far", d.cost_usd == null ? "unknown" : d.cost_usd === 0 ? "free" : usd(d.cost_usd, { exact: true }) + (d.paid_by === "credits" ? ", covered by credits" : "")],
      d.queued_seconds != null ? ["Queued", duration(d.queued_seconds) + " so far (not counted as usage)"] : ["Ran for", duration(d.duration_seconds) + (d.timeout ? ` of ${duration(d.timeout)} limit` : "")],
      d.started_at ? ["Started running", fullTime(d.started_at)] : null,
      d.quota ? ["Credit", `${usd(d.consumed ?? d.reserved ?? 0, { exact: true })} ${d.consumed == null ? "held" : "used"} of ${d.quota}`] : null,
      d.failure ? ["Failure kind", d.failure] : null,
      d.message ? ["Message", d.message] : null,
      d.exit_code != null ? ["Exit code", String(d.exit_code)] : null,
      ["Submitted", fullTime(d.created_at)],
      d.finished_at ? ["Finished", fullTime(d.finished_at)] : null,
      d.attempt > 1 ? ["Attempt", `${d.attempt} of this call`] : null,
      d.run ? ["Started by", el("button", { class: "link-btn", onclick: () => goJob(d.run), text: "detached run " + d.run })] : null,
      ["CLI", `ncpt status ${d.job_id}`],
    ].filter(Boolean);
    $("d-facts").replaceChildren(...facts.flatMap(([k, v]) => [el("dt", { text: k }), el("dd", {}, k === "CLI" ? copyButton(v) : v)]));
    if (d.error) {
      $("d-error-sub").textContent = `${d.error.exc_type} · raised during ${d.error.stage}`;
      $("d-error").textContent = d.error.traceback || d.error.message;
    }
    $("d-attempts").replaceChildren(...d.attempts.map((a) => el("div", { class: "tl" + (a.job_id === d.job_id ? " current" : "") },
      el("span", { class: "n", text: a.attempt }),
      el("div", {}, el("div", { style: "display:flex; gap:10px; align-items:center; flex-wrap:wrap" }, el("b", { text: `${a.provider}${a.offer ? "/" + a.offer : ""}` }), badge(a),
          a.job_id !== d.job_id ? el("button", { class: "link-btn", onclick: () => goJob(a.job_id), text: "open" }) : null),
        el("div", { class: "msg", text: `${a.job_id} · ${duration(a.duration_seconds)}${a.message ? " · " + a.message : ""}` })))));
    $("d-started").replaceChildren(...d.started.map((j) => el("div", { class: "tl" },
      el("span", { class: "n", text: j.attempt }),
      el("div", {}, el("div", { style: "display:flex; gap:10px; align-items:center; flex-wrap:wrap" }, el("b", { text: j.function || j.job_id }), badge(j), el("button", { class: "link-btn", onclick: () => goJob(j.job_id), text: "open" })),
        el("div", { class: "msg", text: `${j.provider}${j.offer ? "/" + j.offer : ""} · ${jobDuration(j)}${j.cost_usd ? " · " + usd(j.cost_usd) : ""}` })))));
    $("d-cancel").hidden = !isActive(d);
    renderTabs();
    if ($("d-follow").checked || first) {
      try {
        const { logs, truncated } = await api("jobs/" + encodeURIComponent(d.job_id) + "/logs");
        if (state.open !== id) return;
        state.logs = logs;
        const pre = $("d-logs");
        const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
        pre.textContent = (truncated ? "… earlier output truncated …\n" : "") + (logs || (isActive(d) ? "(no output yet)" : "(no output)"));
        $("d-log-size").textContent = logs ? `${compact(logs.split("\n").length)} lines` : "";
        if (atBottom || first) pre.scrollTop = pre.scrollHeight;
      } catch (e) {
        $("d-logs").textContent = "Could not load output: " + e.message;
      }
    }
  }
  $("d-close").addEventListener("click", () => closeJob());
  $("scrim").addEventListener("click", () => closeJob());
  $("d-wrap").addEventListener("change", (e) => $("d-logs").classList.toggle("wrap", e.target.checked));
  $("d-link").addEventListener("click", () => copy(location.origin + "/#/jobs/" + encodeURIComponent(state.open)));
  $("d-download").addEventListener("click", () => {
    const a = el("a", { href: URL.createObjectURL(new Blob([state.logs], { type: "text/plain" })), download: (state.open || "job") + ".log" });
    document.body.append(a); a.click(); a.remove();
  });
  $("d-cancel").addEventListener("click", async () => {
    const id = state.open;
    if (!await confirmDialog("Cancel this job?", `${state.detail?.function || id} on ${state.detail?.provider}. The provider stops it; this can't be undone.`, "Cancel job")) return;
    const btn = $("d-cancel");
    btn.disabled = true;
    try {
      await api("jobs/" + encodeURIComponent(id) + "/cancel", { method: "POST" });
      toast("Cancellation requested");
      await Promise.all([refreshDrawer(), loadPage()]);
    } catch (e) {
      toast(e.message);
    } finally {
      btn.disabled = false;
    }
  });

  // ---------------------------------------------------------------- Prices
  const PRICE_METRICS = [["hourly", "Per hour"], ["per_gpu", "Per GPU-hour"], ["your", "Your cost"]];
  const TIER_TAG = { "free": ["good", "free"], "credits": ["info", "covered by credits"], "paid": ["", "paid"], "unknown": ["warn", "price unknown"] };
  const pq = state.priceQuery;
  function priceMetric() { return pq.metric || (pq.gpu && pq.gpu !== "cpu" ? "per_gpu" : "hourly"); }
  function priceValue(r, m = priceMetric()) { return m === "per_gpu" ? r.per_gpu_hour_usd : m === "your" ? r.your_usd : r.hourly_usd; }
  function syncPriceInputs() {
    $("p-cpu").value = pq.cpu || ""; $("p-mem").value = pq.memory || ""; $("p-hours").value = pq.hours ?? 10; $("p-all").checked = Boolean(pq.all);
  }
  function priceHash() {
    const q = new URLSearchParams();
    if (pq.gpu) q.set("gpu", pq.gpu);
    if (pq.count) q.set("count", pq.count);
    if (pq.cpu) q.set("cpu", pq.cpu);
    if (pq.memory) q.set("memory", pq.memory);
    if (pq.hours !== "" && Number(pq.hours) !== 10) q.set("hours", pq.hours);
    if (pq.metric) q.set("metric", pq.metric);
    if (pq.all) q.set("all", "1");
    const s = q.toString();
    history.replaceState(null, "", "#/prices" + (s ? "?" + s : ""));
  }
  function setPrice(changes, refetch = true) {
    Object.assign(pq, changes);
    savePrefs(); priceHash();
    if (refetch) loadPrices(false); else renderPrices();
  }
  let priceTimer;
  for (const [id, key] of [["p-cpu", "cpu"], ["p-mem", "memory"], ["p-hours", "hours"]]) {
    $(id).addEventListener("input", (e) => { clearTimeout(priceTimer); priceTimer = setTimeout(() => setPrice({ [key]: e.target.value }), 250); });
  }
  $("p-all").addEventListener("change", (e) => setPrice({ all: e.target.checked }));

  async function loadPrices(force) {
    const q = new URLSearchParams({ hours: pq.hours === "" ? 1 : pq.hours });
    if (pq.gpu) q.set("gpu", pq.gpu);
    if (pq.count) q.set("count", pq.count);
    if (pq.cpu) q.set("cpu", pq.cpu);
    if (pq.memory) q.set("memory", pq.memory);
    if (pq.all) q.set("all", "1");
    if (force) q.set("refresh", "1");
    $("price-chart").classList.add("loading");
    try {
      const data = await api("prices?" + q);
      // First visit with nothing picked: start on the cheapest GPU model on offer.
      if (!pq.gpu && data.choices.length) {
        const gpus = data.choices.filter((c) => c.family !== "cpu");
        pq.gpu = (gpus[0] || data.choices[0]).family;
        priceHash();
        return loadPrices(false);
      }
      state.prices = data;
      setOnline(true);
      renderPrices();
      markUpdated();
    } catch (e) {
      handleError(e);
      $("price-chart").replaceChildren(empty("Couldn't compare prices", e.message));
    } finally {
      $("price-chart").classList.remove("loading");
    }
  }
  function renderPrices() {
    const data = state.prices;
    if (!data) return;
    $("prices-fetched").textContent = "prices read " + ago(data.fetched_at);
    $("hw-chips").replaceChildren(...(data.choices.length ? data.choices.map((c) => el("button", {
      class: "chip" + (c.family === data.query.gpu ? " on" : ""), "aria-pressed": String(c.family === data.query.gpu),
      title: `${plural(c.offers, "offer")} on ${c.providers.join(", ")}`,
      onclick: () => setPrice({ gpu: c.family, count: c.counts.includes(pq.count) ? pq.count : 0 }),
    }, el("b", { text: c.family === "cpu" ? "CPU only" : c.family }),
      el("span", { text: c.min_per_gpu_hour == null ? plural(c.offers, "offer") : c.min_per_gpu_hour === 0 ? "from free" : "from " + usd(c.min_per_gpu_hour, { exact: true }) + (c.family === "cpu" ? "/h" : "/GPU·h") })))
      : [el("span", { class: "muted", text: "No offers: no provider is set up here. See Settings → From the command line." })]));
    const chosen = data.choices.find((c) => c.family === data.query.gpu);
    const counts = chosen && chosen.family !== "cpu" ? chosen.counts : [];
    $("gpu-count").replaceChildren(...[0, ...counts].map((n) => el("button", { class: (pq.count || 0) === n ? "on" : "", disabled: chosen?.family === "cpu",
      onclick: () => setPrice({ count: n }) }, n ? n + "×" : "Any")));
    if (!counts.length) $("gpu-count").replaceChildren(el("button", { class: "on", disabled: true }, chosen?.family === "cpu" ? "none" : "Any"));
    $("p-metric").replaceChildren(...PRICE_METRICS.filter(([k]) => k !== "per_gpu" || data.query.gpu !== "cpu").map(([k, label]) =>
      el("button", { class: priceMetric() === k ? "on" : "", onclick: () => setPrice({ metric: k }, false) }, k === "your" ? `Your cost, ${Number(data.query.hours) || 0} h` : label)));
    renderPriceTiles();
    renderPriceChart();
    renderPriceTable();
    const missing = data.providers_missing;
    $("missing-card").hidden = !missing.length;
    $("missing").replaceChildren(...missing.map((m) => el("div", {}, el("b", { text: m.name }), ": ", withCode(m.reason || "not set up"))));
  }
  function renderPriceTiles() {
    const data = state.prices, rows = data.rows.filter((r) => r.available);
    const hours = Number(data.query.hours) || 0;
    const known = rows.filter((r) => r.hourly_usd != null);
    const cheapestList = [...known].sort((a, b) => (a.per_gpu_hour_usd ?? a.hourly_usd) - (b.per_gpu_hour_usd ?? b.hourly_usd))[0];
    const paid = known.filter((r) => r.hourly_usd > 0).sort((a, b) => (a.per_gpu_hour_usd ?? a.hourly_usd) - (b.per_gpu_hour_usd ?? b.hourly_usd));
    const yours = rows.filter((r) => r.your_usd != null).sort((a, b) => a.your_usd - b.your_usd || a.hourly_usd - b.hourly_usd)[0];
    const name = (r) => `${r.provider} / ${r.offer}`;
    const perUnit = data.query.gpu === "cpu" ? "/h" : "/GPU·h";
    $("price-tiles").replaceChildren(
      tile("Cheapest list price", cheapestList ? usd(cheapestList.per_gpu_hour_usd ?? cheapestList.hourly_usd, { exact: true }) : "–", cheapestList ? [el("b", { text: name(cheapestList) }), " " + perUnit] : "no priced offers"),
      tile("Cheapest paid option", paid[0] ? usd(paid[0].per_gpu_hour_usd ?? paid[0].hourly_usd, { exact: true }) : "–", paid[0] ? [el("b", { text: name(paid[0]) }), " " + perUnit] : "nothing to pay for"),
      tile(`Cheapest for you, ${hrs(hours)}`, yours ? usd(yours.your_usd) : "–", yours ? [el("b", { text: name(yours) }), yours.tier === "credits" ? " · uses free credit" : ""] : "no option covers that long",
        "after what is left of your free credits"),
      tile("Options", compact(rows.length), spreadNote(paid, rows)),
    );
  }
  function spreadNote(paid, rows) {
    const unit = (r) => r.per_gpu_hour_usd ?? r.hourly_usd;
    const providers = `across ${plural(new Set(rows.map((r) => r.provider)).size, "provider")}`;
    if (paid.length < 2) return providers;
    const spread = unit(paid[paid.length - 1]) / unit(paid[0]);
    return `${providers} · paid prices vary ${spread.toFixed(1)}×`;
  }
  function renderPriceChart() {
    const data = state.prices;
    const wrap = $("price-chart");
    const metric = priceMetric();
    const hours = Number(data.query.hours) || 0;
    const rows = [...data.rows].sort((a, b) => {
      const x = priceValue(a, metric), y = priceValue(b, metric);
      if (a.available !== b.available) return a.available ? -1 : 1;
      if (x == null || y == null) return (x == null) - (y == null);
      return x - y || (b.vram_gb || 0) - (a.vram_gb || 0);
    });
    const hw = data.query.gpu === "cpu" ? "CPU-only machines" : `${data.query.gpu}${data.query.gpu_count ? " ×" + data.query.gpu_count : ""}`;
    $("price-chart-title").textContent = { hourly: "Price per hour", per_gpu: "Price per GPU-hour", your: `Your cost for ${hrs(hours)}` }[metric];
    $("price-chart-sub").textContent = hw;
    $("price-legend").replaceChildren(
      el("span", {}, el("i", { style: "background: var(--series-1)" }), "available"),
      data.rows.some((r) => !r.available) ? el("span", {}, el("i", { style: "background: var(--muted-mark)" }), "unavailable") : null);
    if (!rows.length) {
      wrap.replaceChildren(empty("No offers match", data.query.cpu || data.query.memory ? "Lower the CPU or memory minimums, or pick other hardware." : "Pick other hardware above, or include unavailable offers."));
      return;
    }
    const width = Math.max(wrap.clientWidth, 320);
    const narrow = width < 640;
    const labelW = narrow ? 150 : 250, valueW = narrow ? 92 : 210;
    const rowH = 34, barH = 18, padT = 6, padB = 26;
    const height = padT + rows.length * rowH + padB;
    const vals = rows.map((r) => priceValue(r, metric)).filter((v) => v != null);
    const scale = niceScale(Math.max(...vals, 0) || 1, narrow ? 3 : 5);
    const plotX = labelW, plotW = Math.max(60, width - labelW - valueW);
    const x = (v) => plotX + (v / scale.max) * plotW;
    const svg = svgEl("svg", { viewBox: `0 0 ${width} ${height}`, height, role: "img", "aria-label": `${$("price-chart-title").textContent} for ${hw}, by provider and offer` });
    for (let v = 0; v <= scale.max + 1e-9; v += scale.step) {
      svg.append(svgEl("line", { x1: x(v), x2: x(v), y1: padT, y2: height - padB, stroke: css(v === 0 ? "--axis" : "--grid"), "stroke-width": 1 }));
      svg.append(svgText({ x: x(v), y: height - 8, "text-anchor": "middle", class: "axis-text" }, tickLabel(v, "usd")));
    }
    const tip = tipFor(wrap);
    rows.forEach((r, i) => {
      const yTop = padT + i * rowH;
      const cy = yTop + rowH / 2;
      const v = priceValue(r, metric);
      const g = svgEl("g", { class: "row" });
      const spec = [r.gpu_count ? `${r.gpu_count}× ${r.gpu}` : null, r.vram_gb ? `${r.vram_gb}GB` : null, r.cpu ? `${r.cpu} vCPU` : null].filter(Boolean).join(" · ");
      g.append(svgText({ x: 0, y: cy - 2, class: "bar-name" }, truncate(`${r.provider} / ${r.offer}`, narrow ? 22 : 36)));
      g.append(svgText({ x: 0, y: cy + 12, class: "bar-meta" }, truncate(spec, narrow ? 24 : 40)));
      const color = r.available ? css("--series-1") : css("--muted-mark");
      if (v != null && v > 0) g.append(svgEl("path", { d: roundedEnd(x(0), cy - barH / 2, Math.max(2, x(v) - x(0)), barH, 4), fill: color, class: "mark" }));
      else if (v === 0) g.append(svgEl("rect", { x: x(0), y: cy - barH / 2, width: 3, height: barH, rx: 1.5, fill: css("--good") }));
      const valueText = v == null ? (metric === "your" && r.covered_hours ? `only ${hrs(r.covered_hours)} left` : "unknown") : v === 0 ? "free" : usd(v, { exact: metric !== "your" });
      const endX = v != null && v > 0 ? x(v) + 8 : x(0) + 10;
      const label = svgText({ x: endX, y: cy + 4, class: "bar-label" }, valueText);
      g.append(label);
      if (!narrow) {
        const [, tierText] = TIER_TAG[r.tier] || ["", r.tier];
        const note = !r.available ? "unavailable" : r.free_only_blocks ? "paid · blocked by free_only" : tierText;
        g.append(svgText({ x: endX + valueText.length * 7.2 + 8, y: cy + 4, class: "bar-meta" }, note));
      }
      const hit = svgEl("rect", { x: 0, y: yTop, width, height: rowH, fill: "transparent", tabindex: 0, "aria-label": `${r.provider} ${r.offer}: ${valueText}` });
      const show = (px, py) => {
        g.classList.add("hovered");
        tip.replaceChildren(
          el("div", { class: "t-title", text: `${r.provider} / ${r.offer}` }),
          el("div", { class: "t-row" }, el("i", { class: "key", style: `background:${color}` }), el("b", { text: rate(r.hourly_usd) }), el("span", { text: "per hour" + (r.metered ? " (usage-billed)" : "") })),
          r.gpu_count > 1 && r.per_gpu_hour_usd != null ? el("div", { class: "t-row" }, el("i", { class: "key" }), el("b", { text: rate(r.per_gpu_hour_usd) }), el("span", { text: "per GPU-hour" })) : null,
          el("div", { class: "t-row" }, el("i", { class: "key" }), el("b", { text: r.list_usd == null ? "–" : usd(r.list_usd) }), el("span", { text: `list, ${hrs(hours)}` })),
          el("div", { class: "t-row" }, el("i", { class: "key" }), el("b", { text: r.your_usd == null ? "–" : usd(r.your_usd) }), el("span", { text: `for you, ${hrs(hours)}` })),
          el("div", { class: "t-note", text: [spec, r.memory_gb ? r.memory_gb + " GB RAM" : null].filter(Boolean).join(" · ") }),
          r.covered_hours > 0 ? el("div", { class: "t-note", text: `${r.quota || "free allowance"}: covers about ${hrs(r.covered_hours)}` }) : null,
          r.cloud || r.stock ? el("div", { class: "t-note", text: [r.cloud ? r.cloud + " cloud" : null, r.stock ? STOCK_TEXT[r.stock] : null].filter(Boolean).join(" · ") }) : null,
          !r.available ? el("div", { class: "t-note", text: r.unavailable_reason }) : null,
          r.free_only_blocks ? el("div", { class: "t-note", text: "free_only is on, so the scheduler won't use this" }) : null,
        );
        tip.classList.add("show");
        placeTip(wrap, tip, px ?? endX, py ?? yTop);
      };
      hit.addEventListener("pointermove", (e) => { const b = svg.getBoundingClientRect(); show((e.clientX - b.left) * (width / b.width), (e.clientY - b.top) * (height / b.height)); });
      hit.addEventListener("focus", () => show());
      const hide = () => { g.classList.remove("hovered"); tip.classList.remove("show"); };
      hit.addEventListener("pointerleave", hide);
      hit.addEventListener("blur", hide);
      svg.append(g, hit);
    });
    wrap.replaceChildren(svg, tip);
  }
  const STOCK_TEXT = { high: "plenty free", medium: "some free", low: "few free" };
  const CLOUD_TITLE = { secure: "the provider's own or certified datacenters", community: "machines run by individual hosts" };
  const truncate = (s, n) => s.length > n ? s.slice(0, n - 1) + "…" : s;
  function renderPriceTable() {
    const data = state.prices, hours = Number(data.query.hours) || 0;
    if (!data.rows.length) { $("price-table").replaceChildren(empty("No offers match")); return; }
    const isGpu = data.query.gpu !== "cpu";
    $("price-table").replaceChildren(el("table", {},
      el("thead", {}, el("tr", {}, ...["Provider", "Offer", isGpu ? "GPUs" : null, "vCPU", "Memory", "Per hour", isGpu ? "Per GPU-h" : null, `List, ${hrs(hours)}`, `Your cost, ${hrs(hours)}`, "Status"]
        .filter(Boolean).map((h, i) => el("th", { class: i >= 2 && h !== "Status" ? "num" : "", text: h })))),
      el("tbody", {}, ...data.rows.map((r) => {
        const [cls, text] = TIER_TAG[r.tier] || ["", r.tier];
        return el("tr", { style: r.available ? null : "opacity:.6" },
          el("td", {}, el("b", { style: "font-weight:560", text: r.provider }), r.in_auto ? null : el("span", { class: "tag", style: "margin-left:6px", title: "not in auto_providers: the scheduler won't pick it unless asked", text: "not in auto" })),
          el("td", { class: "mono", text: r.offer }),
          isGpu ? el("td", { class: "num", text: `${r.gpu_count}×${r.vram_gb ? " " + r.vram_gb + " GB" : ""}` }) : null,
          el("td", { class: "num", text: r.cpu ?? "–" }),
          el("td", { class: "num", text: r.memory_gb != null ? r.memory_gb + " GB" : "–" }),
          el("td", { class: "num", title: r.metered ? "usage-billed: priced for the vCPUs and memory above (1 each if blank)" : null, text: rate(r.hourly_usd) + (r.metered ? "*" : "") }),
          isGpu ? el("td", { class: "num", text: r.per_gpu_hour_usd == null ? "–" : usd(r.per_gpu_hour_usd, { exact: true }) }) : null,
          el("td", { class: "num", text: r.list_usd == null ? "–" : usd(r.list_usd) }),
          el("td", { class: "num", title: r.covered_hours ? `${r.quota || "The free allowance"} covers about ${hrs(r.covered_hours)}` : null }, el("b", { style: "font-weight:600", text: r.your_usd != null ? usd(r.your_usd) : r.covered_hours ? `only ${hrs(r.covered_hours)}` : "–" })),
          el("td", {}, el("span", { style: "display:inline-flex; gap:4px; flex-wrap:wrap" },
            !r.available ? el("span", { class: "tag bad", title: r.unavailable_reason, text: "unavailable" }) : el("span", { class: "tag " + cls, text }),
            r.covered_hours > 0 && r.available ? el("span", { class: "tag", title: `${r.quota || "The free allowance"} has about this many hours left for this offer`, text: hrs(r.covered_hours) + " covered" }) : null,
            r.spot ? el("span", { class: "tag info", title: "can be taken back at any time; used only by functions with spot=True", text: "spot" + (r.spot_saves > 0 ? ` −${Math.round(r.spot_saves * 100)}%` : "") }) : null,
            r.cloud ? el("span", { class: "tag", title: CLOUD_TITLE[r.cloud] || null, text: r.cloud + " cloud" }) : null,
            r.stock && r.available ? el("span", { class: "tag" + (r.stock === "low" ? " warn" : ""), title: "how much of this hardware is free right now", text: STOCK_TEXT[r.stock] || r.stock }) : null,
            r.free_only_blocks ? el("span", { class: "tag warn", title: "free_only is on", text: "blocked by free_only" }) : null,
            r.max_timeout ? el("span", { class: "tag", title: "longest job this offer allows", text: "max " + duration(r.max_timeout) }) : null)));
      }))));
  }

  // ---------------------------------------------------------------- Providers
  const PROV_FILTERS = [["all", "All"], ["ready", "Ready"], ["unavailable", "Not set up"]];
  function renderProviders() {
    const list = state.providers;
    if (!list) return;
    const credits = Object.fromEntries((state.credits || []).map((p) => [p.provider, p]));
    const usage = state.spend ? Object.fromEntries(state.spend.groups.provider.map((r) => [r.name, r])) : {};
    $("prov-filter").replaceChildren(...PROV_FILTERS.map(([k, label]) => el("button", { class: state.provFilter === k ? "on" : "", onclick: () => { state.provFilter = k; renderProviders(); } },
      label, el("span", { class: "n", text: list.filter((p) => k === "all" || (k === "ready") === p.available).length }))));
    const shown = list.filter((p) => state.provFilter === "all" || (state.provFilter === "ready") === p.available)
      .sort((a, b) => (b.available - a.available) || (b.default - a.default) || (b.in_auto - a.in_auto));
    $("providers").replaceChildren(...shown.map((p) => {
      const caps = p.capabilities;
      const u = usage[p.name], c = credits[p.name];
      const status = p.available ? el("span", { class: "tag good", text: "ready" }) : el("span", { class: "tag", text: "not set up" });
      const head = el("div", { class: "card-head" },
        el("span", { class: "pname", text: p.name }), status,
        p.default ? el("span", { class: "tag info", text: "default" }) : null,
        p.available && p.home_problem ? el("span", { class: "tag", title: p.home_problem, text: "no home" }) : null,
        p.available && !p.in_auto ? el("span", { class: "tag", title: "not in auto_providers", text: "not in auto" }) : null,
        el("span", { class: "spacer" }),
        u && u.jobs ? el("span", { class: "sub", text: `${plural(u.jobs, "job")} · ${usd(u.usd)}` }) : null);
      if (!p.available) {
        const cmd = (p.reason || "").match(/`([^`]+)`/);
        return el("div", { class: "card prov-card unready" }, head,
          el("div", { class: "section" }, el("div", { class: "reason" }, withCode(p.reason || "not usable here")),
            cmd ? el("div", { style: "margin-top:8px" }, copyButton(cmd[1], el("code", { text: cmd[1] }))) : null));
      }
      const capTags = [["gpu", "GPU"], ["volumes", "volumes"], ["cancellation", "cancel"], ["custom_images", "packages"], ["secrets", "secrets"], ["logs", "logs"]]
        .map(([k, label]) => el("span", { class: "tag" + (caps[k] ? "" : " off"), title: caps[k] ? "supported" : "not supported", text: label }));
      if (caps.max_timeout) capTags.push(el("span", { class: "tag", text: "max " + duration(caps.max_timeout) }));
      if (caps.max_concurrency) capTags.push(el("span", { class: "tag", text: caps.max_concurrency + " at a time" }));
      const offers = [...p.offers].sort((a, b) => (a.price_per_hour ?? 1e9) - (b.price_per_hour ?? 1e9));
      const offerRow = (o) => el("tr", { style: o.available === false ? "opacity:.55" : null, title: o.unavailable_reason || null },
        el("td", { class: "mono", text: o.name }),
        el("td", { text: o.gpu ? `${o.gpu.count}× ${o.gpu.type}` : "CPU" }),
        el("td", { class: "num", text: o.cpu ?? "–" }),
        el("td", { class: "num", text: (o.cpu_price_per_hour || o.memory_price_per_gb_hour) ? (o.price_per_hour ? usd(o.price_per_hour, { exact: true }) + "+" : "usage") : rate(o.price_per_hour) }));
      const LIMIT = 6;
      const tbody = el("tbody", {}, ...offers.slice(0, LIMIT).map(offerRow));
      const more = offers.length > LIMIT ? el("button", { class: "link-btn", style: "margin-top:6px", onclick: (e) => { tbody.replaceChildren(...offers.map(offerRow)); e.target.remove(); } }, `Show all ${offers.length} offers`) : null;
      return el("div", { class: "card prov-card" }, head,
        p.home_problem ? el("div", { class: "section" }, el("div", { class: "reason" }, withCode(p.home_problem))) : null,
        caps.notes.length ? el("div", { class: "section" }, el("div", { class: "reason", text: caps.notes.join(" ") })) : null,
        el("div", { class: "section" }, el("div", { class: "caps" }, ...capTags)),
        c && (c.credits.length || c.error) ? el("div", { class: "section" }, el("h3", { text: "Free credits" }), el("div", { class: "meters" }, ...providerMeters(c, false)),
          c.error ? el("div", { class: "faint", style: "font-size:12px", text: "couldn't read: " + c.error }) : null) : null,
        offers.length ? el("div", { class: "section" }, el("h3", {}, "Offers ", el("a", { href: "#/prices", class: "link-btn", style: "margin-left:6px", text: "compare" })),
          el("table", {}, el("thead", {}, el("tr", {}, el("th", { text: "Offer" }), el("th", { text: "Hardware" }), el("th", { class: "num", text: "vCPU" }), el("th", { class: "num", text: "Rate" }))), tbody), more)
          : el("div", { class: "section faint", style: "font-size:12.5px", text: p.in_auto || p.default ? "No offers." : "Offers aren't read for providers outside auto_providers. The Prices page reads them all." }));
    }));
  }
  async function loadProviders(force) {
    const suffix = force ? "?refresh=1" : "";
    try {
      const [providers, credits, spend] = await Promise.all([api("providers" + suffix), api("credits" + suffix), api("spend?days=" + state.range)]);
      state.providers = providers; state.credits = credits; state.spend = spend;
      setOnline(true);
      renderProviders();
      markUpdated();
    } catch (e) {
      handleError(e);
      $("providers").replaceChildren(el("div", { class: "card" }, empty("Couldn't load providers", e.message)));
    }
  }

  // ---------------------------------------------------------------- Volumes
  function renderVolumes() {
    const all = state.volumes || [];
    const q = $("vol-search").value.trim().toLowerCase();
    const list = all.filter((v) => !q || v.name.toLowerCase().includes(q));
    $("vol-total").textContent = all.length ? `${plural(all.length, "volume")} · ${bytes(all.reduce((s, v) => s + v.bytes, 0))}` : "";
    if (!all.length) {
      $("volumes").replaceChildren(empty("No volumes yet", "Mount ", el("code", { text: 'nc.Volume("name")' }), " in a function to create one."));
      return;
    }
    $("volumes").replaceChildren(el("table", {},
      el("thead", {}, el("tr", {}, el("th", { text: "Volume" }), el("th", { class: "num", text: "Files" }), el("th", { class: "num", text: "Size" }), el("th", { class: "num", text: "Updated" }), el("th", { text: "CLI" }))),
      el("tbody", {}, ...list.map((v) => el("tr", {},
        el("td", {}, el("b", { style: "font-weight:560", text: v.name })),
        el("td", { class: "num", text: compact(v.files) }),
        el("td", { class: "num", text: bytes(v.bytes) }),
        el("td", { class: "num muted", title: fullTime(v.updated_at), text: ago(v.updated_at) }),
        el("td", {}, copyButton(`ncpt volumes ls ${v.name}`, el("code", { text: `ncpt volumes ls ${v.name}` }))))))));
  }
  $("vol-search").addEventListener("input", renderVolumes);
  async function loadVolumes(force) {
    try {
      state.volumes = await api("volumes" + (force ? "?refresh=1" : ""));
      setOnline(true);
      renderVolumes();
      markUpdated();
    } catch (e) {
      handleError(e);
      $("volumes").replaceChildren(empty("Couldn't load volumes", e.message));
    }
  }

  // ---------------------------------------------------------------- Settings
  const CLI = [
    ["ncpt overview", "this overview, in the terminal (--watch to keep it live)"],
    ["ncpt jobs", "recent jobs (--state, --provider, --watch)"],
    ["ncpt status ID", "one job and every attempt of its call"],
    ["ncpt logs ID -f", "follow a job's output"],
    ["ncpt spend --by function", "what jobs cost, by provider, function or GPU"],
    ["ncpt quotas", "free credits left"],
    ["ncpt run --detach train.py", "run a script that outlives this machine"],
    ["ncpt prices A100 --hours 10", "compare prices across providers"],
    ["ncpt plan --gpu T4", "where a job would run, and why not elsewhere"],
    ["ncpt login", "set up providers"],
  ];
  async function loadSettings() {
    try {
      const [summary, config] = await Promise.all([api("summary"), api("config")]);
      state.summary = summary; state.config = config;
      setOnline(true);
      const facts = [
        ["Version", summary.version],
        ["Default provider", summary.default_provider],
        ["Auto providers", summary.auto_providers.join(", ")],
        ["Free only", summary.free_only ? el("span", { class: "tag good", text: "on: never spends money" }) : el("span", { class: "tag warn", text: "off: may use paid offers" })],
        ["Home", summary.home || el("span", { class: "faint", text: "none (volumes stay on this machine)" })],
        ["State directory", copyButton(summary.state_dir)],
        ["Config file", summary.config_file ? copyButton(summary.config_file) : el("span", { class: "faint" }, "none · ", el("code", { text: "ncpt config init" }))],
        ["Jobs recorded", compact(summary.total_jobs)],
      ];
      $("facts").replaceChildren(...facts.flatMap(([k, v]) => [el("dt", { text: k }), el("dd", {}, v)]));
      $("config").textContent = JSON.stringify(config, null, 2);
      $("cli-list").replaceChildren(...CLI.flatMap(([cmd, what]) => [copyButton(cmd, el("code", { text: cmd })), el("span", { class: "muted", text: what })]));
      markUpdated();
    } catch (e) { handleError(e); }
  }
  $("copy-config").addEventListener("click", () => copy($("config").textContent));
  $("cleanup").addEventListener("click", async () => {
    const days = Math.max(0, Number($("cleanup-days").value) || 0);
    if (!await confirmDialog("Clean up finished jobs?", `Releases provider resources of jobs that finished more than ${days} day(s) ago. Their history stays.`, "Clean up")) return;
    try {
      const { cleaned } = await api("cleanup?older_than_days=" + days, { method: "POST" });
      toast(`Cleaned ${plural(cleaned.length, "job")}`);
    } catch (e) { toast(e.message); }
  });

  // ---------------------------------------------------------------- Loops
  async function loadPage(force = false) {
    switch (state.page) {
      case "overview": return loadOverview(force);
      case "spend": return loadSpend();
      case "jobs": return loadJobs();
      case "prices": return loadPrices(force);
      case "providers": return loadProviders(force);
      case "volumes": return loadVolumes(force);
      case "settings": return loadSettings();
    }
  }
  $("refresh").addEventListener("click", async () => {
    const btn = $("refresh");
    btn.classList.add("busy");
    await loadPage(true);
    btn.classList.remove("busy");
    toast("Refreshed from providers");
  });
  // Fast pages poll every few seconds; pages that call provider APIs, once a minute.
  setInterval(() => {
    if (document.hidden) return;
    if (state.page === "jobs") loadJobs();
  }, 3000);
  setInterval(() => {
    if (document.hidden) return;
    if (state.page === "overview") loadOverview(false);
    else if (state.page === "spend") loadSpend();
  }, 5000);
  setInterval(() => { if (!document.hidden && state.open) refreshDrawer(); }, 2000);
  setInterval(() => { if (!document.hidden && ["providers", "volumes"].includes(state.page)) loadPage(false); }, 60000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) loadPage(); });

  // Keyboard: / search, Esc closes, g+key jumps, r refreshes.
  let gPressed = 0;
  document.addEventListener("keydown", (e) => {
    const typing = /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName) || $("confirm").open;
    if (e.key === "Escape") { if (state.open) closeJob(); else $("side").classList.remove("open"); return; }
    if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "/") { e.preventDefault(); if (state.page !== "jobs") location.hash = "#/jobs"; setTimeout(() => $("search").focus(), 0); return; }
    if (e.key === "r") { $("refresh").click(); return; }
    if (e.key === "g") { gPressed = Date.now(); return; }
    if (Date.now() - gPressed < 1200) {
      const target = { o: "overview", j: "jobs", m: "spend", p: "prices", v: "volumes", s: "settings" }[e.key];
      if (target) location.hash = "#/" + target;
      gPressed = 0;
    }
  });

  // ---------------------------------------------------------------- Start
  renderRange();
  renderSpendRange();
  renderActivityControls();
  if (!token) setOnline(false, "This page needs the link printed by `ncpt dashboard`: it carries an access token. Open that link again.");
  if (!location.hash.startsWith("#/")) history.replaceState(null, "", "#/overview");
  state.page = "";
  route();
})();
