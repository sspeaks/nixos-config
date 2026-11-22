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
            if e.code < 500 or attempt == retries:
                raise
        except (urllib.error.URLError, TimeoutError):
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


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    fn = {"snapshot": snapshot, "news": news, "daily": daily}.get(cmd)
    if fn is None:
        sys.exit(__doc__)
    try:
        fn()
    except Exception as e:
        log(f"{cmd}: FAILED: {e!r}")
        raise
