#!/usr/bin/env python3
"""Throwaway raw-data archiver for the WoW Forever AH feasibility study.

Stores raw responses only (gzipped, timestamped). Cleaning into a dataset is a
separate step. Stdlib only.

Usage:
  collect.py snapshot   # Blizzard commodities + non-commodity auctions for each Market in
                        # HOUSES; skips unchanged ones
  collect.py news       # Wowhead Forever RSS + Blizzard staff-post tracker + full text of
                        # changed Forever staff topics (run hourly)
  collect.py daily      # TSM CSVs
  collect.py datamining # Forever-range item and recipe data, plus every item's vendor price; saves only what changed (run daily)

Env / files:
  WOWF_DATA_DIR   archive root (default ~/wow-forever-data)
  WOWF_CREDS      credentials file (default $CREDENTIALS_DIRECTORY/blizzard under
                  systemd, else ~/.config/wow-forever/credentials)
                  with BLIZZARD_CLIENT_ID=... and BLIZZARD_CLIENT_SECRET=...
"""
import base64
import datetime as dt
import email.utils
import fcntl
import hashlib
import http.client
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HOUSES = {
    110: "US PvP Alliance (verified in game 2026-11-21)",
    116: "US PvP Blackwater (neutral; identified during the house check, 2026-11-21)",
}
NAMESPACE = "dynamic-forever-us"


# Feeds archived per house. "auctions" is every non-commodity listing (gear, recipes, ...),
# archived in full (no watchlist) so items found profitable later already have history.
FEEDS = {
    "commodities": "/commodities",
    "auctions": "",
}


def feed_url(house, feed):
    return (
        f"https://us.api.blizzard.com/data/wow/ruleset/1/auctions/{house}{FEEDS[feed]}"
        f"?namespace={NAMESPACE}&locale=en_US"
    )


TSM_URLS = {
    "realm-pvp-alliance": "https://public-data.tradeskillmaster.com/forever/us/realm/pvp-alliance/items.csv",
    "region-us": "https://public-data.tradeskillmaster.com/forever/us/region/items.csv",
}
TRACKER_URL = "https://us.forums.blizzard.com/en/wow/groups/blizzard-tracker/posts.json"
WOWHEAD_RSS_URL = "https://www.wowhead.com/forever/news/rss/all"
TRACKER_BACKFILL_SINCE = "2026-09-01"  # first run pages back to just before the BlizzCon announcement
# Full topic text: the tracker's excerpts stop at ~300 characters. Discourse serves a
# topic's raw Markdown here, paged by ?page=N (100+ posts per page; an empty page ends it).
TOPIC_RAW_URL = "https://us.forums.blizzard.com/en/wow/raw/{}"
# Tracker categories that are Forever-only (seen in the tracker, 2026-11-22). Posts in other
# categories (e.g. 171, the mixed news feed) count only if the topic title says "Forever".
FOREVER_CATEGORIES = {347, 352}
TOPICS_BACKFILL_SINCE = "2026-11-04"  # first run fetches Forever topics already archived since launch
TOPIC_PAGE_POSTS = 100
USER_AGENT = "wowf-price-archive/0.1 (personal research)"

# Fallbacks touch Path.home() only when needed: the systemd DynamicUser has no home.
DATA = Path(os.environ.get("WOWF_DATA_DIR") or Path.home() / "wow-forever-data")
# Under systemd LoadCredential= the secret arrives as $CREDENTIALS_DIRECTORY/blizzard.
_cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
CREDS = Path(
    os.environ.get("WOWF_CREDS")
    or (Path(_cred_dir) / "blizzard" if _cred_dir else Path.home() / ".config/wow-forever/credentials")
)
STATE = DATA / "state.json"


def log(msg):
    line = f"{dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')} {msg}"
    print(line, flush=True)
    DATA.mkdir(parents=True, exist_ok=True)
    with open(DATA / "collector.log", "a") as f:
        f.write(line + "\n")


def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def update_state(**changes):
    """Merge changes into state.json under a lock: snapshot and news timers can overlap."""
    DATA.mkdir(parents=True, exist_ok=True)
    with open(DATA / "state.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load_state()
        state.update(changes)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2))
        tmp.replace(STATE)


def utc_stamp():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def write_gz(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with gzip.open(tmp, "wb", compresslevel=6) as f:
        f.write(body)
    tmp.replace(path)


def request(url, headers=None, data=None, retries=3):
    hdrs = {"User-Agent": USER_AGENT, **(headers or {})}
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdrs, data=data)
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return 304, dict(e.headers), b""
            if (e.code < 500 and e.code != 429) or attempt == retries:
                raise
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, ConnectionError):
            if attempt == retries:
                raise
        time.sleep(5 * attempt)


def token():
    creds = {}
    for line in CREDS.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            creds[k.strip()] = v.strip()
    basic = base64.b64encode(
        f"{creds['BLIZZARD_CLIENT_ID']}:{creds['BLIZZARD_CLIENT_SECRET']}".encode()
    ).decode()
    _, _, body = request(
        "https://oauth.battle.net/token",
        headers={"Authorization": f"Basic {basic}"},
        data=b"grant_type=client_credentials",
    )
    return json.loads(body)["access_token"]


def snapshot():
    state = load_state()
    auth = f"Bearer {token()}"
    failures = 0
    for feed in FEEDS:
        for house in HOUSES:
            try:
                snapshot_house(house, feed, auth, state)
            except Exception as e:  # one feed failing (e.g. during maintenance) must not block the others
                failures += 1
                log(f"snapshot: {feed} house-{house} FAILED: {e!r}")
    if failures:
        sys.exit(1)


def snapshot_house(house, feed, auth, state):
    key = f"{feed}_last_modified_{house}"
    # house 110 commodities used an unsuffixed key before Blackwater was added
    prev = state.get(key) or (
        state.get("commodities_last_modified") if (feed, house) == ("commodities", 110) else None
    )
    headers = {"Authorization": auth}
    if prev:
        headers["If-Modified-Since"] = prev
    status, resp_headers, body = request(feed_url(house, feed), headers=headers)
    if status == 304:
        log(f"snapshot: {feed} house-{house} unchanged since {prev}")
        return
    lm = resp_headers.get("Last-Modified") or resp_headers.get("last-modified")
    stamp = email.utils.parsedate_to_datetime(lm) if lm else dt.datetime.now(dt.timezone.utc)
    n = len(json.loads(body).get("auctions", []))  # also validates JSON before saving
    path = (
        DATA / "blizzard" / feed / f"house-{house}"
        / stamp.strftime("%Y/%m/%d") / f"{stamp.strftime('%Y%m%dT%H%M%SZ')}.json.gz"
    )
    if path.exists():
        log(f"snapshot: {path.name} already archived")
    else:
        write_gz(path, body)
        log(f"snapshot: saved {path.relative_to(DATA)} ({n} listings, {len(body)} bytes)")
    update_state(**{key: lm})


def daily():
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    failures = 0
    for name, url in TSM_URLS.items():
        try:
            _, _, body = request(url)
            write_gz(DATA / "tsm" / name / f"{today}.csv.gz", body)
            log(f"daily: tsm {name} saved ({len(body)} bytes)")
        except Exception as e:  # keep going; one source failing must not block the others
            failures += 1
            log(f"daily: tsm {name} FAILED: {e!r}")
    if failures:
        sys.exit(1)


def news():
    """Hourly: Wowhead keeps only ~5 days of RSS, and the Event study needs hour-level timing."""
    stamp = utc_stamp()
    failures = 0
    try:
        wowhead_rss(stamp)
    except Exception as e:
        failures += 1
        log(f"news: wowhead rss FAILED: {e!r}")
    new_posts = []
    try:
        new_posts = tracker(stamp)
    except Exception as e:
        failures += 1
        log(f"news: blizzard tracker FAILED: {e!r}")
    try:
        failures += staff_topics(stamp, new_posts)
    except Exception as e:
        failures += 1
        log(f"news: staff topics FAILED: {e!r}")
    if failures:
        sys.exit(1)


def wowhead_rss(stamp):
    _, _, body = request(WOWHEAD_RSS_URL)
    digest = hashlib.sha256(body).hexdigest()
    if digest == load_state().get("wowhead_rss_sha256"):
        log("news: wowhead rss unchanged")
        return
    write_gz(DATA / "wowhead-rss" / f"{stamp}.xml.gz", body)
    update_state(wowhead_rss_sha256=digest)
    log(f"news: wowhead rss saved ({len(body)} bytes)")


def tracker(stamp):
    """Page back through staff posts until we reach ones already archived (or the backfill date)."""
    state = load_state()
    seen_max = state.get("tracker_max_post_id", 0)
    pages, before, newest = [], None, seen_max
    while True:
        url = TRACKER_URL + (f"?before_post_id={before}" if before else "")
        _, _, body = request(url)
        posts = json.loads(body).get("posts", [])
        if not posts:
            break
        pages.append(json.loads(body))
        ids = [p["id"] for p in posts]
        newest = max(newest, *ids)
        oldest = min(posts, key=lambda p: p["id"])
        if min(ids) <= seen_max or (not seen_max and oldest["created_at"][:10] < TRACKER_BACKFILL_SINCE):
            break
        before = min(ids)
        time.sleep(1)
    if newest == seen_max:
        log(f"news: blizzard tracker has no new posts (max post id {newest})")
        return []
    write_gz(DATA / "blizzard-tracker" / f"{stamp}.json.gz", json.dumps(pages).encode())
    update_state(tracker_max_post_id=newest)
    log(f"news: blizzard tracker saved ({len(pages)} pages, max post id {newest})")
    return [p for page in pages for p in page["posts"] if p["id"] > seen_max]


def is_forever(post):
    return int(post.get("category_id") or 0) in FOREVER_CATEGORIES or "forever" in post["topic_title"].lower()


def is_hotfix_thread(post):
    return int(post.get("category_id") or 0) in FOREVER_CATEGORIES and "hotfix" in post["topic_title"].lower()


def archived_posts(since):
    posts = {}
    for f in sorted((DATA / "blizzard-tracker").glob("*.json.gz")):
        for page in json.loads(gzip.open(f).read()):
            for p in page.get("posts", []):
                if p["created_at"][:10] >= since:
                    posts[p["id"]] = p
    return list(posts.values())


def fetch_topic(topic_id):
    parts, page = [], 1
    while True:
        _, _, body = request(TOPIC_RAW_URL.format(topic_id) + (f"?page={page}" if page > 1 else ""))
        if not body.strip():
            break
        parts.append(body)
        n_posts = len(re.findall(rb"^.+ \| \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC \| #\d+$", body, re.M))
        if n_posts < TOPIC_PAGE_POSTS:
            break
        page += 1
        time.sleep(2)
    return b"\n".join(parts)


def staff_topics(stamp, new_posts):
    """Save the full text of each Forever staff topic with a new post, plus the current hotfix
    thread every hour (its first post is edited in place, which the tracker doesn't show).
    A new timestamped copy is written only when the text changed. Returns the failure count."""
    state = load_state()
    hashes = dict(state.get("topic_sha256", {}))
    hotfix = state.get("hotfix_topic_id")
    if "topic_sha256" not in state:  # first run: backfill topics the archive already knows
        new_posts = archived_posts(TOPICS_BACKFILL_SINCE) + new_posts
    wanted = dict(state.get("topic_retry", {}))  # topics whose fetch failed last time
    for p in sorted(new_posts, key=lambda p: p["id"]):
        if is_forever(p):
            wanted[str(p["topic_id"])] = p["topic_title"]
        if is_hotfix_thread(p):
            hotfix = str(p["topic_id"])
    if hotfix:
        wanted.setdefault(hotfix, "current hotfix thread")
    retry = {}
    for i, (tid, title) in enumerate(wanted.items()):
        if i:
            time.sleep(2)  # the forum rate-limits quickly
        try:
            body = fetch_topic(tid)
        except Exception as e:
            retry[str(tid)] = title
            log(f"news: staff topic {tid} ({title}) FAILED: {e!r}")
            continue
        digest = hashlib.sha256(body).hexdigest()
        if digest == hashes.get(str(tid)):
            log(f"news: staff topic {tid} unchanged")
            continue
        path = DATA / "blizzard-topics" / str(tid) / f"{stamp}.md.gz"
        write_gz(path, body)
        hashes[str(tid)] = digest
        log(f"news: saved {path.relative_to(DATA)} ({title}, {len(body)} bytes)")
    update_state(topic_sha256=hashes, hotfix_topic_id=hotfix, topic_retry=retry)
    return len(retry)


# ---- datamining watch ----------------------------------------------------------------------
# The static namespace holds the whole Classic item table, so presence alone means nothing
# (ticket "What does each Forever content phase change for Commodities?"). We watch what does:
# Forever-range items (IDs >= 240,000) with their descriptions, every profession recipe, the
# recipe outputs that still 404 (hidden until Blizzard publishes them), and the data build.

STATIC_NS = "static-forever-us"
API = "https://us.api.blizzard.com"
FOREVER_ITEM_MIN = 240_000
DM_THREADS = 8
DM_DIR = "datamining"
STRIP_KEYS = {"key", "_links", "media"}  # hrefs embed the build, so they'd show as changes


def strip(obj):
    if isinstance(obj, dict):
        return {k: strip(v) for k, v in obj.items() if k not in STRIP_KEYS}
    if isinstance(obj, list):
        return [strip(v) for v in obj]
    return obj


def flatten(obj, prefix=""):
    """{'a': {'b': 1}, 'c': [x, y]} -> {'a.b': 1, 'c.0': x, 'c.1': y}; leaves only."""
    if isinstance(obj, dict) and obj:
        out = {}
        for k, v in obj.items():
            out.update(flatten(v, f"{prefix}{k}."))
        return out
    if isinstance(obj, list) and obj:
        out = {}
        for i, v in enumerate(obj):
            out.update(flatten(v, f"{prefix}{i}."))
        return out
    return {prefix[:-1]: obj}


def diff_section(old, new):
    """Diff two {id: record} maps. Changed records list only the leaf paths that changed."""
    added = {k: new[k] for k in new.keys() - old.keys()}
    removed = {k: old[k] for k in old.keys() - new.keys()}
    changed = {}
    for k in old.keys() & new.keys():
        if old[k] == new[k]:
            continue
        a, b = flatten(old[k]), flatten(new[k])
        changed[k] = {p: [a.get(p), b.get(p)] for p in sorted(a.keys() | b.keys()) if a.get(p) != b.get(p)}
    return {"added": added, "removed": removed, "changed": changed}


def diff_snapshots(old, new):
    """None when nothing changed, else {build: [old, new], <section>: {added, removed, changed}}."""
    out = {"build": [old.get("build"), new["build"]]}
    any_change = old.get("build") != new["build"]
    for sec in ("items", "recipes"):
        d = diff_section(old.get(sec, {}), new[sec])
        out[sec] = d
        any_change |= any(d.values())
    hidden_old, hidden_new = set(old.get("hidden_items", [])), set(new["hidden_items"])
    out["hidden_items"] = {"now_published": sorted(hidden_old - hidden_new, key=int),
                           "newly_hidden": sorted(hidden_new - hidden_old, key=int)}
    any_change |= any(out["hidden_items"].values())
    return out if any_change else None


def static_get(path, auth):
    """(status, headers, json or None). 404 is an answer here (hidden item), not an error."""
    sep = "&" if "?" in path else "?"
    try:
        status, headers, body = request(f"{API}{path}{sep}namespace={STATIC_NS}&locale=en_US",
                                        headers={"Authorization": auth})
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return 404, dict(e.headers), None
        raise
    return status, headers, json.loads(body)


def fetch_all(paths, auth):
    """Fetch many static paths in parallel; any non-404 failure raises (so no false 'removed')."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(DM_THREADS) as pool:
        return dict(zip(paths, pool.map(lambda p: static_get(p, auth)[2], paths)))


def datamining_snapshot(auth):
    # Build number, from the namespace the API resolves "static-forever-us" to.
    _, headers, index = static_get("/data/wow/profession/index", auth)
    build = {k.lower(): v for k, v in headers.items()}.get("battlenet-namespace")

    # Recipes: profession -> skill tiers -> categories -> recipe details.
    profs = fetch_all([f"/data/wow/profession/{p['id']}" for p in index["professions"]], auth)
    tiers = [(p["name"], t["id"], f"/data/wow/profession/{p['id']}/skill-tier/{t['id']}")
             for p in profs.values() for t in p.get("skill_tiers", [])]
    tier_data = fetch_all([path for *_, path in tiers], auth)
    where = {}
    for prof, _, path in tiers:
        for cat in tier_data[path].get("categories", []):
            for r in cat.get("recipes", []):
                where[r["id"]] = (prof, tier_data[path].get("name"), cat.get("name"))
    rdata = fetch_all([f"/data/wow/recipe/{rid}" for rid in sorted(where)], auth)
    recipes = {}
    for rid in sorted(where):
        r = rdata[f"/data/wow/recipe/{rid}"]
        if r is None:
            continue
        prof, tier, cat = where[rid]
        recipes[str(rid)] = {"profession": prof, "tier": tier, "category": cat, **strip(r)}

    # Items: everything the search finds from FOREVER_ITEM_MIN up (paged by id; pages cap at
    # 1000), plus Forever-range recipe outputs, which the search misses while they're hidden.
    ids, lo = set(), FOREVER_ITEM_MIN
    while True:
        _, _, page = static_get(f"/data/wow/search/item?id=[{lo},]&orderby=id&_pageSize=1000&_page=1", auth)
        res = page.get("results", [])
        ids |= {x["data"]["id"] for x in res}
        if len(res) < 1000:
            break
        lo = res[-1]["data"]["id"] + 1
    for r in recipes.values():
        for side in ("crafted_item", "alliance_crafted_item", "horde_crafted_item"):
            i = (r.get(side) or {}).get("id")
            if i and i >= FOREVER_ITEM_MIN:
                ids.add(i)
    idata = fetch_all([f"/data/wow/item/{i}" for i in sorted(ids)], auth)
    items, hidden = {}, []
    for i in sorted(ids):
        d = idata[f"/data/wow/item/{i}"]
        if d is None:
            hidden.append(str(i))
        else:
            items[str(i)] = strip(d)
    return {"build": build, "items": items, "recipes": recipes, "hidden_items": hidden}


# ---- vendor prices ----------------------------------------------------------------------------
# Every item's vendor sell price, from the same item search over all IDs (about 18 pages a day).
# Kept apart from datamining/ so the full item records stay limited to the Forever range.
# Research: .scratch/market-dashboard/vendor-prices-research.md.

VENDOR_DIR = "vendor"
SEARCH_PAGE = 1000


def vendor_prices(auth):
    """(build, {"<id>": sell price in copper}) for every item the search finds. Pages by id,
    since pageCount is capped; a short page is the last one."""
    prices, build, lo = {}, None, 1
    while True:
        _, headers, page = static_get(
            f"/data/wow/search/item?id=[{lo},]&orderby=id&_pageSize={SEARCH_PAGE}&_page=1", auth)
        build = build or {k.lower(): v for k, v in headers.items()}.get("battlenet-namespace")
        res = page.get("results", [])
        for x in res:
            prices[str(x["data"]["id"])] = x["data"].get("sell_price", 0)
        if len(res) < SEARCH_PAGE:
            return build, prices
        lo = res[-1]["data"]["id"] + 1


def save_vendor(build, prices, stamp):
    """Rewrite vendor/current.json.gz only when the build or a price changed; log price changes
    (including added and removed items, as None) to vendor/changes/<stamp>.json.gz. Returns a
    one-line summary."""
    base = DATA / VENDOR_DIR
    cur = base / "current.json.gz"
    old = json.loads(gzip.open(cur).read()) if cur.exists() else None
    old_prices = old["sell_price"] if old else {}
    changes = {k: [old_prices.get(k), prices.get(k)] for k in old_prices.keys() | prices.keys()
               if old_prices.get(k) != prices.get(k)}
    if old and not changes and old.get("build") == build:
        return f"no change ({len(prices)} items, build {build})"
    if old and changes:
        write_gz(base / "changes" / f"{stamp}.json.gz", json.dumps(changes, sort_keys=True).encode())
    body = {"build": build, "stamp": stamp, "sell_price": prices}
    write_gz(cur, json.dumps(body, sort_keys=True).encode())
    if not old:
        return f"saved ({len(prices)} items, build {build})"
    return f"{len(changes)} price changes ({len(prices)} items, build {old.get('build')} -> {build})"


def datamining():
    """The daily static-data job: the datamining watch and the vendor price map. Each saves on its
    own; a failure in one is logged and re-raised only after the other has run."""
    stamp, auth = utc_stamp(), f"Bearer {token()}"
    error = None
    for name, job in (("datamining", save_datamining), ("vendor", save_vendor_prices)):
        try:
            job(stamp, auth)
        except Exception as e:
            log(f"{name}: FAILED: {e!r}")
            error = error or e
    if error:
        raise error


def save_vendor_prices(stamp, auth):
    build, prices = vendor_prices(auth)
    log(f"vendor: {save_vendor(build, prices, stamp)}")


def save_datamining(stamp, auth):
    new = datamining_snapshot(auth)
    base = DATA / DM_DIR
    cur = base / "current.json.gz"
    summary = (f"build {new['build']}, {len(new['items'])} items >= {FOREVER_ITEM_MIN}, "
               f"{len(new['recipes'])} recipes, {len(new['hidden_items'])} hidden outputs")
    body = json.dumps(new, sort_keys=True).encode()
    if not cur.exists():
        write_gz(base / "baseline" / f"{stamp}.json.gz", body)
        write_gz(cur, body)
        log(f"datamining: baseline saved ({summary})")
        return
    d = diff_snapshots(json.loads(gzip.open(cur).read()), new)
    if d is None:
        log(f"datamining: no change ({summary})")
        return
    d["stamp"] = stamp
    write_gz(base / "diffs" / f"{stamp}.json.gz", json.dumps(d, sort_keys=True).encode())
    write_gz(cur, body)
    counts = ", ".join(f"{s} +{len(d[s]['added'])}/-{len(d[s]['removed'])}/~{len(d[s]['changed'])}"
                       for s in ("items", "recipes"))
    log(f"datamining: diff saved ({counts}; now published {len(d['hidden_items']['now_published'])}; "
        f"build {d['build'][0]} -> {d['build'][1]}; {summary})")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    fn = {"snapshot": snapshot, "news": news, "daily": daily, "datamining": datamining}.get(cmd)
    if fn is None:
        sys.exit(__doc__)
    try:
        fn()
    except Exception as e:
        log(f"{cmd}: FAILED: {e!r}")
        raise
