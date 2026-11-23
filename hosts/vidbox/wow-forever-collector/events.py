"""Event markers for the Commodity chart: one shared list for every Commodity page.

Spec: .scratch/market-dashboard/spec.md (Chart -> Event markers). Stdlib only; times are UTC.

    markers(archive, start, end) -> [{"t": datetime, "kind", "title"}], oldest first, only
    those with start <= t <= end. Kinds:
      "reset": the weekly raid reset, every Tuesday at RESET_UTC.
      "build": a datamining diff (datamining/diffs/<stamp>.json.gz) whose build changed, titled
               with the new build. Diffs of data within one build are not markers.
      "post": a Forever staff post or patch notes (blizzard-tracker/), titled with its topic; one
              per topic per Pacific day (the day's first post), so a busy hotfix thread is one line.
"""
import datetime as dt
import gzip
import json
from pathlib import Path
from zoneinfo import ZoneInfo

UTC = dt.timezone.utc
PACIFIC = ZoneInfo("America/Los_Angeles")
# The US weekly reset, fixed in UTC (07:00 Pacific in winter, 08:00 in summer). The player chose
# 15:00 UTC (ticket 04's comments); edge ticket 36's "08:00 Pacific" is not used.
RESET_WEEKDAY = 1  # Tuesday
RESET_UTC = dt.time(15, 0, tzinfo=UTC)


def markers(archive, start, end):
    archive = Path(archive)
    out = _resets(start, end) + _builds(archive) + _posts(archive)
    return sorted((m for m in out if start <= m["t"] <= end), key=lambda m: m["t"])


def _resets(start, end):
    day = start.astimezone(UTC).date()
    day += dt.timedelta(days=(RESET_WEEKDAY - day.weekday()) % 7)
    out = []
    while (t := dt.datetime.combine(day, RESET_UTC)) <= end:
        out.append({"t": t, "kind": "reset", "title": "Weekly raid reset"})
        day += dt.timedelta(days=7)
    return out


def _stamp(name):
    return dt.datetime.strptime(name[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def _builds(archive):
    out = []
    for f in sorted((archive / "datamining" / "diffs").glob("*.json.gz")):
        old, new = json.loads(gzip.decompress(f.read_bytes()))["build"]
        if old != new:
            out.append({"t": _stamp(f.name), "kind": "build", "title": f"New build: {new}"})
    return out


# Copied from collect.is_forever (collect.py): importing collect evaluates Path.home() for its
# fallbacks, which the dashboard job (a systemd DynamicUser) may not have. Keep the two in step.
FOREVER_CATEGORIES = {347, 352}


def _is_forever(post):
    return int(post.get("category_id") or 0) in FOREVER_CATEGORIES or "forever" in post["topic_title"].lower()


def _posts(archive):
    posts = {}  # by post id: a post is saved again in every later tracker file
    for f in sorted((archive / "blizzard-tracker").glob("*.json.gz")):
        for page in json.loads(gzip.decompress(f.read_bytes())):
            for p in page.get("posts", []):
                if _is_forever(p):
                    posts[p["id"]] = p
    first = {}  # (topic, Pacific day) -> the day's first post
    for p in posts.values():
        t = dt.datetime.fromisoformat(p["created_at"].replace("Z", "+00:00"))
        key = (p["topic_id"], t.astimezone(PACIFIC).date())
        if key not in first or t < first[key][0]:
            first[key] = (t, p["topic_title"])
    return [{"t": t, "kind": "post",
             "title": ("Patch notes: " if "patch notes" in title.lower() else "Staff post: ") + title}
            for t, title in first.values()]
