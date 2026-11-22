#!/usr/bin/env python3
"""Push dated reminders (reminders.txt beside this file) to the player's ntfy topic.

Run daily at 08:00 Pacific. Each reminder is pushed once, on the first run on or after its
date. Reminders more than STALE_DAYS overdue are marked sent without a push, so a late deploy
doesn't flood the phone. ntfy.sh can only delay a message 3 days, hence this job.

Usage: remind.py [--list]   (--list prints what's due/pending and pushes nothing)
State: <data>/remind-state.json. Secrets: NTFY_TOPIC from the digest env file. Stdlib only.
"""
import datetime as dt
import json
import sys
from pathlib import Path

import digest  # DATA, SECRETS-parsing, push, PT, log helpers

FILE = Path(__file__).with_name("reminders.txt")
STATE = digest.DATA / "remind-state.json"
STALE_DAYS = 2


def parse(text):
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|", 2)]
        if len(parts) != 3:
            raise ValueError(f"reminders.txt line {n}: want 'date | title | body'")
        out.append((dt.date.fromisoformat(parts[0]), parts[1], parts[2]))
    return out


def key(r):
    return f"{r[0].isoformat()} {r[1]}"


def due(reminders, today, sent):
    """(to_push, to_skip): unsent reminders dated <= today; skip those > STALE_DAYS old."""
    push, skip = [], []
    for r in reminders:
        if key(r) in sent or r[0] > today:
            continue
        (skip if (today - r[0]).days > STALE_DAYS else push).append(r)
    return push, skip


def main():
    reminders = parse(FILE.read_text())
    sent = set(json.loads(STATE.read_text())["sent"]) if STATE.exists() else set()
    today = digest.now().astimezone(digest.PT).date()
    push, skip = due(reminders, today, sent)
    if "--list" in sys.argv:
        for r in reminders:
            tag = "sent" if key(r) in sent else "push" if r in push else "skip" if r in skip else "pending"
            print(f"{tag:8} {r[0]}  {r[1]}")
        return
    topic = digest.secrets()["NTFY_TOPIC"] if push else None
    for r in push:
        digest.push(topic, r[1], r[2], "alarm_clock")
        sent.add(key(r))
        digest.log(f"remind: pushed {key(r)}")
    for r in skip:
        sent.add(key(r))
        digest.log(f"remind: skipped stale {key(r)}")
    STATE.write_text(json.dumps({"sent": sorted(sent)}, indent=1))


if __name__ == "__main__":
    main()
