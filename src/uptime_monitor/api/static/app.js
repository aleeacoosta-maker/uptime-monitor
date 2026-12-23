"use strict";

// Dashboard: polls /api/status and renders it. Data is only ever written with textContent or
// SVG attributes (never innerHTML), so service names or error messages cannot inject markup.

const REFRESH_MS = 10_000;
const INCIDENT_LIMIT = 20;
const SSL_WARNING_DAYS = 14;
const SVG_NS = "http://www.w3.org/2000/svg";
const SPARK = { width: 200, height: 46, pad: 5 };

const STATUS_LABEL = { up: "Operativo", down: "Caído", unknown: "Sin datos" };
const STATUS_ORDER = { down: 0, unknown: 1, up: 2 };
const FAVICON_COLOR = { up: "#2fd47f", down: "#ff5468", unknown: "#8d93a5" };

const dateFormat = new Intl.DateTimeFormat("es-ES", { dateStyle: "medium", timeStyle: "short" });
const timeFormat = new Intl.DateTimeFormat("es-ES", { timeStyle: "short" });
const pctFormat = new Intl.NumberFormat("es-ES", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const secondsFormat = new Intl.NumberFormat("es-ES", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

const byId = (id) => document.getElementById(id);
const sparkData = new WeakMap();

const state = {
  filter: "all",
  query: "",
  skewMs: 0, // browser clock minus server clock, so relative times use the server's "now"
  firstRender: true,
  loading: false,
  refreshAgain: false, // a refresh was asked for while one was in flight
  timer: null,
  editable: false, // the API lets this browser add and remove services
  toastKind: null,
  toastTimer: null,
};
const OK_TOAST_MS = 4000;

// ---------- Formatting ----------

function formatMs(value) {
  if (value == null) return "—";
  return value >= 1000 ? `${secondsFormat.format(value / 1000)} s` : `${Math.round(value)} ms`;
}

function formatPct(value) {
  if (value == null) return "—";
  return value >= 99.995 ? "100 %" : `${pctFormat.format(value)} %`;
}

function formatDuration(totalSeconds) {
  const s = Math.max(0, Math.round(totalSeconds));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (d) return `${d}d ${h}h ${m}m`;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${sec}s`;
  return `${sec}s`;
}

function formatAgo(seconds) {
  return seconds < 5 ? "ahora mismo" : `hace ${formatDuration(seconds)}`;
}

function serverNow() {
  return Date.now() - state.skewMs;
}

// ---------- Live text (relative times that tick every second without refetching) ----------

function setLive(node, kind, iso, prefix = "", suffix = "") {
  Object.assign(node.dataset, { live: kind, iso, prefix, suffix });
  updateLive(node);
}

function updateLive(node) {
  const elapsed = (serverNow() - Date.parse(node.dataset.iso)) / 1000;
  const body = node.dataset.live === "ago" ? formatAgo(elapsed) : formatDuration(elapsed);
  node.textContent = `${node.dataset.prefix}${body}${node.dataset.suffix}`;
}

function tick() {
  document.querySelectorAll("[data-live]").forEach(updateLive);
}

// ---------- DOM helpers ----------

function field(root, name) {
  return root.querySelector(`[data-field="${name}"]`);
}

function setField(root, name, text) {
  const node = field(root, name);
  node.textContent = text;
  return node;
}

function svgNode(tag, attrs) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  return node;
}

function htmlNode(tag, className) {
  const node = document.createElement(tag);
  node.className = className;
  return node;
}

// ---------- Sparkline ----------

function sparkPoint(history, index, min, max) {
  const x = history.length > 1 ? (index / (history.length - 1)) * SPARK.width : SPARK.width / 2;
  const value = history[index];
  const y =
    max === min
      ? SPARK.height / 2
      : SPARK.pad + (1 - (value - min) / (max - min)) * (SPARK.height - 2 * SPARK.pad);
  return { x, y };
}

function renderSparkline(box, history) {
  box.classList.toggle("is-empty", history.length === 0);
  if (history.length === 0) {
    box.textContent = "Sin datos todavía";
    return;
  }
  const values = history.filter((v) => v != null);
  const min = values.length ? Math.min(...values) : 0;
  const max = values.length ? Math.max(...values) : 0;
  const point = (index) => sparkPoint(history, index, min, max);

  // Consecutive successful checks form a segment; failed checks break the line.
  let line = "";
  let area = "";
  let segment = [];
  const flush = () => {
    if (segment.length === 0) return;
    const pts = segment.map((i) => point(i));
    const coords = pts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join("L");
    line += pts.length === 1 ? `M${pts[0].x - 1.5},${pts[0].y}h3` : `M${coords}`;
    area += `M${pts[0].x.toFixed(1)},${SPARK.height}L${coords}L${pts.at(-1).x.toFixed(1)},${SPARK.height}Z`;
    segment = [];
  };
  history.forEach((value, index) => (value == null ? flush() : segment.push(index)));
  flush();

  const svg = svgNode("svg", {
    class: "spark",
    viewBox: `0 0 ${SPARK.width} ${SPARK.height}`,
    preserveAspectRatio: "none",
    "aria-hidden": "true",
  });
  const baseline = SPARK.height - 0.5;
  svg.append(
    svgNode("line", {
      class: "spark__base",
      x1: 0,
      x2: SPARK.width,
      y1: baseline,
      y2: baseline,
      "vector-effect": "non-scaling-stroke",
    }),
    svgNode("path", { class: "spark__area", d: area }),
    svgNode("path", { class: "spark__line", d: line, "vector-effect": "non-scaling-stroke" }),
  );
  history.forEach((value, index) => {
    if (value != null) return;
    const x = point(index).x;
    svg.append(
      svgNode("line", {
        class: "spark__fail",
        x1: x,
        x2: x,
        y1: SPARK.height - 7,
        y2: SPARK.height,
        "vector-effect": "non-scaling-stroke",
      }),
    );
  });

  const nodes = [svg, htmlNode("span", "spark__cursor"), htmlNode("span", "spark__cursor-dot")];
  const lastIndex = history.length - 1;
  if (history[lastIndex] != null) {
    const dot = htmlNode("span", "spark__dot");
    placeOnSpark(dot, point(lastIndex));
    nodes.push(dot);
  }
  box.replaceChildren(...nodes);
  sparkData.set(box, { history, min, max });
}

function placeOnSpark(node, { x, y }) {
  node.style.left = `${(x / SPARK.width) * 100}%`;
  node.style.top = `${(y / SPARK.height) * 100}%`;
}

function onSparkMove(event) {
  const box = event.currentTarget;
  const data = sparkData.get(box);
  if (!data) return;
  const { history, min, max } = data;
  const rect = box.getBoundingClientRect();
  const ratio = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
  const index = Math.round(ratio * (history.length - 1));
  const x = history.length > 1 ? (index / (history.length - 1)) * SPARK.width : SPARK.width / 2;

  box.classList.add("is-hovered");
  box.querySelector(".spark__cursor").style.left = `${(x / SPARK.width) * 100}%`;
  const dot = box.querySelector(".spark__cursor-dot");
  const value = history[index];
  dot.hidden = value == null;
  if (value != null) placeOnSpark(dot, sparkPoint(history, index, min, max));

  const ago = history.length - 1 - index;
  const when = ago === 0 ? "Último check" : `Hace ${ago} check${ago === 1 ? "" : "s"}`;
  showTooltip(`${when} · ${value == null ? "Fallo" : formatMs(value)}`, event.clientX, rect.top);
}

function onSparkLeave(event) {
  event.currentTarget.classList.remove("is-hovered");
  hideTooltip();
}

// ---------- Tooltip ----------

function showTooltip(text, x, y) {
  const tip = byId("tooltip");
  tip.textContent = text;
  tip.hidden = false;
  const half = tip.offsetWidth / 2 + 8;
  tip.style.left = `${Math.min(window.innerWidth - half, Math.max(half, x))}px`;
  tip.style.top = `${y}px`;
}

function hideTooltip() {
  byId("tooltip").hidden = true;
}

function onTipOver(event) {
  const target = event.target.closest("[data-tip]");
  if (!target) return;
  const rect = target.getBoundingClientRect();
  showTooltip(target.dataset.tip, rect.left + rect.width / 2, rect.top);
}

function onTipOut(event) {
  if (event.target.closest("[data-tip]")) hideTooltip();
}

// ---------- Service cards ----------

function barClass(pct) {
  if (pct == null) return "bar";
  if (pct >= 99.9) return "bar bar--ok";
  if (pct >= 95) return "bar bar--warn";
  return "bar bar--bad";
}

function renderBars(container, hourly) {
  const bars = hourly.map((pct, index) => {
    const bar = htmlNode("span", barClass(pct));
    const ago = hourly.length - index;
    const label = ago === 1 ? "Última hora" : `Hace ${ago - 1}–${ago} h`;
    bar.dataset.tip = `${label}: ${pct == null ? "sin datos" : formatPct(pct)}`;
    return bar;
  });
  container.replaceChildren(...bars);
  const degraded = hourly.filter((pct) => pct != null && pct < 99.9).length;
  container.setAttribute(
    "aria-label",
    `Uptime por hora en las últimas 24 horas: ${degraded} horas con fallos`,
  );
}

function renderSsl(node, ssl) {
  const days = ssl.days_left;
  node.classList.remove("is-good", "is-warn", "is-bad");
  if (days == null) {
    node.textContent = "—";
    return;
  }
  if (days < 0) {
    node.textContent = "Caducado";
    node.classList.add("is-bad");
  } else {
    node.textContent = `${days} días`;
    node.classList.add(days < SSL_WARNING_DAYS ? "is-warn" : "is-good");
  }
  node.title = `Caduca el ${dateFormat.format(new Date(ssl.expires_at))}`;
}

function renderCard(template, service, index) {
  const card = template.content.firstElementChild.cloneNode(true);
  card.dataset.status = service.status;
  card.dataset.search = `${service.name} ${service.url}`.toLowerCase();
  if (state.firstRender) {
    card.classList.add("is-entering");
    card.style.setProperty("--i", String(index));
  }

  setField(card, "name", service.name);
  setField(card, "pill", STATUS_LABEL[service.status] ?? service.status);
  const remove = field(card, "delete");
  remove.hidden = !state.editable;
  remove.dataset.name = service.name;
  remove.setAttribute("aria-label", `Borrar ${service.name}`);
  remove.title = "Borrar enlace";
  const link = setField(card, "url", service.url.replace(/^https?:\/\//, ""));
  link.href = service.url;
  link.title = service.url;

  setField(card, "uptime-24h", formatPct(service.uptime.last_24h));
  setField(card, "latency-last", formatMs(service.latency.last_ms));
  const { avg_24h_ms: avg, p95_24h_ms: p95 } = service.latency;
  setField(card, "latency-avg", pair(formatMs(avg), formatMs(p95)));
  setField(
    card,
    "uptime-long",
    pair(formatPct(service.uptime.last_7d), formatPct(service.uptime.last_30d)),
  );
  renderSsl(field(card, "ssl"), service.ssl);
  renderBars(field(card, "bars"), service.hourly_uptime);

  const spark = field(card, "spark");
  renderSparkline(spark, service.latency_history);
  spark.addEventListener("pointermove", onSparkMove);
  spark.addEventListener("pointerleave", onSparkLeave);

  const check = service.last_check;
  const checked = field(card, "checked");
  if (check) setLive(checked, "ago", check.checked_at, "Último check ");
  else checked.textContent = "Esperando el primer check";
  setField(card, "http", describeCheck(check));

  const error = field(card, "error");
  const incident = service.open_incident;
  if (incident) {
    setLive(error, "since", incident.started_at, "Caído desde hace ", ` · ${incident.reason ?? "sin detalle"}`);
    error.hidden = false;
  } else if (check && !check.success) {
    error.textContent = check.error ?? "Check fallido";
    error.hidden = false;
  }
  return card;
}

function pair(first, second) {
  return first === "—" && second === "—" ? "—" : `${first} · ${second}`;
}

function describeCheck(check) {
  if (!check) return "";
  const attempts = `${check.attempts} intento${check.attempts === 1 ? "" : "s"}`;
  return check.status_code == null ? attempts : `HTTP ${check.status_code} · ${attempts}`;
}

function renderServices(services) {
  const template = byId("service-card");
  const sorted = [...services].sort(
    (a, b) => (STATUS_ORDER[a.status] ?? 9) - (STATUS_ORDER[b.status] ?? 9),
  );
  // The "+" card stays in place, so a half-typed form survives the periodic refresh.
  const addCard = byId("add-service");
  byId("services").querySelectorAll(".card:not(.card--add)").forEach((node) => node.remove());
  addCard.before(...sorted.map((s, i) => renderCard(template, s, i)));
  addCard.hidden = !state.editable;
  if (!state.editable) closeAddForm({ focus: false });
  applyFilter();
}

function applyFilter() {
  const cards = [...byId("services").querySelectorAll(".card[data-status]")];
  let visible = 0;
  for (const card of cards) {
    const show =
      (state.filter === "all" || card.dataset.status === state.filter) &&
      card.dataset.search.includes(state.query);
    card.hidden = !show;
    if (show) visible += 1;
  }
  byId("no-results").hidden = visible > 0 || cards.length === 0;
}

// ---------- Host cards (resources read from Glances) ----------

const HOST_LABEL = { up: "Operativo", down: "Sin respuesta", unknown: "Sin datos" };
const USAGE = { width: 200, height: 64, pad: 4, slotMinutes: 30 };
const WARN_MARGIN = 10; // a meter turns amber this many points below its limit
const byteFormat = new Intl.NumberFormat("es-ES", { maximumFractionDigits: 1 });
const loadFormat = new Intl.NumberFormat("es-ES", { maximumFractionDigits: 2 });

function formatBytes(bytes) {
  if (bytes == null) return "—";
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${byteFormat.format(value)} ${units[unit]}`;
}

function levelClass(value, limit, scaleMax = 100) {
  if (value == null) return "";
  const threshold = limit ?? scaleMax * 0.9;
  if (value >= threshold) return "is-bad";
  if (value >= threshold - WARN_MARGIN) return "is-warn";
  return "is-ok";
}

function setMeter(meter, { value, text, detail, limit, scaleMax = 100, unit = " %", label }) {
  meter.classList.remove("is-ok", "is-warn", "is-bad");
  const level = levelClass(value, limit, scaleMax);
  if (level) meter.classList.add(level);
  meter.classList.toggle("is-empty", value == null);
  const fill = meter.querySelector(".meter__fill");
  const pct = value == null ? 0 : Math.min(100, Math.max(0, (value / scaleMax) * 100));
  fill.style.width = `${pct}%`;
  const track = meter.querySelector(".meter__track");
  track.setAttribute("aria-valuemax", String(scaleMax));
  if (value == null) track.removeAttribute("aria-valuenow");
  else track.setAttribute("aria-valuenow", String(Math.round(value)));
  if (label) track.setAttribute("aria-label", label);
  track.dataset.tip = limit == null ? "Sin límite de aviso" : `Límite de aviso: ${limit}${unit}`;
  meter.querySelector(".meter__value").textContent = text;
  meter.querySelector(".meter__detail").textContent = detail ?? "";
}

function percentText(value) {
  return value == null ? "—" : `${Math.round(value)} %`;
}

function buildDiskMeter(disk, limit) {
  const item = htmlNode("li", "meter meter--disk");
  const label = htmlNode("span", "meter__label");
  label.textContent = disk.mount;
  label.title = [disk.device, disk.fs_type].filter(Boolean).join(" · ");
  const track = htmlNode("span", "meter__track");
  track.setAttribute("role", "meter");
  track.setAttribute("aria-valuemin", "0");
  track.append(htmlNode("span", "meter__fill"));
  item.append(label, track, htmlNode("strong", "meter__value"), htmlNode("span", "meter__detail"));
  setMeter(item, {
    value: disk.percent,
    text: percentText(disk.percent),
    detail: `${formatBytes(disk.used_bytes)} de ${formatBytes(disk.total_bytes)}`,
    limit,
    label: `Disco ${disk.mount}`,
  });
  return item;
}

function usagePoint(index, count, value) {
  const x = count > 1 ? (index / (count - 1)) * USAGE.width : USAGE.width / 2;
  const y = USAGE.pad + (1 - Math.min(100, Math.max(0, value)) / 100) * (USAGE.height - 2 * USAGE.pad);
  return { x, y };
}

function usagePath(series, { area = false } = {}) {
  let d = "";
  let segment = [];
  const flush = () => {
    if (segment.length === 0) return;
    const pts = segment.map((i) => usagePoint(i, series.length, series[i]));
    const coords = pts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join("L");
    if (area) d += `M${pts[0].x.toFixed(1)},${USAGE.height}L${coords}L${pts.at(-1).x.toFixed(1)},${USAGE.height}Z`;
    else d += pts.length === 1 ? `M${pts[0].x - 1.5},${pts[0].y}h3` : `M${coords}`;
    segment = [];
  };
  series.forEach((value, index) => (value == null ? flush() : segment.push(index)));
  flush();
  return d;
}

function renderUsageChart(box, cpu, memory) {
  const hasData = [...cpu, ...memory].some((v) => v != null);
  box.classList.toggle("is-empty", !hasData);
  if (!hasData) {
    box.textContent = "Sin historial todavía";
    return;
  }
  const svg = svgNode("svg", {
    class: "usage__svg",
    viewBox: `0 0 ${USAGE.width} ${USAGE.height}`,
    preserveAspectRatio: "none",
    "aria-hidden": "true",
  });
  for (const level of [50, 100]) {
    const y = usagePoint(0, 1, level).y;
    svg.append(
      svgNode("line", { class: "usage__grid", x1: 0, x2: USAGE.width, y1: y, y2: y, "vector-effect": "non-scaling-stroke" }),
    );
  }
  svg.append(
    svgNode("path", { class: "usage__area", d: usagePath(cpu, { area: true }) }),
    svgNode("path", { class: "usage__line usage__line--memory", d: usagePath(memory), "vector-effect": "non-scaling-stroke" }),
    svgNode("path", { class: "usage__line usage__line--cpu", d: usagePath(cpu), "vector-effect": "non-scaling-stroke" }),
  );
  box.replaceChildren(svg, htmlNode("span", "spark__cursor"));
  sparkData.set(box, { cpu, memory });
}

function describeSlot(slotsAgo) {
  if (slotsAgo === 0) return "Últimos 30 min";
  const minutes = slotsAgo * USAGE.slotMinutes;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return `Hace ${hours ? `${hours} h` : ""}${hours && rest ? " " : ""}${rest ? `${rest} min` : ""}`;
}

function onUsageMove(event) {
  const box = event.currentTarget;
  const data = sparkData.get(box);
  if (!data) return;
  const { cpu, memory } = data;
  const rect = box.getBoundingClientRect();
  const ratio = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
  const index = Math.round(ratio * (cpu.length - 1));
  box.classList.add("is-hovered");
  box.querySelector(".spark__cursor").style.left = `${(usagePoint(index, cpu.length, 0).x / USAGE.width) * 100}%`;
  const values =
    cpu[index] == null && memory[index] == null
      ? "sin datos"
      : `CPU ${percentText(cpu[index])} · RAM ${percentText(memory[index])}`;
  showTooltip(`${describeSlot(cpu.length - 1 - index)}: ${values}`, event.clientX, rect.top);
}

function describeSystem(host) {
  const parts = [host.hostname, host.os_name].filter(Boolean);
  return parts.length ? parts.join(" · ") : host.url.replace(/^https?:\/\//, "").replace(/\/$/, "");
}

function renderHostCard(template, host, index) {
  const card = template.content.firstElementChild.cloneNode(true);
  card.dataset.status = host.status;
  const limitAlerts = host.alerts.filter((alert) => alert.key !== "unreachable");
  card.classList.toggle("has-alerts", host.status === "up" && limitAlerts.length > 0);
  card.classList.toggle("is-stale", host.status !== "up");
  if (state.firstRender) {
    card.classList.add("is-entering");
    card.style.setProperty("--i", String(index));
  }

  setField(card, "name", host.name);
  const system = setField(card, "system", describeSystem(host));
  system.title = host.url;
  setField(card, "pill", limitAlerts.length && host.status === "up" ? "Aviso" : HOST_LABEL[host.status] ?? host.status);

  const limits = host.limits;
  const cores = host.cpu_cores ? `${host.cpu_cores} núcleos` : "";
  const load = host.load_1m == null ? "" : `carga ${loadFormat.format(host.load_1m)}`;
  setMeter(card.querySelector('[data-meter="cpu"]'), {
    value: host.cpu_percent,
    text: percentText(host.cpu_percent),
    detail: [cores, load].filter(Boolean).join(" · "),
    limit: limits.cpu_percent,
  });
  setMeter(card.querySelector('[data-meter="memory"]'), {
    value: host.memory_percent,
    text: percentText(host.memory_percent),
    detail:
      host.memory_total_bytes == null
        ? ""
        : `${formatBytes(host.memory_used_bytes)} de ${formatBytes(host.memory_total_bytes)}`,
    limit: limits.memory_percent,
  });
  const temperature = card.querySelector('[data-meter="temperature"]');
  temperature.hidden = host.temperature_c == null;
  if (host.temperature_c != null) {
    setMeter(temperature, {
      value: host.temperature_c,
      text: `${Math.round(host.temperature_c)} °C`,
      detail: host.temperature_label ?? "",
      limit: limits.temperature_c,
      unit: " °C",
      label: "Temperatura",
    });
  }

  const disks = field(card, "disks");
  if (host.disks.length) {
    disks.replaceChildren(...host.disks.map((disk) => buildDiskMeter(disk, limits.disk_percent)));
  } else {
    const empty = htmlNode("li", "meters__empty");
    empty.textContent = host.sampled_at ? "Glances no informa de ningún disco" : "Sin datos todavía";
    disks.replaceChildren(empty);
  }

  const chart = field(card, "chart");
  renderUsageChart(chart, host.cpu_history, host.memory_history);
  chart.addEventListener("pointermove", onUsageMove);
  chart.addEventListener("pointerleave", onSparkLeave);

  const alerts = field(card, "alerts");
  alerts.replaceChildren(
    ...limitAlerts.map((alert) => {
      const item = htmlNode("li", "host__alert");
      setLive(item, "since", alert.since, `${alert.reason ?? "Aviso"} · desde hace `);
      return item;
    }),
  );
  alerts.hidden = limitAlerts.length === 0;

  const error = field(card, "error");
  const down = host.alerts.find((alert) => alert.key === "unreachable");
  if (down) {
    setLive(error, "since", down.since, "Sin respuesta desde hace ", ` · ${host.error ?? down.reason ?? "sin detalle"}`);
    error.hidden = false;
  } else if (host.error) {
    error.textContent = `Último intento fallido: ${host.error}`;
    error.hidden = false;
  }

  const sampled = field(card, "sampled");
  if (host.sampled_at) setLive(sampled, "ago", host.sampled_at, "Último dato ");
  else sampled.textContent = "Esperando los primeros datos";
  setField(
    card,
    "uptime",
    host.uptime_seconds == null || host.status !== "up" ? "" : `Encendido hace ${formatDuration(host.uptime_seconds)}`,
  );
  return card;
}

function renderHosts(hosts) {
  byId("hosts-section").hidden = hosts.length === 0;
  const template = byId("host-card");
  byId("hosts").replaceChildren(...hosts.map((host, index) => renderHostCard(template, host, index)));
  const warnings = hosts.reduce(
    (sum, host) => sum + host.alerts.filter((alert) => alert.key !== "unreachable").length,
    0,
  );
  const badge = byId("host-alert-count");
  badge.textContent = warnings === 1 ? "1 aviso" : `${warnings} avisos`;
  badge.hidden = warnings === 0;
}

// ---------- Overview ----------

function average(values) {
  const present = values.filter((v) => v != null);
  return present.length ? present.reduce((a, b) => a + b, 0) / present.length : null;
}

function downTitle(downServices, downHosts) {
  if (downHosts.length && !downServices.length) {
    return downHosts.length === 1 ? `${downHosts[0].name} no responde` : `${downHosts.length} equipos sin respuesta`;
  }
  if (downServices.length && !downHosts.length) {
    return downServices.length === 1 ? "1 servicio caído" : `${downServices.length} servicios caídos`;
  }
  return `${downServices.length + downHosts.length} problemas`;
}

function upDetail(up, total, hosts) {
  const warnings = hosts.flatMap((h) => h.alerts.filter((a) => a.key !== "unreachable").map((a) => `${h.name}: ${a.reason}`));
  if (warnings.length) return warnings.join(" · ");
  const parts = [];
  if (total) parts.push(`${up} de ${total} servicios respondiendo correctamente`);
  const reporting = hosts.filter((h) => h.status === "up").length;
  if (hosts.length) parts.push(`${reporting} de ${hosts.length} equipo${hosts.length === 1 ? "" : "s"} enviando datos`);
  return parts.join(" · ");
}

function renderOverview(data) {
  const services = data.services;
  const hosts = data.hosts ?? [];
  const down = services.filter((s) => s.status === "down");
  const downHosts = hosts.filter((h) => h.status === "down");
  const up = services.filter((s) => s.status === "up").length;
  const total = services.length;

  const warnings = hosts.filter((h) => h.status === "up").flatMap((h) => h.alerts).length;
  document.body.dataset.overall = data.overall;
  byId("hero").className = `hero hero--${data.overall === "up" && warnings ? "warn" : data.overall}`;
  byId("hero-title").textContent = {
    up: warnings
      ? `Operativo, con ${warnings === 1 ? "1 aviso" : `${warnings} avisos`}`
      : "Todos los sistemas operativos",
    down: downTitle(down, downHosts),
    unknown: total || hosts.length ? "Esperando los primeros datos" : "Aún no hay enlaces",
  }[data.overall];
  byId("hero-detail").textContent =
    down.length || downHosts.length
      ? `Afectado: ${[...down, ...downHosts].map((s) => s.name).join(", ")}`
      : total || hosts.length
        ? upDetail(up, total, hosts)
        : state.editable
          ? "Añade el primero con el botón +"
          : "Añade servicios en config.yaml";

  // Services' uptime and hosts' share of samples with data: both are "answered" percentages.
  const uptime = average([
    ...services.map((s) => s.uptime.last_24h),
    ...hosts.map((h) => h.availability_24h),
  ]);
  // Service counters say nothing when only hosts are watched.
  document.querySelector(".kpis").hidden = total === 0 && hosts.length > 0;
  byId("ring-value").style.strokeDasharray = `${uptime ?? 0} 100`;
  byId("ring-text").textContent = formatPct(uptime);

  byId("kpi-total").textContent = String(total);
  byId("kpi-up").textContent = String(up);
  byId("kpi-down").textContent = String(down.length);
  byId("kpi-down").parentElement.classList.toggle("is-alert", down.length > 0);
  byId("kpi-latency").textContent = formatMs(average(services.map((s) => s.latency.avg_24h_ms)));

  const counts = { all: total, up, down: down.length };
  for (const [key, value] of Object.entries(counts)) {
    const badge = document.querySelector(`[data-count="${key}"]`);
    badge.textContent = String(value);
    badge.classList.toggle("is-alert", key === "down" && value > 0);
  }

  const problems = down.length + downHosts.length;
  document.title = problems ? `(${problems}) Caído · Uptime Monitor` : "Uptime Monitor";
  const color = FAVICON_COLOR[data.overall] ?? FAVICON_COLOR.unknown;
  const icon = `<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'><circle cx='8' cy='8' r='6' fill='${color}'/></svg>`;
  byId("favicon").href = `data:image/svg+xml,${encodeURIComponent(icon)}`;
}

// ---------- Incidents ----------

function incidentTime(incident) {
  const started = new Date(incident.started_at);
  if (incident.ongoing) return `Desde ${dateFormat.format(started)}`;
  const ended = new Date(incident.ended_at);
  const sameDay = started.toDateString() === ended.toDateString();
  return `${dateFormat.format(started)} → ${sameDay ? timeFormat.format(ended) : dateFormat.format(ended)}`;
}

function renderIncidents(incidents) {
  const template = byId("incident-item");
  const items = incidents.map((incident) => {
    const item = template.content.firstElementChild.cloneNode(true);
    item.classList.add(incident.ongoing ? "incident--ongoing" : "incident--resolved");
    setField(item, "service", incident.service_name);
    setField(item, "state", incident.ongoing ? "En curso" : "Resuelto");
    const duration = field(item, "duration");
    if (incident.ongoing) setLive(duration, "since", incident.started_at);
    else duration.textContent = formatDuration(incident.duration_seconds);
    setField(item, "reason", incident.reason ?? "Sin detalle");
    setField(item, "time", incidentTime(incident));
    return item;
  });
  byId("incidents").replaceChildren(...items);
  byId("no-incidents").hidden = incidents.length > 0;

  const ongoing = incidents.filter((i) => i.ongoing).length;
  const badge = byId("incident-count");
  badge.textContent = `${ongoing} en curso`;
  badge.hidden = ongoing === 0;
}

// ---------- Refresh loop ----------

function render(data) {
  state.skewMs = Date.now() - Date.parse(data.generated_at);
  state.editable = Boolean(data.editable);
  hideTooltip();
  renderOverview(data);
  renderHosts(data.hosts ?? []);
  renderServices(data.services);
  renderIncidents(data.recent_incidents);
  state.firstRender = false;
}

function setConnection(ok, generatedAt) {
  const live = byId("live");
  live.classList.toggle("live--ok", ok);
  live.classList.toggle("live--error", !ok);
  const updated = byId("updated");
  if (ok) {
    setLive(updated, "ago", generatedAt, "Actualizado ");
  } else {
    delete updated.dataset.live;
    updated.textContent = "Sin conexión";
  }
}

function showToast(message, kind = "error") {
  const toast = byId("toast");
  toast.textContent = message;
  toast.className = kind === "ok" ? "toast toast--ok" : "toast";
  toast.setAttribute("role", kind === "ok" ? "status" : "alert");
  toast.hidden = false;
  state.toastKind = kind;
  clearTimeout(state.toastTimer);
  if (kind === "ok") state.toastTimer = setTimeout(hideToast, OK_TOAST_MS);
}

function hideToast() {
  byId("toast").hidden = true;
  state.toastKind = null;
}

async function refresh() {
  if (state.loading) {
    state.refreshAgain = true;
    return;
  }
  state.loading = true;
  clearTimeout(state.timer);
  const button = byId("refresh");
  button.classList.add("is-loading");
  try {
    const response = await fetch(`/api/status?incidents=${INCIDENT_LIMIT}`, {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    render(data);
    setConnection(true, data.generated_at);
    if (state.toastKind === "error") hideToast();
  } catch (err) {
    setConnection(false);
    showToast(`No se pudo obtener el estado (${err.message}). Reintentando…`);
  } finally {
    state.loading = false;
    button.classList.remove("is-loading");
    if (state.refreshAgain) {
      state.refreshAgain = false;
      refresh();
    } else {
      scheduleNext();
    }
  }
}

// ---------- Adding and removing services ----------

async function errorMessage(response) {
  try {
    const body = await response.json();
    if (typeof body.detail === "string") return body.detail;
    if (Array.isArray(body.detail)) return "Revisa los datos del enlace.";
  } catch {
    // Not JSON: fall back to the status code.
  }
  return `HTTP ${response.status}`;
}

function openAddForm() {
  byId("add-service").classList.add("is-open");
  const open = byId("add-open");
  open.hidden = true;
  open.setAttribute("aria-expanded", "true");
  byId("add-form").hidden = false;
  byId("add-url").focus();
}

function closeAddForm({ focus = true } = {}) {
  const form = byId("add-form");
  if (form.hidden) return;
  form.reset();
  clearAddError();
  form.hidden = true;
  byId("add-service").classList.remove("is-open");
  const open = byId("add-open");
  open.hidden = false;
  open.setAttribute("aria-expanded", "false");
  if (focus) open.focus();
}

function showAddError(message, input) {
  clearAddError();
  const box = byId("add-error");
  box.textContent = message;
  box.hidden = false;
  if (input) {
    input.setAttribute("aria-invalid", "true");
    input.setAttribute("aria-describedby", "add-error");
    input.focus();
  }
}

function clearAddError() {
  byId("add-error").hidden = true;
  for (const input of [byId("add-url"), byId("add-name")]) {
    input.removeAttribute("aria-invalid");
    input.removeAttribute("aria-describedby");
  }
}

async function submitAddForm(event) {
  event.preventDefault();
  const urlInput = byId("add-url");
  const nameInput = byId("add-name");
  const url = urlInput.value.trim();
  const name = nameInput.value.trim();
  if (!url) {
    showAddError("Escribe la dirección web que quieres vigilar.", urlInput);
    return;
  }
  const submit = byId("add-submit");
  submit.disabled = true;
  try {
    const response = await fetch("/api/services", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(name ? { url, name } : { url }),
    });
    if (!response.ok) {
      const message = await errorMessage(response);
      const blamesName = response.status === 409 || /nombre/i.test(message);
      showAddError(message, blamesName ? nameInput : urlInput);
      return;
    }
    const created = await response.json();
    closeAddForm({ focus: false });
    showToast(`Enlace «${created.name}» añadido. Comprobándolo…`, "ok");
    byId("add-open").focus();
    refresh();
  } catch (err) {
    showAddError(`No se pudo añadir el enlace (${err.message}).`);
  } finally {
    submit.disabled = false;
  }
}

async function deleteService(button) {
  const name = button.dataset.name;
  if (!window.confirm(`¿Borrar «${name}»?\n\nDejará de vigilarse y se borrará su historial.`)) {
    return;
  }
  button.disabled = true;
  try {
    const response = await fetch(`/api/services/${encodeURIComponent(name)}`, {
      method: "DELETE",
      headers: { Accept: "application/json" },
    });
    if (!response.ok && response.status !== 404) throw new Error(await errorMessage(response));
    button.closest(".card")?.remove();
    applyFilter();
    showToast(`Enlace «${name}» borrado`, "ok");
    refresh();
  } catch (err) {
    button.disabled = false;
    showToast(`No se pudo borrar «${name}»: ${err.message}`);
  }
}

function scheduleNext() {
  clearTimeout(state.timer);
  const bar = byId("progress");
  bar.classList.remove("is-running");
  if (document.hidden) return;
  state.timer = setTimeout(refresh, REFRESH_MS);
  void bar.offsetWidth; // restart the CSS animation
  bar.style.animationDuration = `${REFRESH_MS}ms`;
  bar.classList.add("is-running");
}

// ---------- Controls ----------

function setFilter(filter) {
  state.filter = filter;
  document.querySelectorAll("[data-filter]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.filter === filter));
  });
  applyFilter();
}

function toggleTheme() {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem("uptime-theme", next);
  } catch {
    // Storage unavailable: the choice simply lasts until the page is reloaded.
  }
}

function onKeydown(event) {
  const search = byId("search");
  const typing = event.target instanceof HTMLInputElement;
  if (event.key === "/" && !typing) {
    event.preventDefault();
    search.focus();
  } else if (event.key === "Escape" && event.target === search) {
    search.value = "";
    state.query = "";
    applyFilter();
    search.blur();
  }
}

byId("refresh").addEventListener("click", refresh);
byId("theme-toggle").addEventListener("click", toggleTheme);
byId("search").addEventListener("input", (event) => {
  state.query = event.target.value.trim().toLowerCase();
  applyFilter();
});
document.querySelectorAll("[data-filter]").forEach((button) => {
  button.addEventListener("click", () => setFilter(button.dataset.filter));
});
document.addEventListener("keydown", onKeydown);
byId("add-open").addEventListener("click", openAddForm);
byId("add-cancel").addEventListener("click", () => closeAddForm());
byId("add-form").addEventListener("submit", submitAddForm);
byId("add-form").addEventListener("input", clearAddError);
byId("add-form").addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeAddForm();
});
byId("services").addEventListener("click", (event) => {
  const button = event.target.closest("[data-action='delete']");
  if (button) deleteService(button);
});
document.addEventListener("pointerover", onTipOver);
document.addEventListener("pointerout", onTipOut);
window.addEventListener("scroll", hideTooltip, { passive: true });
document.addEventListener("visibilitychange", () => {
  if (document.hidden) scheduleNext();
  else refresh();
});

refresh();
setInterval(tick, 1000);
