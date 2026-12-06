#!/usr/bin/env python3
"""The trade plan: Commodities dipped now on Alliance (with the dip rule's odds so far), and the
Dec 9 buy check. Spec: .scratch/trade-plan/spec.md (Dip rule, Odds). Money in copper.

Dip rule (fixed 2026-11-29, before any live dip trade):
- a Commodity's 5g Depth price on Alliance is at least DIP under the median of its previous
  LOOKBACK hours (at least MIN_PRESENT of those hours present);
- it costs MIN_PRICE to MAX_PRICE and its Turnover (Central sold per day x price) is at least
  MIN_TURNOVER;
- buy paying at most MAX_BUY x that median, list at the median, sell what's left after HOLD.
The 5g ceiling is the one choice made after looking: dips above it broke even in the Nov 23-26 scan.

Odds: every past dip (one per item per DEDUPE) still at least PERSIST under its median 3-8h later
(what a once-a-day login catches), judged by its median price on day 3 after the 5% cut. A dip
wins at a net gain of WIN_NET or more. Recomputed each run. A past dip must have met the price
band and Turnover at its own time: its price then, and sold per day over the 7 days up to its
snapshot (pricing.SOLD_WINDOW_DAYS; fewer days at the archive's start). Before 2026-11-29's code review it was judged on
today's band and Turnover; on the vidbox archive as of Nov 29 20:26 PT that moved the odds from
260 dips, 59% won, 32% lost, median +10% to 196 dips, 54% won, 35% lost, median +7%.

Sizing (budget per Position, caps) is sizing.py's, against gold on hand and the open Positions;
each dip row carries what it needs (spiking, deposit).

dashboard.py builds the plan with the Market pages (one archive load, on each new Commodity
snapshot) and writes it with write(): <data>/plans/<Alliance stamp>.json.gz per run, and
<data>/plans/latest.json (the newest).

Ported from backtest/trade-plan/plan.py (retired). On 2026-11-29 both ran on the vidbox archive
as of Sun Nov 29 16:26 PT with the same summary cache: the same odds (244 past dips, 61% won,
30% lost, median +12%), the same five dips (now, cap, units under the cap, budget buy and cost,
list at, sell by, sold per day) and the same twelve Dec 9 rows; only headings and the minus sign
differed.

Usage: plan.py --print FILE [BUDGET]
                              print a plan.json (or .json.gz; - for stdin) as markdown; with a
                              budget (gold per dip), what each dip buys
       plan.py --build        build the plan from WOWF_DATA_DIR and print its JSON; writes no
                              plan, but fills the summary cache (WOWF_PLAN_CACHE, default
                              <data>/pricing-cache; a cold cache makes this slow)
"""
import datetime as dt
import gzip
import json
import os
import statistics
import sys
from pathlib import Path

import pricing

G = pricing.GOLD
H = dt.timedelta(hours=1)

DIP = 0.20                      # at least 20% under the median
LOOKBACK = 72                   # hours of median before the dip
MIN_PRESENT = 0.60              # share of those hours with a price
MIN_PRICE, MAX_PRICE = 0.05 * G, 5 * G  # MIN_PRICE <= price < MAX_PRICE
MIN_TURNOVER = 30 * G           # per day: Central sold per day x price
MAX_BUY = 0.85                  # pay at most 85% of the median
HOLD = 72                       # hours: sell out what's left after this
DEDUPE = 24                     # hours: one past dip per item per this, for the odds
PERSIST = DIP / 2               # a past dip counts if still this far under 3-8h later
PERSIST_HOURS = (3, 8)
DAY3_MIN_POINTS = 12            # hours with a price on day 3, to judge a past dip
# The watch list (trade-plan ticket 07): a standing cap for every Commodity the rule covers, so the
# player can snipe a dip that opens between plans. Cap at the dip trigger, so anything under it is
# a dip by the rule's own threshold. Units by sizing v2 (spec), the skill's per-dip budget.
WATCH_CAP = 1 - DIP             # 80% of the 72h median
SNIPE_BUDGET = 7 * G            # sizing v2: per dip Position
SPIKE_RATIO = 1.3               # as the skill's trend.py: 72h median vs the 96h before it
SPIKE_BEFORE = 96
WATCH_MAX = 100                 # top by Turnover: 369 qualified on 2026-12-05, minutes per Auctionator sweep
WIN_NET = 0.05                  # a win: net return after the cut at least this
CUT = pricing.CUT[pricing.ALLIANCE]

DEC9 = {248821: "Demonsage", 248823: "Marefoil", 248822: "Death Lotus",
        7068: "Elemental Fire", 13457: "Greater Fire Protection Potion", 7077: "Heart of Fire"}
DEC9_BUY_DATES = ("2026-11-30", "2026-12-03", "2026-12-06")
DEC9_RATIO = 1.10               # buy only at or under 110% of the 7-day low of daily Depth
DEC9_DAYS = 7


def _median_before(line, t):
    prior = [q for (u, q) in line if t - LOOKBACK * H <= u < t and q]
    return statistics.median(prior) if len(prior) >= LOOKBACK * MIN_PRESENT else None


def _outcome(line, t, p, med, end):
    """(net return selling at the day-3 median after the cut, still dipped 3-8h later), or None
    when day 3 isn't in the archive yet (or too thin)."""
    if t + HOLD * H > end:
        return None
    day3 = [q for (u, q) in line if t + (HOLD - 24) * H < u <= t + HOLD * H and q]
    if len(day3) < DAY3_MIN_POINTS:
        return None
    still = [q for (u, q) in line if t + PERSIST_HOURS[0] * H <= u <= t + PERSIST_HOURS[1] * H and q]
    persisted = bool(still) and statistics.median(still) <= (1 - PERSIST) * med
    return statistics.median(day3) * (1 - CUT) / p - 1, persisted


def _qualifies(p, s):
    """The dip rule's price band and Turnover, for a price and a Sold per day (None: none known)."""
    return bool(s) and MIN_PRICE <= p < MAX_PRICE and s.central * p >= MIN_TURNOVER


def _dips(m):
    """([(item, now, median, Sold)] dipped in the newest snapshot, [net return of each judged
    past dip that persisted]). Every dip, now or past, must qualify (price band, Turnover) at its
    own time: its price then, and sold per day over the 7 days up to its snapshot."""
    sold_at = {}

    def sold(item, t):
        if t not in sold_at:
            sold_at[t] = m.sold_per_day_all(t, "commodities")
        return sold_at[t].get(item)

    now, history = [], []
    for item, line in m.depth_line.items():
        last = None
        for t, p in line:
            if not p or not (MIN_PRICE <= p < MAX_PRICE):
                continue
            med = _median_before(line, t)
            if med is None or p > (1 - DIP) * med:
                continue
            s = sold(item, t)
            if not _qualifies(p, s):
                continue
            if t == m.newest:
                now.append((item, p, med, s))
            if last and t - last < DEDUPE * H:
                continue
            last = t
            o = _outcome(line, t, p, med, m.newest)
            if o and o[1]:
                history.append(o[0])
    return now, history


def _odds(history):
    n = len(history)
    if not n:
        return {"n": 0, "win": None, "lose": None, "median": None}
    return {"n": n, "win": sum(r >= WIN_NET for r in history) / n, "lose": sum(r < 0 for r in history) / n,
            "median": statistics.median(history)}


def _dip_row(m, item, p, med, s, name, vendor):
    """A dip now, with what the sizing needs (sizing.py): spiking (the 72h median is a spike
    wearing off, _spiking), deposit (24h deposit per unit, copper; None when the vendor price
    isn't known) and units_under_median (units listed at or under the median: what sells before a
    Position listed there)."""
    cap = MAX_BUY * med
    levels = []  # [[unit price, units]] at or under the cap, cheapest first, one per price
    under_median = 0
    for price, q in m.levels(item) or []:
        if price <= round(med):
            under_median += q
        if price <= cap:
            if levels and levels[-1][0] == price:
                levels[-1][1] += q
            else:
                levels.append([price, q])
    return {"item": item, "name": name(item), "now": p, "median": round(med), "cap": int(cap),
            "units_under_cap": sum(q for _, q in levels), "levels_under_cap": levels,
            "sold_lower": s.lower, "sold_central": s.central, "spiking": _spiking(m.depth_line[item], m.newest),
            "deposit": None if vendor.get(item) is None else pricing.deposit(vendor[item]),
            "units_under_median": under_median}


def _spiking(line, t):
    """The 72h median before t is SPIKE_RATIO or more above the SPIKE_BEFORE hours before that
    (the skill's spike check): a dip under it is likely a spike wearing off. False without history."""
    recent = [q for (u, q) in line if t - LOOKBACK * H < u <= t and q]
    before = [q for (u, q) in line if t - (LOOKBACK + SPIKE_BEFORE) * H < u <= t - LOOKBACK * H and q]
    return bool(recent and before) and statistics.median(recent) >= SPIKE_RATIO * statistics.median(before)


def _watch(m, name):
    """[{item, name, median, cap, units, sold_lower}]: the WATCH_MAX Commodities with the most
    Turnover whose newest price qualifies (band and Turnover at the cap) with a 72h median, not
    spiking. units: SNIPE_BUDGET at the cap,
    trimmed to a tenth of Lower sold per day (at least 1)."""
    sold = m.sold_per_day_all(m.newest, "commodities")
    rows = []
    for item, line in m.depth_line.items():
        if not line or line[-1][0] != m.newest or not line[-1][1]:
            continue
        s = sold.get(item)
        med = _median_before(line, m.newest + H)  # the 72h up to and including now
        if med is None or not _qualifies(WATCH_CAP * med, s) or _spiking(line, m.newest):
            continue
        cap = int(WATCH_CAP * med)
        if cap < 1:
            continue
        units = max(1, min(int(SNIPE_BUDGET // cap), int(s.lower / 10)))
        rows.append((s.central * med, {"item": item, "name": name(item), "median": round(med), "cap": cap,
                                       "units": units, "sold_lower": s.lower}))
    return [r for _, r in sorted(rows, key=lambda r: -r[0])][:WATCH_MAX]


def _dec9(markets):
    rows = []
    for item in DEC9:
        for label, mk in markets:
            row = {"item": item, "name": DEC9[item], "market": label, "now": None, "low_7d": None,
                   "ratio": None, "passes": None}
            rows.append(row)
            line = mk.depth_line.get(item) or []
            if not line or line[-1][0] != mk.newest or not line[-1][1]:
                continue
            row["now"] = line[-1][1]
            days = {}
            for t, p in line:
                if p:
                    days.setdefault(t.astimezone(pricing.PACIFIC).date(), []).append(p)
            d0 = mk.newest.astimezone(pricing.PACIFIC).date()
            prev = [statistics.median(v) for d, v in days.items() if d0 - dt.timedelta(days=DEC9_DAYS) <= d < d0]
            if not prev:
                continue
            low = min(prev)
            row.update(low_7d=low, ratio=row["now"] / low, passes=row["now"] <= DEC9_RATIO * low)
    return rows


def build(alliance, blackwater, name, vendor=None):
    """The plan (shape in plan.json; see dashboard.py) from the Alliance and Blackwater Commodity
    Markets (pricing.Market); name(item) gives a Commodity's name, vendor {item: vendor price}
    (pricing.load_vendor_prices) the dips' deposits."""
    if alliance.newest is None:
        return None
    now, history = _dips(alliance)
    dips = [_dip_row(alliance, *r, name, vendor or {}) for r in sorted(now, key=lambda r: -r[3].central * r[1])]
    return {"as_of": pricing.iso(alliance.newest), "odds": _odds(history), "dips": dips,
            "hold_hours": HOLD, "dec9_buy_dates": list(DEC9_BUY_DATES), "watch": _watch(alliance, name),
            "dec9": _dec9((("Alliance", alliance), ("Blackwater", blackwater)))}


def money(c):
    """The plan's prices as it prints them: 0.340g, 1.20g."""
    g = c / G
    return f"{g:.3f}g" if g < 1 else f"{g:.2f}g"


def as_of(p):
    """The plan's snapshot time, Pacific."""
    return pricing.from_iso(p["as_of"]).astimezone(pricing.PACIFIC)


def lists(p, item):
    """Whether plan p (or None) listed item as dipped or watched it: a fill of item can be its buy."""
    p = p or {}
    return any(r["item"] == item for r in (p.get("dips") or []) + (p.get("watch") or []))


def sell_by(p):
    """The day a dip bought on this plan is sold out, as "Wed Dec 02"."""
    return (as_of(p) + p["hold_hours"] * H).strftime("%a %b %d")


DIPS_SHOWN = 5  # the digest's and the Market index's Dipped now rows: the top by Turnover


def under(d):
    """How far a dip's price is under its median, as "−30%"."""
    return f"{d['now'] / d['median'] - 1:+.0%}".replace("-", pricing.MINUS)


def odds_line(o):
    """The dip rule's record so far, in one sentence."""
    if not o["n"]:
        return "No past dips judged yet."
    return (f"{o['n']} past dips that were still there 3-8h later: {o['win']:.0%} made >= {WIN_NET:.0%}, "
            f"{o['lose']:.0%} lost money, median {o['median']:+.0%} after the cut.")


def odds_short(o):
    """The odds as a headline and its detail ("61% won", "244 past dips · 30% lost money · median
    +12%"), or None when no past dip is judged yet."""
    if not o["n"]:
        return None
    return f"{o['win']:.0%} won", f"{o['n']} past dips · {o['lose']:.0%} lost money · median {o['median']:+.0%}"


def dip_row(d, p):
    """A dip of plan p as the digest and the Market pages show it: (what to do, what it is now):
    ("buy ≤ 85s, list at 1g, sell by Wed Dec 02", "now 70s, −30%"), money as pricing.money."""
    m = pricing.money
    return (f"buy ≤ {m(d['cap'])}, list at {m(d['median'])}, sell by {sell_by(p)}",
            f"now {m(d['now'])}, {under(d)}")


def _buy(levels, budget):
    """(units, copper) that `budget` copper buys from levels, cheapest first, whole units."""
    units = cost = 0
    for price, q in levels:
        k = min(q, int((budget - cost) // price))
        units, cost = units + k, cost + k * price
        if k < q:
            break
    return units, cost


def markdown(p, budget=None):
    """The plan as the trade-plan skill reads it: odds, dips, the Dec 9 check. With a budget
    (gold per dip), each dip also says what it buys from the cheapest listing up to the cap."""
    if p is None:
        return "No Alliance Commodity snapshot in the archive.\n"
    newest = pricing.from_iso(p["as_of"])
    local = newest.astimezone(pricing.PACIFIC)
    out = [f"# Trade plan, archive as of {local:%a %b %d %H:%M} PT\n", "## Dips: the odds so far\n"]
    o = p["odds"]
    if o["n"]:
        out.append(f"{o['n']} past dips that were still there 3-8h later: **{o['win']:.0%} made >= {WIN_NET:.0%}**, "
                   f"**{o['lose']:.0%} lost money**, median **{o['median']:+.0%}** after the cut "
                   "(sold at the day-3 median).\n")
    else:
        out.append("No judged dips yet.\n")
    out.append("## Dipped now\n")
    if not p["dips"]:
        out.append(f"Nothing is dipped right now (>= {DIP:.0%} under its {LOOKBACK}h median).\n")
    else:
        sell_by = (local + p["hold_hours"] * H).strftime("%a %b %d")
        buy_heads = f" Buy ({budget:g}g) | Cost |" if budget else ""
        out += [f"| Commodity | ID | Now (5g Depth) | Buy up to | Units at or under that |{buy_heads} List at "
                "| Sell by | Sold/day (Lower-Central) |", "|---" * (8 + 2 * bool(budget)) + "|"]
        for d in p["dips"]:
            bought = ""
            if budget:
                units, cost = _buy(d["levels_under_cap"], budget * G)
                bought = f" {units} | {money(cost)} |"
            out.append(f"| {d['name']} | {d['item']} | {money(d['now'])} ({under(d)}) | {money(d['cap'])} | "
                       f"{d['units_under_cap']} |{bought} {money(d['median'])} | {sell_by} | "
                       f"{d['sold_lower']:.0f}-{d['sold_central']:.0f} |")
        out.append("")
    today = local.date().isoformat()
    out += ["## Dec 9 buy check (110% rule)\n",
            f"Buy dates {', '.join(p['dec9_buy_dates'])}; today is {today}"
            f"{' (a buy date)' if today in p['dec9_buy_dates'] else ' (not a buy date: for reference)'}.\n",
            "| Commodity | Market | Now (5g Depth) | 7-day low of daily Depth | Now / low | Passes |",
            "|---|---|---|---|---|---|"]
    for r in p["dec9"]:
        if r["now"] is None:
            out.append(f"| {r['name']} | {r['market']} | not listed | | | |")
        elif r["low_7d"] is None:
            out.append(f"| {r['name']} | {r['market']} | {money(r['now'])} | no history | | |")
        else:
            out.append(f"| {r['name']} | {r['market']} | {money(r['now'])} | {money(r['low_7d'])} | "
                       f"{r['ratio']:.2f} | {'yes' if r['passes'] else 'no'} |")
    return "\n".join(out) + "\n"


def write(data, p):
    """Keep the plan as <data>/plans/<Alliance stamp>.json.gz (one per Alliance snapshot: a later
    build from the same one, after a Blackwater snapshot, replaces it) and plans/latest.json."""
    root = Path(data) / "plans"
    root.mkdir(parents=True, exist_ok=True)
    text = json.dumps(p, separators=(",", ":"))
    stamp = pricing.from_iso(p["as_of"]).strftime("%Y%m%dT%H%M%SZ")
    for path, body in ((root / f"{stamp}.json.gz", gzip.compress(text.encode())),
                       (root / "latest.json", text.encode())):
        tmp = path.with_name(f"{path.name}.{os.getpid()}.part")
        tmp.write_bytes(body)
        tmp.replace(path)


def _read(path):
    if path == "-":
        return json.load(sys.stdin)
    body = Path(path).read_bytes()
    return json.loads(gzip.decompress(body) if path.endswith(".gz") else body)


def main(argv):
    if argv[:1] == ["--print"] and len(argv) in (2, 3):
        sys.stdout.write(markdown(_read(argv[1]), float(argv[2]) if len(argv) == 3 else None))
        return 0
    if argv == ["--build"]:
        import market
        data = Path(os.environ.get("WOWF_DATA_DIR") or Path.home() / "wow-forever-data")
        loaded = market.load(data, os.environ.get("WOWF_PLAN_CACHE") or data / "pricing-cache")
        json.dump(build(loaded.alliance, loaded.blackwater, loaded.name, loaded.vendor), sys.stdout)
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
