#!/usr/bin/env python3
"""Scheduled news digest for the WoW Forever AH study (ticket "Schedule the news digest").

Run hourly. It writes a digest only when one is due:
  - daily:  the first run at or after 07:00 Pacific with no daily digest yet that PT day;
  - hotfix: the collector saved a new copy of the current hotfix thread since the last digest.
A due digest reads the archive since the previous digest (at most 3 days back), asks
`claude -p` for the digest (prompt: digest_prompt.md), saves it permanently, and sends a push.

Usage:
  digest.py            # run if due
  digest.py --force    # run now as "manual"
  digest.py --inputs   # print the inputs file for the default window and exit (no Claude)

Env / files:
  WOWF_DATA_DIR    archive root (default ~/wow-forever-data)
  WOWF_DIGEST_ENV  env-style secret file (default $CREDENTIALS_DIRECTORY/digest) with
                   CLAUDE_CODE_OAUTH_TOKEN=... and NTFY_TOPIC=...
  WOWF_CLAUDE      claude binary (default "claude")

Output: <data>/digests/<YYYYMMDDTHHMMSSZ>-<reason>.md plus -inputs.md.gz; state in
<data>/digest-state.json. Stdlib only.
"""
import collections
import datetime as dt
import gzip
import html
import json
import os
import re
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DATA = Path(os.environ.get("WOWF_DATA_DIR") or Path.home() / "wow-forever-data")
_cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
SECRETS = Path(
    os.environ.get("WOWF_DIGEST_ENV")
    or (Path(_cred_dir) / "digest" if _cred_dir else Path.home() / ".config/wow-forever/digest")
)
CLAUDE = os.environ.get("WOWF_CLAUDE", "claude")
PROMPT = Path(__file__).with_name("digest_prompt.md")
OUT = DATA / "digests"
STATE = DATA / "digest-state.json"

PT = ZoneInfo("America/Los_Angeles")
DAILY_AT_PT = 7  # hour; ready before the first 08:00 PT login
HOUSE = 110
DEPTH_UNITS = 20
MAX_WINDOW = dt.timedelta(days=3)
DEFAULT_WINDOW = dt.timedelta(days=1)
NEW_TOPIC_CHARS = 40_000  # cap on one staff post's text
# Tagged, not dropped: Claude lists them as filtered. Both feeds mix retail news in.
RETAIL = re.compile(r"12\.\d+\.\d+|Talebound|Midnight|D&D|Anniversary Celebration|Season \d|Kino'jan", re.I)
NTFY = "https://ntfy.sh/"


def now():
    return dt.datetime.now(dt.timezone.utc)


def stamp_of(t):
    return t.strftime("%Y%m%dT%H%M%SZ")


def parse_stamp(s):
    return dt.datetime.strptime(s[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)


def log(msg):
    line = f"{now().isoformat(timespec='seconds')} digest: {msg}"
    print(line, flush=True)
    DATA.mkdir(parents=True, exist_ok=True)
    with open(DATA / "collector.log", "a") as f:
        f.write(line + "\n")


def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE)


def secrets():
    out = {}
    for line in SECRETS.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


# ---- when is a digest due ------------------------------------------------------------------


def hotfix_copies():
    tid = json.loads((DATA / "state.json").read_text()).get("hotfix_topic_id")
    return sorted((DATA / "blizzard-topics" / str(tid)).glob("*.md.gz")) if tid else []


def due(state, t):
    """Return the reason a digest is due, or None."""
    local = t.astimezone(PT)
    if local.hour >= DAILY_AT_PT and state.get("last_daily_pt_date") != local.date().isoformat():
        return "daily"
    copies = hotfix_copies()
    if copies and copies[-1].name != state.get("last_hotfix_copy"):
        return "hotfix"
    return None


# ---- inputs --------------------------------------------------------------------------------


def wowhead(since):
    files = sorted((DATA / "wowhead-rss").glob("*.xml.gz"))
    if not files:
        return ["_No Wowhead RSS archived._"]
    out = []
    for it in ET.fromstring(gzip.open(files[-1]).read()).iter("item"):  # the feed keeps ~5 days
        when = parsedate_to_datetime(it.findtext("pubDate"))
        if when < since:
            continue
        title = it.findtext("title")
        desc = " ".join(re.sub("<[^>]+>", " ", html.unescape(it.findtext("description") or "")).split())
        tag = " [RETAIL, skip]" if RETAIL.search(title) else ""
        out.append(f"- {when.astimezone(dt.timezone.utc):%Y-%m-%d %H:%MZ} | **{title}**{tag}\n"
                   f"  {desc.replace('Continue reading »', '').strip()}\n  {it.findtext('link')}")
    return out or ["_No new Wowhead articles in the window._"]


def tracker_posts(since):
    posts = {}
    for f in sorted((DATA / "blizzard-tracker").glob("*.json.gz")):
        for page in json.loads(gzip.open(f).read()):
            for p in page.get("posts", []):
                if dt.datetime.fromisoformat(p["created_at"].replace("Z", "+00:00")) >= since:
                    posts[p["id"]] = p
    out = []
    for p in sorted(posts.values(), key=lambda p: p["created_at"], reverse=True):
        tag = " [RETAIL, skip]" if RETAIL.search(p["topic_title"]) else ""
        ex = " ".join(re.sub("<[^>]+>", " ", html.unescape(p.get("excerpt") or "")).split())
        out.append(f"- {p['created_at'][:16]}Z {p['username']} | **{p['topic_title']}** "
                   f"(topic {p['topic_id']}, category {p.get('category_id')}){tag}\n  {ex[:400]}")
    return out or ["_No new staff posts in the window._"]


POST_HEAD = re.compile(r"^(.+?) \| (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC \| #(\d+)$", re.M)


def posts_of(text):
    """Split a raw topic into {post number: (username, created UTC, body)}."""
    heads = list(POST_HEAD.finditer(text))
    out = {}
    for h, nxt in zip(heads, heads[1:] + [None]):
        body = text[h.end():nxt.start() if nxt else len(text)].strip()
        when = dt.datetime.strptime(h[2], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
        out[int(h[3])] = (h[1], when, body)
    return out


def tracker_index():
    """Staff usernames and topic titles seen in the tracker archive."""
    staff, titles = set(), {}
    for f in sorted((DATA / "blizzard-tracker").glob("*.json.gz")):
        for page in json.loads(gzip.open(f).read()):
            for p in page.get("posts", []):
                staff.add(p["username"])
                titles[str(p["topic_id"])] = p["topic_title"]
    return staff, titles


def topic_changes(since):
    """Staff posts in Forever topics saved since `since`: posts that are new since the last copy
    before `since` (or, with no earlier copy, created in the window), and for posts edited in
    place (the hotfix thread's first post) only the lines added. Player replies are left out."""
    staff, titles = tracker_index()
    out = []
    for d in sorted((DATA / "blizzard-topics").glob("*")):
        copies = sorted(d.glob("*.md.gz"))
        newer = [c for c in copies if parse_stamp(c.name) >= since]
        if not newer:
            continue
        # Baseline: the last copy before the window; failing that, the first copy in it (so edits
        # after a topic's first archived copy still show).
        older = [c for c in copies if parse_stamp(c.name) < since]
        base = older[-1] if older else (newer[0] if len(newer) > 1 else None)
        now_posts = posts_of(gzip.open(newer[-1]).read().decode(errors="replace"))
        old_posts = posts_of(gzip.open(base).read().decode(errors="replace")) if base else {}
        parts = []
        for n, (user, when, body) in sorted(now_posts.items()):
            if user not in staff:
                continue
            if n in old_posts and when < since:
                if old_posts[n][2] == body:
                    continue
                before = set(old_posts[n][2].splitlines())
                added = "\n".join(l for l in body.splitlines() if l not in before).strip()
                if added:
                    parts.append(f"#### Post #{n} by {user} (edited; lines added)\n\n{added}")
            elif n not in old_posts and base or when >= since:
                if len(body) > NEW_TOPIC_CHARS:
                    body = body[:NEW_TOPIC_CHARS] + "\n\n[... cut]"
                parts.append(f"#### Post #{n} by {user}, {when:%Y-%m-%d %H:%MZ}\n\n{body}")
        if parts:
            out.append(f"### {titles.get(d.name, '?')} (topic {d.name})\n\n" + "\n\n".join(parts) + "\n")
    return out or ["_No new or edited staff posts in Forever topics in the window._"]


def names():
    files = sorted((DATA / "tsm" / "realm-pvp-alliance").glob("*.csv.gz"))
    out = {}
    if files:
        for line in gzip.open(files[-1], "rt").read().splitlines()[1:]:
            i, n = line.split(",")[:2]
            out[int(i)] = n
    return out


def book(f):
    b = collections.defaultdict(list)
    for a in json.loads(gzip.open(f).read())["auctions"]:
        b[a["item"]["id"]].append((a["unit_price"], a["quantity"]))
    return b


def depth(rows, n=DEPTH_UNITS):
    need, cost = n, 0
    for p, q in sorted(rows):
        take = min(q, need)
        cost += take * p
        need -= take
        if not need:
            break
    return round(cost / (n - need) / 1e4, 4) if need < n else None


def price_table(since):
    snaps = sorted((DATA / "blizzard" / "commodities" / f"house-{HOUSE}").glob("*/*/*/*.json.gz"))
    if not snaps:
        return ["_No commodity snapshots archived._"]
    start = [s for s in snaps if parse_stamp(s.name) <= since] or snaps[:1]
    a_f, b_f = start[-1], snaps[-1]
    first, last, nm = book(a_f), book(b_f), names()
    out = [f"House {HOUSE}, snapshot {a_f.name[:16]} -> {b_f.name[:16]}. "
           f"id | name | Depth price for {DEPTH_UNITS} units, first -> last (g) | units listed first -> last\n"]
    for i in sorted(set(first) | set(last)):
        ua, ub = sum(q for _, q in first.get(i, [])), sum(q for _, q in last.get(i, []))
        out.append(f"{i} | {nm.get(i, '?')} | {depth(first.get(i, []))} -> {depth(last.get(i, []))} | {ua} -> {ub}")
    return out


def build_inputs(since, until, reason):
    parts = [
        f"# Digest inputs ({reason}): {since:%Y-%m-%d %H:%MZ} -> {until:%Y-%m-%d %H:%MZ}\n",
        "## Wowhead Forever RSS (headline and one sentence per article)\n", *wowhead(since),
        "\n## Blizzard staff posts (tracker excerpts, ~300 characters)\n", *tracker_posts(since),
        "\n## Full text of new or edited staff posts in Forever topics\n", *topic_changes(since),
        "\n## Commodity price table\n", *price_table(since),
    ]
    return "\n".join(parts) + "\n"


# ---- run -----------------------------------------------------------------------------------


def ask_claude(inputs, token):
    env = {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": token}
    r = subprocess.run(
        [CLAUDE, "-p", "--model", "opus", "--tools", "", "--no-session-persistence",
         "--system-prompt-file", str(PROMPT),
         "Write the digest from these inputs (provided on stdin)."],
        input=inputs, capture_output=True, text=True, env=env, timeout=900,
    )
    if r.returncode or not r.stdout.strip():
        raise RuntimeError(f"claude exited {r.returncode}: {(r.stderr or r.stdout)[-500:]}")
    return r.stdout.strip()


def push_text(digest):
    """Headline plus one line per call: '<Commodity> <direction>: <act>'."""
    head = next((l[5:].strip() for l in digest.splitlines() if l.startswith("PUSH:")), "")
    calls, in_calls = [], False
    for l in digest.splitlines():
        if l.startswith("## "):
            in_calls = l.strip() == "## Calls"
        elif in_calls and l.startswith("|") and not re.match(r"\|\s*(#|-)", l):
            c = [x.strip().replace("**", "") for x in l.strip("|").split("|")]
            if len(c) >= 7:
                calls.append(f"• {c[1]} {c[2]}: {c[6]}")
    body = "\n".join([head, *calls]) if calls else head + "\n(no calls)"
    return body.encode()[:3900].decode(errors="ignore")


def push(topic, title, body, tags="moneybag"):
    req = urllib.request.Request(
        NTFY + topic, data=body.encode(), method="POST",
        headers={"Title": title, "Tags": tags, "User-Agent": "wowf-digest/0.1"},
    )
    urllib.request.urlopen(req, timeout=30).read()


def run(reason, state):
    t = now()
    last = state.get("last_digest_at")
    since = max(parse_stamp(last), t - MAX_WINDOW) if last else t - DEFAULT_WINDOW
    inputs = build_inputs(since, t, reason)
    sec = secrets()
    stamp = stamp_of(t)
    OUT.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT / f"{stamp}-{reason}-inputs.md.gz", "wt") as f:
        f.write(inputs)
    try:
        digest = ask_claude(inputs, sec["CLAUDE_CODE_OAUTH_TOKEN"])
    except Exception as e:
        log(f"{reason} FAILED: {e!r}")
        push(sec["NTFY_TOPIC"], "WoW digest FAILED", f"{reason} digest at {stamp}: {e}"[:3900], "warning")
        raise
    path = OUT / f"{stamp}-{reason}.md"
    path.write_text(digest + "\n")
    copies = hotfix_copies()
    state.update(last_digest_at=stamp, last_hotfix_copy=copies[-1].name if copies else None)
    if reason == "daily":
        state["last_daily_pt_date"] = t.astimezone(PT).date().isoformat()
    save_state(state)
    log(f"{reason} saved {path.relative_to(DATA)} (inputs {len(inputs)} chars, window from {stamp_of(since)})")
    title = {"daily": "WoW daily digest", "hotfix": "WoW hotfix digest"}.get(reason, "WoW digest")
    push(sec["NTFY_TOPIC"], f"{title} {t.astimezone(PT):%a %H:%M} PT", push_text(digest))


def main():
    state = load_state()
    if "--inputs" in sys.argv:
        t = now()
        print(build_inputs(t - DEFAULT_WINDOW, t, "preview"))
        return
    if "--force" in sys.argv:
        return run("manual", state)
    if not state:  # first run: don't call the existing hotfix copy "new"
        copies = hotfix_copies()
        state["last_hotfix_copy"] = copies[-1].name if copies else None
        save_state(state)
    reason = due(state, now())
    if reason:
        run(reason, state)
    else:
        print("digest: nothing due", flush=True)


if __name__ == "__main__":
    main()
