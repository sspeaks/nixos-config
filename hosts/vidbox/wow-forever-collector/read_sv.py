#!/usr/bin/env python3
"""Read ForeverScribe's SavedVariables file and print it as JSON,
or answer one question.

  python3 read_sv.py <ForeverScribe.lua> json
  python3 read_sv.py <ForeverScribe.lua> recipes [Blacksmithing]
  python3 read_sv.py <ForeverScribe.lua> bags [Cornin]
  python3 read_sv.py <ForeverScribe.lua> trades [since]   (since: epoch or UTC 2026-11-22[T01:15])
  python3 read_sv.py <ForeverScribe.lua> request items 12360 12359   (game must be closed)
"""
import json, re, sys, time

TOKEN = re.compile(r'''\s+|--[^\n]*|"((?:\\.|[^"\\])*)"|(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)|(true|false|nil)|([A-Za-z_]\w*)|([{}\[\]=,;])''')

def tokens(src):
    pos = 0
    while pos < len(src):
        m = TOKEN.match(src, pos)
        if not m: raise ValueError(f"bad input at {pos}: {src[pos:pos+30]!r}")
        pos = m.end()
        s, num, kw, ident, punct = m.groups()
        if s is not None: yield ("val", bytes(s, "latin-1", "backslashreplace").decode("unicode_escape").encode("latin-1").decode("utf-8", "replace"))
        elif num is not None: yield ("val", float(num) if re.search(r"[.eE]", num) else int(num))
        elif kw is not None: yield ("val", {"true": True, "false": False, "nil": None}[kw])
        elif ident is not None: yield ("id", ident)
        elif punct is not None: yield ("p", punct)

def parse(src):
    toks = list(tokens(src)); i = 0
    def value():
        nonlocal i
        kind, v = toks[i]
        if kind == "val": i += 1; return v
        if (kind, v) != ("p", "{"): raise ValueError(f"unexpected {v!r}")
        i += 1; d, arr = {}, []
        while toks[i] != ("p", "}"):
            if toks[i] == ("p", "["):
                i += 1; k = value(); i += 2  # skip ] =
                d[k] = value()
            elif toks[i][0] == "id" and toks[i+1] == ("p", "="):
                k = toks[i][1]; i += 2; d[k] = value()
            else:
                arr.append(value())
            if toks[i] in (("p", ","), ("p", ";")): i += 1
        i += 1
        if arr and not d: return arr
        for n, v in enumerate(arr, 1): d[n] = v
        # tables keyed 1..n are arrays
        if d and all(isinstance(k, int) for k in d) and sorted(d) == list(range(1, len(d) + 1)):
            return [d[k] for k in sorted(d)]
        return d
    out = {}
    while i < len(toks):
        name = toks[i][1]; i += 2; out[name] = value()
    return out

def write_request(path, kind, values):
    """Set one kind of request (items or spells), keeping the others.
    Do this while the game is closed, or WoW overwrites the file on logout."""
    src = open(path, encoding="utf-8").read()
    reqs = parse(src)["ForeverScribeDB"].get("requests", {})
    reqs[kind] = [int(v) if str(v).isdigit() else v for v in values]
    lua = lambda v: str(v) if isinstance(v, int) else json.dumps(v)
    block = '["requests"] = {\n' + "".join(
        f'["{k}"] = {{ {", ".join(lua(v) for v in vs)} }},\n' for k, vs in reqs.items()) + "},\n"
    src = re.sub(r'\n\s*\["requests"\] = \{.*?\n\s*\},\n', "\n", src, flags=re.S)
    src = src.replace("ForeverScribeDB = {\n", "ForeverScribeDB = {\n" + block, 1)
    open(path, "w", encoding="utf-8").write(src)

def print_bags(db, only=None):
    for name, char in sorted(db.get("bags", {}).items()):
        if only and name != only: continue
        slots = char.get("slots") or []
        when = lambda t: time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t))
        saved = f", saved {when(char['savedAt'])}" if char.get("savedAt") else ""
        print(f"{name}: {len(slots)} slots, captured {when(char['at'])}{saved}")
        for s in slots:
            m = re.search(r"\|h\[(.*?)\]\|h", s.get("link") or "")
            item = f"{m.group(1) if m else '?'} (item {s.get('itemId')})"
            bound = ", bound" if s.get("bound") else ""
            sell = f"sells {s['sellCopper']}c each" if s.get("sellCopper") is not None else "sell price unknown"
            print(f"  bag {s['bag']} slot {s['slot']}: {s.get('count')}x {item}{bound}, {sell}")

def parse_since(s):
    """An epoch, or a UTC date/time like 2026-11-22 or 2026-11-22T01:15."""
    if s.isdigit(): return int(s)
    import calendar
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try: return calendar.timegm(time.strptime(s.rstrip("Z"), fmt))
        except ValueError: pass
    raise SystemExit(f"since: not a date, time or epoch: {s!r}")

def trades(db, since=None):
    """ForeverScribeDB.trades, oldest first, each with a UTC "time" next to its epoch "at"."""
    out = []
    for t in sorted(db.get("trades") or [], key=lambda t: t.get("at", 0)):
        if since is not None and t.get("at", 0) < since: continue
        t = dict(t)
        t["time"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t.get("at", 0)))
        out.append(t)
    return out

if __name__ == "__main__":
    path, cmd, *rest = sys.argv[1:]
    if cmd == "request":
        write_request(path, rest[0], rest[1:]); sys.exit()
    db = parse(open(path, encoding="utf-8").read())["ForeverScribeDB"]
    if cmd == "json":
        print(json.dumps(db, indent=1, default=str))
    elif cmd == "recipes":
        line = rest[0] if rest else "Blacksmithing"
        ts = db["tradeskills"][line]
        known = [r for r in ts["recipes"] if r.get("learned")]
        print(f"{line} {ts['rank']}/{ts['max']}: {len(known)} of {len(ts['recipes'])} recipes known")
        diff = {0: "optimal", 1: "medium", 2: "easy", 3: "trivial"}
        for r in sorted(known, key=lambda r: r.get("difficulty", 9)):
            mats = ", ".join(f"{x['count']}x {x.get('name') or x.get('itemId')}" for x in r.get("reagents", []))
            print(f"  [{diff.get(r.get('difficulty'), '?'):7}] {r['name']} (item {r.get('itemId')}): {mats}")
    elif cmd == "errors":
        print(json.dumps({"api": db.get("api"), "errors": db.get("errors")}, indent=1))
    elif cmd == "bags":
        print_bags(db, rest[0] if rest else None)
    elif cmd == "trades":
        print(json.dumps(trades(db, parse_since(rest[0]) if rest else None), indent=1))
