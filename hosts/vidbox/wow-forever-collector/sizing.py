"""The trade plan sized to the player's gold and open Positions: what the game shows as today's
buys, held Positions and snipe slots. Runs on vidbox with every full inventory run (dashboard.py)
and goes to the game in Prices.lua (trade-plan ticket 08; docs/adr/0003-vidbox-sizes-the-plan.md).
Rules: .scratch/trade-plan/spec.md (Sizing v2, Snipes). Money in copper, times in epoch seconds.

Every buy it lists counts as approved: the plan as of the buy (plans/<stamp>.json.gz) is its
pre-registration, and pnl.py takes each fill's strategy and target from it.

- 7g per dip Position at its cap, trimmed to a tenth of its Lower sold per day (at least 1 unit).
- At most 25 dip Positions open, and everything open (dips, Dec 9, other) at 50% of gold on hand
  or less; an open Position risks its cost for the units it still holds, a buy its units at the cap.
- The v2 stop: closed dip Positions opened since V2_START down 40g net between them: no dip buys.
- Skipped dips: one whose 72h median is a spike wearing off (plan.py `spiking`), or from a plan
  older than that flag; one already held (it isn't bought again); and one whose 24h deposit is
  over 15% of its median (unknown: not skipped), unless the book at or under its median plus our
  units would sell in a third of one 8h listing at Lower sold per day.
- When not every dip left fits (the 25 open or the 50% of gold binds), the smaller 24h deposit (as
  a share of the median) goes first; otherwise the plan's order (Turnover).
- No buys when the plan's snapshot is over 2 hours old, or gold on hand isn't known.
- Snipe slots: how many more 7g dip Positions fit after the buys, under both caps.
Dec 9 buys aren't sized here (their last buy date was Dec 6; their Positions count in the 50%).

Usage: sizing.py --in-force <trade-plan.json or -> (the saved sizing as it stands now: in_force)
"""
import json
import sys
import time

import plan
import pricing

G = pricing.GOLD
H = 3600
PER_DIP = plan.SNIPE_BUDGET     # 7g
MAX_OPEN_DIPS = 25
GOLD_SHARE = 0.5
STOP = -40 * G
# Sizing v2 starts with the first buy after Sealed Artisan's Writ (its fill at 2026-12-05 21:03:43Z).
V2_START = 1796504624
MAX_AGE = 2 * H                 # no buys on a plan whose snapshot is older than this
FRESH = 3 * H                   # a dip not in the plan this long before is "fresh"
TRIM = 10                       # a Position at most a tenth of Lower sold per day
# Skip a dip whose 24h deposit is over this share of its median: one lost 8h listing (a third
# of it) would eat about half the margin bought at the cap (Red Dragonscale, Dec 5: 42%).
MAX_DEPOSIT_SHARE = 0.15
# ... unless it would sell well inside one 8h listing: the units listed at or under the median
# (they sell first) plus ours are at most a third of 8h of Lower sold per day (a 3x margin for
# new cheaper listings and slow hours). A plan without units_under_median gets no exception.
ONE_LISTING = 8 / 24
ONE_LISTING_MARGIN = 3


def _unit_floor(cost, units):
    """cost / units / 0.95, rounded up to the copper: what a unit must sell for not to lose."""
    return -(-cost * 100 // (units * 95))


def _at_risk(p):
    if p["cost"] is None or not p["bought"]:
        return 0
    return p["cost"] * p["held"] // p["bought"]


def v2_closed(ps):
    """The closed dip Positions opened under sizing v2 with a known net: what the stop counts."""
    return [p for p in ps if p["strategy"] == "dip" and p["closed"] is not None
            and p["net"] is not None and p["opened"] >= V2_START]


def v2_net(ps):
    return sum(p["net"] for p in v2_closed(ps))


def _too_old(as_of, now):
    """The halt for a plan whose snapshot (as_of, ISO) is over MAX_AGE old at now, else None."""
    age = now - pricing.from_iso(as_of).timestamp()
    if age > MAX_AGE:
        return f"no buys: the newest Alliance snapshot is {age / H:.0f}h old (over 2h: the collector may be stuck)"
    return None


def in_force(sized, now):
    """A saved sizing (size(), inventory/trade-plan.json) as it stands at now: halted, with no buys
    (nor their held rows and gold at risk) or snipe slots, once its plan is over MAX_AGE old. The
    file is rewritten only on full runs, so its buys outlive their plan; review.py and the
    trade-plan skill (sizing.py --in-force) read it through this."""
    if sized.get("halt") or not sized.get("as_of"):
        return sized
    halt = _too_old(sized["as_of"], now)
    if not halt:
        return sized
    buys = sized.get("buys") or []
    bought = {b["item"] for b in buys}  # a held Position is never bought again: these rows are the buys'
    return {**sized, "buys": [], "snipe_slots": 0, "halt": halt,
            "held": [h for h in sized.get("held") or [] if h["item"] not in bought],
            "at_risk": sized.get("at_risk", 0) - sum(b["cap"] * b["units"] for b in buys)}


def _halt(plan_, gold, ps, now):
    if plan_ is None:
        return "no buys: no trade plan yet"
    old = _too_old(plan_["as_of"], now)
    if old:
        return old
    if gold is None:
        return "no buys: the trading character's gold on hand isn't in the save"
    net = v2_net(ps)
    if net <= STOP:
        return f"no dip buys: v2 dips have lost {pricing.money(-net)} (the −40g stop): review the dip rule"
    return None


def _units(d):
    by_gold = max(1, PER_DIP // d["cap"])
    by_sales = max(1, int(d["sold_lower"] / TRIM))
    return min(by_gold, by_sales), by_sales < by_gold


def _deposit_share(d):
    """24h deposit / median; infinite when the deposit isn't known (vendor price unknown)."""
    return d["deposit"] / d["median"] if d.get("deposit") is not None and d["median"] else float("inf")


def _deposit_check(d, units):
    """(buy, note) for a dip's 24h deposit: buy is False when the deposit is too much to risk
    (the dip is skipped); note is the one-listing exception's words for the buy's why, else None."""
    if d.get("deposit") is None or _deposit_share(d) <= MAX_DEPOSIT_SHARE:
        return True, None
    under = d.get("units_under_median")
    if under is not None and under + units <= d["sold_lower"] * ONE_LISTING / ONE_LISTING_MARGIN:
        return True, f"deposit {_deposit_share(d):.0%} but sells inside one listing"
    return False, None


def _held(ps, buys, now, todays_list):
    """The held rows: each open dip Position (listed at its target, or past its deadline at
    todays_list, {item: today's list price}), then each buy at its median."""
    out = []
    for p in ps:
        if p["closed"] is not None or p["strategy"] != "dip" or not p["item"]:
            continue
        lst = todays_list.get(p["item"]) if now >= p["sell_by"] else None
        lst = lst or p["target"] or todays_list.get(p["item"])
        if lst is None:
            continue
        floor = _unit_floor(p["cost"], p["bought"]) if p["cost"] is not None and p["bought"] else 0
        out.append({"item": p["item"], "name": p["name"] or f"item {p['item']}", "list": int(lst),
                    "floor": floor, "sell_by": p["sell_by"]})
    for b, d in buys:
        out.append({"item": b["item"], "name": b["name"], "list": d["median"], "floor": _unit_floor(b["cap"], 1),
                    "sell_by": int(now) + plan.HOLD * H})
    return out


def size(plan_, ps, gold, now, earlier=None, going=None):
    """The sized plan: {as_of, buys [{item, name, cap, units, why}], held [{item, name, list,
    floor, sell_by}], snipe_slots, halt (why there are no buys, or None), at_risk, limit}.

    plan_: the newest plan (plan.json); ps: the trading character's Positions (pnl.positions);
    gold: its gold on hand (copper, None unknown); earlier: the plan FRESH before plan_ (for the
    fresh tag); going: {item: today's list price}, the price a Position past its deadline lists at."""
    going = going or {}
    open_ = [p for p in ps if p["closed"] is None]
    at_risk = sum(_at_risk(p) for p in open_)
    limit = int(GOLD_SHARE * gold) if gold is not None else 0
    held_items = {p["item"] for p in open_}
    dips_open = sum(p["strategy"] == "dip" for p in open_)
    halt = _halt(plan_, gold, ps, now)
    chosen = []
    if not halt:
        seen = {d["item"] for d in (earlier or {}).get("dips") or []}
        cands = []  # (plan order, dip, units, trimmed, deposit note)
        for i, d in enumerate(plan_["dips"]):
            if d.get("spiking") is not False or d["item"] in held_items:
                continue
            units, trimmed = _units(d)
            buy, note = _deposit_check(d, units)
            if buy:
                cands.append((i, d, units, trimmed, note))
        slots = MAX_OPEN_DIPS - dips_open
        if slots < len(cands) or at_risk + sum(c[2] * c[1]["cap"] for c in cands) > limit:
            # not every one fits (the slots or the 50% gold cap bind): smaller deposit first
            cands.sort(key=lambda c: (_deposit_share(c[1]), c[0]))
        for _, d, units, trimmed, note in cands:
            if len(chosen) >= slots:
                break
            cost = units * d["cap"]
            if at_risk + cost > limit:
                continue
            at_risk += cost
            under = f"{d['now'] / d['median'] - 1:+.0%}".replace("-", pricing.MINUS)
            why = f"dip {under} v2" + (" fresh" if earlier is not None and d["item"] not in seen else "")
            if trimmed:
                why += "; trimmed to a tenth of Lower sold/day"
            if note:
                why += f"; {note}"
            chosen.append(({"item": d["item"], "name": d["name"], "cap": d["cap"], "units": units, "why": why}, d))
    snipe = 0 if halt else max(0, min(MAX_OPEN_DIPS - dips_open - len(chosen), (limit - at_risk) // PER_DIP))
    return {"as_of": (plan_ or {}).get("as_of"), "buys": [b for b, _ in chosen],
            "held": _held(ps, chosen, now, going), "snipe_slots": int(snipe), "halt": halt,
            "at_risk": at_risk, "limit": limit}


def main(argv):
    """sizing.py --in-force <file or ->: a saved sizing (inventory/trade-plan.json) as it stands
    now (in_force), as JSON: what the trade-plan skill reads."""
    if argv[:1] != ["--in-force"] or len(argv) != 2:
        print(main.__doc__, file=sys.stderr)
        return 2
    text = sys.stdin.read() if argv[1] == "-" else open(argv[1]).read()
    print(json.dumps(in_force(json.loads(text), time.time())))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
