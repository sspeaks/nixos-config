#!/usr/bin/env python3
"""Profit and loss: the player's trades as Positions, per strategy, against the plan's odds.
Ticket .scratch/trade-plan/issues/05-profit-and-loss.md; spec .scratch/trade-plan/spec.md (Odds,
Sizing). Money in copper, times in epoch seconds.

Gold on hand can't say whether trading pays (questing, mining and repairs move it too), so this
counts only what trades do, from the fills ForeverScribe records (ForeverScribeDB.trades, shapes
in addon/ForeverScribe/Trades.lua) and, for fills from before it recorded any, the trade log
(.scratch/wow-forever-ah-edge/trades.md in the repo; <data>/trades.md on vidbox, copied there by
the trade-plan skill: docs/adr/0002-the-trade-log-is-copied-to-vidbox.md).

A Position (GLOSSARY) is every unit of one Commodity bought and not yet sold, at its blended
average cost: a buy adds to the open Position of its Commodity (or opens one), a sale takes units
out of it, and it closes when the last unit sells. Its net is the gold received after the cut,
minus its cost, minus every deposit paid while it was open (a deposit lost on expiry stays paid;
one returned with a sale is in that sale's mail money). Sales and posts of things no open
Position holds (mined ore, quest loot) aren't trades and are left out. Neither is a buy the trade log
marks as used (a `Use` row: bought to use, such as quest turn-ins): use_rows() reads those,
not_trades() finds the buy fills they mean, and positions() drops them. Pnl.lua can't read the log,
so vidbox carries the same {item, at} list into Prices.lua's notTrades (dashboard.prices_lua).
Only the trading character's fills (TRADER) are trades: other characters' buys are for use.

addon/ForeverScribe/Pnl.lua groups the same way in game (/fs pnl); both are tested on
addon/test/pnl-vectors.json. dashboard.py renders the Trades page from positions() and summary().

Usage: pnl.py --line <ForeverScribe.lua> [plans dir]
                              the trade-plan skill's line: realised net, the dip record (and the
                              plan's odds when they were bought, given a copy of vidbox's plans/)
       pnl.py --not-trades <ForeverScribe.lua>
                              the buy fills the trade log's Use rows mark as not trades, as JSON
                              [{"item", "at"}] (vidbox sends the same list in Prices.lua's notTrades)
"""
import datetime as dt
import gzip
import json
import re
import sys
import time
from pathlib import Path

import events
import plan
import pricing

G = pricing.GOLD
CUT_PCT = round(pricing.CUT[pricing.ALLIANCE] * 100)
WIN_NET = plan.WIN_NET  # a win: net return of at least this (spec, Odds)
HOLD = plan.HOLD * 3600  # seconds: a Position's sell-by is its first buy + this
# The character the trade plan trades on (Bloodfox, labelled "Bloodfox Bank"): only its fills (each
# record's char) are trades; other characters' buys are for use (trade-plan ticket 08). Pnl.lua too.
TRADER = "Bloodfox"
HERE = Path(__file__).resolve().parent
# The trade log: in the repo, where the trade-plan skill edits and commits it. The skill copies
# it into vidbox's data dir as <data>/trades.md, where the inventory job reads it (ADR 0002).
REPO_LOG = HERE.parent / ".scratch" / "wow-forever-ah-edge" / "trades.md"
LOG_NAME = "trades.md"
LISTED_LOOKBACK = 24 * 3600  # seconds: how far back a fill looks for the plan that listed its item


def unit_value(list_price):
    """Today's value of one unit held: its list price after the cut, to the nearest copper (half
    up, in integers, as Pnl.lua does it)."""
    return (list_price * (100 - CUT_PCT) + 50) // 100


# ---- The fills ledger --------------------------------------------------------------------------
# ForeverScribe keeps only its newest records (Trades.lua's CAP), so old fills drop out of the save.
# vidbox keeps every fill it has seen in <data>/inventory/fills.json, merging each pulled save in
# (dashboard.run), and every reader takes the save merged with it (trade-plan ticket 11).
LEDGER = Path("inventory") / "fills.json"


def _fill_key(t):
    """What identifies a fill across saves: fields set when it's recorded, never ones added later
    (confirmed, auctionId)."""
    return (t["at"], t["kind"], t.get("char"), t.get("name"), t.get("itemId"), t.get("quantity"),
            t.get("copper"), t.get("grossCopper"))


def merge_fills(ledger, fills):
    """The ledger with a save's fills merged in, oldest first. Two identical sales are two records,
    so a fill is kept as many times as the ledger or the save holds it, whichever is more; a fill in
    both takes the save's later fields (confirmed, auctionId)."""
    out, seen = [dict(t) for t in ledger], {}
    for i, t in enumerate(out):
        seen.setdefault(_fill_key(t), []).append(i)
    used = {}
    for t in fills:
        k = _fill_key(t)
        n = used.get(k, 0)
        used[k] = n + 1
        if n < len(seen.get(k, [])):
            out[seen[k][n]].update(t)
        else:
            out.append(dict(t))
    return sorted(out, key=lambda t: t["at"])


def ledger_path(data):
    return Path(data) / LEDGER


def load_ledger(path):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else []


def with_ledger(fills, data):
    """A save's fills merged with <data>'s ledger (read only)."""
    return merge_fills(load_ledger(ledger_path(data)), fills)


def keep_fills(data, fills):
    """Merge a save's fills into <data>'s ledger and write it if it changed. Returns the merged fills."""
    path = ledger_path(data)
    old = load_ledger(path)
    new = merge_fills(old, fills)
    if new != old:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text("[\n" + ",\n".join(json.dumps(t, sort_keys=True) for t in new) + "\n]\n")
        tmp.replace(path)
    return new


def log_path(data=None):
    """Where the trade log is: <data>/trades.md given vidbox's data dir, else the repo's."""
    return Path(data) / LOG_NAME if data is not None else REPO_LOG


def load_log(data=None):
    """The trade log's rows (log_rows) from log_path(data), or [] when it isn't there."""
    path = log_path(data)
    return log_rows(path.read_text(encoding="utf-8")) if path.exists() else []


def plan_reader(data):
    """plan_at(epoch, item=None) over <data>/plans/<stamp>.json.gz (plan.write): the newest plan at
    or before that time, or None. Given an item, the newest such plan within LISTED_LOOKBACK that
    listed it as dipped or watched it (plan.lists), or None: the plan the game showed when it was
    bought can be older than the newest (trade-plan ticket 08), and a fill no plan listed or watched
    has no dip strategy or target. Reads each plan once, when first asked for."""
    stamps = sorted((int(dt.datetime.strptime(f.name[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)
                         .timestamp()), f) for f in (Path(data) / "plans").glob("*.json.gz"))
    cache = {}

    def load(f):
        if f not in cache:
            cache[f] = json.loads(gzip.decompress(f.read_bytes()))
        return cache[f]

    def at(t, item=None):
        before = [(s, f) for s, f in stamps if s <= t]
        if not before:
            return None
        if item is None:
            return load(before[-1][1])
        for s, f in reversed(before):
            if s < t - LISTED_LOOKBACK:
                break
            if plan.lists(load(f), item):
                return load(f)
        return None
    return at


# ---- The trade log (.scratch/wow-forever-ah-edge/trades.md) --------------------------------------
MONEY = re.compile(r"([+\-−]?)\s*((?:\d+(?:\.\d+)?\s*[gsc]\s*)+)")
COIN = {"g": G, "s": 100, "c": 1}


def _copper(text):
    """'1g 5s', '0.85g', '8c', '+0.03g', '−30s' -> copper (int), or None without any money."""
    m = MONEY.search(text or "")
    if not m:
        return None
    c = sum(float(n) * COIN[u] for n, u in re.findall(r"(\d+(?:\.\d+)?)\s*([gsc])", m.group(2)))
    return round(-c if m.group(1) in "-−" and m.group(1) else c)


def _strategy(why):
    w = (why or "").lower()
    return "dip" if "dip" in w else "Dec 9" if "dec 9" in w else "other"


def _sell_by(exit_, year):
    m = re.search(r"sell by\s+([A-Z][a-z]{2})\s+(\d{1,2})", exit_ or "")
    if not m:
        return None
    try:
        return dt.datetime.strptime(f"{m.group(1)} {m.group(2)} {year}", "%b %d %Y").date()
    except ValueError:
        return None


def _cells(text, side):
    """(cells, date, qty) of each trade-log table row whose Buy/Sell column is side."""
    for line in (text or "").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 9 or cells[3].lower() != side:
            continue
        try:
            yield cells, dt.date.fromisoformat(cells[0]), int(cells[4])
        except ValueError:
            continue


def use_rows(text):
    """The trade log's Use rows: buys made to use (quest turn-ins), not to trade. {date (PT),
    commodity, qty}."""
    return [{"date": day, "commodity": cells[2], "qty": qty} for cells, day, qty in _cells(text, "use")]


def load_use_rows(data=None):
    """use_rows() of the trade log at log_path(data), or [] when it isn't there."""
    path = log_path(data)
    return use_rows(path.read_text(encoding="utf-8")) if path.exists() else []


def not_trades(fills, uses):
    """The buy fills the Use rows mean, as [{item, at}] in fill order: each row takes the earliest
    unused buy of its Commodity on its PT date with its quantity. A row with no such fill marks
    nothing."""
    out, used = [], set()
    for t in sorted(fills, key=lambda t: t["at"]):
        if t["kind"] != "buy" or not t.get("itemId"):
            continue
        for i, r in enumerate(uses):
            if (i not in used and r["commodity"].lower() == (t.get("name") or "").lower()
                    and r["date"] == _pt_date(t["at"]) and r["qty"] == t.get("quantity")):
                used.add(i)
                out.append({"item": t["itemId"], "at": t["at"]})
                break
    return out


def log_rows(text):
    """The trade log's Buy rows, in order: {date (PT), commodity, qty, unit, why, strategy, target
    (the Exit's "list at", copper), sell_by (date), result (net copper, once filled)}. Sell rows
    and rows that don't parse are skipped: the trade-plan skill writes only Buy rows."""
    rows = []
    for cells, day, qty in _cells(text, "buy"):
        exit_ = cells[7]
        listed = re.search(r"list at\s*([^/]+)", exit_)
        rows.append({"date": day, "commodity": cells[2], "qty": qty, "unit": _copper(cells[5]), "why": cells[6],
                     "strategy": _strategy(cells[6]), "target": _copper(listed.group(1)) if listed else None,
                     "sell_by": _sell_by(exit_, day.year), "result": _copper(cells[8])})
    return rows


def _noon(day):
    return int(dt.datetime.combine(day, dt.time(12), pricing.PACIFIC).timestamp())


def _pt_date(epoch):
    return dt.datetime.fromtimestamp(epoch, pricing.PACIFIC).date()


def _with_log(fills, log):
    """Fills plus the trade log: each recorded buy takes the earliest unused logged Buy row of
    its Commodity dated on or before it (its Why, its target). Rows dated before ForeverScribe's
    first record, never matched, are fills of their own (a Result closes them); later unmatched
    rows weren't bought. Returns (fills, {id(buy fill): row})."""
    fills = sorted(fills, key=lambda t: t["at"])
    tags, used = {}, set()
    for t in fills:
        if t["kind"] != "buy":
            continue
        day = _pt_date(t["at"])
        for i, r in enumerate(log):
            if i not in used and r["commodity"].lower() == (t.get("name") or "").lower() and r["date"] <= day:
                used.add(i)
                tags[id(t)] = r
                break
    start = _pt_date(fills[0]["at"]) if fills else None
    extra = []
    for i, r in enumerate(log):
        if i in used or (start and r["date"] >= start) or r["unit"] is None:
            continue
        buy = {"kind": "buy", "at": _noon(r["date"]), "name": r["commodity"], "quantity": r["qty"],
               "copper": r["qty"] * r["unit"]}
        tags[id(buy)] = r
        extra.append(buy)
        if r["result"] is not None:
            at = max(_noon(r["sell_by"] or r["date"]), buy["at"] + 1)
            extra.append({"kind": "sold", "at": at, "name": r["commodity"], "quantity": r["qty"],
                          "copper": buy["copper"] + r["result"], "logged": True})
    return sorted(fills + extra, key=lambda t: t["at"]), tags


def of_trader(fills, trader):
    """The fills of the trading character (trader, e.g. TRADER; None: every fill): only its fills
    are trades. Untagged fills (from before ForeverScribe tagged them, all the main's) aren't."""
    return [t for t in fills if trader is None or t.get("char") == trader]


UNFILLED_AFTER = 24 * 3600  # seconds after a logged row's date (noon PT) with no fill: dropped


def unfilled(fills, log, now, trader=None):
    """The logged Buy rows dated on or after ForeverScribe's first fill that no buy fill matched
    (_with_log) a day after their date: they weren't bought and are dropped (trade-plan ticket 08;
    the Trades page lists them). trader: as positions()."""
    fills = of_trader(fills, trader)
    _, tags = _with_log(fills, list(log))
    matched = {id(r) for r in tags.values()}
    start = min((_pt_date(t["at"]) for t in fills), default=None)
    return [r for r in log if id(r) not in matched and start and r["date"] >= start
            and now - _noon(r["date"]) > UNFILLED_AFTER]


# ---- Positions -------------------------------------------------------------------------------------

def _open_of(open_, t):
    """The open Position a fill belongs to: by item ID, else by name (a sale mail names the item
    only when no buy or post was recorded under that name; a trade-log fill has no item ID)."""
    item, name = t.get("itemId"), t.get("name")
    return (next((p for p in open_ if item and p["item"] == item), None)
            or next((p for p in open_ if p["name"] == name and not (item and p["item"])), None))


def _share(copper, quantity, held):
    """The part of a post's deposit or a sale's gold that belongs to the Position: all of it,
    unless it covered more units than the Position holds (the rest came from elsewhere)."""
    if not quantity or quantity <= held:
        return copper
    return (copper * held * 2 + quantity) // (2 * quantity)  # half up, in integers, as Pnl.lua does


def _strategy_from_plan(item, plan_, unit=None):
    """(strategy, target) of a buy with no logged row: a dip if the plan listed it as dipped, or
    watched it (trade-plan ticket 07) and it was bought at or under the watch cap (unit: copper per
    unit, None if unknown); the median is the target. A Dec 9 Commodity is Dec 9 unless the plan
    listed it as dipped (the sized plan buys dips, Dec 9 Commodities included); a watched one stays
    Dec 9, since a Dec 9 buy by hand can fall under a watch cap."""
    dip = next((d for d in (plan_ or {}).get("dips") or [] if d["item"] == item), None)
    if dip:
        return "dip", dip["median"]
    if item in plan.DEC9:
        return "Dec 9", None
    w = next((w for w in (plan_ or {}).get("watch") or [] if w["item"] == item), None)
    if w and unit is not None and unit <= w["cap"]:
        return "dip", w["median"]
    return "other", None


def _ending(p):
    """still open; sold out at the deadline (the last sale at or after the sell-by, buy + HOLD);
    sold at target (an earlier last sale at or above the target); else sold. A Position closed
    only by a trade log Result has no known sale time or price: sold."""
    if p["closed"] is None:
        return "still open"
    if p["last_sale"] is None:
        return "sold"
    if p["closed"] >= p["sell_by"]:
        return "sold out at the deadline"
    return "sold at target" if p["target"] is not None and p["last_sale"] >= p["target"] else "sold"


def _sale_price(t, last_list):
    """A sale's unit price: the mail's gross over its units, else the last list price posted."""
    if t.get("grossCopper") and t.get("quantity"):
        return t["grossCopper"] // t["quantity"]
    return last_list


def positions(fills, log=(), plan_at=None, skip=(), trader=None):
    """Group fills (ForeverScribeDB.trades records, any order) and the trade log's rows
    (log_rows) into Positions, oldest first: {item, name, opened, closed (None while open),
    bought, held, cost, proceeds, deposits, net, ret (net / cost), strategy (dip / Dec 9 /
    other), why, target (list price, copper), last_list, last_sale (unit price of the last sale),
    sell_by (first buy + HOLD, epoch), odds (the plan's, for a dip), ending (_ending: still open /
    sold out at the deadline / sold at target / sold)}. cost,
    net and ret are None when a buy's price is known nowhere.

    A Position takes its strategy and target from the logged row of its first buy; without one,
    from the plan as of that buy (plan_at(epoch, item) -> the newest plans/ plan at or before it
    that listed or watched the item, or None: plan_reader): a dip if the plan listed it as dipped, or watched it and the buy was at or under the
    watch cap (its median is the target), else Dec 9 for a Dec 9 Commodity.

    skip: buy fills that aren't trades ({item, at}: not_trades(), or Prices.lua's notTrades), left
    out with the posts and sales of their item that no other Position holds.

    trader: when given (TRADER), only that character's fills count; other characters' and
    untagged ones (from before ForeverScribe tagged them, all the main's) are left out."""
    skip = {(s["item"], s["at"]) for s in skip}
    fills = [t for t in of_trader(fills, trader) if not (t["kind"] == "buy" and (t.get("itemId"), t["at"]) in skip)]
    fills, tags = _with_log(fills, list(log))
    out, open_ = [], []
    for t in fills:
        kind = t["kind"]
        p = _open_of(open_, t)
        row = tags.get(id(t)) or {}
        if kind == "buy":
            if p is None:
                plan_ = plan_at(t["at"], item=t.get("itemId")) if plan_at else None
                strategy, target = row.get("strategy"), row.get("target")
                if not row:
                    unit = t["copper"] / t["quantity"] if t.get("copper") and t.get("quantity") else None
                    strategy, target = _strategy_from_plan(t.get("itemId"), plan_, unit)
                p = {"item": t.get("itemId"), "name": t.get("name"), "opened": t["at"], "closed": None,
                     "bought": 0, "held": 0, "cost": 0, "proceeds": 0, "deposits": 0, "strategy": strategy,
                     "why": row.get("why"), "target": target, "last_list": None, "last_sale": None,
                     "sell_by": t["at"] + HOLD,
                     "odds": (plan_ or {}).get("odds") if strategy == "dip" else None}
                open_.append(p)
                out.append(p)
            elif p["item"] is None and t.get("itemId"):
                p["item"] = t["itemId"]
            p["bought"] += t["quantity"]
            p["held"] += t["quantity"]
            copper = t.get("copper")
            if copper is None and row.get("unit") is not None:
                copper = row["unit"] * t["quantity"]
            p["cost"] = None if copper is None or p["cost"] is None else p["cost"] + copper
        elif p is None:
            continue
        elif kind == "post":
            p["deposits"] += _share(t.get("depositCopper") or 0, t.get("quantity"), p["held"])
            unit = t.get("unitCopper") or (t.get("buyoutCopper") or 0) // max(t.get("quantity") or 1, 1)
            p["last_list"] = unit or p["last_list"]
        elif kind == "sold":
            p["proceeds"] += _share(t.get("copper") or 0, t.get("quantity"), p["held"])
            p["last_sale"] = None if t.get("logged") else _sale_price(t, p["last_list"])
            p["held"] -= t.get("quantity") or 0
            if p["held"] <= 0:
                p["held"], p["closed"] = 0, t["at"]
                open_.remove(p)
    for p in out:
        p["net"] = None if p["cost"] is None else p["proceeds"] - p["cost"] - p["deposits"]
        p["ret"] = p["net"] / p["cost"] if p["net"] is not None and p["cost"] else None
        p["ending"] = _ending(p)
    return out


# ---- The figures ---------------------------------------------------------------------------------
WEEK = 7 * 86400
# A weekly reset (events.py: every Tuesday at RESET_UTC). Pnl.lua uses the same epoch.
RESET_ANCHOR = int(dt.datetime.combine(dt.date(2026, 12, 1), events.RESET_UTC).timestamp())
STRATEGIES = ("dip", "Dec 9", "other")


def week_start(now):
    """The last weekly reset at or before now (epoch)."""
    return RESET_ANCHOR + (now - RESET_ANCHOR) // WEEK * WEEK


def _mean(xs):
    return round(sum(xs) / len(xs), 4)


def _record(closed):
    """Win rate (net >= WIN_NET), share losing (net < 0) and median return of closed Positions."""
    rets = sorted(p["ret"] for p in closed)
    n = len(rets)
    if not n:
        return {"closed": 0, "win": None, "lose": None, "median": None}
    mid = rets[n // 2] if n % 2 else (rets[n // 2 - 1] + rets[n // 2]) / 2
    return {"closed": n, "win": sum(r >= WIN_NET - 1e-9 for r in rets) / n,
            "lose": sum(p["net"] < 0 for p in closed) / n, "median": mid}


def summary(ps, now, unit_value):
    """The Trades page's figures from positions(): {week_start, week and all_time (realised net
    of Positions closed since the weekly reset / ever), open {n, value (units held x today's unit
    value), net (unrealised: gold in so far + value - cost - deposits), unpriced (open Positions
    with no price today)}, unrealised [each Position's unrealised net, None unless open and
    priced; in ps order], now, since (the first Position's opening), strategies [{strategy, closed, win, lose, median, odds: the plan's
    odds when each was bought, averaged over the closed Positions that have them, with n of them,
    or None}], cumulative [[close time, realised net so far]]}. unit_value: {item: copper per
    unit after the cut}. Positions without a known cost count nowhere."""
    known = [p for p in ps if p["net"] is not None]
    closed = sorted((p for p in known if p["closed"] is not None), key=lambda p: p["closed"])
    start = week_start(now)
    open_ = {"n": 0, "value": 0, "net": 0, "unpriced": 0}
    unrealised = []
    for p in ps:
        v = unit_value.get(p["item"])
        unrealised.append(None if p["closed"] is not None or p["net"] is None or v is None
                          else p["net"] + p["held"] * v)
        if p["closed"] is None and p["net"] is not None:
            open_["n"] += 1
            if v is None:
                open_["unpriced"] += 1
                continue
            open_["value"] += p["held"] * v
            open_["net"] += unrealised[-1]
    rows = []
    for s in STRATEGIES:
        mine = [p for p in closed if p["strategy"] == s]
        odds = [p["odds"] for p in mine if p.get("odds") and p["odds"].get("n")]
        rows.append({"strategy": s, **_record(mine),
                     "odds": {"n": len(odds), **{k: _mean([o[k] for o in odds]) for k in ("win", "lose", "median")}}
                     if odds else None})
    cum, total = [], 0
    for p in closed:
        total += p["net"]
        cum.append([p["closed"], total])
    return {"now": now, "since": min((p["opened"] for p in ps), default=now), "week_start": start,
            "week": sum(p["net"] for p in closed if p["closed"] >= start), "all_time": total, "open": open_,
            "unrealised": unrealised, "strategies": rows, "cumulative": cum}


def _signed(c):
    return ("+" if c > 0 else pricing.MINUS if c < 0 else "") + pricing.money(abs(c))


def _pct(x):
    return f"{x:+.0%}".replace("-", pricing.MINUS)


def line(s):
    """The trade-plan skill's one line (step 5): realised net, and the dip record against the odds."""
    head = f"Realised net {_signed(s['week'])} this week, {_signed(s['all_time'])} all time."
    d = next(r for r in s["strategies"] if r["strategy"] == "dip")
    if not d["closed"]:
        return head + " Dips: none closed yet."
    out = (f"{head} Dips: {d['closed']} of 20 closed, {d['win']:.0%} won (net >= +{WIN_NET:.0%}), "
           f"{d['lose']:.0%} lost, median {_pct(d['median'])}")
    o = d["odds"]
    if o:
        out += (f" (the plan said {o['win']:.0%} won, {o['lose']:.0%} lost, median {_pct(o['median'])} "
                "when they were bought)")
    return out + "."


def main(argv):
    """pnl.py --line <ForeverScribe.lua> [plans dir] [--ledger fills.json]: the skill's line, from
    the saved fills and the trade log (and the plans, for the odds, when given a copy of vidbox's
    plans/). The save holds only its newest fills, so give it a copy of vidbox's ledger
    (<data>/inventory/fills.json) to count the older ones.
    pnl.py --not-trades <ForeverScribe.lua> [--ledger fills.json]: the buy fills the log's Use rows
    mark, as JSON."""
    ledger = []
    if "--ledger" in argv:
        i = argv.index("--ledger")
        if i + 1 >= len(argv):
            print(main.__doc__, file=sys.stderr)
            return 2
        ledger = load_ledger(argv[i + 1])
        argv = argv[:i] + argv[i + 2:]
    if argv[:1] not in (["--line"], ["--not-trades"]) or len(argv) not in (2, 3):
        print(main.__doc__, file=sys.stderr)
        return 2
    sys.path.append(str(HERE.parent / "addon"))
    from read_sv import parse
    db = parse(Path(argv[1]).read_text(encoding="utf-8", errors="replace")).get("ForeverScribeDB") or {}
    fills = merge_fills(ledger, db.get("trades") or [])
    skip = not_trades(fills, load_use_rows())
    if argv[0] == "--not-trades":
        print(json.dumps(skip))
        return 0
    ps = positions(fills, load_log(), plan_reader(argv[2]) if len(argv) == 3 else None, skip, trader=TRADER)
    print(line(summary(ps, int(time.time()), {})))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
