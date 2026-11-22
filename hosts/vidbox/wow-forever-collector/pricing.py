"""Price bag items from the snapshot archive and give each a Suggestion.

Spec: .scratch/inventory-dashboard/spec.md (Price rules, Suggestion rule, Hold list).
Reads the archive and writes nothing (except an optional summary cache). Stdlib only.
Money is in copper; times are UTC.

    price_bags(bags, archive_dir, hold=None, today=None, cache_dir=None) ->
      {"prices_as_of": ISO time of the newest Alliance snapshot, "items": [one per bag entry]}

    bag entry: {"item_id", "count", "vendor_price", "bound", "quest"} (bound/quest optional)
    item: {"item_id", "count", "vendor_price", "list_price", "net", "total_net",
           "change_24h", "change_7d" (fractions), "low_7d", "median_7d", "high_7d",
           "sold_per_day", "bw_badge" ("BW +N%" or None),
           "series": {"alliance": [{"t", "price", "qty"}], "blackwater": [...]},
           "suggestion": "Sell" | "Hold" | "Vendor" | "Keep", "reason"}
    Price fields are None for Keep items and whenever there's no data.
"""
import datetime as dt
import gzip
import json
import math
from pathlib import Path

ALLIANCE, BLACKWATER = 110, 116
FEEDS = ("commodities", "auctions")  # commodities: unit_price per stack; auctions: buyout per listing
SKIP_FRAC = 0.05  # Commodities: skip the cheapest 5% of listed units (lone low posts)
CUT = {ALLIANCE: 0.05, BLACKWATER: 0.15}
# UNVERIFIED: the 24h deposit as a share of the vendor price, per unit. Ticket 10 of the edge
# effort never confirmed the 12/24/48h rates (5/20/60%); 20% is the prototype simulator's guess.
DEPOSIT_RATE_24H = 0.20
BW_BADGE_MIN = 0.10  # show "BW +N%" only when Blackwater's net beats Alliance's by >= 10%
BW_MIN_VOLUME = 0.20  # ...and Blackwater lists at least 20% as many units as Alliance
MAX_PAIR_GAP = dt.timedelta(hours=3)  # longer gaps between snapshots don't count toward sold/day
SOLD_WINDOW_DAYS = 7
# Suggestion rule thresholds (spec, "Suggestion rule")
SLOW_SELLER_PER_DAY = 1
SLOW_SELLER_VENDOR_SHARE = 0.70
DIP = 0.20         # list price at least 20% below its 7-day median
DOWNTREND = 0.10   # this week's median more than 10% below last week's
DIP_HISTORY = dt.timedelta(days=14)
HOLD_LIST = Path(__file__).resolve().parent / "hold-list.txt"
MINUS = "−"


def deposit(vendor_price):
    return math.floor(DEPOSIT_RATE_24H * (vendor_price or 0))


def net_value(list_price, vendor_price, house=ALLIANCE):
    """Per unit: list price minus the cut (rounded down to the copper) minus a 24h deposit."""
    return list_price - math.floor(CUT[house] * list_price) - deposit(vendor_price)


# ---- reading the archive -------------------------------------------------------------------

def _stamp(path):
    return dt.datetime.strptime(path.name[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)


def _snapshots(archive, feed, house):
    return sorted((Path(archive) / "blizzard" / feed / f"house-{house}").rglob("*.json.gz"))


def _listings(path, feed):
    """[(auction id, item id, quantity, unit price)]; auctions without a buyout are skipped."""
    key = "unit_price" if feed == "commodities" else "buyout"
    out = []
    for a in json.load(gzip.open(path)).get("auctions", []):
        if a.get(key):
            out.append((a["id"], a["item"]["id"], a["quantity"], a[key]))
    return out


def _list_prices(listings, feed):
    """{item: (list price, listed units)}. Commodities skip the cheapest 5% of units; other
    items use the lowest buyout for the item ID."""
    books = {}
    for _, item, q, price in listings:
        books.setdefault(item, []).append((price, q))
    out = {}
    for item, levels in books.items():
        levels.sort()
        units = sum(q for _, q in levels)
        if feed != "commodities":
            out[item] = (levels[0][0], units)
            continue
        skip = math.floor(SKIP_FRAC * units)
        for price, q in levels:
            if skip < q:
                out[item] = (price, units)
                break
            skip -= q
    return out


def _gone(prev, cur):
    """{item: units} that left the bottom of the book between two snapshots (the Backtest
    simulator prototype's method, edge effort ticket 14). Buys fill from the cheapest listing
    up, so an auction whose quantity dropped, or that vanished at or below the item's new
    cheapest price, counts as sold. Auctions vanishing above the new floor are mostly
    undercutters cancelling to repost, so they don't count."""
    now = {aid: q for aid, _, q, _ in cur}
    floor = {}
    for _, item, _, price in cur:
        floor[item] = min(price, floor.get(item, price))
    out = {}
    for aid, item, q, price in prev:
        if aid in now:
            n = max(0, q - now[aid])
        elif price <= floor.get(item, math.inf):
            n = q
        else:
            continue
        if n:
            out[item] = out.get(item, 0) + n
    return out


def _summarize(f, prev_f, feed, raw):
    """{"prev", "hours", "prices": {item: [list price, units]}, "gone": {item: units sold}}
    for snapshot f; raw(path) returns a snapshot's listings."""
    cur = raw(f)
    pair = prev_f is not None and _stamp(f) - _stamp(prev_f) <= MAX_PAIR_GAP
    return {"prev": prev_f.name if prev_f else None,
            "hours": (_stamp(f) - _stamp(prev_f)).total_seconds() / 3600 if pair else None,
            "prices": {str(i): list(v) for i, v in _list_prices(cur, feed).items()},
            "gone": {str(i): n for i, n in _gone(raw(prev_f), cur).items()} if pair else {}}


def _summaries(archive, feed, house, cache_dir=None):
    """Yield (time, summary) per snapshot, oldest first. With cache_dir, each snapshot's
    summary is kept there, so a later run parses only new snapshots."""
    loaded = {}

    def raw(path):  # keep at most the current and previous snapshot's listings in memory
        if path not in loaded:
            if len(loaded) > 1:
                loaded.pop(next(iter(loaded)))
            loaded[path] = _listings(path, feed)
        return loaded[path]

    prev_f = None
    for f in _snapshots(archive, feed, house):
        cached = Path(cache_dir) / feed / f"house-{house}" / f"{f.name[:16]}.json.gz" if cache_dir else None
        summary = None
        if cached and cached.exists():
            summary = json.loads(gzip.decompress(cached.read_bytes()))
            if summary["prev"] != (prev_f.name if prev_f else None):
                summary = None  # a snapshot arrived late, in between: recompute
        if summary is None:
            summary = _summarize(f, prev_f, feed, raw)
            if cached:
                cached.parent.mkdir(parents=True, exist_ok=True)
                tmp = cached.with_name(cached.name + ".part")
                tmp.write_bytes(gzip.compress(json.dumps(summary).encode()))
                tmp.replace(cached)
        yield _stamp(f), summary
        prev_f = f


def load_market(archive, house, items=None, cache_dir=None):
    """One Market's history, for `items` (all items if None):
    {"series": {item: [(time, list price, units)] oldest first},
     "pairs": [(time, hours, feed, {item: units sold})] for consecutive snapshots of one feed,
     "feed": {item: feed}, "newest": time of the newest snapshot or None,
     "newest_by_feed": {feed: time of that feed's newest snapshot}}."""
    m = {"series": {}, "pairs": [], "feed": {}, "newest": None, "newest_by_feed": {}}
    want = None if items is None else {str(i) for i in items}
    for feed in FEEDS:
        for t, sm in _summaries(archive, feed, house, cache_dir):
            m["newest"] = max(t, m["newest"] or t)
            m["newest_by_feed"][feed] = max(t, m["newest_by_feed"].get(feed, t))
            if sm["hours"] is not None:
                m["pairs"].append((t, sm["hours"], feed, {int(i): n for i, n in sm["gone"].items()
                                                          if want is None or i in want}))
            prices = sm["prices"] if want is None else {i: sm["prices"][i] for i in want & sm["prices"].keys()}
            for item, (price, qty) in ((int(i), v) for i, v in prices.items()):
                m["series"].setdefault(item, []).append((t, price, qty))
                m["feed"][item] = feed
    for s in m["series"].values():
        s.sort()
    return m


def sold_per_day(market, item, end, days=SOLD_WINDOW_DAYS):
    """Units per day leaving the bottom of the book over (end - days, end], or None without
    a pair of consecutive snapshots in that window."""
    feed = market["feed"].get(item)
    pairs = [(h, g) for t, h, f, g in market["pairs"]
             if f == feed and end - dt.timedelta(days=days) < t <= end]
    hours = sum(h for h, _ in pairs)
    return 24 * sum(g.get(item, 0) for _, g in pairs) / hours if hours else None


# ---- Hold list ---------------------------------------------------------------------------

def parse_hold_list(text):
    """`item_id | hold-until YYYY-MM-DD | reason` lines -> [(item id, date, reason)]."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|", 2)]
        if len(parts) != 3:
            raise ValueError(f"bad hold-list line: {line!r}")
        out.append((int(parts[0]), dt.date.fromisoformat(parts[1]), parts[2]))
    return out


def load_hold_list():
    return parse_hold_list(HOLD_LIST.read_text()) if HOLD_LIST.exists() else []


# ---- per item ------------------------------------------------------------------------------

def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _price_at(series, t):
    """List price of the newest point at or before t, or None."""
    older = [p for p in series if p[0] <= t]
    return older[-1][1] if older else None


def _change(series, back):
    then = _price_at(series, series[-1][0] - back)
    return series[-1][1] / then - 1 if then else None


def _window(series, end, days):
    """Prices in (end - days, end]."""
    return [p for t, p, _ in series if end - dt.timedelta(days=days) < t <= end]


def _median(xs):
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def _points(series):
    return [{"t": _iso(t), "price": p, "qty": q} for t, p, q in series]


def money(c):
    """1g 20s / 7s 58c / 10c (copper dropped once there's gold)."""
    c = int(c)
    sign, c = ("-", -c) if c < 0 else ("", c)
    g, s, cc = c // 10_000, c // 100 % 100, c % 100
    parts = [f"{g}g"] if g else []
    if s:
        parts.append(f"{s}s")
    if (cc and not g) or not parts:
        parts.append(f"{cc}c")
    return sign + " ".join(parts)


def _weekly_trend(series):
    """This week's median over the previous week's, minus 1; None without both weeks."""
    end = series[-1][0]
    this = _median(_window(series, end, 7))
    prev = _median(_window(series, end - dt.timedelta(days=7), 7))
    return this / prev - 1 if this and prev else None


def suggest(r, bag, series, hold, today):
    """(Suggestion, reason) for one priced bag item. The first matching rule wins."""
    if bag.get("bound"):
        return "Keep", "soulbound"
    if bag.get("quest"):
        return "Keep", "quest item"
    if r["list_price"] is None:
        return "Keep", "no auction data"
    for item, until, why in hold:
        if item == r["item_id"] and today <= until:
            return "Hold", f"{why} (until {until.isoformat()})"
    vendor, net, spd = r["vendor_price"], r["net"], r["sold_per_day"]
    if vendor and vendor >= net:
        return "Vendor", f"vendor {money(vendor)} vs {money(net)} net on AH"
    if (vendor and spd is not None and spd < SLOW_SELLER_PER_DAY
            and vendor >= SLOW_SELLER_VENDOR_SHARE * net):
        return "Vendor", f"slow seller ({spd:.1f}/day); vendor {money(vendor)} vs {money(net)} net"
    trend = _weekly_trend(series)
    below = 1 - r["list_price"] / r["median_7d"]
    if (below >= DIP and trend is not None and trend >= -DOWNTREND
            and series[-1][0] - series[0][0] >= DIP_HISTORY):
        return "Hold", f"{round(below * 100)}% below 7-day median"
    if trend is not None and trend < -DOWNTREND:
        return "Sell", f"falling {MINUS}{abs(round(trend * 100))}%/week"
    return "Sell", f"AH net {money(net)} vs vendor {money(vendor)}"


def _bw_badge(r, alliance, bw, bw_market, vendor):
    """"BW +N%" when the item is listed in Blackwater's latest snapshot with at least
    BW_MIN_VOLUME of Alliance's latest listed units, and Blackwater's net beats Alliance's
    by at least BW_BADGE_MIN; else None."""
    if not bw or r["net"] <= 0:
        return None
    if bw[-1][0] != bw_market["newest_by_feed"][bw_market["feed"][r["item_id"]]]:
        return None  # sold out on Blackwater: its last asks are stale
    if bw[-1][2] < BW_MIN_VOLUME * alliance[-1][2]:
        return None
    gain = net_value(bw[-1][1], vendor, BLACKWATER) / r["net"] - 1
    return f"BW +{math.floor(gain * 100)}%" if gain >= BW_BADGE_MIN else None


def price_bags(bags, archive, hold=None, today=None, cache_dir=None):
    """Price each bag item on the Alliance Market and give it a Suggestion (shapes in the
    module docstring). hold: [(item id, date, reason)], default collector/hold-list.txt;
    today: date for the Hold list, default today in UTC; cache_dir: optional directory for
    per-snapshot summaries, so repeated runs parse only new snapshots."""
    hold = load_hold_list() if hold is None else hold
    today = today or dt.datetime.now(dt.timezone.utc).date()
    ids = {b["item_id"] for b in bags}
    market = load_market(archive, ALLIANCE, ids, cache_dir)
    alliance = market["series"]
    bw_market = load_market(archive, BLACKWATER, ids, cache_dir)
    blackwater = bw_market["series"]
    newest = market["newest"]
    items = []
    for b in bags:
        i, vendor = b["item_id"], b.get("vendor_price") or 0
        s = None if b.get("bound") or b.get("quest") else alliance.get(i)
        r = {"item_id": i, "count": b.get("count", 1), "vendor_price": vendor, "list_price": None,
             "net": None, "total_net": None, "change_24h": None, "change_7d": None,
             "low_7d": None, "median_7d": None, "high_7d": None, "sold_per_day": None, "bw_badge": None,
             "series": {"alliance": _points(s or []), "blackwater": _points(blackwater.get(i, []))}}
        if s:
            r["list_price"] = s[-1][1]
            r["net"] = net_value(r["list_price"], vendor)
            r["total_net"] = r["net"] * r["count"]
            r["change_24h"] = _change(s, dt.timedelta(days=1))
            r["change_7d"] = _change(s, dt.timedelta(days=7))
            week = _window(s, s[-1][0], 7)
            r["low_7d"], r["median_7d"], r["high_7d"] = min(week), _median(week), max(week)
            r["sold_per_day"] = sold_per_day(market, i, s[-1][0])
            r["bw_badge"] = _bw_badge(r, s, blackwater.get(i), bw_market, vendor)
        r["suggestion"], r["reason"] = suggest(r, b, s, hold, today)
        items.append(r)
    return {"prices_as_of": _iso(newest) if newest else None, "items": items}
