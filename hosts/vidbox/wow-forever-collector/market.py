"""The Market section's data: every Commodity on the Alliance Market, ranked by Turnover, and
each Commodity's page.

Spec: .scratch/market-dashboard/spec.md (Market index, Commodity page). Statistics only: no
Recommendation or Suggestion. Reads the snapshot archive (through pricing's summary cache),
TSM's daily CSV (names, reference values) and the vendor price map. Stdlib only. Money is in
copper; times are UTC.

    load(archive, cache_dir=None) -> Loaded: read everything once per build.
    commodity(loaded, item) -> one Commodity page's figures (shape in its docstring).
    index(archive, cache_dir=None, loaded=None) ->
      {"prices_as_of": ISO time of the newest Alliance Commodity snapshot or None,
       "items": [{"item_id", "name", "list_price", "change_24h", "change_7d" (fractions),
                  "sold_per_day" (Central), "turnover" (copper per day, on Central), "series": [{"t", "price", "qty"}]}]}
    Items are ranked by Turnover, highest first; items without one (sold out, or no snapshot
    pair in the last 7 days) come last, by name. Fields are None when there's no data.
"""
import bisect
import csv
import dataclasses
import datetime as dt
import functools
import gzip
import math
from pathlib import Path

import pricing

TSM_SCOPE = "realm-pvp-alliance"
MOVEMENT_MIN_DAYS = 14    # Movement figures stay hidden until the archive is this old (spec)
VOLATILITY_DAYS = 7       # hourly % changes over this many days
PROFILE_DAYS = 28         # hour-of-day and day-of-week profiles over this many days
HOURLY = (dt.timedelta(minutes=45), dt.timedelta(minutes=75))  # a snapshot pair "one hour apart"


def tsm(archive):
    """{item id: {"name", "market_value", "historical"}} from the newest TSM realm CSV
    (tsm/realm-pvp-alliance/<date>.csv.gz); {} without one. Missing values are None."""
    files = sorted((Path(archive) / "tsm" / TSM_SCOPE).glob("*.csv.gz"))
    if not files:
        return {}
    out = {}
    with gzip.open(files[-1], "rt", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("itemId") or "").isdigit():
                out[int(row["itemId"])] = {"name": (row.get("name") or "").strip() or None,
                                           "market_value": _int(row.get("marketValue")),
                                           "historical": _int(row.get("historical"))}
    return out


def _int(text):
    text = (text or "").strip()
    return int(text) if text.isdigit() else None


def names(archive):
    """{item id: name} from the newest TSM realm CSV; empty names are left out."""
    return {i: r["name"] for i, r in tsm(archive).items() if r["name"]}


class Loaded:
    """Everything the Market pages read, loaded once per build: the Alliance and Blackwater
    Commodity Markets (pricing.Market), TSM's newest row per item, and the vendor price map."""

    def __init__(self, archive, cache_dir=None):
        self.alliance = pricing.load_market(archive, pricing.ALLIANCE, cache_dir=cache_dir, feeds=("commodities",))
        self.blackwater = pricing.load_market(archive, pricing.BLACKWATER, cache_dir=cache_dir,
                                              feeds=("commodities",))
        self.tsm = tsm(archive)
        self.vendor = pricing.load_vendor_prices(archive)
        a = self.alliance
        # {item: pricing.Sold per day over the last 7 days, or None}, every Commodity at once
        self.sold_per_day = a.sold_per_day_all(a.newest, "commodities") if a.newest else {}
        self.start = min((s[0][0] for s in a.series.values()), default=None)  # the archive's oldest snapshot
        self._by_day = None

    def daily(self, item):
        """[(Pacific date, Central sold per day that day)] for days with a snapshot pair, oldest
        first (pricing.Market.sold_per_day_by, grouped by Pacific day)."""
        if self._by_day is None:  # one pass over every pair, shared by all items' pages
            days = self.alliance.sold_per_day_by("commodities", lambda t: t.astimezone(pricing.PACIFIC).date())
            self._by_day = sorted((day, rates) for day, (hours, rates) in days.items() if hours)
        return [(day, rates.get(item, pricing.NOT_SOLD).central) for day, rates in self._by_day]

    def name(self, item):
        return (self.tsm.get(item) or {}).get("name") or f"item {item}"


def load(archive, cache_dir=None):
    return Loaded(archive, cache_dir)


def _rank(r):
    return (r["turnover"] is None, -(r["turnover"] or 0), r["name"].lower(), r["item_id"])


def index(archive, cache_dir=None, loaded=None):
    """Every Commodity seen in the Alliance archive, ranked by Turnover (shapes in the module
    docstring). Turnover = 7-day sold per day (Central) x the current list price (GLOSSARY).
    loaded: a Loaded to reuse instead of reading the archive again."""
    loaded = loaded or load(archive, cache_dir)
    alliance = loaded.alliance
    rows = []
    for item, history in alliance.series.items():
        figures = pricing.price_figures(history, alliance.latest(item))
        sold = getattr(loaded.sold_per_day.get(item), "central", None)
        list_price = figures["list_price"]
        rows.append({"item_id": item, "name": loaded.name(item), "list_price": list_price,
                     "change_24h": figures["change_24h"], "change_7d": figures["change_7d"],
                     "sold_per_day": sold,
                     "turnover": sold * list_price if sold is not None and list_price is not None else None,
                     "series": pricing.points(history)})
    rows.sort(key=_rank)
    return {"prices_as_of": pricing.iso(alliance.newest) if alliance.newest else None, "items": rows}


# ---- One Commodity's page ---------------------------------------------------------------------
# commodity() returns one dict per page, in sections. Each section is built by its own function
# (_price, _supply, _demand, _blackwater) from one shared _Item, so a new section is a new
# function and a new key. "series" holds the chart's data; "chart" holds extras the chart draws
# without knowing what they are: extra price-panel lines and this item's own event markers (the
# markers every page shares, events.py, go in one market/markers.js instead: dashboard.write_markers).

def commodity(loaded, item):
    """The Commodity page's figures for one item (Alliance unless marked):

    {"item_id", "name", "prices_as_of",
     "price": {"list_price", "change_24h", "change_7d", "low_7d", "median_7d", "high_7d",
               "vendor_price" (None unknown, 0 can't be vendored), "net" (per unit, after the
               5% cut and a 24h deposit), "deposit_known" (False: net leaves the deposit out),
               "tsm": {"market_value", "historical"} or None},
     "supply": {"units", "listings", "levels"},
     "depth": {"prices": [{"gold" (1, 5, 20, 100), "price" (average per unit), "listed" (the
               book's total value when it holds less than that gold, else None)}]},
     "ladder": {"points": [(unit price, cumulative units)], "cap", "above" (units over the cap)},
     "demand": {"sold_per_day" (Central), "lower", "upper", "days_of_supply" (on Central),
                "daily": [(Pacific date, Central sold per day)]},
     "blackwater": {"list_price", "net", "gap" (BW net - Alliance net), "gap_pct"},
     "movement": {"days_needed" (0 once the archive is 14 days old), "volatility",
                  "by_hour": [24, Pacific hour 0 first], "by_weekday": [7, Monday first]},
     "series": {"alliance": [(time, price, units)], "blackwater": [(time, price, units)]},
     "chart": {"lines": [{"key", "label", "points": [(time, price)]}], "markers": [{"t", "title"}]}}
    Figures are None without data. A sold-out item (not in the newest snapshot) has none of
    the "now" figures but keeps its history."""
    a = loaded.alliance
    it = _Item(item, loaded, a.series.get(item, []), a.latest(item), pricing.vendor_price(item, loaded.vendor))
    return {"item_id": item, "name": loaded.name(item),
            "prices_as_of": pricing.iso(a.newest) if a.newest else None,
            "price": _price(it),
            "supply": _supply(it),
            "depth": _depth(it),
            "ladder": _ladder(it),
            "demand": _demand(it),
            "blackwater": _blackwater(it),
            "movement": _movement(it),
            "series": {"alliance": it.history, "blackwater": loaded.blackwater.series.get(item, [])},
            "chart": {"lines": [_depth_line_chart(it)], "markers": []}}


@dataclasses.dataclass(frozen=True)
class _Item:
    """What every section of one Commodity's page reads."""
    item: int
    loaded: Loaded
    history: list   # [(time, list price, units)] on Alliance, oldest first
    now: tuple      # Market.latest(): (time, list price, units), or None when sold out
    vendor: int     # vendor price: None unknown, 0 can't be vendored


def _price(it):
    t = it.loaded.tsm.get(it.item)
    return {**pricing.price_figures(it.history, it.now), "vendor_price": it.vendor,
            "net": pricing.net_value(it.now[1], it.vendor) if it.now else None,
            "deposit_known": it.vendor is not None,
            "tsm": {"market_value": t["market_value"], "historical": t["historical"]} if t else None}


def _supply(it):
    book = it.loaded.alliance.book(it.item)
    return {"units": it.now[2] if it.now else None,
            "listings": book[0] if book else None, "levels": book[1] if book else None}


DEPTH_GOLD = (1, 5, 20, 100)  # the Depth price amounts on the page, in gold


def _depth(it):
    """Depth price at each DEPTH_GOLD amount in the newest snapshot (pricing.depth_price)."""
    levels = it.loaded.alliance.levels(it.item) or []
    prices = []
    for gold in DEPTH_GOLD if levels else ():
        price, listed = pricing.depth_price(levels, gold * pricing.GOLD)
        prices.append({"gold": gold, "price": price, "listed": listed})
    return {"prices": prices}


LADDER_CAP = 3  # the ladder's price axis stops at 3x the list price, so one silly ask can't flatten it


def _ladder(it):
    """The order book ladder now: {"points": [(unit price, cumulative units)] per price level up
    to "cap" (LADDER_CAP x the list price), "above": units listed above the cap}, or None when
    the item isn't listed."""
    levels = it.loaded.alliance.levels(it.item)
    if not levels or not it.now:
        return None
    cap = LADDER_CAP * it.now[1]
    points, units = [], 0
    for price, q in levels:
        if price > cap:
            break
        units += q
        if points and points[-1][0] == price:
            points[-1] = (price, units)
        else:
            points.append((price, units))
    return {"points": points, "cap": cap, "above": it.now[2] - units}


def _depth_line_chart(it):
    """The chart's Depth price line (pricing.DEPTH_LINE_GOLD), from every snapshot (pricing's
    summary cache)."""
    return {"key": pricing.DEPTH_LINE_KEY, "label": pricing.DEPTH_LINE_LABEL,
            "points": it.loaded.alliance.depth_line.get(it.item, [])}


def _demand(it):
    """Sold per day over the last 7 days (the shared function: Central, with the Lower-Upper
    range; includes possible Sweeps until edge ticket 40), Days of supply = units listed now /
    Central, and daily bars (Central)."""
    sold = it.loaded.sold_per_day.get(it.item)
    central = sold.central if sold else None
    return {"sold_per_day": central, "lower": sold.lower if sold else None, "upper": sold.upper if sold else None,
            "days_of_supply": it.now[2] / central if it.now and central else None,
            "daily": it.loaded.daily(it.item)}


def _blackwater(it):
    """Blackwater's list price now, its net after its 15% cut, and that net's gap over
    Alliance's (both with the same deposit)."""
    bw = it.loaded.blackwater.latest(it.item)
    out = {"list_price": None, "net": None, "gap": None, "gap_pct": None}
    if bw:
        out["list_price"] = bw[1]
        out["net"] = pricing.net_value(bw[1], it.vendor, pricing.BLACKWATER)
        if it.now:
            ours = pricing.net_value(it.now[1], it.vendor)
            out["gap"] = out["net"] - ours
            out["gap_pct"] = out["net"] / ours - 1 if ours > 0 else None
    return out


@functools.lru_cache(maxsize=8192)  # every item shares the same few hundred snapshot times
def _pacific(t):
    local = t.astimezone(pricing.PACIFIC)
    return local.hour, local.weekday()


def _movement(it):
    """Volatility: the population standard deviation of hourly % changes in the list price,
    over snapshot pairs one hour apart whose later snapshot is in the last 7 days.
    Profiles: the median list price per Pacific hour (and per Pacific weekday) over the last
    28 days, as a fraction above or below the median over those days; None for an hour or day
    without a price. All None, with days_needed > 0, until the archive (its oldest Alliance
    snapshot) is 14 days old: with less, they would mislead."""
    loaded, history = it.loaded, it.history
    end = loaded.alliance.newest
    out = {"days_needed": MOVEMENT_MIN_DAYS, "volatility": None, "by_hour": None, "by_weekday": None}
    if end is None:
        return out
    age = (end - loaded.start) / dt.timedelta(days=1)
    out["days_needed"] = max(0, math.ceil(MOVEMENT_MIN_DAYS - age))
    if out["days_needed"] or not history:
        return out
    # history is oldest first: start each window with a bisect, not a scan of all of it
    # (the snapshot just before the window pairs with the window's first)
    first = bisect.bisect_right(history, (end - dt.timedelta(days=VOLATILITY_DAYS), math.inf))
    recent = history[max(0, first - 1):]
    lo, hi = HOURLY
    changes = [p / q - 1 for (s, q, _), (t, p, _) in zip(recent, recent[1:]) if lo <= t - s <= hi and q > 0]
    if len(changes) >= 2:  # statistics.pstdev, in plain floats (pstdev's exact fractions cost 5x this)
        mean = sum(changes) / len(changes)
        out["volatility"] = math.sqrt(sum((c - mean) ** 2 for c in changes) / len(changes))
    hours, days, prices = [[] for _ in range(24)], [[] for _ in range(7)], []
    for t, p, _ in history[bisect.bisect_right(history, (end - dt.timedelta(days=PROFILE_DAYS), math.inf)):]:
        h, d = _pacific(t)
        hours[h].append(p)
        days[d].append(p)
        prices.append(p)
    overall = pricing.median(prices)
    if overall:
        def rel(xs):
            return pricing.median(xs) / overall - 1 if xs else None
        out["by_hour"], out["by_weekday"] = [rel(x) for x in hours], [rel(x) for x in days]
    return out
