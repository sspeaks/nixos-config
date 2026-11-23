// Inventory dashboard and Market: local times, the Market index's sort and search, and the
// price chart (drawChart), on a Commodity page and when a character page's row is clicked.
// Data: <script id="details"> on each character page and <script id="commodity"> on each
// Commodity page, written by dashboard.py, and market/markers.js (window.MARKET_MARKERS: the
// event markers every Commodity page shares).
// Item rows: {name, vendor, low, median, high, spd, a: [[minute, price, qty]], b: [[minute, price]]}.
// Commodity: drawChart's d (see there).
(function () {
  "use strict";
  var SVG = "http://www.w3.org/2000/svg";

  // Light/dark toggle. No stored choice = follow the system (the page's <head> applies a stored
  // one before the stylesheet). Picking the system's own theme clears the choice again.
  (function themeToggle() {
    var btn = document.getElementById("theme"), root = document.documentElement;
    var dark = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
    if (!btn) return;
    function system() { return dark && dark.matches ? "dark" : "light"; }
    function shown() { return root.dataset.theme || system(); }
    function label() {
      var next = shown() === "dark" ? "light" : "dark";
      btn.textContent = next === "dark" ? "☾ Dark" : "☀ Light";
      btn.setAttribute("aria-label", "Switch to " + next + " mode");
    }
    btn.addEventListener("click", function () {
      var next = shown() === "dark" ? "light" : "dark";
      try {
        if (next === system()) { delete root.dataset.theme; localStorage.removeItem("theme"); }
        else { root.dataset.theme = next; localStorage.setItem("theme", next); }
      } catch (e) { root.dataset.theme = next; }
      label();
    });
    if (dark && dark.addEventListener) dark.addEventListener("change", label);
    label();
    btn.hidden = false;
  })();

  function money(c) {
    if (c == null) return "–";
    c = Math.round(c);
    var sign = c < 0 ? "-" : "";
    c = Math.abs(c);
    var g = Math.floor(c / 10000), s = Math.floor(c / 100) % 100, cc = c % 100, parts = [];
    if (g) parts.push(g.toLocaleString() + "g");
    if (s) parts.push(s + "s");
    if ((cc && !g) || !parts.length) parts.push(cc + "c");
    return sign + parts.join(" ");
  }
  function compact(n) {
    if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 0 : 1) + "M";
    if (n >= 1e4) return Math.round(n / 1e3) + "K";
    return n.toLocaleString();
  }
  function dateOf(min) { return new Date(min * 60000); }
  function fmtWhen(d) {
    return d.toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  }
  function ago(d) {
    var m = Math.round((Date.now() - d.getTime()) / 60000);
    if (m < 1) return "just now";
    if (m < 60) return m + " min ago";
    if (m < 48 * 60) return Math.round(m / 60) + " h ago";
    return Math.round(m / 1440) + " days ago";
  }

  // <time> in the viewer's zone, with its age.
  document.querySelectorAll("time[datetime]").forEach(function (el) {
    var d = new Date(el.getAttribute("datetime"));
    if (isNaN(d)) return;
    el.title = el.textContent;
    el.textContent = fmtWhen(d) + " (" + ago(d) + ")";
  });

  // Market index: sort on a column's data-v (click again to reverse; no value always last),
  // and filter rows by name or item ID as you type.
  var market = document.getElementById("market");
  if (market) {
    var body = market.tBodies[0], rows = Array.prototype.slice.call(body.rows);
    var heads = market.tHead.rows[0].cells, q = document.getElementById("q"), shown = document.getElementById("shown");
    Array.prototype.forEach.call(heads, function (th, col) {
      th.querySelector("button").addEventListener("click", function () {
        var dir = th.getAttribute("aria-sort") === "descending" ? 1 : -1;
        if (th.getAttribute("aria-sort") === "none" && col === 0) dir = 1;  // names start A to Z
        Array.prototype.forEach.call(heads, function (h) { h.setAttribute("aria-sort", "none"); });
        th.setAttribute("aria-sort", dir > 0 ? "ascending" : "descending");
        var key = function (r) { return r.cells[col].getAttribute("data-v"); };
        rows.sort(function (a, b) {
          var x = key(a), y = key(b);
          if (x === "" || y === "") return (x === "") - (y === "");
          if (col > 0) { x = +x; y = +y; }
          return x < y ? -dir : x > y ? dir : 0;
        });
        rows.forEach(function (r) { body.appendChild(r); });
      });
    });
    var filter = function () {
      var t = q.value.trim().toLowerCase(), n = 0;
      rows.forEach(function (r) {
        var hit = !t || r.getAttribute("data-name").indexOf(t) >= 0 || r.getAttribute("data-id").indexOf(t) >= 0;
        r.hidden = !hit;
        if (hit) n++;
      });
      shown.textContent = t ? n + " of " + rows.length + " shown" : "";
    };
    q.addEventListener("input", filter);
    filter();  // the browser may restore the box's text on back
  }

  function el(tag, attrs, parent) {
    var n = document.createElementNS(SVG, tag);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(n);
    return n;
  }
  function h(tag, cls, text, parent) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    if (parent) parent.appendChild(n);
    return n;
  }
  function niceStep(max, n) {
    var raw = max / n, p = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / p;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * p;
  }
  function nearest(arr, t) { // index of the point closest to t (arr sorted by minute)
    var lo = 0, hi = arr.length - 1;
    while (hi - lo > 1) { var mid = (lo + hi) >> 1; if (arr[mid][0] < t) lo = mid; else hi = mid; }
    return Math.abs(arr[lo][0] - t) <= Math.abs(arr[hi][0] - t) ? lo : hi;
  }
  function atOrBefore(arr, t) {
    var best = null;
    for (var i = 0; i < arr.length && arr[i][0] <= t; i++) best = arr[i];
    return best;
  }
  function rate(v) { return v == null ? "–" : v < 10 ? v.toFixed(1) : compact(Math.round(v)); }

  function stat(parent, label, value) {
    var t = h("div", "tile", null, parent);
    h("span", "label", label, t);
    h("span", "value", value, t);
  }

  function legendKey(legend, label, color, style) {
    var s = h("span", null, null, legend);
    var key = h("span", "key", null, s);
    key.style.cssText = "border-color:" + color + ";" + (style || "");
    s.appendChild(document.createTextNode(label));
  }

  // The price chart: stacked panels on one time axis, with one crosshair and tooltip.
  //   d: {name, vendor, a: [[minute, price, qty]], b: [[minute, price]],
  //       sold: [[day start, next day start, sold per day]] (optional; draws a bars panel),
  //       lines: [{key, label, pts: [[minute, price]]}] (optional extra price-panel lines,
  //         styled by .line.extra.<key>), markers: [{t, title}] (optional event markers,
  //         vertical lines on every panel with the title on hover)}
  //   opts: {range: minutes shown back from the newest point (null: all), title: price title}
  // Returns false (and draws a note) when the range holds under two Alliance points.
  function drawChart(inner, d, opts) {
    var range = opts.range, all = d.a, lines = d.lines || [], markers = d.markers || [];
    var t1 = all[all.length - 1][0], t0 = range ? Math.max(all[0][0], t1 - range) : all[0][0];
    var inWin = function (p) { return p[0] >= t0 && p[0] <= t1; };
    var a = all.filter(inWin), b = (d.b || []).filter(inWin);
    if (a.length < 2) {
      h("p", "empty", "Under two Alliance snapshots in this range.", inner);
      return false;
    }
    var W = Math.max(320, Math.min(inner.clientWidth || 320, 1100)), narrow = W < 560;
    var M = { l: narrow ? 52 : 64, r: narrow ? 56 : 84, t: 10, b: 24 }, PH = narrow ? 170 : 200, QH = 80, SH = 80;
    var x = function (t) { return M.l + (t - t0) / Math.max(t1 - t0, 1) * (W - M.l - M.r); };

    // One y-scale from the Alliance price, the vendor price and the extra lines (those only up to
    // twice the Alliance high, so one spike can't flatten it); Blackwater is clipped above it.
    var pmax = 0;
    a.forEach(function (p) { pmax = Math.max(pmax, p[1]); });
    var extraMax = 0, extraCap = 2 * pmax;
    lines.forEach(function (ln) { ln.pts.filter(inWin).forEach(function (p) { extraMax = Math.max(extraMax, Math.min(p[1], extraCap)); }); });
    pmax = Math.max(pmax, extraMax);
    if (d.vendor) pmax = Math.max(pmax, d.vendor);
    var step = niceStep(pmax * 1.1, 4), ymax = Math.ceil(pmax * 1.1 / step) * step;
    var bwClipped = b.some(function (p) { return p[1] > ymax; });
    var y = function (v) { return M.t + PH - v / ymax * PH; };

    var legend = h("div", "legend", null, inner);
    legendKey(legend, "Alliance list price", "var(--alliance)");
    lines.forEach(function (ln) { legendKey(legend, ln.label, "var(--" + ln.key + ", var(--ink-2))"); });
    if (b.length) legendKey(legend, "Blackwater" + (bwClipped ? " (above scale in places)" : ""), "var(--blackwater)", "opacity:.5");
    if (d.vendor) legendKey(legend, "Vendor price", "var(--vendor)", "border-top-style:dashed");

    function panel(title, height, attrs) {
      var c = h("div", "chart", null, inner);
      h("div", "title", title, c);
      attrs.viewBox = "0 0 " + W + " " + (M.t + height + M.b);
      return { box: c, svg: el("svg", attrs, c), height: height };
    }
    function gridY(p, top, stepV, fmt, yf) {
      var g = el("g", { "class": "grid" }, p.svg), ax = el("g", { "class": "axis" }, p.svg);
      for (var v = 0; v <= top + 1e-9; v += stepV) {
        el("line", { x1: M.l, x2: W - M.r, y1: yf(v), y2: yf(v) }, g);
        el("text", { x: M.l - 8, y: yf(v) + 4, "text-anchor": "end" }, ax).textContent = fmt(v);
      }
      return ax;
    }
    function drawMarkers(p) {
      var g = el("g", { "class": "markers" }, p.svg);
      markers.forEach(function (m) {
        if (m.t < t0 || m.t > t1) return;
        var mx = x(m.t);
        el("line", { "class": "marker", x1: mx, x2: mx, y1: M.t, y2: M.t + p.height }, g);
        var hit = el("line", { "class": "marker-hit", x1: mx, x2: mx, y1: M.t, y2: M.t + p.height }, g);
        el("title", {}, hit).textContent = m.title + " · " + fmtWhen(dateOf(m.t));
      });
    }

    // Panel 1: price.
    var pp = panel(opts.title || "List price per unit", PH, { tabindex: "0", role: "img",
      "aria-label": "Price history of " + d.name + ". Use left and right arrows to read values." });
    var svg = pp.svg;
    var clipId = "clip" + Math.random().toString(36).slice(2);
    el("rect", { x: M.l, y: M.t, width: W - M.l - M.r, height: PH }, el("clipPath", { id: clipId }, el("defs", {}, svg)));
    var axis = gridY(pp, ymax, step, money, y);
    el("line", { "class": "base", x1: M.l, x2: W - M.r, y1: y(0), y2: y(0) }, axis);
    // Day ticks, or hour ticks while the range is under two days.
    var days = (t1 - t0) / 1440, hours = days < 2, stepH = days * 24 <= 8 ? 1 : days < 1 ? 3 : 6;
    if (narrow && hours) stepH *= 2;
    var everyMs = hours ? stepH * 3600000 : (days > 60 ? 14 : days > 21 ? 7 : days > (narrow ? 5 : 8) ? 2 : 1) * 86400000;
    var first = new Date(dateOf(t0));
    if (hours) { first.setMinutes(0, 0, 0); first.setHours(Math.ceil((first.getHours() + 1) / stepH) * stepH); }
    else { first.setHours(0, 0, 0, 0); first.setDate(first.getDate() + 1); }
    for (var dd = first; dd.getTime() / 60000 <= t1; dd = new Date(dd.getTime() + everyMs)) {
      el("text", { x: x(dd.getTime() / 60000), y: M.t + PH + 16, "text-anchor": "middle" }, axis).textContent = hours
        ? dd.toLocaleTimeString(undefined, { hour: "numeric" })
        : dd.toLocaleDateString(undefined, { month: "short", day: "numeric" });
    }
    function path(pts, i) {
      return pts.filter(inWin).map(function (p, n) {
        return (n ? "L" : "M") + x(p[0]).toFixed(1) + "," + y(p[i]).toFixed(1);
      }).join("");
    }
    var plot = el("g", { "clip-path": "url(#" + clipId + ")" }, svg);
    if (d.vendor) el("line", { "class": "line vendor", x1: M.l, x2: W - M.r, y1: y(d.vendor), y2: y(d.vendor) }, plot);
    if (b.length) el("path", { "class": "line blackwater", d: path(b, 1) }, plot);
    lines.forEach(function (ln) { el("path", { "class": "line extra " + ln.key, d: path(ln.pts, 1) }, plot); });
    el("path", { "class": "line alliance", d: path(a, 1) }, plot);
    drawMarkers(pp);
    var last = a[a.length - 1];
    el("circle", { "class": "dot alliance", cx: x(last[0]), cy: y(last[1]), r: 4 }, svg);
    el("text", { "class": "endlabel", x: W - M.r + 8, y: y(last[1]) + 4 }, svg).textContent = money(last[1]);
    if (d.vendor) el("text", { "class": "endlabel", x: W - M.r + 8, y: y(d.vendor) + 4 + (Math.abs(y(d.vendor) - y(last[1])) < 14 ? 14 : 0) }, svg).textContent = "vendor";

    // Panel 2: units listed, its own scale (never a second axis).
    var qp = panel("Units listed on Alliance", QH, { "aria-hidden": "true" });
    var qmax = 0;
    a.forEach(function (p) { qmax = Math.max(qmax, p[2] || 0); });
    var qstep = niceStep(Math.max(qmax, 1) * 1.05, 2), qtop = Math.ceil(Math.max(qmax, 1) * 1.05 / qstep) * qstep;
    var qy = function (v) { return M.t + QH - v / qtop * QH; };
    gridY(qp, qtop, qstep, compact, qy);
    var qline = a.map(function (p, n) { return (n ? "L" : "M") + x(p[0]).toFixed(1) + "," + qy(p[2] || 0).toFixed(1); }).join("");
    el("path", { "class": "area", d: qline + "L" + x(t1).toFixed(1) + "," + qy(0) + "L" + x(t0).toFixed(1) + "," + qy(0) + "Z" }, qp.svg);
    el("path", { "class": "qty-line", d: qline }, qp.svg);
    drawMarkers(qp);
    var panels = [pp, qp];

    // Panel 3: sold per day, one bar per (Pacific) day, clipped to the range.
    var sold = (d.sold || []).filter(function (s) { return s[1] > t0 && s[0] <= t1; });
    if (d.sold) {
      var sp = panel("Sold per day on Alliance (Pacific days; includes possible Sweeps)", SH, { "aria-hidden": "true" });
      var smax = 1;
      sold.forEach(function (s) { smax = Math.max(smax, s[2]); });
      var sstep = niceStep(smax * 1.05, 2), stop = Math.ceil(smax * 1.05 / sstep) * sstep;
      var sy = function (v) { return M.t + SH - v / stop * SH; };
      gridY(sp, stop, sstep, compact, sy);
      var bars = el("g", { "class": "bars" }, sp.svg);
      sold.forEach(function (s) {
        var bx0 = x(Math.max(s[0], t0)) + 1, bx1 = x(Math.min(s[1], t1)) - 1, top = sy(s[2]), base = sy(0);
        if (bx1 - bx0 < 1 || base - top < 0.5) return;
        var r = Math.min(4, (bx1 - bx0) / 2, base - top);  // rounded data end, square at the baseline
        el("path", { "class": "bar", d: "M" + bx0 + "," + base + "V" + (top + r) + "Q" + bx0 + "," + top + " " + (bx0 + r) + "," + top +
          "H" + (bx1 - r) + "Q" + bx1 + "," + top + " " + bx1 + "," + (top + r) + "V" + base + "Z" }, bars);
      });
      drawMarkers(sp);
      panels.push(sp);
    }

    // Crosshair and one tooltip for every series, shared by all panels.
    var tip = h("div", "tip", null, pp.box);
    var crosses = panels.map(function (p) { return el("line", { "class": "cross", y1: M.t, y2: M.t + p.height, visibility: "hidden" }, p.svg); });
    var hover = el("circle", { "class": "dot alliance", r: 4, visibility: "hidden" }, svg);
    var idx = a.length - 1;
    function row(color, value, label) {
      var r = h("div", "row", null, tip);
      var k = h("span", "k", null, r); k.style.borderColor = color;
      h("b", null, value, r); h("span", null, label, r);
    }
    function show(i) {
      idx = i;
      var p = a[i], cx = x(p[0]);
      crosses.forEach(function (c) { c.setAttribute("x1", cx); c.setAttribute("x2", cx); c.setAttribute("visibility", "visible"); });
      hover.setAttribute("cx", cx); hover.setAttribute("cy", y(p[1])); hover.setAttribute("visibility", "visible");
      tip.textContent = "";
      h("div", "when", fmtWhen(dateOf(p[0])), tip);
      row("var(--alliance)", money(p[1]), "Alliance");
      lines.forEach(function (ln) {
        var v = atOrBefore(ln.pts, p[0]);
        if (v && p[0] - v[0] <= 180) row("var(--" + ln.key + ", var(--ink-2))", money(v[1]), ln.label);
      });
      var bw = atOrBefore(b, p[0]);
      if (bw && p[0] - bw[0] <= 180) row("var(--blackwater)", money(bw[1]), "Blackwater");
      if (d.vendor) row("var(--vendor)", money(d.vendor), "vendor");
      row("transparent", compact(p[2] || 0), "units listed");
      sold.forEach(function (s) { if (s[0] <= p[0] && p[0] < s[1]) row("transparent", rate(s[2]), "sold per day that day"); });
      tip.style.display = "block";
      var scale = svg.getBoundingClientRect().width / W;
      var left = cx * scale + 12;
      if (left + tip.offsetWidth > pp.box.clientWidth) left = cx * scale - tip.offsetWidth - 12;
      tip.style.left = Math.max(0, left) + "px";
      tip.style.top = "28px";
    }
    function hide() {
      crosses.concat([hover]).forEach(function (c) { c.setAttribute("visibility", "hidden"); });
      tip.style.display = "none";
    }
    panels.forEach(function (p) {
      p.svg.addEventListener("pointermove", function (e) {
        var r = p.svg.getBoundingClientRect();
        show(nearest(a, t0 + ((e.clientX - r.left) / r.width * W - M.l) / (W - M.l - M.r) * (t1 - t0)));
      });
      p.svg.addEventListener("pointerleave", hide);
    });
    svg.addEventListener("focus", function () { show(idx); });
    svg.addEventListener("blur", hide);
    svg.addEventListener("keydown", function (e) {
      if (e.key === "ArrowLeft") { show(Math.max(0, idx - 1)); e.preventDefault(); }
      if (e.key === "ArrowRight") { show(Math.min(a.length - 1, idx + 1)); e.preventDefault(); }
    });

    // Table view of the points in range (the last 7 days at most).
    var det = h("details", "data", null, inner);
    h("summary", null, "Data table" + (range && range <= 7 * 1440 ? "" : " (last 7 days)"), det);
    var wrap = h("div", "scroll", null, det), tbl = h("table", null, null, wrap);
    var hr = h("tr", null, null, h("thead", null, null, tbl));
    ["Time", "Alliance", "Blackwater", "Units listed"].forEach(function (c, i) { h("th", i ? "num" : null, c, hr); });
    var tb = h("tbody", null, null, tbl);
    a.filter(function (p) { return p[0] >= t1 - 7 * 1440; }).reverse().forEach(function (p) {
      var tr = h("tr", null, null, tb), bw = atOrBefore(b, p[0]);
      h("td", null, fmtWhen(dateOf(p[0])), tr);
      h("td", "num", money(p[1]), tr);
      h("td", "num", bw && p[0] - bw[0] <= 180 ? money(bw[1]) : "–", tr);
      h("td", "num", (p[2] || 0).toLocaleString(), tr);
    });
    return true;
  }

  // Commodity page (market/<id>/): the chart with 24h / 7d / All toggles. Every page opens on 7d
  // (spec): the choice isn't remembered.
  var commodityEl = document.getElementById("commodity");
  var chartHost = document.getElementById("chart");
  if (commodityEl && chartHost) {
    var cd = JSON.parse(commodityEl.textContent);
    // Event markers shared by every page (market/markers.js), plus any of the page's own.
    cd.markers = (cd.markers || []).concat(window.MARKET_MARKERS || []);
    if (cd.a.length < 2) {
      h("p", "empty", cd.a.length ? "Only one Alliance snapshot so far." : "No Alliance snapshots for this item.", chartHost);
    } else {
      var RANGES = [["24h", 1440], ["7d", 7 * 1440], ["All", null]], current = 7 * 1440;
      var bar = h("div", "range", null, chartHost);
      bar.setAttribute("role", "group");
      bar.setAttribute("aria-label", "Time range");
      var area = h("div", "detail-inner", null, chartHost);
      var buttons = RANGES.map(function (r) {
        var btn = h("button", null, r[0], bar);
        btn.type = "button";
        btn.addEventListener("click", function () {
          current = r[1];
          draw();
        });
        return btn;
      });
      var draw = function () {
        buttons.forEach(function (btn, i) { btn.setAttribute("aria-pressed", String(RANGES[i][1] === current)); });
        area.textContent = "";
        drawChart(area, cd, { range: current, title: "List price per unit, hourly" });
      };
      draw();
      var lastW = chartHost.clientWidth, timer = null;
      window.addEventListener("resize", function () {
        clearTimeout(timer);
        timer = setTimeout(function () { if (chartHost.clientWidth !== lastW) { lastW = chartHost.clientWidth; draw(); } }, 150);
      });
    }
  }

  // Character pages: a row's chart opens under it on click.
  var dataEl = document.getElementById("details");
  if (!dataEl) return;
  var details = JSON.parse(dataEl.textContent);

  function render(container, d) {
    var inner = h("div", "detail-inner", null, container);
    var stats = h("div", "stats", null, inner);
    stat(stats, "7-day low", money(d.low));
    stat(stats, "7-day median", money(d.median));
    stat(stats, "7-day high", money(d.high));
    stat(stats, "Sold per day (est.)", rate(d.spd));
    stat(stats, "Vendor price", d.vendor ? money(d.vendor) : "–");
    if (d.a.length < 2) {
      h("p", "empty", d.a.length ? "Only one Alliance snapshot so far." : "No Alliance auction data for this item.", inner);
      return;
    }
    drawChart(inner, d, { range: null, title: "List price per unit, hourly since the archive began" });
  }

  document.querySelectorAll("tr.item").forEach(function (tr) {
    var btn = tr.querySelector(".expand");
    btn.addEventListener("click", function () {
      var open = btn.getAttribute("aria-expanded") === "true";
      var next = tr.nextElementSibling;
      if (open) {
        btn.setAttribute("aria-expanded", "false");
        tr.classList.remove("open");
        if (next && next.classList.contains("detail")) next.hidden = true;
        return;
      }
      btn.setAttribute("aria-expanded", "true");
      tr.classList.add("open");
      if (next && next.classList.contains("detail")) { next.hidden = false; return; }
      var dtr = document.createElement("tr");
      dtr.className = "detail";
      var td = h("td", null, null, dtr);
      td.colSpan = tr.children.length;
      tr.parentNode.insertBefore(dtr, tr.nextSibling);
      render(td, details[tr.dataset.key]);
      history.replaceState(null, "", "#" + tr.dataset.key);
    });
  });
  // A link to #r3 opens that row's chart.
  var linked = location.hash && document.querySelector('tr.item[data-key="' + location.hash.slice(1) + '"] .expand');
  if (linked) linked.click();
})();
