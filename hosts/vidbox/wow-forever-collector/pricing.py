"""Price bag items from the snapshot archive and give each a Suggestion.

Spec: .scratch/inventory-dashboard/spec.md (Price rules, Suggestion rule, Hold list).
Reads the archive and writes nothing (except an optional summary cache). Stdlib only.
Money is in copper; times are UTC.

    price_bags(bags, archive_dir, hold=None, today=None, cache_dir=None) ->
      {"prices_as_of": ISO time of the newest Alliance snapshot, "items": [one per bag entry]}

    bag entry: {"item_id", "count", "vendor_price", "bound", "quest"} (bound/quest optional)
    item: {"item_id", "count", "vendor_price", "list_price", "net", "total_net",
           "change_24h", "change_7d" (fractions), "low_7d", "median_7d", "high_7d",
           "sold_per_day" (Central), "sold_per_day_lower" (Lower, for the slow-seller rule),
           "bw_badge" ("BW +N%" or None), "commodity" (on the commodities feed),
           "series": {"alliance": [{"t", "price", "qty"}], "blackwater": [...]},
           "suggestion": "Sell" | "Hold" | "Vendor" | "Keep", "reason"}
    Price fields are None for Keep items and whenever there's no data.
"""
import datetime as dt
import functools
import gzip
import json
import math
import os
from collections import namedtuple
from pathlib import Path
from zoneinfo import ZoneInfo

import pipe_list

ALLIANCE, BLACKWATER = 110, 116
GOLD = 10_000  # copper
PACIFIC = ZoneInfo("America/Los_Angeles")  # the player's day (daily bars, profiles, markers)
FEEDS = ("commodities", "auctions")  # commodities: unit_price per stack; auctions: buyout per listing
# Commodities: skip the cheapest 5% of listed units (lone low posts). The add-on's
# AuctionatorFill.lua does the same; both are tested on addon/test/skip-5pct-vectors.json.
SKIP_FRAC = 0.05
CUT = {ALLIANCE: 0.05, BLACKWATER: 0.15}
# The 24h deposit as a share of the vendor price. Listings last 2/8/24h at 5/20/60% of the
# vendor value, rounded down to the copper (checked in game 2026-11-22, edge ticket 38).
DEPOSIT_RATE_24H = 0.60
BW_BADGE_MIN = 0.10  # show "BW +N%" only when Blackwater's net beats Alliance's by >= 10%
BW_MIN_VOLUME = 0.20  # ...and Blackwater lists at least 20% as many units as Alliance
# Only snapshot pairs at most this far apart count toward sold/day. Normal pairs are 1h apart (give or
# take seconds); a 2h pair sees ~23% fewer units per hour than two 1h pairs over the same span, a 3h
# pair ~40% fewer (edge ticket 41), so a missed snapshot leaves its hours out instead of counting them low.
MAX_PAIR_GAP = dt.timedelta(minutes=75)
# The expiry filter (edge ticket 37). time_left only counts down: SHORT < 30 min, MEDIUM 30 min-2h,
# LONG 2-12h, VERY_LONG > 12h. A floor listing that vanished from VERY_LONG, or from LONG with a gap
# of at most LONG_SAFE_GAP, can't have expired; one that vanished from SHORT/MEDIUM may have.
EXPIRY_POSSIBLE = ("SHORT", "MEDIUM")
LONG_SAFE_GAP = dt.timedelta(hours=2)  # above MAX_PAIR_GAP, so today every LONG listing that vanished counts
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
    """[(auction id, item id, quantity, unit price, time_left)]; auctions without a buyout are
    skipped."""
    key = "unit_price" if feed == "commodities" else "buyout"
    out = []
    for a in json.load(gzip.open(path)).get("auctions", []):
        if a.get(key):
            out.append((a["id"], a["item"]["id"], a["quantity"], a[key], a.get("time_left")))
    return out


def _list_prices(listings, feed):
    """{item: (list price, listed units)}. Commodities skip the cheapest 5% of units; other
    items use the lowest buyout for the item ID."""
    books = {}
    for _, item, q, price, _ in listings:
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


def depth_price(book, budget):
    """The Depth price of spending `budget` copper on a book [(unit price, units)]: whole
    levels from the cheapest upward (no 5% skip), then as many whole units of the next as still
    fit. Returns (average unit price, listed): listed is the book's total value in copper when
    it holds less than the budget, else None. One unit dearer than the budget costs its price;
    an empty book is (None, 0). The same rule as backtest/dec9-buy-check/depth.py."""
    spent = units = 0
    for price, q in sorted(book):
        if spent + price * q <= budget:
            spent, units = spent + price * q, units + q
            continue
        k = (budget - spent) // price
        if units + k == 0:
            return price, None
        return (spent + price * k) / (units + k), None
    return (spent / units if units else None), (spent if spent < budget else None)


def _gone(prev, cur, gap):
    """{item: [units sold, units that may have expired]} that left the bottom of the book
    between two snapshots `gap` apart (edge tickets 14 and 37). Buys fill from the cheapest
    listing up, so an auction whose quantity dropped counts as sold. One that vanished at or
    below the item's new cheapest price counts as sold if it couldn't have expired (last seen
    VERY_LONG, or LONG with a gap of at most LONG_SAFE_GAP), and as "may have expired" if last
    seen at SHORT/MEDIUM, or at LONG over a longer gap (so Upper is every vanished floor listing:
    the measure before the expiry filter). One without a time_left counts in neither. Auctions
    vanishing above the new floor are mostly undercutters cancelling to repost, so they don't
    count."""
    now = {aid: q for aid, _, q, _, _ in cur}
    floor = {}
    for _, item, _, price, _ in cur:
        floor[item] = min(price, floor.get(item, price))
    out = {}
    for aid, item, q, price, left in prev:
        if aid in now:
            n, k = max(0, q - now[aid]), 0
        elif price > floor.get(item, math.inf):
            continue
        elif left == "VERY_LONG" or (left == "LONG" and gap <= LONG_SAFE_GAP):
            n, k = q, 0
        elif left in EXPIRY_POSSIBLE or left == "LONG":
            n, k = 0, q
        else:
            continue
        if n or k:
            v = out.setdefault(item, [0, 0])
            v[0] += n
            v[1] += k
    return out


def _listed(listings):
    """{item: [listings, listings at SHORT/MEDIUM]} in one snapshot: Central's c (edge ticket 37)."""
    out = {}
    for _, item, _, _, left in listings:
        v = out.setdefault(item, [0, 0])
        v[0] += 1
        v[1] += left in EXPIRY_POSSIBLE
    return out


# Sold per day as three figures (edge ticket 37). lower: partial fills plus vanished floor
# listings that couldn't have expired. upper: lower plus the vanished floor listings that may
# have expired (edge ticket 42 adds LONG over a gap > 2h to ticket 37's SHORT/MEDIUM). central: lower / (1 - c), capped at upper, where c is the item's share of
# listing-snapshots at SHORT/MEDIUM (Lower misses that share of sales); upper when c is 1.
# Pages show central; Turnover and Days of supply use it; the slow-seller rule uses lower.
Sold = namedtuple("Sold", "lower central upper")
NOT_SOLD = Sold(0, 0, 0)


def sold_figures(sold, maybe, listings, expiring, hours):
    """Sold (per day) from units counted over `hours` of snapshot pairs: sold (Lower's units),
    maybe (units that may have expired), listings and expiring (listing-snapshots, and those
    at SHORT/MEDIUM, in the pairs' earlier snapshots).
    Sweeps (edge ticket 40, Market dashboard ticket 06) will come out of `sold`, and so out of
    Lower and Central, and go into Upper: pass them in here and add them to upper."""
    lower, upper = 24 * sold / hours, 24 * (sold + maybe) / hours
    c = expiring / listings if listings else 0
    return Sold(lower, min(upper, lower / (1 - c)) if c < 1 else upper, upper)


# The summary cache's format. Bump it when a summary gains or changes a field, so entries
# written by an older version are recomputed. Entries from before the field existed are
# version 1 (the format they have). 2: "book" (listings and price levels per item).
# 3: "depth5" (the 5g Depth price per Commodity). 4: the expiry filter: "gone" is
# {item: [sold, may have expired]}, and "listed" (the previous snapshot's listings per item).
# 5: MAX_PAIR_GAP 3h -> 75 min ("hours", "gone" and "listed" depend on it).
CACHE_VERSION = 5
# The chart's Depth price line: the Depth price of this much gold in every snapshot. The cache
# key and the chart's label follow it; changing it needs a CACHE_VERSION bump.
DEPTH_LINE_GOLD = 5
DEPTH_LINE_KEY = f"depth{DEPTH_LINE_GOLD}"
DEPTH_LINE_LABEL = f"{DEPTH_LINE_GOLD}g Depth price"


def _depth_line_prices(listings, feed):
    """{item: DEPTH_LINE_GOLD Depth price, rounded to the copper} for a commodities snapshot;
    {} otherwise."""
    if feed != "commodities":
        return {}
    books = {}
    for _, item, q, price, _ in listings:
        books.setdefault(item, []).append((price, q))
    return {i: round(depth_price(b, DEPTH_LINE_GOLD * GOLD)[0]) for i, b in books.items()}


def _summarize(snapshot, prev_snapshot, feed, raw):
    """{"v", "prev", "hours", "prices": {item: [list price, units]},
    "gone": {item: [units sold, units that may have expired]} (_gone),
    "listed": {item: [listings, at SHORT/MEDIUM]} in the previous snapshot (pairs only),
    "book": {item: [listings, price levels]}, DEPTH_LINE_KEY: {item: that Depth price}} for one
    snapshot file; raw(path) returns a snapshot's listings."""
    listings = raw(snapshot)
    gap = _stamp(snapshot) - _stamp(prev_snapshot) if prev_snapshot is not None else None
    pair = gap is not None and gap <= MAX_PAIR_GAP
    prev = raw(prev_snapshot) if pair else None
    return {"v": CACHE_VERSION, "prev": prev_snapshot.name if prev_snapshot else None,
            "hours": gap.total_seconds() / 3600 if pair else None,
            "prices": {str(i): list(v) for i, v in _list_prices(listings, feed).items()},
            "gone": {str(i): v for i, v in _gone(prev, listings, gap).items()} if pair else {},
            "listed": {str(i): v for i, v in _listed(prev).items()} if pair else {},
            "book": {str(i): v for i, v in _book(listings).items()},
            DEPTH_LINE_KEY: {str(i): v for i, v in _depth_line_prices(listings, feed).items()}}


def _book(listings):
    """{item: [listings, distinct price levels]} in one snapshot."""
    n, levels = {}, {}
    for _, item, _, price, _ in listings:
        n[item] = n.get(item, 0) + 1
        levels.setdefault(item, set()).add(price)
    return {i: [n[i], len(levels[i])] for i in n}


def _summaries(archive, feed, house, cache_dir=None, loaded=None):
    """Yield (snapshot path, summary) per snapshot, oldest first. With cache_dir, each snapshot's
    summary is kept there, so a later run parses only new snapshots. loaded: a dict that
    keeps the last snapshots' parsed listings {path: listings}, for the caller to reuse."""
    loaded = {} if loaded is None else loaded

    def raw(path):  # keep at most the current and previous snapshot's listings in memory
        if path not in loaded:
            if len(loaded) > 1:
                loaded.pop(next(iter(loaded)))
            loaded[path] = _listings(path, feed)
        return loaded[path]

    prev_snapshot = None
    for snapshot in _snapshots(archive, feed, house):
        cached = Path(cache_dir) / feed / f"house-{house}" / f"{snapshot.name[:16]}.json.gz" if cache_dir else None
        summary = None
        if cached and cached.exists():
            summary = json.loads(gzip.decompress(cached.read_bytes()))
            if summary.get("v", 1) != CACHE_VERSION:
                summary = None  # written in another format: recompute
            elif summary["prev"] != (prev_snapshot.name if prev_snapshot else None):
                summary = None  # a snapshot arrived late, in between: recompute
        if summary is None:
            summary = _summarize(snapshot, prev_snapshot, feed, raw)
            if cached:
                cached.parent.mkdir(parents=True, exist_ok=True)
                # per process: the digest and the dashboard can both write a new snapshot's entry
                tmp = cached.with_name(f"{cached.name}.{os.getpid()}.part")
                tmp.write_bytes(gzip.compress(json.dumps(summary).encode()))
                tmp.replace(cached)
        yield snapshot, summary
        prev_snapshot = snapshot


class Market:
    """One Market's history for some items.

    series: {item: [(time, list price, units)] oldest first}
    pairs: [(time, hours, feed, {item: [units sold, may have expired]},
             {item: [listings, at SHORT/MEDIUM] in the earlier snapshot})]
           for consecutive snapshots of one feed
    feed: {item: feed}; newest: time of the newest snapshot or None
    newest_by_feed: {feed: time of that feed's newest snapshot}
    books: {feed: {"<item>": [listings, price levels]} in that feed's newest snapshot}
    depth_line: {item: [(time, DEPTH_LINE_GOLD Depth price)] oldest first} (Commodities)"""

    def __init__(self):
        self.series, self.pairs, self.feed, self.newest, self.newest_by_feed = {}, [], {}, None, {}
        self.books, self.depth_line = {}, {}
        self._newest_path = {}  # {feed: path of the newest snapshot the load read}
        self._parsed = {}       # {feed: {path: listings} parsed during the load}
        self._levels = {}       # {feed: {item: [(unit price, units)]}}, built on first use

    def levels(self, item):
        """[(unit price, units)] per listing, cheapest first, in the newest snapshot of the
        item's feed (the one the load read, so it agrees with latest() and book()), or None when
        it isn't listed there. The first call per feed parses that snapshot, unless the load
        already did."""
        if not self.latest(item):
            return None
        feed = self.feed[item]
        if feed not in self._levels:
            path = self._newest_path[feed]
            listings = self._parsed[feed].get(path)
            if listings is None:
                listings = _listings(path, feed)
            by_item = {}
            for _, i, q, price, _ in listings:
                by_item.setdefault(i, []).append((price, q))
            for v in by_item.values():
                v.sort()
            self._levels[feed] = by_item
        return self._levels[feed].get(item)

    def book(self, item):
        """(listings, distinct price levels) in the newest snapshot of the item's feed, or None
        when it isn't listed there."""
        if not self.latest(item):
            return None
        v = self.books.get(self.feed[item], {}).get(str(item))
        return tuple(v) if v else None

    def latest(self, item):
        """(time, list price, units) if the item is listed in the newest snapshot of its feed,
        else None (sold out: its last listing is stale)."""
        s = self.series.get(item)
        if s and s[-1][0] == self.newest_by_feed[self.feed[item]]:
            return s[-1]
        return None

    def sold_per_day_by(self, feed, group):
        """{key: (paired hours, {item: Sold per day})} over `feed`'s pairs of consecutive
        snapshots, grouped by key = group(the pair's later time); a None key leaves the pair out.
        Items that sold nothing in a group are absent from it. Every sold-per-day figure is
        counted here (sold_figures: Lower, Central, Upper)."""
        totals = {}
        for t, hours, f, gone, listed in self.pairs:
            key = group(t) if f == feed else None
            if key is None:
                continue
            h, units = totals.get(key, (0, {}))
            for i, (n, k) in gone.items():  # units: {item: [sold, maybe, listings, expiring]}
                u = units.setdefault(i, [0, 0, 0, 0])
                u[0] += n
                u[1] += k
            for i, (n, k) in listed.items():
                u = units.setdefault(i, [0, 0, 0, 0])
                u[2] += n
                u[3] += k
            totals[key] = (h + hours, units)
        return {k: (h, {i: sold_figures(*u, h) for i, u in units.items() if u[0] or u[1]} if h else {})
                for k, (h, units) in totals.items()}

    def sold_per_day_all(self, end, feed, days=SOLD_WINDOW_DAYS):
        """{item: Sold per day (units leaving the bottom of the book) over (end - days, end]} for
        every item of `feed`; None without a pair of consecutive snapshots in that window."""
        start = end - dt.timedelta(days=days)
        hours, rates = self.sold_per_day_by(feed, lambda t: True if start < t <= end else None).get(True, (0, {}))
        return {i: (rates.get(i, NOT_SOLD) if hours else None) for i, f in self.feed.items() if f == feed}

    def sold_per_day(self, item, end, days=SOLD_WINDOW_DAYS):
        """One item's sold_per_day_all Sold (None for an item this Market hasn't seen)."""
        feed = self.feed.get(item)
        return self.sold_per_day_all(end, feed, days).get(item) if feed else None


def load_market(archive, house, items=None, cache_dir=None, feeds=FEEDS):
    """One Market's history for `items` (all items if None) in `feeds`, as a Market."""
    m = Market()
    want = None if items is None else {str(i) for i in items}
    for feed in feeds:
        m._parsed[feed] = {}
        for path, summary in _summaries(archive, feed, house, cache_dir, m._parsed[feed]):
            t = _stamp(path)
            m._newest_path[feed] = path  # oldest first: the newest stays
            m.newest = max(t, m.newest or t)
            m.newest_by_feed[feed] = max(t, m.newest_by_feed.get(feed, t))
            m.books[feed] = summary["book"]  # oldest first: the newest snapshot's book stays
            if summary["hours"] is not None:
                m.pairs.append((t, summary["hours"], feed,
                                {int(i): v for i, v in summary["gone"].items() if want is None or i in want},
                                {int(i): v for i, v in summary["listed"].items() if want is None or i in want}))
            prices, depth_line = summary["prices"], summary[DEPTH_LINE_KEY]
            if want is not None:
                prices = {i: prices[i] for i in want & prices.keys()}
                depth_line = {i: depth_line[i] for i in want & depth_line.keys()}
            for i, v in depth_line.items():
                m.depth_line.setdefault(int(i), []).append((t, v))
            for item, (price, qty) in ((int(i), v) for i, v in prices.items()):
                m.series.setdefault(item, []).append((t, price, qty))
                m.feed[item] = feed
    for s in (*m.series.values(), *m.depth_line.values()):
        s.sort()
    return m


# ---- Hold list ---------------------------------------------------------------------------

def parse_hold_list(text):
    """`item_id | hold-until YYYY-MM-DD | reason` lines -> [(item id, date, reason)]."""
    return pipe_list.parse(text, "hold-list.txt", "item_id | hold-until YYYY-MM-DD | reason",
                           lambda f: (int(f[0]), dt.date.fromisoformat(f[1]), f[2]))


def load_hold_list():
    return parse_hold_list(HOLD_LIST.read_text()) if HOLD_LIST.exists() else []


# ---- per item ------------------------------------------------------------------------------

ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


@functools.lru_cache(maxsize=8192)  # every item shares the same few hundred snapshot times
def iso(t):
    """UTC datetime -> "2026-11-22T07:25:10Z", the one time format of the job's outputs."""
    return t.strftime(ISO_FORMAT)


@functools.lru_cache(maxsize=8192)
def from_iso(text):
    """"2026-11-22T07:25:10Z" -> UTC datetime."""
    return dt.datetime.strptime(text, ISO_FORMAT).replace(tzinfo=dt.timezone.utc)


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


def median(xs):
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def points(series):
    """A series [(time, price, units)] as JSON-ready [{"t", "price", "qty"}]."""
    return [{"t": iso(t), "price": p, "qty": q} for t, p, q in series]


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


def price_figures(history, now):
    """{"list_price", "change_24h", "change_7d" (fractions), "low_7d", "median_7d", "high_7d"}
    for a series and its Market.latest() point; all None when now is None (not listed)."""
    out = dict.fromkeys(("list_price", "change_24h", "change_7d", "low_7d", "median_7d", "high_7d"))
    if now:
        week = _window(history, now[0], 7)
        out.update(list_price=now[1], change_24h=_change(history, dt.timedelta(days=1)),
                   change_7d=_change(history, dt.timedelta(days=7)),
                   low_7d=min(week), median_7d=median(week), high_7d=max(week))
    return out


def _weekly_trend(series):
    """This week's median over the previous week's, minus 1; None without both weeks."""
    end = series[-1][0]
    this = median(_window(series, end, 7))
    prev = median(_window(series, end - dt.timedelta(days=7), 7))
    return this / prev - 1 if this and prev else None


def suggest(row, bag, series, hold, today):
    """(Suggestion, reason) for one priced bag item. The first matching rule wins."""
    if bag.get("bound"):
        return "Keep", "soulbound"
    if bag.get("quest"):
        return "Keep", "quest item"
    if row["list_price"] is None:
        return "Keep", "not listed on Alliance" if series else "no auction data"
    for item, until, why in hold:
        if item == row["item_id"] and today <= until:
            return "Hold", f"{why} (until {until.isoformat()})"
    vendor, net, spd = row["vendor_price"], row["net"], row["sold_per_day_lower"]
    if vendor and vendor >= net:
        return "Vendor", f"vendor {money(vendor)} vs {money(net)} net on Alliance"
    if (vendor and spd is not None and spd < SLOW_SELLER_PER_DAY
            and vendor >= SLOW_SELLER_VENDOR_SHARE * net):
        return "Vendor", f"slow seller ({spd:.1f}/day); vendor {money(vendor)} vs {money(net)} net"
    trend = _weekly_trend(series)
    below = 1 - row["list_price"] / row["median_7d"]
    if (below >= DIP and trend is not None and trend >= -DOWNTREND
            and series[-1][0] - series[0][0] >= DIP_HISTORY):
        return "Hold", f"{round(below * 100)}% below 7-day median"
    if trend is not None and trend < -DOWNTREND:
        return "Sell", f"falling {MINUS}{abs(round(trend * 100))}%/week"
    return "Sell", f"Alliance net {money(net)} vs vendor {money(vendor)}"


def _bw_badge(net, alliance_now, bw_now, vendor):
    """"BW +N%" when the item is listed in both Markets' latest snapshots, Blackwater lists at
    least BW_MIN_VOLUME of Alliance's units, and Blackwater's net beats Alliance's by at least
    BW_BADGE_MIN; else None. alliance_now, bw_now: Market.latest() points or None."""
    if not alliance_now or not bw_now or net <= 0:
        return None
    if bw_now[2] < BW_MIN_VOLUME * alliance_now[2]:
        return None
    gain = net_value(bw_now[1], vendor, BLACKWATER) / net - 1
    return f"BW +{math.floor(gain * 100)}%" if gain >= BW_BADGE_MIN else None


def price_bags(bags, archive, hold=None, today=None, cache_dir=None):
    """Price each bag item on the Alliance Market and give it a Suggestion (shapes in the
    module docstring). hold: [(item id, date, reason)], default collector/hold-list.txt;
    today: date for the Hold list, default today in UTC; cache_dir: optional directory for
    per-snapshot summaries, so repeated runs parse only new snapshots.

    The list price is the item's listing in the newest Alliance snapshot of its feed. An item
    missing from it has no current price (Keep, "not listed on Alliance") but keeps its history."""
    hold = load_hold_list() if hold is None else hold
    today = today or dt.datetime.now(dt.timezone.utc).date()
    ids = {bag["item_id"] for bag in bags}
    alliance = load_market(archive, ALLIANCE, ids, cache_dir)
    blackwater = load_market(archive, BLACKWATER, ids, cache_dir)
    rows = []
    for bag in bags:
        item_id, vendor = bag["item_id"], bag.get("vendor_price") or 0
        tradable = not (bag.get("bound") or bag.get("quest"))
        history = alliance.series.get(item_id, []) if tradable else []
        now = alliance.latest(item_id) if tradable else None
        row = {"item_id": item_id, "count": bag.get("count", 1), "vendor_price": vendor,
               **price_figures(history, now), "net": None, "total_net": None, "sold_per_day": None, "sold_per_day_lower": None,
               "bw_badge": None,
               "commodity": alliance.feed.get(item_id) == "commodities",
               "series": {"alliance": points(history),
                          "blackwater": points(blackwater.series.get(item_id, []))}}
        if now:
            row["net"] = net_value(row["list_price"], vendor)
            row["total_net"] = row["net"] * row["count"]
            sold = alliance.sold_per_day(item_id, now[0])
            if sold:
                row["sold_per_day"], row["sold_per_day_lower"] = sold.central, sold.lower
            row["bw_badge"] = _bw_badge(row["net"], now, blackwater.latest(item_id), vendor)
        row["suggestion"], row["reason"] = suggest(row, bag, history, hold, today)
        rows.append(row)
    return {"prices_as_of": iso(alliance.newest) if alliance.newest else None, "items": rows}


# ---- vendor prices -------------------------------------------------------------------------
# vendor/current.json.gz is written daily by collect.py's datamining job (every item's sell
# price from the Blizzard item search). Static data: a stale file is still almost always right.

def load_vendor_prices(archive):
    """{item id: vendor sell price in copper} from the archive; {} when there's no file yet."""
    path = Path(archive) / "vendor" / "current.json.gz"
    if not path.exists():
        return {}
    return {int(k): v for k, v in json.load(gzip.open(path))["sell_price"].items()}


def vendor_price(item_id, vendor_map, bag_sell=None):
    """Vendor price for an item: the vendor map first, then the bag's sellCopper, else None
    (unknown). 0 means the item can't be sold to a vendor ("no vendor price"), not unknown."""
    if item_id in vendor_map:
        return vendor_map[item_id]
    return bag_sell
