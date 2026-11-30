#!/usr/bin/env python3
"""
Squads of the top managers in the overall standings, stored as counts per player.

Usage:
  python collector/pull_elite.py              # the current gameweek, if it has no file yet
  python collector/pull_elite.py --backfill   # also every earlier gameweek that has no file

Writes data/elite/gw<N>.csv: for each player, how many of the top managers own him, start him,
captain him or vice-captain him, and how many bought or sold him for that gameweek. Also writes
data/elite/meta.json: per gameweek, how many managers were read and on what basis, the points range
of the group, its chips, hits and average score, and how many of the group were already in the top
1,000, 10,000 and 100,000 after that gameweek.

Only counts are stored. No manager, team name or entry id is written or printed.

A file made while its gameweek is current ("live") describes the top managers of that moment, so
their squads can fairly be compared with what happens in LATER gameweeks. A back-filled file
describes today's top managers in an earlier gameweek: they are at the top because those weeks went
well for them, so back-filled files flatter the group and are for description only.
"""
import argparse, csv, datetime as dt, json, re, sys, time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    import requests
except ImportError:  # pragma: no cover
    sys.exit("pip install requests")

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "elite"
API = "https://fantasy.premierleague.com/api"
HEADERS = {"User-Agent": "Mozilla/5.0 (personal fantasy analytics)"}
OVERALL = 314                      # the game's "Overall" league; its name is checked before use
POS = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}
WORKERS, PAUSE = 4, 0.2
COLS = ["element", "web_name", "team", "pos", "own", "start", "cap", "vice", "bought", "sold"]


def redact(text):
    """Logs of a public repo's Actions runs are public too: never print a league or entry id."""
    return re.sub(r"(leagues-classic|entry)/\d+", r"\1/<id>", str(text))


def get(path, retries=4):
    url = f"{API}/{path}"
    for attempt in range(retries):
        wait = 2 * (attempt + 1)
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            if r.status_code == 200:
                time.sleep(PAUSE)
                return r.json()
            if r.status_code == 404:
                return None
            if r.status_code == 429:
                wait = 20
        except (requests.RequestException, ValueError) as e:  # noqa: BLE001
            print(f"  ! {redact(path)}: {redact(e)}", file=sys.stderr)
        time.sleep(wait)
    return None


def fetch_all(paths):
    with ThreadPoolExecutor(WORKERS) as ex:
        return list(ex.map(get, paths))


def top_entries(n):
    """[(entry id, total points)] for the first n managers of the overall standings."""
    out, page = [], 1
    while len(out) < n:
        j = get(f"leagues-classic/{OVERALL}/standings/?page_standings={page}")
        if not j:
            break
        if page == 1 and "overall" not in str((j.get("league") or {}).get("name", "")).lower():
            sys.exit("the overall league has moved: nothing pulled")
        out += [(r["entry"], r["total"]) for r in j["standings"]["results"]]
        if not j["standings"].get("has_next"):
            break
        page += 1
    return out[:n]


def tally(squads):
    """Counts per player and a summary of the group, from one gameweek's picks responses."""
    c = {k: Counter() for k in ("own", "start", "cap", "vice")}
    chips, pts, hits, then = Counter(), [], [], Counter()
    for s in squads:
        for p in s.get("picks", []):
            el = p["element"]
            c["own"][el] += 1
            if p.get("multiplier", 0) > 0:
                c["start"][el] += 1
            if p.get("is_captain"):
                c["cap"][el] += 1
            if p.get("is_vice_captain"):
                c["vice"][el] += 1
        chips[s.get("active_chip") or "none"] += 1
        eh = s.get("entry_history") or {}
        pts.append(eh.get("points", 0))
        hits.append(eh.get("event_transfers_cost", 0))
        rank = eh.get("overall_rank") or 0
        for cut in (1000, 10000, 100000):
            if 0 < rank <= cut:
                then[str(cut)] += 1
    n = max(len(squads), 1)
    summary = {"chips": dict(chips), "gw_points_mean": round(sum(pts) / n, 2), "hit_points_mean": round(sum(hits) / n, 2),
               "ranked_then_within": dict(then)}
    return c, summary


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--top", type=int, default=1000, help="how many managers from the top of the overall standings")
    ap.add_argument("--backfill", action="store_true", help="also fill every earlier gameweek that has no file")
    ap.add_argument("--force", action="store_true", help="rebuild files that already exist")
    a = ap.parse_args()

    boot = get("bootstrap-static/")
    if not boot:
        sys.exit("bootstrap not available")
    cur = next((e["id"] for e in boot["events"] if e.get("is_current")), None)
    if cur is None:
        print("no current gameweek: nothing to do")
        return
    todo = [g for g in (range(1, cur + 1) if a.backfill else [cur]) if a.force or not (OUT / f"gw{g}.csv").exists()]
    if not todo:
        print(f"GW{cur}: already pulled")
        return
    teams = {t["id"]: t["short_name"] for t in boot["teams"]}
    info = {e["id"]: (e["web_name"], teams.get(e["team"], ""), POS.get(e["element_type"], "")) for e in boot["elements"]}

    managers = top_entries(a.top)
    if len(managers) < min(a.top, 50):
        sys.exit(f"only {len(managers)} managers in the standings response: nothing pulled")
    ids = [m[0] for m in managers]
    totals = [m[1] for m in managers]
    bought, sold = Counter(), Counter()
    for tr in fetch_all([f"entry/{i}/transfers/" for i in ids]):
        for t in tr or []:
            bought[(t.get("event"), t.get("element_in"))] += 1
            sold[(t.get("event"), t.get("element_out"))] += 1

    OUT.mkdir(parents=True, exist_ok=True)
    meta_p = OUT / "meta.json"
    meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {}
    for g in todo:
        squads = [s for s in fetch_all([f"entry/{i}/event/{g}/picks/" for i in ids]) if s and s.get("picks")]
        if len(squads) < len(ids) // 2:
            print(f"GW{g}: only {len(squads)} of {len(ids)} squads read: skipped", file=sys.stderr)
            continue
        c, summary = tally(squads)
        els = set(c["own"]) | {el for (ev, el) in bought if ev == g} | {el for (ev, el) in sold if ev == g}
        rows = [{"element": el, "web_name": info.get(el, ("", "", ""))[0], "team": info.get(el, ("", "", ""))[1],
                 "pos": info.get(el, ("", "", ""))[2], "own": c["own"][el], "start": c["start"][el], "cap": c["cap"][el],
                 "vice": c["vice"][el], "bought": bought[(g, el)], "sold": sold[(g, el)]} for el in els if el is not None]
        rows.sort(key=lambda r: (-r["own"], -r["bought"], r["element"]))
        with (OUT / f"gw{g}.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=COLS)
            w.writeheader()
            w.writerows(rows)
        meta[str(g)] = {"managers": len(squads), "basis": "live" if g == cur else "backfill", "top_as_of_gw": cur,
                        "pulled_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                        "group_total_points_min": min(totals), "group_total_points_max": max(totals), **summary}
        meta_p.write_text(json.dumps(meta, indent=1, sort_keys=True), encoding="utf-8")
        print(f"GW{g}: {len(squads)} squads, {len(rows)} players, {'live' if g == cur else 'backfill'}")


if __name__ == "__main__":
    main()
