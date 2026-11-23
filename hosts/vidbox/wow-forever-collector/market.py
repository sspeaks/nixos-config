"""The Market section's data: every Commodity on the Alliance Market, ranked by Turnover.

Spec: .scratch/market-dashboard/spec.md (Market index). Statistics only: no Recommendation or
Suggestion. Reads the snapshot archive (through pricing's summary cache) and TSM's daily CSV
for names. Stdlib only. Money is in copper; times are UTC.

    index(archive, cache_dir=None) ->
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

import pricing

TSM_SCOPE = "realm-pvp-alliance"


def names(archive):
    """{item id: name} from the newest TSM realm CSV (tsm/realm-pvp-alliance/<date>.csv.gz);
    {} without one. Empty names are left out."""
    files = sorted((Path(archive) / "tsm" / TSM_SCOPE).glob("*.csv.gz"))
    if not files:
        return {}
    out = {}
    with gzip.open(files[-1], "rt", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            name = (row.get("name") or "").strip()
            if name and (row.get("itemId") or "").isdigit():
                out[int(row["itemId"])] = name
    return out


def _rank(r):
    return (r["turnover"] is None, -(r["turnover"] or 0), r["name"].lower(), r["item_id"])


def index(archive, cache_dir=None):
    """Every Commodity seen in the Alliance archive, ranked by Turnover (shapes in the module
    docstring). Turnover = 7-day sold per day x the current list price (GLOSSARY)."""
    m = pricing.load_market(archive, pricing.ALLIANCE, cache_dir=cache_dir, feeds=("commodities",))
    known = names(archive)
    end = m.newest
    rows = []
    for item, history in m.series.items():
        now = m.latest(item)
        spd = m.sold_per_day(item, end)
        row = {"item_id": item, "name": known.get(item, f"item {item}"), "list_price": None,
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
