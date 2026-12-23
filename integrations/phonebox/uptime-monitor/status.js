"use strict";

// PhoneBox widget for uptime-monitor (PhoneBox plugin API 1).
// The monitor pushes its status to the PhoneBox agent (POST /api/push/<key>); PhoneBox hands it to
// this frame as { <key>: { data, at } }, at most once a second and only when it changed. Plugins
// have no network access: this file only renders what it is given, and writes every value with
// textContent. Plain ES5 on purpose: the panel runs on Android WebViews as old as Chromium 80.
// Texts are English here and translated by locales/<code>.json ("ui.<key>").

(function () {
  var pb = window.phonebox || null;
  var DEFAULT_KEY = "uptime-monitor";
  var MIN_STALE_SECONDS = 60;
  var MIN_FONT_PX = 11;
  var BASE_FONT_PX = 16;
  var MAX_FONT_PX = 28;
  var HOST_ORDER = { down: 0, warn: 1, unknown: 2, up: 3 };

  var EN = {
    title: "Uptime Monitor",
    waiting: "Waiting for data…",
    "no-data": "No data. Set PHONEBOX_URL in uptime-monitor's .env and check the push key.",
    "all-good": "All systems operational",
    "warn.one": "Operational, {n} warning",
    "warn.other": "Operational, {n} warnings",
    "down.one": "{n} down",
    "down.other": "{n} down",
    checking: "Waiting for checks",
    "n-ok": "{up}/{total} OK",
    "empty.nothing": "Nothing watched yet. Add links with the + button of the dashboard.",
    "empty.services": "No services watched",
    "empty.hosts": "No machines watched",
    "empty.ok": "✓ All good",
    down: "Down",
    "no-answer": "not responding",
    "no-data-short": "No data",
    cpu: "CPU {v}",
    ram: "RAM {v}",
    disk: "Disk {v}",
    "issue.cpu": "CPU {v} · limit {limit}",
    "issue.memory": "RAM {v} · limit {limit}",
    "issue.temperature": "Temperature {v} · limit {limit}",
    "issue.disk": "Disk {mount} {v} · limit {limit}",
    "cause.http": "HTTP {status} (expected {expected})",
    "cause.status": "HTTP {status}",
    "cause.timeout": "No answer in {v}",
    "cause.keyword": "Expected text not found",
    "cause.redirects": "Too many redirects",
    "cause.offline": "Off, or Glances is not running",
    "cause.auth": "Glances password missing or wrong",
    "cause.certificate": "Invalid TLS certificate",
    "cause.dns": "Host name not found",
    "cause.connection": "Connection failed",
    now: "Updated just now",
    ago: "{time} ago",
    stale: "Not updated for {time}",
    more: "+{n} more",
    pct: "{v}%",
    ms: "{v} ms",
    s: "{v} s",
    celsius: "{v} °C",
  };

  var nodes = {};
  var state = { items: null, signature: null, since: [], lang: null, size: 0, frame: 0 };
  var fmt = { whole: null, one: null, two: null, plural: null };

  // ---------------------------------------------------------------- texts and numbers

  function t(key, vars) {
    var strings = (pb && pb.strings) || {};
    var text = strings["ui." + key];
    if (typeof text !== "string") text = EN[key];
    if (typeof text !== "string") return key;
    if (!vars) return text;
    return text.replace(/\{(\w+)\}/g, function (match, name) {
      return vars[name] == null ? match : String(vars[name]);
    });
  }

  function hasText(key) {
    var strings = (pb && pb.strings) || {};
    return typeof strings["ui." + key] === "string" || typeof EN[key] === "string";
  }

  // "{n} down" in the plural form the language uses for n (Intl.PluralRules), else one / other.
  function plural(base, n) {
    var key = base + "." + (fmt.plural ? fmt.plural.select(n) : n === 1 ? "one" : "other");
    if (!hasText(key)) key = base + "." + (n === 1 ? "one" : "other");
    return t(key, { n: n });
  }

  function numberFormat(lang, digits) {
    var options = { maximumFractionDigits: digits };
    try {
      return new Intl.NumberFormat(lang, options);
    } catch (err) {
      return new Intl.NumberFormat("en", options);
    }
  }

  function setLanguage() {
    var lang = (pb && pb.lang) || "en";
    if (lang === state.lang) return;
    state.lang = lang;
    fmt.whole = numberFormat(lang, 0);
    fmt.one = numberFormat(lang, 1);
    fmt.two = numberFormat(lang, 2);
    try {
      fmt.plural = window.Intl && Intl.PluralRules ? new Intl.PluralRules(lang) : null;
    } catch (err) {
      fmt.plural = null;
    }
  }

  function isNumber(value) {
    return typeof value === "number" && isFinite(value);
  }

  function percent(value, format) {
    return isNumber(value) ? t("pct", { v: (format || fmt.whole).format(value) }) : "—";
  }

  function latency(ms) {
    if (!isNumber(ms)) return "—";
    return ms >= 1000 ? t("s", { v: fmt.one.format(ms / 1000) }) : t("ms", { v: Math.round(ms) });
  }

  function celsius(value) {
    return isNumber(value) ? t("celsius", { v: Math.round(value) }) : "—";
  }

  function duration(totalSeconds) {
    var s = Math.max(0, Math.round(totalSeconds));
    var d = Math.floor(s / 86400);
    var h = Math.floor((s % 86400) / 3600);
    var m = Math.floor((s % 3600) / 60);
    if (d) return d + "d " + h + "h";
    if (h) return h + "h " + m + "m";
    if (m) return m + "m " + (s % 60) + "s";
    return s + "s";
  }

  function secondsSince(iso) {
    var time = Date.parse(iso);
    return isNaN(time) ? null : (Date.now() - time) / 1000;
  }

  // ---------------------------------------------------------------- data

  function option(name, fallback) {
    var options = (pb && pb.options) || {};
    var value = options[name];
    return value === undefined || value === null || value === "" ? fallback : value;
  }

  function currentEntry() {
    var items = state.items;
    if (!items) return null;
    var entry = items[option("key", DEFAULT_KEY)];
    return entry && entry.data && typeof entry.data === "object" ? entry : null;
  }

  function list(value) {
    return Object.prototype.toString.call(value) === "[object Array]" ? value : [];
  }

  function objects(value) {
    return list(value).filter(function (item) {
      return !!item && typeof item === "object";
    });
  }

  function hostLevel(host) {
    if (host.status !== "up") return host.status === "down" ? "down" : "unknown";
    return list(host.issues).length || list(host.alerts).length ? "warn" : "up";
  }

  // What the header counts: everything the monitor reports, or the part the "show" option keeps.
  function scope(data) {
    var show = option("show", "all");
    var services = show === "hosts" ? [] : objects(data.services);
    var hosts = show === "services" ? [] : objects(data.hosts);
    var counts = { total: 0, up: 0, down: 0, warn: 0, names: [] };
    var i;
    for (i = 0; i < hosts.length; i += 1) {
      var level = hostLevel(hosts[i]);
      counts.total += 1;
      if (level === "up" || level === "warn") counts.up += 1;
      if (level === "warn") counts.warn += 1;
      if (level === "down") counts.names.push(hosts[i].name);
    }
    for (i = 0; i < services.length; i += 1) {
      counts.total += 1;
      if (services[i].status === "up") counts.up += 1;
      if (services[i].status === "down") counts.names.push(services[i].name);
    }
    counts.down = counts.names.length;
    // the lists are capped by the monitor: its own totals win when nothing is filtered out
    if (show === "all" && isNumber(data.total) && data.total >= counts.total) {
      counts.total = data.total;
      counts.up = isNumber(data.up) ? data.up : counts.up;
      counts.down = isNumber(data.down) ? data.down : counts.down;
    }
    return { show: show, services: services, hosts: hosts, counts: counts };
  }

  function issueText(issue) {
    var kind = issue && issue.kind;
    if (kind === "cpu" || kind === "memory" || kind === "temperature" || kind === "disk") {
      var value = kind === "temperature" ? celsius(issue.value) : percent(issue.value);
      var limit = kind === "temperature" ? celsius(issue.limit) : percent(issue.limit);
      return t("issue." + kind, { v: value, limit: limit, mount: issue.mount || "" });
    }
    return (issue && issue.reason) || "";
  }

  // Why something is down, in the panel's language; the monitor's own text for unknown causes.
  function causeText(item) {
    var cause = item.cause;
    if (!cause || !hasText("cause." + cause.kind)) return item.reason || "";
    return t("cause." + cause.kind, {
      status: cause.status,
      expected: cause.expected,
      v: t("s", { v: fmt.one.format(Number(cause.seconds) || 0) }),
    });
  }

  function hostProblem(host) {
    if (host.status === "down") return causeText(host);
    var issues = list(host.issues);
    if (issues.length) return issueText(issues[0]);
    return list(host.alerts)[0] || "";
  }

  // ---------------------------------------------------------------- DOM

  function el(tag, className, text) {
    var node = document.createElement(tag);
    node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function since(node, iso) {
    if (iso) state.since.push({ node: node, iso: iso });
  }

  function serviceRow(service) {
    var down = service.status === "down";
    var row = el("li", "row row--" + (down ? "down" : service.status === "up" ? "up" : "unknown"));
    row.appendChild(el("span", "row__dot"));
    var main = el("div", "row__main");
    main.appendChild(el("div", "row__name", service.name));
    var problem = down ? causeText(service) : "";
    if (problem) main.appendChild(el("div", "row__reason", problem));
    row.appendChild(main);
    var meta = el("div", "row__meta");
    var primary = el("div", "row__primary", down ? t("down") : latency(service.latency_ms));
    if (down) since(primary, service.down_since);
    meta.appendChild(primary);
    meta.appendChild(el("div", "row__secondary", percent(service.uptime_24h, fmt.two)));
    row.appendChild(meta);
    return row;
  }

  // A machine: CPU and RAM on the right, the fullest disk and the temperature under its name.
  function hostRow(host) {
    var level = hostLevel(host);
    var row = el("li", "row row--host row--" + level);
    row.appendChild(el("span", "row__dot"));
    var main = el("div", "row__main");
    main.appendChild(el("div", "row__name", host.name));
    var problem = hostProblem(host);
    if (problem) {
      main.appendChild(el("div", "row__reason", problem));
    } else if (isNumber(host.disk) || isNumber(host.temperature)) {
      var parts = [];
      if (isNumber(host.disk)) parts.push(t("disk", { v: percent(host.disk) }));
      if (isNumber(host.temperature)) parts.push(celsius(host.temperature));
      main.appendChild(el("div", "row__detail", parts.join(" · ")));
    }
    row.appendChild(main);
    var meta = el("div", "row__meta");
    if (host.status === "down") {
      var primary = el("div", "row__primary", t("no-data-short"));
      since(primary, host.down_since);
      meta.appendChild(primary);
      meta.appendChild(el("div", "row__secondary", t("no-answer")));
    } else {
      meta.appendChild(el("div", "row__primary", t("cpu", { v: percent(host.cpu) })));
      meta.appendChild(el("div", "row__secondary", t("ram", { v: percent(host.memory) })));
    }
    row.appendChild(meta);
    return row;
  }

  function byLevel(a, b) {
    return HOST_ORDER[hostLevel(a)] - HOST_ORDER[hostLevel(b)];
  }

  // Rows that do not fit are hidden from the end, so the order is: machines that do not answer,
  // services that are down, then the other machines (warnings first), then the other services.
  function fillList(view, showUp) {
    var hosts = view.hosts.slice().sort(byLevel);
    var rows = [];
    var later = [];
    var i;
    for (i = 0; i < hosts.length; i += 1) {
      var level = hostLevel(hosts[i]);
      if (!showUp && level === "up") continue;
      (level === "down" ? rows : later).push(hostRow(hosts[i]));
    }
    for (i = 0; i < view.services.length; i += 1) {
      var service = view.services[i];
      if (service.status === "down") rows.push(serviceRow(service));
    }
    rows = rows.concat(later);
    for (i = 0; i < view.services.length; i += 1) {
      var other = view.services[i];
      if (other.status !== "down" && (showUp || other.status !== "up")) rows.push(serviceRow(other));
    }
    var fragment = document.createDocumentFragment();
    for (i = 0; i < rows.length; i += 1) fragment.appendChild(rows[i]);
    nodes.list.appendChild(fragment);
    return rows.length;
  }

  function header(entry, view) {
    var c = view.counts;
    var status = "unknown";
    var title = t("title");
    var sub = "";
    if (!entry) {
      sub = t("waiting");
    } else if (c.total === 0) {
      sub = "";
    } else if (c.down > 0) {
      status = "down";
      title = plural("down", c.down);
      sub = c.names.join(", ");
    } else if (c.up === c.total) {
      status = c.warn ? "warn" : "up";
      title = c.warn ? plural("warn", c.warn) : t("all-good");
      sub = t("n-ok", { up: c.up, total: c.total });
    } else {
      title = t("checking");
      sub = t("n-ok", { up: c.up, total: c.total });
    }
    nodes.title.textContent = title;
    nodes.subtitle.textContent = sub;
    nodes.count.textContent = entry && c.total ? c.up + "/" + c.total : "";
    return status;
  }

  function applyTheme() {
    var mode = option("theme", "auto");
    var light = mode === "light" || (mode !== "dark" && !!pb && pb.theme === "white");
    nodes.app.classList.toggle("theme-light", light);
    nodes.app.classList.toggle("theme-dark", !light);
  }

  // The data without what changes on every push (its time): nothing else changed, nothing to redo.
  function signatureOf(entry) {
    var options = (pb && pb.options) || {};
    var data = entry
      ? JSON.stringify(entry.data, function (key, value) {
          return key === "generated_at" ? undefined : value;
        })
      : "";
    return [data, JSON.stringify(options), state.lang].join("\n");
  }

  function render() {
    setLanguage();
    var entry = currentEntry();
    var signature = signatureOf(entry);
    if (signature === state.signature) {
      tick();
      return;
    }
    state.signature = signature;
    state.since = [];
    clear(nodes.list);

    var data = entry ? entry.data : {};
    var view = scope(data);
    var status = header(entry, view);
    nodes.app.className = "app status-" + status + (entry ? "" : " is-waiting");
    applyTheme();

    if (!entry) {
      nodes.empty.textContent = t("no-data");
      nodes.empty.hidden = false;
    } else {
      var shown = fillList(view, option("showUp", true) !== false);
      var emptyKey = "empty.ok";
      if (!view.counts.total) emptyKey = view.show === "all" ? "empty.nothing" : "empty." + view.show;
      nodes.empty.textContent = t(emptyKey);
      nodes.empty.hidden = shown > 0;
    }
    tick();
    layout();
  }

  // Updates the durations, the footer and the stale state every second, between pushes.
  function tick() {
    var now = Date.now();
    for (var i = 0; i < state.since.length; i += 1) {
      var seconds = secondsSince(state.since[i].iso);
      if (seconds != null) state.since[i].node.textContent = duration(seconds);
    }
    var entry = currentEntry();
    if (!entry || !isNumber(entry.at)) {
      nodes.age.textContent = "";
      nodes.app.classList.remove("is-stale");
      return;
    }
    var elapsed = Math.max(0, (now - entry.at) / 1000);
    var interval = Number(entry.data.interval_seconds) || 15;
    var stale = elapsed > Math.max(MIN_STALE_SECONDS, interval * 3);
    nodes.app.classList.toggle("is-stale", stale);
    if (stale) nodes.age.textContent = t("stale", { time: duration(elapsed) });
    else nodes.age.textContent = elapsed < 5 ? t("now") : t("ago", { time: duration(elapsed) });
  }

  // ---------------------------------------------------------------- fitting the widget

  function applySize(size, width, height) {
    state.size = size;
    document.body.style.fontSize = size.toFixed(1) + "px";
    nodes.app.classList.toggle("is-tiny", height < size * 8.5);
    nodes.app.classList.toggle("is-narrow", width < size * 15);
  }

  // How many rows, from the top, end inside the list: one pass of measurements. 1px of slack
  // absorbs sub-pixel rounding.
  function rowsThatFit() {
    var rows = nodes.list.children;
    var limit = nodes.list.clientHeight + 1;
    for (var i = 0; i < rows.length; i += 1) {
      if (rows[i].offsetTop + rows[i].offsetHeight > limit) return i;
    }
    return rows.length;
  }

  // Scales the text with the widget, then hides the rows that still do not fit. A big widget gets
  // big text (up to MAX_FONT_PX), but never at the cost of a row: the text shrinks, never below
  // what a small widget uses, to the largest size that still shows as many rows as the smallest
  // one would. A binary search, so a few layouts instead of one per pixel.
  function layout() {
    var width = window.innerWidth;
    var height = window.innerHeight;
    if (!width || !height) return;
    var fit = Math.min(width / 19, height / 9);
    var floor = Math.min(BASE_FONT_PX, Math.max(MIN_FONT_PX, fit));
    var size = Math.max(floor, Math.min(MAX_FONT_PX, fit));
    var rows = nodes.list.children;
    var i;
    for (i = 0; i < rows.length; i += 1) rows[i].hidden = false;

    applySize(size, width, height);
    var shown = rowsThatFit();
    if (shown < rows.length && size > floor) {
      applySize(floor, width, height);
      var most = rowsThatFit();
      if (most > shown) {
        var low = floor;
        var high = size;
        while (high - low > 0.5) {
          var middle = (low + high) / 2;
          applySize(middle, width, height);
          if (rowsThatFit() < most) high = middle;
          else low = middle;
        }
        applySize(low, width, height);
        shown = most;
      } else {
        applySize(size, width, height);
      }
    }

    for (i = shown; i < rows.length; i += 1) rows[i].hidden = true;
    var hidden = rows.length - shown;
    nodes.more.textContent = hidden ? t("more", { n: hidden }) : "";
  }

  function scheduleLayout() {
    if (state.frame) return;
    state.frame = window.requestAnimationFrame(function () {
      state.frame = 0;
      layout();
    });
  }

  // ---------------------------------------------------------------- start

  function start() {
    var ids = ["app", "title", "subtitle", "count", "list", "empty", "age", "more"];
    for (var i = 0; i < ids.length; i += 1) nodes[ids[i]] = document.getElementById(ids[i]);

    if (pb) {
      pb.on("push", function (items) {
        state.items = items;
        render();
      });
      pb.on("options", function () {
        state.signature = null;
        render();
      });
      pb.on("lang", function () {
        state.signature = null;
        render();
      });
      pb.on("theme", applyTheme);
    }

    // The frame can get its final size after this script ran: refit whenever it changes.
    if (window.ResizeObserver) new ResizeObserver(scheduleLayout).observe(document.documentElement);
    else window.addEventListener("resize", scheduleLayout);

    // Nothing to count while the panel is in the background.
    var timer = 0;
    function run() {
      if (!timer) timer = window.setInterval(tick, 1000);
    }
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        window.clearInterval(timer);
        timer = 0;
      } else {
        tick();
        run();
      }
    });
    if (!document.hidden) run();
    render();
  }

  start();
})();
