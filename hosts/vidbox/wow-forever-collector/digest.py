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
  digest.py --try F [PLAN]
                       # run the real prompt on a saved inputs file F and print the digest
                       # and its push text (no state, no save, no push); uses claude's own login.
                       # PLAN, a plan.json: the push's dip line (without it, the push has none)

The digest's "Dipped now" section is the trade plan's (plans/latest.json, plan.py), put into the
inputs and from there into the digest as is, after the Calls: Claude never restates its figures.
The push's dip line comes from the same plan's data (plan.dip_row, as the Market pages use).

Env / files:
  WOWF_DATA_DIR    archive root (default ~/wow-forever-data)
  WOWF_DIGEST_ENV  env-style secret file (default $CREDENTIALS_DIRECTORY/digest) with
                   CLAUDE_CODE_OAUTH_TOKEN=... and NTFY_TOPIC=...
  WOWF_CLAUDE      claude binary (default "claude")

Output: <data>/digests/<YYYYMMDDTHHMMSSZ>-<reason>.md plus -inputs.md.gz; state in
<data>/digest-state.json. Stdlib only.
"""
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

import market
import plan
import pricing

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
TABLE_BASELINE = dt.timedelta(days=7)  # the price table's median / low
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
    """{item id: name} from the newest TSM realm CSV (one reader for the digest and the Market)."""
    return market.names(DATA)


def _g(copper):
    return None if copper is None else round(copper / 1e4, 4)


def price_table(since):
    """One line per Commodity: the 5g Depth price at the window's first and last snapshot, its
    7-day median and low (so a cleared cheap end and the recovery after it don't read as a
    trend), and units listed first -> fewest in the window -> last."""
    m = pricing.load_market(DATA, HOUSE, cache_dir=DATA / "pricing-cache", feeds=("commodities",))
    times = sorted({t for s in m.series.values() for t, _, _ in s})
    if not times:
        return ["_No commodity snapshots archived._"]
    t0 = ([t for t in times if t <= since] or times[:1])[-1]
    end = times[-1]
    window = [t for t in times if t >= t0]
    week = end - TABLE_BASELINE
    nm = names()
    out = [f"House {HOUSE}, snapshot {stamp_of(t0)} -> {stamp_of(end)}. "
           f"id | name | {pricing.DEPTH_LINE_LABEL}, first -> last (g) | 7-day median / low of it (g) "
           "| units listed first -> fewest in the window -> last\n"]
    for i in sorted(m.series):
        dl = dict(m.depth_line.get(i, []))
        units = {t: q for t, _, q in m.series[i]}
        wk = [v for t, v in m.depth_line.get(i, []) if t > week]
        if not wk and t0 not in units and end not in units:
            continue  # not listed this week
        med = _g(pricing.median(wk)) if wk else None
        low = _g(min(wk)) if wk else None
        out.append(f"{i} | {nm.get(i, '?')} | {_g(dl.get(t0))} -> {_g(dl.get(end))} | {med} / {low} | "
                   f"{units.get(t0, 0)} -> {min(units.get(t, 0) for t in window)} -> {units.get(end, 0)}")
    return out


def dipped_now(p):
    """The Dipped now section's lines from a plan (plan.py's plan.json), its figures as the plan
    gives them: the digest quotes the plan and computes none of its own (edge ticket 44)."""
    if p is None:
        return ["No trade plan yet."]
    when = f"trade plan as of {plan.as_of(p):%a %b %d %H:%M} PT"
    if not p["dips"]:
        return [f"Nothing dipped ({when})."]
    rows = [f"{n}. **{d['name']}** ({d['item']}): {_dip_text(d, p)}"
            for n, d in enumerate(p["dips"][:plan.DIPS_SHOWN], 1)]
    more = len(p["dips"]) - plan.DIPS_SHOWN
    if more > 0:
        rows.append(f"{more} more dipped: `plan.py --print` or /trade-plan for all {len(p['dips'])}.")
    return rows + ["", f"Odds so far ({when}): {plan.odds_line(p['odds'])}"]


def _dip_text(d, p):
    act, now_ = plan.dip_row(d, p)
    return f"{act} ({now_})"


def latest_plan():
    """The newest plan.json (dashboard.py writes it with each Market build), or None."""
    f = DATA / "plans" / "latest.json"
    return json.loads(f.read_text()) if f.exists() else None


DIPPED_HEAD = "## Dipped now (the trade plan's figures; added to the digest as is, after the Calls)"


def _section(text, head):
    """The lines under the line `head` up to the next "## " heading, or None without it."""
    lines = text.splitlines()
    if head not in lines:
        return None
    body = []
    for line in lines[lines.index(head) + 1:]:
        if line.startswith("## "):
            break
        body.append(line)
    return "\n".join(body).strip()


def finish(digest, inputs):
    """Claude's digest with the inputs' Dipped now section put in as is, after the Calls (so the
    plan's figures reach the player untouched). Inputs saved before the section existed leave
    the digest as it is."""
    body = _section(inputs, DIPPED_HEAD)
    if body is None:
        return digest
    block = f"## Dipped now\n\n{body}\n\n"
    lines = digest.splitlines(keepends=True)
    calls = next((n for n, l in enumerate(lines) if l.strip() == "## Calls"), None)
    nxt = next((n for n, l in enumerate(lines) if calls is not None and n > calls and l.startswith("## ")), None)
    if nxt is None:
        return digest.rstrip("\n") + "\n\n" + block.rstrip("\n") + "\n"
    return "".join(lines[:nxt]) + block + "".join(lines[nxt:])


DM_CHARS = 30_000  # cap on the datamining section
DM_PATHS_PER_ITEM = 8


def item_line(i, rec):
    p = rec.get("preview_item", {})
    kind = "/".join(x for x in ((rec.get("item_class") or {}).get("name"),
                                 (rec.get("item_subclass") or {}).get("name")) if x)
    text = " ".join(x for x in [p.get("description"), *(s.get("description") for s in p.get("spells", []))] if x)
    tags = ", ".join(x for x in (kind, (rec.get("quality") or {}).get("name")) if x)
    return f"- {i} **{rec.get('name', '?')}**" + (f" ({tags})" if tags else "") + (
        f": {' '.join(text.split())}" if text else "")


def recipe_line(i, rec):
    out = rec.get("crafted_item") or rec.get("alliance_crafted_item") or {}
    mats = ", ".join(f"{r['quantity']}× {r['reagent'].get('name')} ({r['reagent'].get('id')})"
                     for r in rec.get("reagents", []))
    return (f"- recipe {i} **{rec.get('name', '?')}** ({rec.get('profession')}, {rec.get('category')})"
            f" -> {out.get('name', '?')} ({out.get('id', '?')}); reagents: {mats or 'none listed'}")


def datamining(since):
    """Changes in the Forever-range item and recipe data saved since `since` (collect.py datamining)."""
    diffs = [f for f in sorted((DATA / "datamining" / "diffs").glob("*.json.gz")) if parse_stamp(f.name) >= since]
    if not diffs:
        return ["_No changes in the item or recipe data in the window._"]
    cur_f = DATA / "datamining" / "current.json.gz"
    cur = json.loads(gzip.open(cur_f).read()) if cur_f.exists() else {"items": {}, "recipes": {}}
    out = []
    for f in diffs:
        d = json.loads(gzip.open(f).read())
        out.append(f"### Changes saved {f.name[:16]}\n")
        if d["build"][0] != d["build"][1]:
            out.append(f"- Data build changed: {d['build'][0]} -> {d['build'][1]}")
        pub = d["hidden_items"]["now_published"]
        if pub:
            out.append("\n**Hidden recipe outputs now published** (Blizzard released their data):")
            out += [item_line(i, cur["items"].get(i) or d["items"]["added"].get(i, {})) for i in pub]
        for title, sec, fmt in (("New items", "items", item_line), ("New recipes", "recipes", recipe_line)):
            added = {k: v for k, v in d[sec]["added"].items() if k not in pub}
            if added:
                out.append(f"\n**{title}:**")
                out += [fmt(k, v) for k, v in sorted(added.items(), key=lambda kv: int(kv[0]))]
        for sec in ("items", "recipes"):
            ch = d[sec]["changed"]
            if ch:
                out.append(f"\n**Changed {sec}** (field: before -> after):")
                for k, paths in sorted(ch.items(), key=lambda kv: int(kv[0])):
                    name = cur[sec].get(k, {}).get("name", "?")
                    shown = list(paths.items())[:DM_PATHS_PER_ITEM]
                    more = f"; +{len(paths) - len(shown)} more fields" if len(paths) > len(shown) else ""
                    out.append(f"- {k} **{name}**: " + "; ".join(f"`{p}`: {a!r} -> {b!r}" for p, (a, b) in shown) + more)
            rem = d[sec]["removed"]
            if rem:
                out.append(f"\n**Removed {sec}:** " + ", ".join(f"{k} {v.get('name', '?')}" for k, v in rem.items()))
        if d["hidden_items"]["newly_hidden"]:
            out.append("\n**Newly hidden outputs (404):** " + ", ".join(d["hidden_items"]["newly_hidden"]))
        out.append("")
    text = "\n".join(out)
    if len(text) > DM_CHARS:
        text = text[:DM_CHARS] + "\n\n[... cut; full diffs in datamining/diffs/]"
    return [text]


def build_inputs(since, until, reason, p=None):
    """The digest's inputs; p: the trade plan for the Dipped now section (default latest_plan())."""
    p = latest_plan() if p is None else p
    parts = [
        f"# Digest inputs ({reason}): {since:%Y-%m-%d %H:%MZ} -> {until:%Y-%m-%d %H:%MZ}\n",
        "## Wowhead Forever RSS (headline and one sentence per article)\n", *wowhead(since),
        "\n## Blizzard staff posts (tracker excerpts, ~300 characters)\n", *tracker_posts(since),
        "\n## Full text of new or edited staff posts in Forever topics\n", *topic_changes(since),
        "\n## Datamining: Forever item and recipe data changes (Blizzard API, daily)\n", *datamining(since),
        f"\n{DIPPED_HEAD}\n", *dipped_now(p),
        "\n## Commodity price table\n", *price_table(since),
    ]
    return "\n".join(parts) + "\n"


# ---- run -----------------------------------------------------------------------------------


def ask_claude(inputs, token=None, prompt=PROMPT, ask="Write the digest from these inputs (provided on stdin)."):
    """token=None uses whatever login the claude binary already has (for --try on the Mac).
    prompt, ask: the system prompt file and the request (review.py passes its own)."""
    env = {**os.environ, **({"CLAUDE_CODE_OAUTH_TOKEN": token} if token else {})}
    r = subprocess.run(
        [CLAUDE, "-p", "--model", "opus", "--tools", "", "--no-session-persistence",
         "--system-prompt-file", str(prompt), ask],
        input=inputs, capture_output=True, text=True, env=env, timeout=900,
    )
    if r.returncode or not r.stdout.strip():
        raise RuntimeError(f"claude exited {r.returncode}: {(r.stderr or r.stdout)[-500:]}")
    return r.stdout.strip()


def push_text(digest, p=None):
    """Headline plus one line per call: '<Commodity> <direction>: <act>'; then, from the plan p
    the digest's Dipped now section came from, a line naming its top dip."""
    head = next((l[5:].strip() for l in digest.splitlines() if l.startswith("PUSH:")), "")
    calls, in_calls = [], False
    for l in digest.splitlines():
        if l.startswith("## "):
            in_calls = l.strip() == "## Calls"
        elif in_calls and l.startswith("|") and not re.match(r"\|\s*(#|-)", l):
            c = [x.strip().replace("**", "") for x in l.strip("|").split("|")]
            if len(c) >= 7:
                calls.append(f"• {c[1]} {c[2]}: {c[6]}")
    dip = _top_dip(p)
    body = "\n".join([head, *calls]) if calls else head + "\n(no calls)"
    if dip:
        body += "\n" + dip
    return body.encode()[:3900].decode(errors="ignore")


def _top_dip(p):
    """'• Dipped: <the plan's top dip> +N more', or None without a plan or dips."""
    if not p or not p["dips"]:
        return None
    d, more = p["dips"][0], len(p["dips"]) - 1
    return f"• Dipped: {d['name']} ({d['item']}): {_dip_text(d, p)}" + (f" +{more} more" if more else "")


def push(topic, title, body, tags="moneybag", headers=None):
    """headers: more ntfy headers (Click, Priority, or Tags in place of tags)."""
    req = urllib.request.Request(
        NTFY + topic, data=body.encode(), method="POST",
        headers={"Title": title, "Tags": tags, "User-Agent": "wowf-digest/0.1", **(headers or {})},
    )
    urllib.request.urlopen(req, timeout=30).read()


def run(reason, state):
    t = now()
    last = state.get("last_digest_at")
    since = max(parse_stamp(last), t - MAX_WINDOW) if last else t - DEFAULT_WINDOW
    p = latest_plan()
    inputs = build_inputs(since, t, reason, p)
    sec = secrets()
    stamp = stamp_of(t)
    OUT.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT / f"{stamp}-{reason}-inputs.md.gz", "wt") as f:
        f.write(inputs)
    try:
        digest = finish(ask_claude(inputs, sec["CLAUDE_CODE_OAUTH_TOKEN"]), inputs)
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
    push(sec["NTFY_TOPIC"], f"{title} {t.astimezone(PT):%a %H:%M} PT", push_text(digest, p))


def main():
    state = load_state()
    if "--try" in sys.argv:
        args = sys.argv[sys.argv.index("--try") + 1:]
        inputs = Path(args[0]).read_text()
        p = json.loads(Path(args[1]).read_text()) if len(args) > 1 else None  # the plan, for the push's dip line
        out = finish(ask_claude(inputs), inputs)
        print(out)
        print("\n---- push ----\n" + push_text(out, p))
        return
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
