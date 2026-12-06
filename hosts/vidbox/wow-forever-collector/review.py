#!/usr/bin/env python3
"""Daily review of the trade automation by Claude, pushed to the player (trade-plan ticket 10).

Since ticket 08 the plan runs itself on vidbox (dashboard.py, sizing.py) with no one watching.
Once a day this gathers what the automation did in the last 24 hours, asks `claude -p` (no tools)
for a short note on whether anything needs the player, saves it and pushes a one-line summary.
Made like the news digest (digest.py): the same Claude call and secrets, the same ntfy topic. The
digest is about the Market; this is about the automation.

The inputs are gathered here, never by Claude:
  - the inventory job's runs, from the journal: failures, refused pushes, PC-off stretches, how
    soon after the PC came up a push landed, each run's sized plan line and any halt;
  - the plans of the window (plans/<stamp>.json.gz): how many, gaps, dips per plan;
  - the trading character's fills and Positions (the last pulled save, pnl.positions): opened,
    closed and their Results, open past their deadline, buy fills that matched no plan;
  - the v2 dip record against the Odds and the distance to the -40g stop;
  - gold at risk against the 50% cap (inventory/trade-plan.json, the last sizing).

Usage:
  review.py              # review the last 24h, save, push
  review.py --inputs     # print the inputs (no Claude, nothing saved)
  review.py --try F      # run the real prompt on a saved inputs file F and print the review and
                         # its push text (nothing saved or pushed); uses claude's own login

Env: as digest.py (WOWF_DATA_DIR, WOWF_DIGEST_ENV, WOWF_CLAUDE), plus WOWF_JOURNALCTL (journalctl
binary, default "journalctl"), WOWF_SITE_URL (the inventory site, for the push's link).

Output: <data>/reviews/<YYYYMMDDTHHMMSSZ>.md plus -inputs.md.gz, and a copy on the inventory site
(inventory/site/reviews/<stamp>.html, tailnet only), which the push links to. Stdlib only.
"""
import datetime as dt
import gzip
import html
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import digest
import plan
import pnl
import pricing
import sizing

HERE = Path(__file__).resolve().parent
sys.path.append(str(HERE.parent / "addon"))  # read_sv.py: beside this file on vidbox, in addon/ here
from read_sv import parse  # noqa: E402

DATA = digest.DATA
PROMPT = HERE / "review_prompt.md"
ASK = "Write the automation review from these inputs (provided on stdin)."
OUT = DATA / "reviews"
SITE = DATA / "inventory" / "site"
SITE_URL = os.environ.get("WOWF_SITE_URL", "https://vidbox.tail813a62.ts.net:8443/")
JOURNALCTL = os.environ.get("WOWF_JOURNALCTL", "journalctl")
UNIT = "wow-forever-inventory.service"
WINDOW = 24 * 3600
PLAN_GAP = 2 * 3600  # plans further apart than this: a stale stretch (sizing.MAX_AGE)


# ---- the inventory job's runs, from the journal ------------------------------------------------

def _message(e):
    m = e.get("MESSAGE")
    return bytes(m).decode(errors="replace") if isinstance(m, list) else (m or "")


def runs(entries):
    """Group `journalctl -o json` records of the inventory unit into runs, oldest first:
    {at, lines, pc ("on" / "off" / None unknown), pushed, push_failed (the line or None), failed,
    errors (its FAILED lines), plan (its "plan: ..." line or None)}."""
    by = {}
    for e in entries:
        inv = e.get("_SYSTEMD_INVOCATION_ID") or e.get("INVOCATION_ID") or f"pid-{e.get('_PID')}"
        at = int(e["__REALTIME_TIMESTAMP"]) / 1e6
        r = by.setdefault(inv, {"at": at, "lines": [], "systemd": []})
        r["at"] = min(r["at"], at)
        (r["systemd"] if e.get("_PID") == "1" else r["lines"]).append(_message(e))
    out = []
    for r in sorted(by.values(), key=lambda r: r["at"]):
        lines = r["lines"]
        pc = None
        if any(l == "pull: offline" or l == "no change (PC off)" for l in lines):
            pc = "off"
        elif any(l == "no change" or l.startswith("pull: pulled") or l.startswith("pull FAILED")
                 or l.startswith("push Prices.lua") for l in lines):
            pc = "on"
        errors = [l for l in lines if "FAILED" in l or l.startswith("still failing")]
        failed = bool(errors) or any("Failed with result" in l or "status=1/FAILURE" in l for l in r["systemd"])
        if failed and not errors:
            errors = [l for l in r["systemd"] if "Failed with result" in l] or ["failed"]
        out.append({"at": int(r["at"]), "lines": lines, "pc": pc,
                    "pushed": "push Prices.lua: pushed" in lines,
                    "push_failed": next((l for l in lines if l.startswith("push Prices.lua FAILED")), None),
                    "failed": failed, "errors": errors,
                    "plan": next((l for l in lines if l.startswith("plan: ")), None)})
    return out


def automation(rs, now):
    """What the runs (runs()) say about the automation: {runs, full (runs that sized a plan),
    failures [(at, first error line)], refused [(at, line)], offline [(from, to or None while still
    off)], came_up [(at, first push at or after it, or None)], plans [(at, plan line)], halts
    [(at, plan line)]}."""
    a = {"runs": len(rs), "full": sum(r["plan"] is not None for r in rs), "failures": [], "refused": [],
         "offline": [], "came_up": [], "plans": [], "halts": []}
    off_since = None
    for n, r in enumerate(rs):
        if r["failed"]:
            a["failures"].append((r["at"], r["errors"][0]))
        if r["push_failed"]:
            a["refused"].append((r["at"], r["push_failed"]))
        if r["plan"]:
            a["plans"].append((r["at"], r["plan"]))
            if "(no " in r["plan"]:
                a["halts"].append((r["at"], r["plan"]))
        if r["pc"] == "off" and off_since is None:
            off_since = r["at"]
        elif r["pc"] == "on" and off_since is not None:
            a["offline"].append((off_since, r["at"]))
            pushed = next((x["at"] for x in rs[n:] if x["pushed"]), None)
            a["came_up"].append((r["at"], pushed))
            off_since = None
    if off_since is not None:
        a["offline"].append((off_since, None))
    return a


# ---- fills and Positions -----------------------------------------------------------------------

def _listed(p, item):
    p = p or {}
    return any(r["item"] == item for r in (p.get("dips") or []) + (p.get("watch") or []))


def trading(fills, now, plan_at=None, log=(), skip=()):
    """The trading character's (pnl.TRADER) Positions as the review needs them: {positions (all),
    opened and closed (in the last WINDOW), past_deadline (open after their sell-by), unmatched
    (its buy fills in the window that no plan listed or watched, Dec 9 Commodities and Use rows
    aside), v2 {closed, won (net >= WIN_NET), lost (net < 0), median (return), net, to_stop
    (gold left before the -40g stop; 0 or less: hit)}}. plan_at, log, skip: as pnl.positions."""
    since = now - WINDOW
    ps = pnl.positions(fills, log, plan_at, skip, trader=pnl.TRADER)
    skipped = {(s["item"], s["at"]) for s in skip}
    unmatched = [t for t in sorted(fills, key=lambda t: t["at"])
                 if t["kind"] == "buy" and t.get("char") == pnl.TRADER and t["at"] >= since
                 and (t.get("itemId"), t["at"]) not in skipped and t.get("itemId") not in plan.DEC9
                 and not (plan_at and _listed(plan_at(t["at"], item=t.get("itemId")), t.get("itemId")))]
    v2 = sizing.v2_closed(ps)
    rets = sorted(p["ret"] for p in v2 if p["ret"] is not None)
    median = None
    if rets:
        n = len(rets)
        median = rets[n // 2] if n % 2 else (rets[n // 2 - 1] + rets[n // 2]) / 2
    net = sum(p["net"] for p in v2)
    return {"positions": ps,
            "opened": [p for p in ps if p["opened"] >= since],
            "closed": [p for p in ps if p["closed"] is not None and p["closed"] >= since],
            "past_deadline": [p for p in ps if p["closed"] is None and now >= p["sell_by"]],
            "unmatched": unmatched,
            "v2": {"closed": len(v2),
                   "won": sum(p["ret"] is not None and p["ret"] >= pnl.WIN_NET - 1e-9 for p in v2),
                   "lost": sum(p["net"] < 0 for p in v2), "median": median, "net": net,
                   "to_stop": net - sizing.STOP}}


# ---- the inputs text -----------------------------------------------------------------------------

def _pt(epoch):
    return dt.datetime.fromtimestamp(epoch, pricing.PACIFIC).strftime("%a %b %d %H:%M")


def _dur(secs):
    """90 min and under in minutes, else hours: "12 min", "8h", "1.5h"."""
    if secs < 90 * 60:
        return f"{round(secs / 60)} min"
    return f"{secs / 3600:.1f}".rstrip("0").rstrip(".") + "h"


def _signed(c):
    return ("+" if c > 0 else pricing.MINUS if c < 0 else "") + pricing.money(abs(c))


def _pct(x):
    return "?" if x is None else f"{x:+.0%}".replace("-", pricing.MINUS)


def _name(p):
    return f"{p.get('name') or 'item'} ({p.get('item') or p.get('itemId')})"


def _lines(rows, empty):
    return [f"- {r}" for r in rows] or [empty]


def _folded(rows):
    """[(at, text)] with consecutive repeats of the same text folded into one, with a count."""
    out = []
    for at, text in rows:
        if out and out[-1][1] == text:
            out[-1][2] += 1
        else:
            out.append([at, text, 1])
    return [f"{_pt(at)}: {text}" + (f" (x{n} in a row)" if n > 1 else "") for at, text, n in out]


def _automation_lines(a, now):
    off = [f"{_pt(f)} -> " + (f"{_pt(t)} ({_dur(t - f)})" if t else f"still off ({_dur(now - f)} so far)")
           for f, t in a["offline"]]
    up = [f"PC up {_pt(at)}: " + (f"Prices.lua pushed {_dur(p - at)} later" if p else "no push since")
          for at, p in a["came_up"]]
    return [
        f"{a['runs']} runs in the window; full runs (pulled or rebuilt, and sized the plan): {a['full']}.",
        "", "Failed runs:", *_lines([f"{_pt(at)}: {e}" for at, e in a["failures"]], "none"),
        "", "Refused Prices.lua pushes:", *_lines([f"{_pt(at)}: {e}" for at, e in a["refused"]], "none"),
        "", "PC off (no SSH answer):", *_lines(off, "never off in the window (or no quiet run said so)"),
        "", "PC coming up, then the first push:", *_lines(up, "none in the window"),
        "", "Runs that held back buys:", *_lines([f"{_pt(at)}: {t}" for at, t in a["halts"]], "none"),
        "", "Each full run's sizing (`plan: buys, snipe slots`):", *_lines(_folded(a["plans"]), "none"),
    ]


def _plans_lines(plans_, now):
    """plans_: the window's plans, after the newest one before it if any (the gaps start there)."""
    since = now - WINDOW
    before = [at for at, _ in plans_ if at <= since]
    plans_ = [(at, p) for at, p in plans_ if at > since]
    if not plans_:
        return [f"No plan written in the window (a stale stretch of {_dur(WINDOW)} or more)."]
    ats = (before[-1:] or [since]) + [at for at, _ in plans_] + [now]
    gaps = [f"{_pt(a)} -> {_pt(b)} ({_dur(b - a)})" for a, b in zip(ats, ats[1:]) if b - a > PLAN_GAP]
    dips = sorted(len(p.get("dips") or []) for _, p in plans_)
    newest_at, newest = plans_[-1]
    return [
        f"{len(plans_)} plans (one per Alliance Commodity snapshot); newest {_pt(newest_at)}, "
        f"{_dur(now - newest_at)} before this review.",
        f"Dips per plan: fewest {dips[0]}, median {dips[len(dips) // 2]}, most {dips[-1]}; the newest has "
        f"{len(newest.get('dips') or [])} dips and {len(newest.get('watch') or [])} watched.",
        "", f"Gaps over {_dur(PLAN_GAP)} between plans (from the last plan before the window to now; "
            "sizing halts buys meanwhile):",
        *_lines(gaps, "none"),
    ]


def _sized_lines(sized):
    if not sized:
        return ["No sized plan saved (inventory/trade-plan.json missing)."]
    at = pricing.from_iso(sized["as_of"]).timestamp() if sized.get("as_of") else None
    return [
        f"Sized against the plan as of {_pt(at) if at else '?'}: {len(sized['buys'])} buys, "
        f"{sized['snipe_slots']} snipe slots" + (f"; halted: {sized['halt']}" if sized.get("halt") else "") + ".",
        f"Gold at risk (open Positions at cost, plus these buys): {pricing.money(sized['at_risk'])} of "
        f"{pricing.money(sized['limit'])} allowed (the 50% cap: half of gold on hand)"
        + (" — OVER the cap" if sized["at_risk"] > sized["limit"] else "") + ".",
    ]


def _position_lines(t, now):
    opened = [f"{_pt(p['opened'])} {_name(p)}: {p['bought']} units for "
              f"{'?' if p['cost'] is None else pricing.money(p['cost'])}, {p['strategy']}" for p in t["opened"]]
    closed = [f"{_pt(p['closed'])} {_name(p)} ({p['strategy']}): net "
              f"{'?' if p['net'] is None else _signed(p['net'])} ({_pct(p['ret'])}), {p['ending']}" for p in t["closed"]]
    past = [f"{_name(p)} ({p['strategy']}): {p['held']} of {p['bought']} units still held, sell-by "
            f"{_pt(p['sell_by'])}, {_dur(now - p['sell_by'])} past" for p in t["past_deadline"]]
    loose = [f"{_pt(f['at'])} {_name(f)}: {f.get('quantity')} units for "
             f"{'?' if f.get('copper') is None else pricing.money(f['copper'])}" for f in t["unmatched"]]
    open_ = [p for p in t["positions"] if p["closed"] is None]
    return [
        f"Open now: {len(open_)} Positions ({sum(p['strategy'] == 'dip' for p in open_)} dips; "
        f"the cap is {sizing.MAX_OPEN_DIPS} dips).",
        "", "Opened in the window:", *_lines(opened, "none"),
        "", "Closed in the window (Results after the cut and deposits):", *_lines(closed, "none"),
        "", "Open Positions past their deadline (the rule sells them out at the going price):",
        *_lines(past, "none"),
        "", "Buy fills in the window that matched no plan (no plan within 24h listed or watched the item):",
        *_lines(loose, "none"),
    ]


def _v2_lines(v2, odds):
    stop = (f"{pricing.money(v2['to_stop'])} left before the {pricing.MINUS}40g stop" if v2["to_stop"] > 0
            else "the stop is HIT: the sizing buys no dips until the rule is reviewed")
    rec = (f"{v2['closed']} closed: {v2['won']} won (net >= +{pnl.WIN_NET:.0%}), {v2['lost']} lost money, "
           f"median {_pct(v2['median'])}, net {_signed(v2['net'])}" if v2["closed"] else "none closed yet")
    return [f"v2 dip Positions (since {_pt(sizing.V2_START)}): {rec}; {stop}.",
            f"The Odds (newest plan): {plan.odds_line(odds) if odds else 'none'}",
            "Review points: 20 and 40 closed dip Positions (v1 and v2 together)."]


def render(now, a, t, plans_, sized, extra=()):
    """The review's inputs, as text for Claude: a from automation(), t from trading(), plans_ the
    window's plans [(epoch, plan)], sized inventory/trade-plan.json. extra: lines to add at the end."""
    odds = plans_[-1][1].get("odds") if plans_ else None  # the newest, even if from before the window
    return "\n".join([
        f"# Automation review inputs: {_pt(now - WINDOW)} -> {_pt(now)} PT\n",
        "## The inventory job (wow-forever-inventory: every minute; pulls the save, sizes the plan, "
        "pushes Prices.lua)\n", *_automation_lines(a, now),
        "\n## Trade plans written (plans/)\n", *_plans_lines(plans_, now),
        "\n## The sizing now (inventory/trade-plan.json, the last full run)\n", *_sized_lines(sized),
        f"\n## Positions ({pnl.TRADER}'s fills, from the last pulled save)\n", *_position_lines(t, now),
        "\n## The v2 dip record against the Odds and the stop\n", *_v2_lines(t["v2"], odds),
        *extra,
    ]) + "\n"


# ---- gathering on vidbox ------------------------------------------------------------------------

def journal(since):
    """The inventory unit's journal records since `since` (epoch), parsed."""
    r = subprocess.run([JOURNALCTL, "-u", UNIT, "-o", "json", "--no-pager", f"--since=@{int(since)}"],
                       capture_output=True, text=True, timeout=300)
    if r.returncode:
        raise RuntimeError(f"journalctl exited {r.returncode}: {r.stderr[-500:]}")
    return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]


def plans_in(since, now):
    """The plans written in (since, now], after the newest one at or before since if any:
    [(epoch, plan)], oldest first."""
    files = [(digest.parse_stamp(f.name).timestamp(), f) for f in sorted((DATA / "plans").glob("*.json.gz"))]
    before = [x for x in files if x[0] <= since][-1:]
    return [(int(at), json.loads(gzip.decompress(f.read_bytes())))
            for at, f in before + [x for x in files if since < x[0] <= now]]


def build_inputs(now, entries=None):
    """The inputs from the archive and the journal (entries: journal records, default journal())."""
    since = now - WINDOW
    entries = journal(since) if entries is None else entries
    lua = DATA / "inventory" / "ForeverScribe.lua"
    fills, extra = [], []
    if lua.exists():
        db = parse(lua.read_text(encoding="utf-8", errors="replace")).get("ForeverScribeDB") or {}
        fills = db.get("trades") or []
        extra = ["", f"(The last pulled save was copied {_dur(now - lua.stat().st_mtime)} before this review; "
                     "fills after it aren't in these figures.)"]
    else:
        extra = ["", "(No pulled save: no fills.)"]
    skip = pnl.not_trades(fills, pnl.load_use_rows(DATA))
    t = trading(fills, now, pnl.plan_reader(DATA), pnl.load_log(DATA), skip)
    sized_f = DATA / "inventory" / "trade-plan.json"
    sized = json.loads(sized_f.read_text()) if sized_f.exists() else None
    return render(now, automation(runs(entries), now), t, plans_in(since, now), sized, extra)


# ---- the review ---------------------------------------------------------------------------------

def split(text):
    """Claude's review -> {needs (the player must act), line (the push), body (the report)}. It
    starts "PUSH: <line>" then "NEEDS YOU: yes|no"; without a clear "no" the review is flagged."""
    lines = text.strip().splitlines()
    line, needs = None, None
    while lines and (lines[0].startswith("PUSH:") or lines[0].startswith("NEEDS YOU:") or not lines[0].strip()):
        head = lines.pop(0)
        if head.startswith("PUSH:"):
            line = head[5:].strip()
        elif head.startswith("NEEDS YOU:"):
            needs = head[10:].strip().lower() != "no"
    body = "\n".join(lines).strip()
    return {"needs": True if needs is None else needs,
            "line": line or (body.splitlines() or ["(empty review)"])[0][:200], "body": body}


def push_parts(r, stamp):
    """(title, body, headers) of the day's push for split() r, linking to the saved report."""
    title = "WoW trade review: " + ("needs you" if r["needs"] else "all fine")
    headers = {"Tags": "warning" if r["needs"] else "robot", "Click": f"{SITE_URL}reviews/{stamp}.html"}
    if r["needs"]:
        headers["Priority"] = "high"
    return title, r["line"], headers


def page(r, stamp, now):
    """The report as a page on the inventory site (inventory/site/reviews/<stamp>.html)."""
    import dashboard  # the site's page frame and stylesheet
    title = f"Trade review {_pt(now)} PT"
    body = (f'<nav><a href="../">← Inventory</a> · <a href="../trades/">Trades →</a></nav>\n'
            f"<h1>{html.escape(title)}</h1>\n"
            f'<p><strong>{"Needs you" if r["needs"] else "All fine"}:</strong> {html.escape(r["line"])}</p>\n'
            f'<pre style="white-space: pre-wrap">{html.escape(r["body"])}</pre>')
    return dashboard._page(title, body, 1)


def run(now=None):
    now = time.time() if now is None else now
    stamp = digest.stamp_of(dt.datetime.fromtimestamp(now, dt.timezone.utc))
    inputs = build_inputs(now)
    sec = digest.secrets()
    OUT.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT / f"{stamp}-inputs.md.gz", "wt") as f:
        f.write(inputs)
    try:
        text = digest.ask_claude(inputs, sec["CLAUDE_CODE_OAUTH_TOKEN"], prompt=PROMPT, ask=ASK)
    except Exception as e:  # the unit fails and wow-forever-alert@ pushes it, as for every job
        digest.log(f"review FAILED: {e!r}")
        raise
    (OUT / f"{stamp}.md").write_text(text + "\n")
    r = split(text)
    site = SITE / "reviews" / f"{stamp}.html"
    site.parent.mkdir(parents=True, exist_ok=True)
    site.write_text(page(r, stamp, now), encoding="utf-8")
    title, body, headers = push_parts(r, stamp)
    digest.push(sec["NTFY_TOPIC"], title, body, headers=headers)
    digest.log(f"review saved reviews/{stamp}.md (needs you: {'yes' if r['needs'] else 'no'})")


def main(argv):
    if "--try" in argv:
        inputs = Path(argv[argv.index("--try") + 1]).read_text()
        r = split(digest.ask_claude(inputs, prompt=PROMPT, ask=ASK))
        print(r["body"])
        title, body, headers = push_parts(r, "<stamp>")
        print(f"\n---- push ----\n{title}\n{body}\n{headers}")
        return 0
    if "--inputs" in argv:
        print(build_inputs(time.time()))
        return 0
    run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
