#!/usr/bin/env python3
"""Inventory dashboard job: pull the player's bags from the PC, price them, write the site.

Spec: .scratch/inventory-dashboard/spec.md (Pieces 2 and 3). Runs every minute on vidbox.

  0. Ask the PC for the SavedVariables file's modification time (`mtime`, one short SSH call).
     Go on only if it changed since the last pull, or a price snapshot arrived since the last
     build (or, PC on, since the last push). Otherwise print "no change" and stop. State:
     <data>/inventory/check.json.
  1. Pull ForeverScribe.lua (SavedVariables) from wowpc over SSH into <data>/inventory/.
     Its trade records are merged into <data>/inventory/fills.json (pnl.keep_fills), which keeps
     every fill seen: the add-on keeps only its newest (trade-plan ticket 11).
     PC off or asleep: keep the last copy and carry on (not a failure).
  2. Price every character's bags with pricing.price_bags.
  3. Write the static site to <data>/inventory/site/ (index.html, <Character>/index.html,
     trades/index.html: the trades as Positions, pnl.py, from the saved fills, the trade log
     the trade-plan skill copies to <data>/trades.md, and <data>/plans/).
     When a price snapshot arrived since the Market was last built, also write the Market
     section (market/index.html: every Commodity; market/<item id>/index.html: one Commodity
     page each; both from market.py), and the trade plan (plan.py: <data>/plans/), all from
     one archive load. A save alone doesn't rebuild them.
  4. Size the newest plan to the trading character's gold and Positions (sizing.py; kept in
     <data>/inventory/trade-plan.json). If the pull reached the PC, push Prices.lua (the same
     Suggestions, plus open Positions out of the bags for /fs pnl, and the sized plan) into ForeverScribe's
     add-on folder for the tooltip. The PC side is addon/wowpc-gate.sh.

Usage: dashboard.py            check, then pull, price, write, push; exit 1 only if a call failed
                               for a reason other than the PC being unreachable (bad key, file
                               missing, Prices.lua refused)
       dashboard.py --no-pull  price and write from the last copy

Env: WOWF_DATA_DIR (archive root), WOWF_SSH (ssh binary), WOWF_WOWPC (ssh destination),
WOWF_WOWPC_KNOWN_HOSTS (pinned host key file), CREDENTIALS_DIRECTORY/wowpc (private key).
Without them it uses `ssh wowpc` and the caller's ssh config. Stdlib only.
"""
import datetime as dt
import functools
import hashlib
import html
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.append(str(HERE.parent / "addon"))  # read_sv.py: beside this file on vidbox, in addon/ here
from read_sv import parse  # noqa: E402

import events  # noqa: E402
import market  # noqa: E402
import plan  # noqa: E402
import pnl  # noqa: E402
import pricing  # noqa: E402
import sizing  # noqa: E402

# The PC side is addon/wowpc-gate.sh, the forced command on vidbox's key: it only answers
# `mtime` (the SavedVariables file's modification time), `pull` (cat that file) and
# `push-prices` (stdin -> ForeverScribe/Prices.lua).

# ssh's messages when the PC (or WSL on it) is off, asleep or still booting: skip quietly.
UNREACHABLE = re.compile(r"timed out|No route to host|Connection refused|Network is unreachable"
                         r"|Could not resolve|Connection closed|Connection reset|kex_exchange_identification")

# What a run prints, as the daily review (review.py) reads it back from the journal: change these
# and the review's parsing changes with them.
SAID_NO_CHANGE = "no change"
SAID_PC_OFF = "no change (PC off)"   # a quiet run whose mtime call found the PC off
SAID_PULL = "pull: "                 # + pull()'s "pulled" / "offline"
SAID_PULL_FAILED = "pull FAILED"
SAID_PLAN = "plan: "                 # + plan_line()
SAID_PUSH = "push Prices.lua: "      # + push()'s "pushed" / "offline"
SAID_PUSH_FAILED = "push Prices.lua FAILED"
SAID_HALT = " (no "                  # in a plan line: a halt (sizing's halts all start "no ")


def plan_line(sized):
    """What a full run prints of its sizing (after SAID_PLAN): buys, snipe slots, and the halt."""
    return (f"{len(sized['buys'])} buys, {sized['snipe_slots']} snipe slots"
            + (f" ({sized['halt']})" if sized["halt"] else ""))


class PullError(Exception):
    """The PC answered but the pull failed (rejected key, changed host key, file missing)."""


class PushError(Exception):
    """The PC answered but refused or failed to write Prices.lua."""


def _offline(returncode, err):
    return returncode == 255 and UNREACHABLE.search(err) is not None


def pull(dest, ssh):
    """Copy the SavedVariables file from the PC to dest. ssh: argv up to the destination host.
    Returns "pulled" or "offline" (the last copy is kept); raises PullError otherwise."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    try:
        with open(part, "wb") as out:
            p = subprocess.run([*ssh, "pull"], stdout=out, stderr=subprocess.PIPE, timeout=120)
    except subprocess.TimeoutExpired:
        part.unlink(missing_ok=True)
        return "offline"
    err = p.stderr.decode(errors="replace").strip()
    if p.returncode == 0:
        os.replace(part, dest)
        return "pulled"
    part.unlink(missing_ok=True)
    if _offline(p.returncode, err):
        return "offline"
    raise PullError(f"ssh exited {p.returncode}: {err[-500:]}")


NAME = re.compile(r"\|h\[(.*?)\]\|h")
QUALITY = re.compile(r"^\|c[fF]{2}([0-9a-fA-F]{6})")


def _rows(slots):
    """Collapse slots into one bag entry per (item, bound, quest), in first-seen order."""
    rows = {}
    for s in slots or []:
        key = (s["itemId"], bool(s.get("bound")), bool(s.get("quest")))
        if key not in rows:
            link = s.get("link") or ""
            name, color = NAME.search(link), QUALITY.search(link)
            rows[key] = {"item_id": s["itemId"], "count": 0, "vendor_price": s.get("sellCopper") or 0,
                         "bound": key[1], "quest": key[2],
                         "name": name.group(1) if name else f"item {s['itemId']}",
                         "color": "#" + color.group(1).lower() if color else None}
        rows[key]["count"] += s.get("count") or 1
    return list(rows.values())


def _sort_key(r):
    return (r["total_net"] is None, -(r["total_net"] or 0), -(r["vendor_price"] * r["count"]), r["name"])


def _utc(secs):
    return dt.datetime.fromtimestamp(secs, dt.timezone.utc) if secs else None


def inventory(sv_text, archive, hold=None, today=None, cache_dir=None, log=None, now=None, uses=None):
    """Price every character's bags, and the player's trades as Positions (pnl.py). Returns
    {"prices_as_of", "saved_at", "characters": [{"name", "inventory_as_of", "saved_at",
    "total_net", "rows": [priced item + name, color, bound, quest]}], "trades": {"positions",
    "summary", "prices_as_of"}, "position_rows": [priced open Position items not in any bag]},
    characters by name, rows by total net value (unpriced last). A character's saved_at is its
    last save (logout or /reload); None in saves from before the add-on recorded it.
    log: the trade log's rows (default: pnl.load_log(archive), <archive>/trades.md); uses: its Use
    rows, buys that aren't trades (default: pnl.load_use_rows(archive)); now: epoch, for the week's
    figures. Also "gold": the trading character's gold on hand (pnl.TRADER; copper, None unknown),
    and "not_trades": the buy fills the Use rows mark."""
    db = parse(sv_text).get("ForeverScribeDB") or {}
    chars = [(c.get("name") or key, c, _rows(c.get("slots")))
             for key, c in sorted((db.get("bags") or {}).items())]
    entries = [r for _, _, rows in chars for r in rows]
    fills = pnl.with_ledger(db.get("trades") or [], archive)  # the save holds only its newest fills
    uses = pnl.load_use_rows(archive) if uses is None else uses
    log = pnl.load_log(archive) if log is None else log
    now = int(time.time() if now is None else now)
    skip = pnl.not_trades(fills, uses)
    ps = pnl.positions(fills, log, pnl.plan_reader(archive), skip, trader=pnl.TRADER)
    in_bags = {r["item_id"] for r in entries}
    held = [{"item_id": p["item"], "count": p["held"], "vendor_price": 0, "bound": False, "quest": False,
             "name": p["name"], "color": None}
            for p in ps if p["closed"] is None and p["item"] and p["item"] not in in_bags]
    priced = pricing.price_bags(entries + held, archive, hold=hold, today=today, cache_dir=cache_dir)
    it = iter(priced["items"])
    out = []
    for name, char, rows in chars:
        rows = [{**r, **next(it)} for r in rows]
        rows.sort(key=_sort_key)
        out.append({"name": name, "inventory_as_of": _utc(char.get("at")), "saved_at": _utc(char.get("savedAt")),
                    "total_net": sum(r["total_net"] or 0 for r in rows), "rows": rows})
    position_rows = [{**r, **next(it)} for r in held]
    values = {r["item_id"]: pnl.unit_value(r["list_price"])
              for r in [*(r for c in out for r in c["rows"] if not (r["bound"] or r["quest"])), *position_rows]
              if r["list_price"] is not None}
    summary = pnl.summary(ps, now, values) if ps else None
    return {"prices_as_of": priced["prices_as_of"], "saved_at": _utc(db.get("savedAt")), "characters": out,
            "trades": {"positions": ps, "summary": summary, "prices_as_of": priced["prices_as_of"],
                       "unfilled": pnl.unfilled(fills, log, now, trader=pnl.TRADER)},
            "position_rows": position_rows, "not_trades": skip, "gold": trader_gold(db)}


def trader_gold(db):
    """The trading character's gold on hand from a save: its bags' copper (kept current by
    ForeverScribe), else the logged-in character's if that's the trader; None when unknown."""
    bags = (db.get("bags") or {}).get(pnl.TRADER) or {}
    if bags.get("copper") is not None:
        return bags["copper"]
    c = db.get("character") or {}
    return c.get("copper") if c.get("name") == pnl.TRADER else None


def trade_plan(inv, data, now):
    """The newest plan (plans/latest.json) sized to the trading character's gold and open
    Positions (sizing.size): what Prices.lua carries to the game as its buys, held and snipe slots."""
    p = latest_plan(data)
    earlier = pnl.plan_reader(data)(pricing.from_iso(p["as_of"]).timestamp() - sizing.FRESH) if p else None
    going = {r["item_id"]: r["list_price"] for r in [*(r for c in inv["characters"] for r in c["rows"]),
                                                     *(inv.get("position_rows") or [])]
             if r.get("list_price") is not None and not (r["bound"] or r["quest"])}
    return sizing.size(p, inv["trades"]["positions"], inv.get("gold"), now, earlier, going)


# ---- The site -------------------------------------------------------------------------------
# Static files: index.html, <Character>/index.html, and dashboard.css/.js (copied from beside
# this file). Pages render fully without JS; dashboard.js adds local times and the item charts.
ASSETS = ("dashboard.css", "dashboard.js")
SPARK_W, SPARK_H = 96, 24


def _ts(t):
    return pricing.iso(t) if isinstance(t, dt.datetime) else t


def _time(t):
    """A <time> that dashboard.js rewrites to local time; UTC text without JS."""
    if not t:
        return "never"
    iso = _ts(t)
    return f'<time datetime="{iso}">{iso[:16].replace("T", " ")} UTC</time>'


def _pct(x):
    if x is None:
        return '<span class="muted">–</span>'
    arrow = "▲" if x > 0 else "▼" if x < 0 else ""
    return f"{arrow}{abs(round(x * 100))}%" if arrow else "0%"


def _epoch_min(iso):
    return int(pricing.from_iso(iso).timestamp() // 60)


def _spark(points):
    """Inline SVG of the last 7 days of list price, one series, end dot."""
    pts = [(_epoch_min(p["t"]), p["price"]) for p in points]
    if pts:
        end = pts[-1][0]
        pts = [(t, p) for t, p in pts if t >= end - 7 * 1440]
    if len(pts) < 2:
        return ""
    t0, end = pts[0][0], pts[-1][0]
    lo, hi = min(p for _, p in pts), max(p for _, p in pts)
    pad = 3

    def xy(t, p):
        x = pad + (t - t0) / max(end - t0, 1) * (SPARK_W - 2 * pad)
        y = SPARK_H - pad - ((p - lo) / (hi - lo) if hi > lo else 0.5) * (SPARK_H - 2 * pad)
        return x, y
    line = " ".join("%.1f,%.1f" % xy(t, p) for t, p in pts)
    ex, ey = xy(*pts[-1])
    return (f'<svg class="spark" width="{SPARK_W}" height="{SPARK_H}" viewBox="0 0 {SPARK_W} {SPARK_H}" '
            f'role="img" aria-label="7-day list price, {pricing.money(lo)} to {pricing.money(hi)}">'
            f'<polyline points="{line}"/><circle cx="{ex:.1f}" cy="{ey:.1f}" r="3"/></svg>')


def _detail(r):
    """What dashboard.js needs to draw a row's chart: compact [minute, price, qty] arrays."""
    s = r["series"]
    return {"name": r["name"], "vendor": r["vendor_price"] or None,
            "low": r["low_7d"], "median": r["median_7d"], "high": r["high_7d"], "spd": r["sold_per_day"],
            "a": [[_epoch_min(p["t"]), p["price"], p["qty"]] for p in s["alliance"]],
            "b": [[_epoch_min(p["t"]), p["price"]] for p in s["blackwater"]]}


def _json_script(id_, obj):
    data = json.dumps(obj, separators=(",", ":")).replace("<", "\\u003c")
    return f'<script type="application/json" id="{id_}">{data}</script>'


# The viewer's light/dark choice (dashboard.js's toggle; none = follow the system), applied
# before the stylesheet so a dark page never flashes light.
THEME_EARLY = ('<script>try{var t=localStorage.getItem("theme");'
               'if(t==="light"||t==="dark")document.documentElement.dataset.theme=t}catch(e){}</script>')


def page(title, body, depth):
    up = "../" * depth
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
{THEME_EARLY}
<link rel="stylesheet" href="{up}dashboard.css">
</head>
<body>
<button type="button" id="theme" class="theme" hidden></button>
<main>
{body}
</main>
<script src="{up}dashboard.js"></script>
</body>
</html>
"""


FOOT = ("Suggestions come from a fixed rule that has never been Backtested: a lean, not a Recommendation.")


INDEX_NAV = ('<nav><a href="market/">Market →</a> · <a href="trades/">Trades →</a> · '
             '<a href="reviews/">Reviews →</a></nav>')


def render_index(inv):
    e = html.escape
    if not inv or not inv["characters"]:
        body = (f'{INDEX_NAV}<h1>Inventory</h1><p class="empty">No inventory yet. It appears after the next '
                '<code>/reload</code> or logout in game, once the PC is on.</p>')
        return page("Inventory", body, 0)
    rows = "".join(
        f'<tr><th scope="row"><a href="{e(c["name"])}/">{e(c["name"])}</a></th>'
        f'<td>{_time(c["saved_at"] or c["inventory_as_of"])}</td><td class="num">{pricing.money(c["total_net"])}</td></tr>'
        for c in inv["characters"])
    body = f"""{INDEX_NAV}
<h1>Inventory</h1>
<p class="meta">Prices as of {_time(inv["prices_as_of"])} · Alliance Market</p>
<div class="scroll"><table class="chars">
<thead><tr><th scope="col">Character</th><th scope="col">Last save</th>
<th scope="col" class="num">Net value of bags</th></tr></thead>
<tbody>{rows}</tbody></table></div>
<p class="foot">{FOOT}</p>"""
    return page("Inventory", body, 0)


def _row(key, r):
    e = html.escape
    quality = f' style="--q:{r["color"]}"' if r.get("color") else ""
    if r["list_price"] is not None:
        price = pricing.money(r["list_price"])
    elif r["vendor_price"]:
        price = f'<span class="muted">vendor {pricing.money(r["vendor_price"])}</span>'
    else:
        price = ""
    bw = f'<span class="badge">{e(r["bw_badge"])}</span>' if r["bw_badge"] else ""
    link = (f' <a class="mlink" href="../market/{r["item_id"]}/" title="{e(r["name"])} on the Market">Market</a>'
            if r.get("commodity") else "")
    return (f'<tr class="item" data-key="{key}">'
            f'<th scope="row"><button type="button" class="expand" aria-expanded="false"{quality}>'
            f'<span class="q" aria-hidden="true"></span>{e(r["name"])}</button>{link}</th>'
            f'<td class="num">{r["count"]}</td>'
            f'<td><span class="sugg sugg-{r["suggestion"].lower()}">{r["suggestion"]}</span> '
            f'<span class="reason">{e(r["reason"])}</span></td>'
            f'<td class="num">{price}</td>'
            f'<td class="num">{"" if r["total_net"] is None else pricing.money(r["total_net"])}</td>'
            f'<td class="num">{_pct(r["change_24h"])}</td>'
            f'<td class="num">{_pct(r["change_7d"])}</td>'
            f'<td class="sparkcell">{_spark(r["series"]["alliance"])}</td>'
            f'<td>{bw}</td></tr>')


def render_character(c, prices_as_of):
    rows = c["rows"]
    table = ('<p class="empty">Bags are empty.</p>' if not rows else
             '<div class="scroll"><table class="items"><thead><tr>'
             '<th scope="col">Item</th><th scope="col" class="num">Qty</th><th scope="col">Suggestion</th>'
             '<th scope="col" class="num">List price</th><th scope="col" class="num">Net value</th>'
             '<th scope="col" class="num">24h</th><th scope="col" class="num">7d</th>'
             '<th scope="col">7 days</th><th scope="col">Blackwater</th></tr></thead><tbody>'
             + "".join(_row(f"r{n}", r) for n, r in enumerate(rows)) + "</tbody></table></div>")
    body = f"""<nav><a href="../">← All characters</a></nav>
<h1>{html.escape(c["name"])}</h1>
<p class="meta">Inventory as of {_time(c["inventory_as_of"])} · Prices as of {_time(prices_as_of)}</p>
<div class="tile"><span class="label">Net value of bags</span>
<span class="value">{pricing.money(c["total_net"])}</span></div>
{table}
<p class="foot">List price: Alliance, after skipping the cheapest 5% of listed units for Commodities.
Net value: after the 5% cut and a 24h deposit (rate unverified). Click an item for its price history.
{FOOT}</p>
{_json_script("details", {f"r{n}": _detail(r) for n, r in enumerate(rows)})}"""
    return page(f"{c['name']} · Inventory", body, 1)


# ---- The Trades page (pnl.py's Positions) -----------------------------------------------------
# trades/index.html: realised net (week, all time), open Positions at today's price, the record
# per strategy beside the plan's odds (the spec's 20-trade check), every Position, and a
# cumulative realised-net line (server-side SVG, no JS needed).
NET_W, NET_H = 560, 200
NET_M = {"l": 56, "r": 12, "t": 10, "b": 26}


def _signed(c):
    if c is None:
        return '<span class="muted">–</span>'
    return ("+" if c > 0 else pricing.MINUS if c < 0 else "") + pricing.money(abs(c))


def _share(x):
    return '<span class="muted">–</span>' if x is None else f"{x:.0%}"


def _ret(x):
    if x is None:
        return '<span class="muted">–</span>'
    return f"{x:+.0%}".replace("-", pricing.MINUS)


def _net_svg(cum, since, now):
    """Cumulative realised net (y) against close time (x, from the first Position's opening to
    now) as a step line, with the zero line."""
    t0 = min(since, cum[0][0])
    t1 = max(now, cum[-1][0], t0 + 86400)
    vals = [0] + [v for _, v in cum]
    lo, hi = min(vals), max(vals)
    step = _nice_step(hi - lo or 1)
    ymin, ymax = math.floor(lo / step) * step, math.ceil(hi / step) * step
    ymax = ymax if ymax > ymin else ymin + step
    l, r, t, b = NET_M["l"], NET_M["r"], NET_M["t"], NET_M["b"]
    pw, ph = NET_W - l - r, NET_H - t - b
    x = lambda s: l + (s - t0) / (t1 - t0) * pw  # noqa: E731
    y = lambda v: t + ph - (v - ymin) / (ymax - ymin) * ph  # noqa: E731
    out = []
    for i in range(int((ymax - ymin) // step) + 1):
        v = ymin + i * step
        out.append(f'<line x1="{l}" x2="{l + pw}" y1="{y(v):.1f}" y2="{y(v):.1f}" '
                   f'class="{"zero-line" if v == 0 else "grid-line"}"/>'
                   f'<text x="{l - 6}" y="{y(v) + 4:.1f}" text-anchor="end">{_signed(v) if v else 0}</text>')
    for s, anchor in ((t0, "start"), (t1, "end")):
        day = dt.datetime.fromtimestamp(s, pricing.PACIFIC).strftime("%b %d")
        out.append(f'<text x="{x(s):.1f}" y="{NET_H - 8}" text-anchor="{anchor}">{day}</text>')
    path = [f"M{x(t0):.1f},{y(0):.1f}"]
    for s, v in cum:
        path.append(f"H{x(s):.1f}V{y(v):.1f}")
    path.append(f"H{x(t1):.1f}")
    label = f"Cumulative realised net: {_signed(cum[-1][1])} over {len(cum)} closed Positions"
    return (f'<svg class="ladder" viewBox="0 0 {NET_W} {NET_H}" role="img" aria-label="{label}">'
            + "".join(out) + f'<path class="ladder-line" d="{"".join(path)}"/></svg>')


def _odds_text(o):
    if not o:
        return '<span class="muted">–</span>'
    return (f'{o["win"]:.0%} won, {o["lose"]:.0%} lost, median {_ret(o["median"])}'
            f' <span class="muted">({o["n"]} bought)</span>')


def _strategy_row(r):
    return (f'<tr><th scope="row">{r["strategy"]}</th><td class="num">{r["closed"]}</td>'
            f'<td class="num">{_share(r["win"])}</td><td class="num">{_share(r["lose"])}</td>'
            f'<td class="num">{_ret(r["median"])}</td><td>{_odds_text(r["odds"])}</td></tr>')


def _position_row(p, unrealised):
    e = html.escape
    name = e(p["name"] or f"item {p['item']}")
    if p["item"]:
        name = f'<a href="../market/{p["item"]}/">{name}</a>'
    held = f' <span class="muted">({p["held"]:,} held)</span>' if p["held"] else ""
    closed = _time(_utc(p["closed"])) if p["closed"] else '<span class="muted">open</span>'
    return (f'<tr><th scope="row">{name}</th><td>{e(p["strategy"])}</td>'
            f'<td>{_time(_utc(p["opened"]))}</td><td>{closed}</td>'
            f'<td class="num">{p["bought"]:,}{held}</td>'
            f'<td class="num">{_money(p["cost"])}</td>{_net_cells(p, unrealised)}<td>{e(p["ending"])}</td></tr>')


def _net_cells(p, unrealised):
    """Net and return; for an open Position, unrealised at today's price (or – unpriced)."""
    if p["closed"] is not None:
        return f'<td class="num">{_signed(p["net"])}</td><td class="num">{_ret(p["ret"])}</td>'
    if unrealised is None:
        return '<td class="num"><span class="muted">no price</span></td><td class="num">' + _ret(None) + '</td>'
    ret = unrealised / p["cost"] if p["cost"] else None
    return (f'<td class="num">{_signed(unrealised)} <span class="muted">unrealised</span></td>'
            f'<td class="num">{_ret(ret)}</td>')


TRADES_FOOT = ("Counts only what trades do: ForeverScribe's recorded buys, posts and sales (and the trade log's "
               "rows from before it recorded any). Net: gold in the mail after the 5% cut, minus cost, minus every "
               "deposit paid, including deposits lost on expiry. A Position closes when its last unit sells; "
               "sales are dated when a mailbox first showed them. Win: net of +5% or more. Open Positions are "
               "valued at today's Alliance list price after the cut: unrealised until sold.")


def render_trades(t):
    s = t and t["summary"]
    nav = '<nav><a href="../">← Inventory</a></nav>\n<h1>Trades</h1>'
    if not s:
        body = (f'{nav}<p class="empty">No trades yet. ForeverScribe records each buy, post and sale; they '
                'appear here after the next <code>/reload</code> or logout.</p>')
        return page("Trades", body, 1)
    o = s["open"]
    unpriced = f', {o["unpriced"]} without a price today' if o["unpriced"] else ""
    tiles = [_tile("Realised net this week", _signed(s["week"]),
                   f'since the weekly reset, {_time(_utc(s["week_start"]))}'),
             _tile("All time", _signed(s["all_time"]), "realised"),
             _tile("Open Positions", f'{o["n"]}',
                   f'worth {_money(o["value"])} today, unrealised net {_signed(o["net"])}{unpriced}')]
    dip = next(r for r in s["strategies"] if r["strategy"] == "dip")
    check = (f'Dip Positions closed: {dip["closed"]} of 20. At 20, compare the realised win rate and median '
             'with the odds and re-size only if they agree (spec, Sizing).')
    strategies = ('<div class="scroll"><table class="strategies"><thead><tr><th scope="col">Strategy</th>'
                  '<th scope="col" class="num">Closed</th><th scope="col" class="num">Win rate</th>'
                  '<th scope="col" class="num">Losing</th><th scope="col" class="num">Median return</th>'
                  '<th scope="col">Plan\'s odds when bought</th></tr></thead><tbody>'
                  + "".join(_strategy_row(r) for r in s["strategies"]) + "</tbody></table></div>")
    chart = (f'<div class="ladder-box">{_net_svg(s["cumulative"], s["since"], s["now"])}</div>' if s["cumulative"]
             else '<p class="empty">No Position has closed yet.</p>')
    rows = "".join(_position_row(p, u) for p, u in reversed(list(zip(t["positions"], s["unrealised"]))))
    table = ('<div class="scroll"><table class="positions"><thead><tr><th scope="col">Item</th>'
             '<th scope="col">Strategy</th><th scope="col">Opened</th><th scope="col">Closed</th>'
             '<th scope="col" class="num">Units</th><th scope="col" class="num">Cost</th>'
             '<th scope="col" class="num">Net</th><th scope="col" class="num">Return</th>'
             f'<th scope="col">Ended</th></tr></thead><tbody>{rows}</tbody></table></div>')
    body = f"""{nav}
<p class="meta">Prices as of {_time(t["prices_as_of"])} · Alliance Market</p>
<section><div class="stats">{"".join(tiles)}</div></section>
<section><h2>By strategy</h2>{strategies}
<p class="note">Win rate: net of +5% or more; losing: net under 0; both over closed Positions. The plan's odds:
the dip rule's record on the archive as the plan reported it when each was bought, averaged. {check}</p></section>
<section><h2>Realised net over time</h2>{chart}</section>
<section><h2>Every Position</h2>{table}</section>{_unfilled(t.get("unfilled"))}
<p class="foot">{TRADES_FOOT}</p>"""
    return page("Trades", body, 1)


def _unfilled(rows):
    """The trade log's buy rows dropped for no fill after 24h (pnl.unfilled), or nothing."""
    if not rows:
        return ""
    items = "".join(f"<li>{html.escape(r['commodity'])}: {r['qty']} logged {r['date']:%b %d}</li>" for r in rows)
    return ('<section><h2>Logged, never bought</h2><p class="note">Buy rows in the trade log with no fill after '
            f"24h: they weren't bought, so they are no Position.</p><ul>{items}</ul></section>")


# ---- The Market section (market.py's data) ----------------------------------------------------
SPARK_POINTS = 42  # the index's sparklines keep at most this many points (page size)


def _thin(points):
    """The last 7 days of points, thinned to at most SPARK_POINTS (the newest always kept)."""
    if not points:
        return points
    start = pricing.iso(pricing.from_iso(points[-1]["t"]) - dt.timedelta(days=7))
    week = [p for p in points if p["t"] >= start]  # one ISO format: string order is time order
    step = -(-len(week) // SPARK_POINTS)
    return week[::-1][::step][::-1]


def _sortable(v, text):
    """A cell dashboard.js sorts on data-v (empty: no value, always last)."""
    return f'<td class="num" data-v="{"" if v is None else v}">{text}</td>'


DIP_BADGE = ' <span class="badge dip" title="Dipped now: in the trade plan">dip</span>'


def _market_row(r, dipped=frozenset()):
    e = html.escape
    lp, t, ch7 = r["list_price"], r["turnover"], r["change_7d"]
    badge = DIP_BADGE if r["item_id"] in dipped else ""
    return (f'<tr data-name="{e(r["name"].lower())}" data-id="{r["item_id"]}">'
            f'<th scope="row" data-v="{e(r["name"].lower())}"><a href="{r["item_id"]}/">{e(r["name"])}</a>{badge}</th>'
            + _sortable(lp, pricing.money(lp) if lp is not None else '<span class="muted">sold out</span>')
            + _sortable(r["change_24h"], _pct(r["change_24h"]))
            + _sortable(ch7, _pct(ch7))
            + _sortable(None if t is None else round(t), f"{pricing.money(t)}/day" if t is not None else _pct(None))
            + f'<td class="sparkcell" data-v="{"" if ch7 is None else ch7}">{_spark(_thin(r["series"]))}</td></tr>')


MARKET_COLS = (("Item", ""), ("List price", "num"), ("24h", "num"), ("7d", "num"), ("Turnover", "num"),
               ("7 days", ""))


PLAN_NOTE = "From the trade plan's fixed dip rule (spec: .scratch/trade-plan/spec.md)"


def _plan_when(p):
    return f"trade plan as of {plan.as_of(p):%a %b %d %H:%M} PT"


def _dipped_strip(p):
    """The Market index's Dipped now strip: the plan's top dips by Turnover, each as buy at or
    under the cap, list at the median, sell by; and the odds. Nothing without a plan."""
    if p is None:
        return ""
    head = '<section class="dipped" aria-labelledby="dipped"><h2 id="dipped">Dipped now</h2>'
    if not p["dips"]:
        return f'{head}<p class="note">Nothing dipped ({_plan_when(p)}).</p></section>'
    e = html.escape
    rows = "".join(f'<li><a href="{d["item"]}/">{e(d["name"])}</a>: {e(act)} <span class="muted">({e(now_)})</span></li>'
                   for d in p["dips"][:plan.DIPS_SHOWN] for act, now_ in [plan.dip_row(d, p)])
    more = len(p["dips"]) - plan.DIPS_SHOWN
    more = f'<p class="note">{more} more dipped (badged below): /trade-plan for all {len(p["dips"])}.</p>' if more > 0 else ""
    return (f'{head}<ol>{rows}</ol>{more}<p class="note">Odds so far: {plan.odds_line(p["odds"])} '
            f'{PLAN_NOTE}, {_plan_when(p)}: a rule, not a Recommendation.</p></section>')


def render_market(idx, p=None):
    """The Market index; p, the trade plan (plan.json), adds the Dipped now strip and badges."""
    items = idx["items"]
    dipped = frozenset(d["item"] for d in p["dips"]) if p else frozenset()
    head = "".join(f'<th scope="col" class="{c}" aria-sort="{"descending" if n == "Turnover" else "none"}">'
                   f'<button type="button" class="sort">{n}</button></th>' for n, c in MARKET_COLS)
    table = ('<p class="empty">No Commodity snapshots yet.</p>' if not items else
             f'<div class="scroll"><table class="market" id="market"><thead><tr>{head}</tr></thead><tbody>'
             + "".join(_market_row(r, dipped) for r in items) + "</tbody></table></div>")
    body = f"""<nav><a href="../">← Inventory</a></nav>
<h1>Market</h1>
<p class="meta">Prices as of {_time(idx["prices_as_of"])} · Alliance Market · {len(items)} Commodities</p>
{_dipped_strip(p)}
<p class="search"><label for="q">Search</label>
<input type="search" id="q" placeholder="Name or item ID" autocomplete="off" spellcheck="false">
<span class="muted" id="shown" aria-live="polite"></span></p>
{table}
<p class="foot">List price: Alliance, after skipping the cheapest 5% of listed units. Turnover: sold per day
over the last 7 days × list price. Sold per day: units leaving the cheap end of the book between hourly snapshots.
{EXPIRY_NOTE} It {SWEEPS_NOTE}. 24h, 7d: change in list price; the 7 days
column sorts by 7d change. Statistics only, not a Recommendation.</p>"""
    return page("Market", body, 1)


# ---- A Commodity's page (market.commodity's data) ------------------------------------------
# market/<item id>/index.html: figures as server-side tiles (no JS needed), then the chart,
# drawn by dashboard.js from <script id="commodity">. The page is a list of sections
# (COMMODITY_SECTIONS); each takes market.commodity's dict and returns HTML, so a new section
# is one function added to the list.
SWEEPS_NOTE = "includes possible Sweeps"
EXPIRY_NOTE = ("A listing that vanished when it could have expired isn't counted as sold; sold per day is "
               "scaled up for the sales that rule misses. Sales posted and bought within the hour are never "
               "seen, so fast sellers probably sell 10–20% more than shown.")
TRUST_LOWER_BELOW = 5  # sold per day: below this, only the range's low end is trustworthy (edge ticket 37)


def _tile(label, value, sub=None):
    sub = f'<span class="sub">{sub}</span>' if sub else ""
    return f'<div class="tile"><span class="label">{label}</span><span class="value">{value}</span>{sub}</div>'


def _money(c):
    return '<span class="muted">–</span>' if c is None else pricing.money(c)


def _section(title, tiles, note="", extra=""):
    note = f'<p class="note">{note}</p>' if note else ""
    return f'<section><h2>{title}</h2><div class="stats">{"".join(tiles)}</div>{extra}{note}</section>'


def _vendor_text(v):
    if v is None:
        return '<span class="muted">no vendor price known</span>'
    return '<span class="muted">can\'t be sold to a vendor</span>' if v == 0 else pricing.money(v)


def _c_price(d):
    p = d["price"]
    changes = f'24h {_pct(p["change_24h"])} · 7d {_pct(p["change_7d"])}' if p["list_price"] is not None else ""
    t = p["tsm"] or {}
    note = "List price: after skipping the cheapest 5% of listed units. Net value: per unit, after the 5% cut"
    note += " and a 24h deposit." if p["deposit_known"] else "; the 24h deposit is left out (no vendor price known)."
    return _section("Price", [
        _tile("List price", _money(p["list_price"]) if p["list_price"] is not None else '<span class="muted">sold out</span>',
              changes),
        _tile("7-day low", _money(p["low_7d"])), _tile("7-day median", _money(p["median_7d"])),
        _tile("7-day high", _money(p["high_7d"])),
        _tile("Vendor price", _vendor_text(p["vendor_price"])),
        _tile("Net value", _money(p["net"])),
        _tile("TSM market value", _money(t.get("market_value")), "TSM, for reference"),
        _tile("TSM historical", _money(t.get("historical")), "TSM, for reference")], note)


def _c_chart(d):
    return ('<section><h2>Chart</h2><div id="chart" class="market-chart">'
            '<noscript><p class="empty">The chart needs JavaScript.</p></noscript></div></section>')


def _count(n):
    return '<span class="muted">–</span>' if n is None else f"{n:,}"


def _c_supply(d):
    s = d["supply"]
    return _section("Supply", [_tile("Units listed", _count(s["units"])), _tile("Listings", _count(s["listings"])),
                               _tile("Price levels", _count(s["levels"]))],
                    "In the latest snapshot. Price levels: distinct unit prices listed.")


def _c_depth(d):
    tiles = [_tile(f"{p['gold']}g", _money(round(p["price"])),
                   f"only {pricing.money(p['listed'])} listed" if p["listed"] is not None else None)
             for p in d["depth"]["prices"]]
    if not tiles:
        tiles = [_tile(f"{g}g", _money(None)) for g in market.DEPTH_GOLD]
    return _section("Depth price", tiles,
                    "Average unit price to buy that much gold's worth now, from the cheapest listing upward "
                    f"(no 5% skip). The {pricing.DEPTH_LINE_GOLD}g Depth price is also on the chart: when it "
                    "pulls away from the list price, the cheap end of the book is thinning out.")


LADDER_W, LADDER_H = 560, 220
LADDER_M = {"l": 56, "r": 12, "t": 10, "b": 26}


def _nice_step(span, n=4):
    raw = max(span, 1) / n
    mag = 10 ** math.floor(math.log10(raw))
    return next(m * mag for m in (1, 2, 5, 10) if m * mag >= raw)


def _ladder_svg(ladder):
    """Cumulative units (y) against unit price (x, 0 to the cap) as a step line."""
    pts, cap = ladder["points"], ladder["cap"]
    top = max(pts[-1][1], 1)
    ystep, xstep = _nice_step(top), _nice_step(cap)
    ymax = math.ceil(top / ystep) * ystep
    l, r, t, b = LADDER_M["l"], LADDER_M["r"], LADDER_M["t"], LADDER_M["b"]
    pw, ph = LADDER_W - l - r, LADDER_H - t - b
    x = lambda p: l + p / cap * pw  # noqa: E731
    y = lambda u: t + ph - u / ymax * ph  # noqa: E731
    out = []
    for i in range(0, int(ymax // ystep) + 1):
        v = i * ystep
        out.append(f'<line x1="{l}" x2="{l + pw}" y1="{y(v):.1f}" y2="{y(v):.1f}" class="grid-line"/>'
                   f'<text x="{l - 6}" y="{y(v) + 4:.1f}" text-anchor="end">{_count(v)}</text>')
    for i in range(0, int(cap // xstep) + 1):
        v = i * xstep
        anchor = "end" if x(v) > LADDER_W - 30 else "middle"  # keep the last label inside
        out.append(f'<text x="{x(v):.1f}" y="{LADDER_H - 8}" text-anchor="{anchor}">{pricing.money(v) if v else 0}</text>')
    path = [f"M{x(pts[0][0]):.1f},{y(0):.1f}"]
    for price, cum in pts:
        path.append(f"H{x(price):.1f}V{y(cum):.1f}")
    path.append(f"H{x(cap):.1f}")
    label = (f"Order book ladder: {pts[-1][1]:,} units listed up to {pricing.money(cap)}, "
             f"from {pricing.money(pts[0][0])}")
    return (f'<svg class="ladder" viewBox="0 0 {LADDER_W} {LADDER_H}" role="img" aria-label="{label}">'
            + "".join(out) + f'<path class="ladder-line" d="{"".join(path)}"/></svg>')


def _c_ladder(d):
    ladder = d["ladder"]
    if not ladder or not ladder["points"]:
        return ('<section><h2>Order book ladder</h2>'
                '<p class="empty">Not listed in the latest snapshot.</p></section>')
    note = (f"Units you could buy at or below each price, in the latest snapshot. Walls show as steep steps. "
            f"The price axis stops at {market.LADDER_CAP}× the list price, so one silly ask can't flatten it")
    if ladder["above"]:
        note += (f": {ladder['above']:,} units listed above {pricing.money(ladder['cap'])} "
                 f"({market.LADDER_CAP}× the list price) are off the chart")
    note += "."
    return (f'<section><h2>Order book ladder</h2><div class="ladder-box">{_ladder_svg(ladder)}</div>'
            f'<p class="note">{note}</p></section>')


def _rate(x):
    if x is None:
        return '<span class="muted">–</span>'
    return f"{x:.1f}" if x < 10 else f"{round(x):,}"


def _c_demand(d):
    m = d["demand"]
    supply = _rate(m["days_of_supply"])
    if m["sold_per_day"] == 0 and d["supply"]["units"]:
        supply = '<span class="muted">no sales in 7 days</span>'
    sold_range = '<span class="muted">–</span>' if m["lower"] is None else f'{_rate(m["lower"])}–{_rate(m["upper"])}'
    return _section("Demand", [_tile("Sold per day", _rate(m["sold_per_day"]), "last 7 days"),
                               _tile("Sold per day range", sold_range, "low end – high end"),
                               _tile("Days of supply", supply, "units listed ÷ sold per day")],
                    f"Sold per day counts units leaving the cheap end of the book between hourly snapshots. "
                    f"{EXPIRY_NOTE} The range runs from counting none of those listings as sold to counting "
                    f"all of them: it is what the snapshots can see, not bounds on true sales. Below about "
                    f"{TRUST_LOWER_BELOW} sold per day, trust only the low end, and even that is rough to a "
                    f"factor of two. "
                    f"It {SWEEPS_NOTE}. Daily bars on the chart use Pacific days.")


def _c_blackwater(d):
    b = d["blackwater"]
    gap = _money(b["gap"])
    if b["gap"] is not None and b["gap"] > 0:
        gap = "+" + gap
    return _section("Blackwater", [
        _tile("Blackwater list price", _money(b["list_price"]) if b["list_price"] is not None
              else '<span class="muted">not listed</span>'),
        _tile("Blackwater net", _money(b["net"]), "after its 15% cut"),
        _tile("Net gap", gap, None if b["gap_pct"] is None else f"{_pct(b['gap_pct'])} vs Alliance net")],
        "For comparison only. Net gap: Blackwater's net minus Alliance's, per unit, with the same deposit.")


WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _profile(title, heads, values, needs):
    """One profile as a one-row table (heads over % vs the item's median), or 'needs N more days'."""
    if needs:
        return f'<h3>{title}</h3><p class="muted">needs {needs} more days</p>'
    if values is None:
        return f'<h3>{title}</h3><p class="muted">no prices</p>'
    return (f'<h3>{title}</h3><div class="scroll"><table class="profile"><thead><tr>'
            + "".join(f"<th>{h}</th>" for h in heads) + "</tr></thead><tbody><tr>"
            + "".join(f'<td class="num">{_pct(v)}</td>' for v in values) + "</tr></tbody></table></div>")


def _c_movement(d):
    m = d["movement"]
    needs = m["days_needed"]
    vol = (f'<span class="muted">needs {needs} more days</span>' if needs
           else _money(None) if m["volatility"] is None else f'{m["volatility"] * 100:.1f}%')
    extra = (_profile("Hour of day (Pacific)", [str(h) for h in range(24)], m["by_hour"], needs)
             + _profile("Day of week (Pacific)", WEEKDAYS, m["by_weekday"], needs))
    return _section("Movement", [_tile("Volatility", vol, "spread of hourly % changes, last 7 days")],
                    "Volatility: the standard deviation of the list price's % change between snapshots one hour "
                    "apart. Profiles: the median list price in each Pacific hour or weekday over the last 28 days, "
                    "vs the median over all of them. Shown once the archive holds 14 days; with less they "
                    "would mislead.", extra)


COMMODITY_SECTIONS = [_c_price, _c_depth, _c_chart, _c_supply, _c_ladder, _c_demand, _c_blackwater, _c_movement]


def _day_min(day):
    return int(dt.datetime.combine(day, dt.time(), pricing.PACIFIC).timestamp() // 60)


@functools.lru_cache(maxsize=8192)  # every page shares the same few hundred snapshot times
def _minute(t):
    return int(t.timestamp() // 60)


def _chart_data(d):
    """What dashboard.js's chart draws: compact [minute, ...] arrays. sold: [[day start, next
    day start, sold per day]] (Pacific days); lines: extra price-panel lines; markers: events.
    vendor: the vendor price as is; 0 (can't be vendored) and None (unknown) both draw no vendor
    line, and the Price section's Vendor price tile says which it is."""
    s, c = d["series"], d["chart"]
    minute = _minute
    return {"name": d["name"], "vendor": d["price"]["vendor_price"],
            "a": [[minute(t), p, q] for t, p, q in s["alliance"]],
            "b": [[minute(t), p] for t, p, _ in s["blackwater"]],
            "sold": [[_day_min(day), _day_min(day + dt.timedelta(days=1)), round(v, 2)]
                     for day, v in d["demand"]["daily"]],
            "lines": [{"key": ln["key"], "label": ln["label"], "pts": [[minute(t), p] for t, p in ln["points"]]}
                      for ln in c["lines"]],
            "markers": [{"t": minute(m["t"]), "title": m["title"]} for m in c["markers"]]}


def _c_dipped(d, p):
    """The Dipped now tile, first on a page the trade plan has dipped: the cap, the median and
    the odds, as the plan gives them. Nothing for an item that isn't dipped."""
    dip = next((x for x in (p or {}).get("dips", []) if x["item"] == d["item_id"]), None)
    if dip is None:
        return ""
    short = plan.odds_short(p["odds"])
    odds = _tile("Odds so far", *short) if short else _tile("Odds so far", _money(None), plan.odds_line(p["odds"]))
    return _section("Dipped now", [
        _tile("Pay at most", pricing.money(dip["cap"]),
              f"now {pricing.money(dip['now'])}, {plan.under(dip)} vs its 72h median"),
        _tile("List at", pricing.money(dip["median"]), f"its 72h median; sell out by {plan.sell_by(p)}"),
        odds],
        f"{PLAN_NOTE}, {_plan_when(p)}. A dip wins at a net gain of 5% or more after the cut, sold at the "
        "day-3 median. A rule, not a Recommendation.", "")


def render_commodity(d, p=None):
    """A Commodity's page; p, the trade plan (plan.json), adds the Dipped now tile when it's dipped."""
    e = html.escape
    body = (f'<nav><a href="../">← Market</a></nav>\n<h1>{e(d["name"])}</h1>\n'
            f'<p class="meta">Prices as of {_time(d["prices_as_of"])} · Alliance Market · item {d["item_id"]}</p>\n'
            + "\n".join(x for x in [_c_dipped(d, p), *(f(d) for f in COMMODITY_SECTIONS)] if x)
            + '\n<p class="foot">All figures are Alliance unless marked. Statistics only, not a Recommendation.</p>\n'
            + _json_script("commodity", _chart_data(d))
            + '\n<script src="../markers.js"></script>')  # the shared event markers (write_markers)
    return page(f"{d['name']} · Market", body, 2)


def write_market(site, data, cache_dir=None):
    """Write <site>/market/index.html and market/<item id>/index.html for every Commodity, and
    the trade plan (plan.write: <data>/plans/), from one load of the archive. Returns the number
    of Commodities."""
    loaded = market.load(data, cache_dir)
    p = plan.build(loaded.alliance, loaded.blackwater, loaded.name, loaded.vendor)
    if p:
        plan.write(data, p)
    idx = market.index(data, loaded=loaded)
    root = Path(site) / "market"
    write_markers(root, data, loaded)
    for r in idx["items"]:
        _write(root / str(r["item_id"]) / "index.html", render_commodity(market.commodity(loaded, r["item_id"]), p))
    _write(root / "index.html", render_market(idx, p))
    return len(idx["items"])


def write_markers(root, data, loaded):
    """<root>/markers.js: the chart's event markers (events.markers) over the whole Alliance
    archive, one file every Commodity page loads, as window.MARKET_MARKERS = [{t: minute, title}].
    dashboard.js draws those inside the shown range, with the page's own chart.markers."""
    found = events.markers(data, loaded.start, loaded.alliance.newest) if loaded.alliance.newest else []
    out = [{"t": _minute(m["t"]), "title": m["title"]} for m in found]
    _write(root / "markers.js", "window.MARKET_MARKERS=" + json.dumps(out, separators=(",", ":")) + ";\n")


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_site(site, inv):
    site = Path(site)
    for a in ASSETS:
        _write(site / a, (HERE / a).read_text(encoding="utf-8"))
    for c in (inv or {}).get("characters", []):
        _write(site / c["name"] / "index.html", render_character(c, inv["prices_as_of"]))
    _write(site / "trades" / "index.html", render_trades((inv or {}).get("trades")))
    _write(site / "index.html", render_index(inv))


# ---- Prices.lua: the same Suggestions, for ForeverScribe's tooltip ---------------------------
# Loaded by the game from Interface/AddOns/ForeverScribe/ at login or /reload (shape: notes in
# the ticket and ForeverScribe's Tooltip.lua). Never SavedVariables: the game overwrites those.

def _lua_str(s):
    out = []
    for ch in s:
        if ch in '"\\':
            out.append("\\" + ch)
        elif ord(ch) < 32:
            out.append(f"\\{ord(ch):03d}")
        else:
            out.append(ch)  # non-ASCII goes in as raw UTF-8, which WoW's Lua keeps as bytes
    return '"' + "".join(out) + '"'


def _lua_val(v):
    if v is None:
        return "nil"
    return _lua_str(v) if isinstance(v, str) else str(int(v))


def _epoch(iso):
    return int(pricing.from_iso(iso).timestamp())


def push(text, ssh):
    """Send Prices.lua to the PC. Returns "pushed" or "offline"; raises PushError otherwise."""
    try:
        p = subprocess.run([*ssh, "push-prices"], input=text.encode("utf-8"), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=120)
    except subprocess.TimeoutExpired:
        return "offline"
    err = p.stderr.decode(errors="replace").strip()
    if p.returncode == 0:
        return "pushed"
    if _offline(p.returncode, err):
        return "offline"
    raise PushError(f"ssh exited {p.returncode}: {err[-500:]}")


def latest_plan(data):
    """The newest trade plan (plan.write's plans/latest.json), or None."""
    try:
        return json.loads((Path(data) / "plans" / "latest.json").read_text())
    except (OSError, ValueError):
        return None


def prices_lua(inv, generated_at, plan_=None, sized=None):
    """Prices.lua text: ForeverScribePrices = {generatedAt, pricesAsOf (unix secs or nil),
    items = {[itemId] = {suggestion, reason, listPrice (copper or nil), bw ("BW +N%" or nil)}},
    watchAsOf (unix secs or nil), watch = {[itemId] = {name, cap, median, units}},
    planAsOf (unix secs or nil), snipeSlots, planHalt (text or nil), buys = {[itemId] = {name, cap,
    units, why}}, held = {[itemId] = {name, list, floor, sellBy}}, notTrades = {{item, at}, ...}}:
    watch is the plan's standing dip caps (plan_, a plan.json; trade-plan ticket 07), for the
    in-game snipe list; planAsOf to held are the plan sized to the player's gold (sized:
    sizing.size, trade-plan ticket 08); notTrades are the buy fills the trade log's Use rows mark
    (inv["not_trades"]), which /fs pnl leaves out.
    One entry per item ID across all characters and open Positions out of the bags (so /fs pnl
    can value them); a tradable copy wins over a soulbound or quest one, since that's the copy
    with a price."""
    best = {}
    for rows in [*(c["rows"] for c in inv["characters"]), inv.get("position_rows") or []]:
        for r in rows:
            tradable = not (r["bound"] or r["quest"])
            if r["item_id"] not in best or (tradable and not best[r["item_id"]][0]):
                best[r["item_id"]] = (tradable, r)
    asof = inv.get("prices_as_of")
    lines = ["-- Written by vidbox's wow-forever-inventory job. Do not edit; it is replaced every run.",
             "ForeverScribePrices = {",
             f"  generatedAt = {int(generated_at)},",
             f"  pricesAsOf = {_epoch(asof) if asof else 'nil'},",
             "  items = {"]
    for i, (_, r) in sorted(best.items()):
        lines.append(f"    [{int(i)}] = {{ suggestion = {_lua_str(r['suggestion'])}, reason = {_lua_str(r['reason'])}, "
                     f"listPrice = {_lua_val(r['list_price'])}, bw = {_lua_val(r['bw_badge'])} }},")
    lines.append("  },")
    watch = (plan_ or {}).get("watch") or []
    lines += [f"  watchAsOf = {_epoch(plan_['as_of']) if watch else 'nil'},", "  watch = {"]
    for w in watch:
        lines.append(f"    [{int(w['item'])}] = {{ name = {_lua_str(w['name'])}, cap = {int(w['cap'])}, "
                     f"median = {int(w['median'])}, units = {int(w['units'])} }},")
    sized = sized or {}
    lines += ["  },",
              f"  planAsOf = {_epoch(sized['as_of']) if sized.get('as_of') else 'nil'},",
              f"  snipeSlots = {int(sized.get('snipe_slots') or 0)},",
              f"  planHalt = {_lua_val(sized.get('halt'))},",
              "  buys = {"]
    for b in sized.get("buys") or []:
        lines.append(f"    [{int(b['item'])}] = {{ name = {_lua_str(b['name'])}, cap = {int(b['cap'])}, "
                     f"units = {int(b['units'])}, why = {_lua_str(b['why'])} }},")
    lines += ["  },", "  held = {"]
    for h in sized.get("held") or []:
        lines.append(f"    [{int(h['item'])}] = {{ name = {_lua_str(h['name'])}, list = {int(h['list'])}, "
                     f"floor = {int(h['floor'])}, sellBy = {int(h['sell_by'])} }},")
    lines += ["  },", "  notTrades = {"]
    for n in inv.get("not_trades") or []:
        lines.append(f"    {{ item = {int(n['item'])}, at = {int(n['at'])} }},")
    lines += ["  },", "}", ""]
    return "\n".join(lines)


# ---- One timer run --------------------------------------------------------------------------

def saved_mtime(ssh):
    """Modification time (unix secs) of the SavedVariables file on the PC: one short SSH call.
    Returns it, or "offline"; raises PullError if the PC answered with anything else."""
    try:
        p = subprocess.run([*ssh, "mtime"], capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        return "offline"
    err = p.stderr.decode(errors="replace").strip()
    out = p.stdout.decode(errors="replace").strip()
    if p.returncode == 0 and out.isdigit():
        return int(out)
    if _offline(p.returncode, err):
        return "offline"
    raise PullError(f"mtime: ssh exited {p.returncode}: {(err or out)[-500:]}")


def newest_snapshot(data):
    """File name of the newest price snapshot in the archive (any feed, either Market), or None."""
    names = [f.name for f in (Path(data) / "blizzard").glob("*/house-*/*/*/*/*.json.gz")]
    return max(names, default=None)


def newest_market_snapshots(data):
    """The newest Commodity snapshot's file name per Market (Alliance, Blackwater), joined as
    one string for check.json: what the Market pages are built from. None without any."""
    newest = [max((f.name for f in (Path(data) / "blizzard" / "commodities" / f"house-{h}").glob("*/*/*/*.json.gz")),
                  default="") for h in (pricing.ALLIANCE, pricing.BLACKWATER)]
    return " ".join(newest) if any(newest) else None


def trade_log_mtime(data):
    """The trade log's modification time (ns) in the data dir, where the trade-plan skill copies
    it (pnl.log_path), or None without one: a new copy rebuilds the site's Trades page."""
    try:
        return pnl.log_path(data).stat().st_mtime_ns
    except OSError:
        return None


# What the site is built by: a deploy that changes any of these rebuilds the site and the Market
# on the next run instead of waiting for the next snapshot.
CODE_FILES = ("dashboard.py", "dashboard.css", "dashboard.js", "market.py", "pricing.py", "events.py", "plan.py", "pnl.py", "sizing.py")


def code_version():
    h = hashlib.sha256()
    for name in CODE_FILES:
        h.update((Path(__file__).parent / name).read_bytes())
    return h.hexdigest()[:16]


def _load_state(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


RETRY_FAILED = 3600  # seconds before a failed run with unchanged inputs is tried again in full


def run(data, ssh, hold=None, today=None, now=None):
    """One timer run (every minute). Asks the PC for the save's modification time, and does the
    full run (pull, price, write the site, push Prices.lua) only if the save changed since the
    last pull, a price snapshot arrived since the last build or push, or the trade log in the data
    dir (<data>/trades.md, copied by the trade-plan skill) changed. Returns the exit code:
    0, or 1 if a call to the PC failed with the PC on.

    A failed run is recorded with its inputs (save time, newest snapshot). While they stay the
    same, later runs skip the full run for RETRY_FAILED seconds and exit 1 straight away, so the
    unit stays failed (and alerting) without repricing every minute. now: unix secs, for tests."""
    now = time.time() if now is None else now
    data = Path(data)
    inv_dir = data / "inventory"
    lua = inv_dir / "ForeverScribe.lua"
    state_file = inv_dir / "check.json"
    market_page = inv_dir / "site" / "market" / "index.html"
    state = _load_state(state_file)
    snapshot = newest_snapshot(data)
    log_mtime = trade_log_mtime(data)
    code = code_version()
    failed, pulled, mtime = None, None, None
    if ssh:
        try:
            mtime = saved_mtime(ssh)
        except PullError as e:
            failed = e
            print(f"check FAILED: {e}", file=sys.stderr)
    online = isinstance(mtime, int)
    inputs = {"sv_mtime": mtime if online else None, "snapshot": snapshot, "log_mtime": log_mtime}
    last_fail = state.get("failed")
    if (ssh and mtime != "offline" and last_fail and last_fail["inputs"] == inputs
            and now - last_fail["at"] < RETRY_FAILED):
        print(f"still failing, nothing changed since the attempt at {pricing.iso(_utc(last_fail['at']))}: "
              f"{last_fail['error']}", file=sys.stderr)
        return 1
    new_save = online and mtime != state.get("sv_mtime")
    if (ssh and not failed and not new_save and snapshot == state.get("built") and log_mtime == state.get("log_mtime")
            and not (online and snapshot != state.get("pushed")) and (inv_dir / "site" / "index.html").exists()
            and market_page.exists() and code == state.get("code")):
        print(SAID_PC_OFF if mtime == "offline" else SAID_NO_CHANGE)
        return 0
    if online:
        try:
            pulled = pull(lua, ssh)
            print(SAID_PULL + pulled)
        except PullError as e:
            failed = e
            print(f"{SAID_PULL_FAILED}, keeping the last copy: {e}", file=sys.stderr)
    elif ssh and not failed:
        print(SAID_PULL + "offline")
    inv = None
    if lua.exists():
        text = lua.read_text(encoding="utf-8", errors="replace")
        pnl.keep_fills(data, (parse(text).get("ForeverScribeDB") or {}).get("trades") or [])
        inv = inventory(text, data, hold=hold, today=today,
                        cache_dir=data / "pricing-cache")
    write_site(inv_dir / "site", inv)
    state["built"] = snapshot
    state["log_mtime"] = log_mtime
    # The Market changes only with a new Alliance or Blackwater Commodity snapshot, so a save (or
    # an auctions-feed snapshot) alone stays fast. Its own state key: "built" is set on every full
    # run. --no-pull (no ssh) is the by-hand rebuild: always build.
    market_snapshots = newest_market_snapshots(data)
    if (not ssh or market_snapshots != state.get("market_built") or not market_page.exists()
            or code != state.get("code")):
        started = time.monotonic()
        n = write_market(inv_dir / "site", data, cache_dir=data / "pricing-cache")
        state["market_built"] = market_snapshots
        state["code"] = code
        print(f"market: {n} Commodities in {time.monotonic() - started:.1f}s")
    sized = None
    if inv:  # every full run: the newest plan, sized to the newest save (kept for the trade-plan skill)
        sized = trade_plan(inv, data, now)
        _write(inv_dir / "trade-plan.json", json.dumps(sized))
        print(SAID_PLAN + plan_line(sized))
    if pulled == "pulled":
        state["sv_mtime"] = mtime
        if inv:  # PC on: refresh the tooltip's prices and the plan too
            try:
                print(SAID_PUSH + push(prices_lua(inv, time.time(), latest_plan(data), sized), ssh))
                state["pushed"] = snapshot
            except PushError as e:
                failed = e
                print(f"{SAID_PUSH_FAILED}: {e}", file=sys.stderr)
    for c in (inv or {}).get("characters", []):
        print(f"{c['name']}: {len(c['rows'])} items, net {pricing.money(c['total_net'])}, "
              f"bags as of {_ts(c['inventory_as_of'])}")
    if failed:
        state["failed"] = {"at": now, "inputs": inputs, "error": str(failed)[-500:]}
    else:
        state.pop("failed", None)
    if ssh:
        _write(state_file, json.dumps(state))
    return 1 if failed else 0


def ssh_command():
    """ssh argv up to the host, from the unit's env; plain `ssh wowpc` when run by hand."""
    cmd = [os.environ.get("WOWF_SSH", "ssh"), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    known = os.environ.get("WOWF_WOWPC_KNOWN_HOSTS")
    if known:
        cmd += ["-F", "/dev/null", "-o", f"UserKnownHostsFile={known}", "-o", "GlobalKnownHostsFile=/dev/null",
                "-o", "StrictHostKeyChecking=yes"]
    creds = os.environ.get("CREDENTIALS_DIRECTORY")
    if creds:
        cmd += ["-i", f"{creds}/wowpc", "-o", "IdentitiesOnly=yes"]
    return cmd + [os.environ.get("WOWF_WOWPC", "wowpc")]


def main(argv):
    data = Path(os.environ.get("WOWF_DATA_DIR") or Path.home() / "wow-forever-data")
    return run(data, None if "--no-pull" in argv else ssh_command())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
