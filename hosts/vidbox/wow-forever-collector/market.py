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
                  "sold_per_day", "turnover" (copper per day), "series": [{"t", "price", "qty"}]}]}
    Items are ranked by Turnover, highest first; items without one (sold out, or no snapshot
    pair in the last 7 days) come last, by name. Fields are None when there's no data.
"""
import csv
import datetime as dt
import gzip
from pathlib import Path
from zoneinfo import ZoneInfo

import pricing

TSM_SCOPE = "realm-pvp-alliance"
PACIFIC = ZoneInfo("America/Los_Angeles")  # the player's day: daily sold-per-day bars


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
        self._daily = None
        a = self.alliance
        self.spd = a.sold_per_day_all(a.newest, "commodities") if a.newest else {}  # 7-day sold per day

    def daily(self, item):
        """[(Pacific date, units sold per day that day)] for days with a snapshot pair, oldest
        first, from the same pairs as pricing.Market.sold_per_day."""
        if self._daily is None:  # one pass over every pair, shared by all items' pages
            self._hours, self._daily = {}, {}
            for t, hours, _, gone in self.alliance.pairs:
                day = t.astimezone(PACIFIC).date()
                self._hours[day] = self._hours.get(day, 0) + hours
                for i, n in gone.items():
                    per = self._daily.setdefault(i, {})
                    per[day] = per.get(day, 0) + n
        sold = self._daily.get(item, {})
        return [(day, 24 * sold.get(day, 0) / h) for day, h in sorted(self._hours.items()) if h]

    def name(self, item):
        return (self.tsm.get(item) or {}).get("name") or f"item {item}"


def load(archive, cache_dir=None):
    return Loaded(archive, cache_dir)


def _rank(r):
    return (r["turnover"] is None, -(r["turnover"] or 0), r["name"].lower(), r["item_id"])


def index(archive, cache_dir=None, loaded=None):
    """Every Commodity seen in the Alliance archive, ranked by Turnover (shapes in the module
    docstring). Turnover = 7-day sold per day x the current list price (GLOSSARY).
    loaded: a Loaded to reuse instead of reading the archive again."""
    loaded = loaded or load(archive, cache_dir)
    m = loaded.alliance
    end = m.newest
    rows = []
    for item, history in m.series.items():
        now = m.latest(item)
        spd = loaded.spd.get(item)
        row = {"item_id": item, "name": loaded.name(item), "list_price": None,
               "change_24h": None, "change_7d": None, "sold_per_day": spd, "turnover": None,
               "series": pricing._points(history)}
        if now:
            row["list_price"] = now[1]
            row["change_24h"] = pricing._change(history, dt.timedelta(days=1))
            row["change_7d"] = pricing._change(history, dt.timedelta(days=7))
            if spd is not None:
                row["turnover"] = spd * now[1]
        rows.append(row)
    rows.sort(key=_rank)
    return {"prices_as_of": pricing.iso(end) if end else None, "items": rows}


# ---- One Commodity's page ---------------------------------------------------------------------
# commodity() returns one dict per page, in sections. Each section is built by its own function
# (_price, _supply, _demand, _blackwater) from one shared context, so a new section is a new
# function and a new key. "series" holds the chart's data; "chart" holds extras the chart draws
# without knowing what they are: extra price-panel lines and event markers.

def commodity(loaded, item):
    """The Commodity page's figures for one item (Alliance unless marked):

    {"item_id", "name", "prices_as_of",
     "price": {"list_price", "change_24h", "change_7d", "low_7d", "median_7d", "high_7d",
               "vendor_price" (None unknown, 0 can't be vendored), "net" (per unit, after the
               5% cut and a 24h deposit), "deposit_known" (False: net leaves the deposit out),
               "tsm": {"market_value", "historical"} or None},
     "supply": {"units", "listings", "levels"},
     "demand": {"sold_per_day", "days_of_supply", "daily": [(Pacific date, sold per day)]},
     "blackwater": {"list_price", "net", "gap" (BW net - Alliance net), "gap_pct"},
     "series": {"alliance": [(time, price, units)], "blackwater": [(time, price, units)]},
     "chart": {"lines": [{"key", "label", "points": [(time, price)]}], "markers": [{"t", "title"}]}}
    Figures are None without data. A sold-out item (not in the newest snapshot) has none of
    the "now" figures but keeps its history."""
    a = loaded.alliance
    ctx = {"item": item, "loaded": loaded, "history": a.series.get(item, []), "now": a.latest(item),
           "vendor": pricing.vendor_price(item, loaded.vendor)}
    return {"item_id": item, "name": loaded.name(item),
            "prices_as_of": pricing.iso(a.newest) if a.newest else None,
            "price": _price(ctx),
            "supply": _supply(ctx),
            "demand": _demand(ctx),
            "blackwater": _blackwater(ctx),
            "series": {"alliance": ctx["history"], "blackwater": loaded.blackwater.series.get(item, [])},
            "chart": {"lines": [], "markers": []}}


def _price(ctx):
    history, now, vendor = ctx["history"], ctx["now"], ctx["vendor"]
    t = ctx["loaded"].tsm.get(ctx["item"])
    p = {"list_price": None, "change_24h": None, "change_7d": None, "low_7d": None, "median_7d": None,
         "high_7d": None, "vendor_price": vendor, "net": None, "deposit_known": vendor is not None,
         "tsm": {"market_value": t["market_value"], "historical": t["historical"]} if t else None}
    if now:
        week = pricing._window(history, now[0], 7)
        p.update(list_price=now[1], net=pricing.net_value(now[1], vendor),
                 change_24h=pricing._change(history, dt.timedelta(days=1)),
                 change_7d=pricing._change(history, dt.timedelta(days=7)),
                 low_7d=min(week), median_7d=pricing._median(week), high_7d=max(week))
    return p


def _supply(ctx):
    book = ctx["loaded"].alliance.book(ctx["item"])
    return {"units": ctx["now"][2] if ctx["now"] else None,
            "listings": book[0] if book else None, "levels": book[1] if book else None}


def _demand(ctx):
    """Sold per day over the last 7 days (the shared function; includes possible Sweeps until
    edge ticket 40), Days of supply = units listed now / sold per day, and daily bars."""
    loaded, now = ctx["loaded"], ctx["now"]
    m = loaded.alliance
    spd = loaded.spd.get(ctx["item"])
    return {"sold_per_day": spd,
            "days_of_supply": now[2] / spd if now and spd else None,
            "daily": loaded.daily(ctx["item"])}


def _blackwater(ctx):
    """Blackwater's list price now, its net after its 15% cut, and that net's gap over
    Alliance's (both with the same deposit)."""
    bw = ctx["loaded"].blackwater.latest(ctx["item"])
    out = {"list_price": None, "net": None, "gap": None, "gap_pct": None}
    if bw:
        out["list_price"] = bw[1]
        out["net"] = pricing.net_value(bw[1], ctx["vendor"], pricing.BLACKWATER)
        if ctx["now"]:
            ours = pricing.net_value(ctx["now"][1], ctx["vendor"])
            out["gap"] = out["net"] - ours
            out["gap_pct"] = out["net"] / ours - 1 if ours > 0 else None
    return out
