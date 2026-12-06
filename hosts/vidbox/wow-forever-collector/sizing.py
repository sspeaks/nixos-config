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
- A dip whose 72h median is a spike wearing off (plan.py `spiking`) is skipped, and so is one from a plan older than that flag; an item already
  held isn't bought again. So is a dip whose 24h deposit is over 15% of its median (unknown: not
  skipped), unless the book at or under its median plus our units would sell in a third of one 8h
  listing at Lower sold per day. When dips compete for the last slots, the smaller 24h deposit (as a
  share of the median) wins; otherwise the plan's order (Turnover).
- No buys when the plan's snapshot is over 2 hours old, or gold on hand isn't known.
- Snipe slots: how many more 7g dip Positions fit after the buys, under both caps.
Dec 9 buys aren't sized here (their last buy date was Dec 6; their Positions count in the 50%).
"""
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


def _halt(plan_, gold, ps, now):
    if plan_ is None:
        return "no buys: no trade plan yet"
    age = now - pricing.from_iso(plan_["as_of"]).timestamp()
    if age > MAX_AGE:
        return f"no buys: the newest Alliance snapshot is {age / H:.0f}h old (over 2h: the collector may be stuck)"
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


def _deposit_ok(d, units):
    """None when the dip's deposit is fine to risk, else why: 'skip', or the one-listing exception's
    note for the buy's why."""
    if d.get("deposit") is None or _deposit_share(d) <= MAX_DEPOSIT_SHARE:
        return None
    under = d.get("units_under_median")
    if under is not None and under + units <= d["sold_lower"] * ONE_LISTING / ONE_LISTING_MARGIN:
        return f"deposit {_deposit_share(d):.0%} but sells inside one listing"
    return "skip"


def _held(ps, buys, now, going):
    out = []
    for p in ps:
        if p["closed"] is not None or p["strategy"] != "dip" or not p["item"]:
            continue
        lst = going.get(p["item"]) if now >= p["sell_by"] else None
        lst = lst or p["target"] or going.get(p["item"])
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
        cands = [(i, d) for i, d in enumerate(plan_["dips"]) if d.get("spiking") is False and d["item"] not in held_items
                 and _deposit_ok(d, _units(d)[0]) != "skip"]
        slots = MAX_OPEN_DIPS - dips_open
        if slots < len(cands):  # competing for the last slots: smaller deposit first
            cands.sort(key=lambda c: (_deposit_share(c[1]), c[0]))
        for _, d in cands:
            if len(chosen) >= slots:
                break
            units, trimmed = _units(d)
            cost = units * d["cap"]
            if at_risk + cost > limit:
                continue
            at_risk += cost
            under = f"{d['now'] / d['median'] - 1:+.0%}".replace("-", pricing.MINUS)
            why = f"dip {under} v2" + (" fresh" if earlier is not None and d["item"] not in seen else "")
            if trimmed:
                why += "; trimmed to a tenth of Lower sold/day"
            note = _deposit_ok(d, units)
            if note:
                why += f"; {note}"
            chosen.append(({"item": d["item"], "name": d["name"], "cap": d["cap"], "units": units, "why": why}, d))
    snipe = 0 if halt else max(0, min(MAX_OPEN_DIPS - dips_open - len(chosen), (limit - at_risk) // PER_DIP))
    return {"as_of": (plan_ or {}).get("as_of"), "buys": [b for b, _ in chosen],
            "held": _held(ps, chosen, now, going), "snipe_slots": int(snipe), "halt": halt,
            "at_risk": at_risk, "limit": limit}
