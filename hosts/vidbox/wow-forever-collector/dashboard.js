// Inventory dashboard: local times, and the full price chart when a row is clicked.
// Data: <script id="details"> on each character page, written by dashboard.py.
// Item rows: {name, vendor, low, median, high, spd, a: [[minute, price, qty]], b: [[minute, price]]}.
(function () {
  "use strict";
  var SVG = "http://www.w3.org/2000/svg";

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

  var dataEl = document.getElementById("details");
  if (!dataEl) return;
  var details = JSON.parse(dataEl.textContent);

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

  function stat(parent, label, value) {
    var t = h("div", "tile", null, parent);
    h("span", "label", label, t);
    h("span", "value", value, t);
  }

  function render(container, d) {
    var inner = h("div", "detail-inner", null, container);
    var stats = h("div", "stats", null, inner);
    stat(stats, "7-day low", money(d.low));
    stat(stats, "7-day median", money(d.median));
    stat(stats, "7-day high", money(d.high));
    stat(stats, "Sold per day (est.)", d.spd == null ? "–" : (d.spd < 10 ? d.spd.toFixed(1) : compact(Math.round(d.spd))));
    stat(stats, "Vendor price", d.vendor ? money(d.vendor) : "–");

    if (d.a.length < 2) {
      h("p", "empty", d.a.length ? "Only one Alliance snapshot so far." : "No Alliance auction data for this item.", inner);
      return;
    }

    var W = Math.max(320, Math.min(container.clientWidth - 24, 1100));
    var M = { l: 64, r: 84, t: 10, b: 24 }, PH = 200, QH = 80;
    var a = d.a, b = d.b;
    var t0 = a[0][0], t1 = a[a.length - 1][0];
    var x = function (t) { return M.l + (t - t0) / Math.max(t1 - t0, 1) * (W - M.l - M.r); };

    // One y-scale from the Alliance price and the vendor price; Blackwater is clipped above it.
    var pmax = 0;
    a.forEach(function (p) { pmax = Math.max(pmax, p[1]); });
    if (d.vendor) pmax = Math.max(pmax, d.vendor);
    var bwClipped = b.some(function (p) { return p[0] >= t0 && p[1] > pmax * 1.15; });
    var step = niceStep(pmax * 1.1, 4), ymax = Math.ceil(pmax * 1.1 / step) * step;
    var y = function (v) { return M.t + PH - v / ymax * PH; };

    var legend = h("div", "legend", null, inner);
    [["Alliance list price", "var(--alliance)", ""], ["Blackwater" + (bwClipped ? " (above scale in places)" : ""), "var(--blackwater)", "opacity:.5"],
     ["Vendor price", "var(--vendor)", "border-top-style:dashed"]].forEach(function (k) {
      if (k[0].indexOf("Blackwater") === 0 && !b.length) return;
      if (k[0] === "Vendor price" && !d.vendor) return;
      var s = h("span", null, null, legend);
      var key = h("span", "key", null, s);
      key.style.cssText = "border-color:" + k[1] + ";" + k[2];
      s.appendChild(document.createTextNode(k[0]));
    });

    // Price chart.
    var pc = h("div", "chart", null, inner);
    h("div", "title", "List price per unit, hourly since the archive began", pc);
    var svg = el("svg", { viewBox: "0 0 " + W + " " + (M.t + PH + M.b), tabindex: "0", role: "img",
      "aria-label": "Price history of " + d.name + ". Use left and right arrows to read values." }, pc);
    var clipId = "clip" + Math.random().toString(36).slice(2);
    el("rect", { x: M.l, y: M.t, width: W - M.l - M.r, height: PH }, el("clipPath", { id: clipId }, el("defs", {}, svg)));
    var grid = el("g", { "class": "grid" }, svg), axis = el("g", { "class": "axis" }, svg);
    for (var v = 0; v <= ymax + 1e-9; v += step) {
      el("line", { x1: M.l, x2: W - M.r, y1: y(v), y2: y(v) }, grid);
      el("text", { x: M.l - 8, y: y(v) + 4, "text-anchor": "end" }, axis).textContent = money(v);
    }
    el("line", { "class": "base", x1: M.l, x2: W - M.r, y1: y(0), y2: y(0) }, axis);
    // Day ticks, or 6-hour ticks while the archive is under two days old.
    var days = (t1 - t0) / 1440, hours = days < 2, stepH = days * 24 <= 8 ? 1 : days < 1 ? 3 : 6;
    var everyMs = hours ? stepH * 3600000 : (days > 60 ? 14 : days > 21 ? 7 : days > 8 ? 2 : 1) * 86400000;
    var first = new Date(dateOf(t0));
    if (hours) { first.setMinutes(0, 0, 0); first.setHours(Math.ceil((first.getHours() + 1) / stepH) * stepH); }
    else { first.setHours(0, 0, 0, 0); first.setDate(first.getDate() + 1); }
    for (var dd = first; dd.getTime() / 60000 <= t1; dd = new Date(dd.getTime() + everyMs)) {
      el("text", { x: x(dd.getTime() / 60000), y: M.t + PH + 16, "text-anchor": "middle" }, axis).textContent = hours
        ? dd.toLocaleTimeString(undefined, { hour: "numeric" })
        : dd.toLocaleDateString(undefined, { month: "short", day: "numeric" });
    }
    function path(pts, i) {
      return pts.filter(function (p) { return p[0] >= t0; }).map(function (p, n) {
        return (n ? "L" : "M") + x(p[0]).toFixed(1) + "," + y(p[i]).toFixed(1);
      }).join("");
    }
    var plot = el("g", { "clip-path": "url(#" + clipId + ")" }, svg);
    if (d.vendor) el("line", { "class": "line vendor", x1: M.l, x2: W - M.r, y1: y(d.vendor), y2: y(d.vendor) }, plot);
    if (b.length) el("path", { "class": "line blackwater", d: path(b, 1) }, plot);
    el("path", { "class": "line alliance", d: path(a, 1) }, plot);
    var last = a[a.length - 1];
    el("circle", { "class": "dot alliance", cx: x(last[0]), cy: y(last[1]), r: 4 }, svg);
    el("text", { "class": "endlabel", x: W - M.r + 8, y: y(last[1]) + 4 }, svg).textContent = money(last[1]);
    if (d.vendor) el("text", { "class": "endlabel", x: W - M.r + 8, y: y(d.vendor) + 4 + (Math.abs(y(d.vendor) - y(last[1])) < 14 ? 14 : 0) }, svg).textContent = "vendor";

    // Listed quantity, its own chart with its own scale underneath (never a second axis).
    var qc = h("div", "chart", null, inner);
    h("div", "title", "Units listed on Alliance", qc);
    var qsvg = el("svg", { viewBox: "0 0 " + W + " " + (M.t + QH + M.b), "aria-hidden": "true" }, qc);
    var qmax = 0;
    a.forEach(function (p) { qmax = Math.max(qmax, p[2] || 0); });
    var qstep = niceStep(Math.max(qmax, 1) * 1.05, 2), qtop = Math.ceil(Math.max(qmax, 1) * 1.05 / qstep) * qstep;
    var qy = function (v) { return M.t + QH - v / qtop * QH; };
    var qg = el("g", { "class": "grid" }, qsvg), qa = el("g", { "class": "axis" }, qsvg);
    for (var q = 0; q <= qtop + 1e-9; q += qstep) {
      el("line", { x1: M.l, x2: W - M.r, y1: qy(q), y2: qy(q) }, qg);
      el("text", { x: M.l - 8, y: qy(q) + 4, "text-anchor": "end" }, qa).textContent = compact(q);
    }
    var qline = a.map(function (p, n) { return (n ? "L" : "M") + x(p[0]).toFixed(1) + "," + qy(p[2] || 0).toFixed(1); }).join("");
    el("path", { "class": "area", d: qline + "L" + x(t1).toFixed(1) + "," + qy(0) + "L" + x(t0).toFixed(1) + "," + qy(0) + "Z" }, qsvg);
    el("path", { "class": "qty-line", d: qline }, qsvg);

    // Crosshair and one tooltip for every series, shared by both charts.
    var tip = h("div", "tip", null, pc);
    var cross = el("line", { "class": "cross", y1: M.t, y2: M.t + PH, visibility: "hidden" }, svg);
    var qcross = el("line", { "class": "cross", y1: M.t, y2: M.t + QH, visibility: "hidden" }, qsvg);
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
      [cross, qcross].forEach(function (c) { c.setAttribute("x1", cx); c.setAttribute("x2", cx); c.setAttribute("visibility", "visible"); });
      hover.setAttribute("cx", cx); hover.setAttribute("cy", y(p[1])); hover.setAttribute("visibility", "visible");
      tip.textContent = "";
      h("div", "when", fmtWhen(dateOf(p[0])), tip);
      row("var(--alliance)", money(p[1]), "Alliance");
      var bw = atOrBefore(b, p[0]);
      if (bw && p[0] - bw[0] <= 180) row("var(--blackwater)", money(bw[1]), "Blackwater");
      if (d.vendor) row("var(--vendor)", money(d.vendor), "vendor");
      row("transparent", compact(p[2] || 0), "units listed");
      tip.style.display = "block";
      var scale = svg.getBoundingClientRect().width / W;
      var left = cx * scale + 12;
      if (left + tip.offsetWidth > pc.clientWidth) left = cx * scale - tip.offsetWidth - 12;
      tip.style.left = Math.max(0, left) + "px";
      tip.style.top = "28px";
    }
    function hide() {
      [cross, qcross, hover].forEach(function (c) { c.setAttribute("visibility", "hidden"); });
      tip.style.display = "none";
    }
    function fromEvent(e, s) {
      var r = s.getBoundingClientRect();
      var t = t0 + ((e.clientX - r.left) / r.width * W - M.l) / (W - M.l - M.r) * (t1 - t0);
      show(nearest(a, t));
    }
    [svg, qsvg].forEach(function (s) {
      s.addEventListener("pointermove", function (e) { fromEvent(e, s); });
      s.addEventListener("pointerleave", hide);
    });
    svg.addEventListener("focus", function () { show(idx); });
    svg.addEventListener("blur", hide);
    svg.addEventListener("keydown", function (e) {
      if (e.key === "ArrowLeft") { show(Math.max(0, idx - 1)); e.preventDefault(); }
      if (e.key === "ArrowRight") { show(Math.min(a.length - 1, idx + 1)); e.preventDefault(); }
    });

    // Table view of the last 7 days.
    var det = h("details", "data", null, inner);
    h("summary", null, "Data table (last 7 days)", det);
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
