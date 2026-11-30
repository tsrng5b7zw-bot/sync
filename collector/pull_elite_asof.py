#!/usr/bin/env python3
"""
The top managers' squads in past gameweeks, chosen as they stood at the time.

Usage:
  python collector/pull_elite_asof.py                        # every finished gameweek
  python collector/pull_elite_asof.py --max-pool 50000 --minutes 60

For each finished gameweek k, the group is every manager whose overall rank after gameweek k was
--top or better (default 1,000), and data/elite/asof/gw<k>.csv holds their gameweek-k squads as
counts per player, in the same columns as data/elite/gw<k>.csv. Nothing that happened after
gameweek k enters the choice, so a file can fairly be compared with gameweek k+1 and later.

FPL keeps no old standings, so the group is found in a pool: the first managers of today's overall
standings, whose histories give their overall rank after every gameweek. Managers who have since
fallen below the pool are missed, and data/elite/asof/meta.json gives, per gameweek, the share of
the group that was found ("coverage"). Those missed are the ones whose later weeks went worst, so a
gameweek with low coverage still flatters the group: rely only on gameweeks with coverage near 100%.
The pool grows until every gameweek from --target-from on reaches --target, or until --max-pool or
--minutes runs out.

Only counts are stored. No manager, team name or entry id is written or printed.
"""
import argparse, csv, datetime as dt, json, sys, time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pull_elite as pe  # noqa: E402  (same folder: get, fetch_all, tally, the overall league)

OUT = pe.ROOT / "data" / "elite" / "asof"
CHUNK = 100   # standings pages per step (5,000 managers)


def fetch_retry(paths):
    """fetch_all, then one more try for anything that failed; results in the order asked."""
    res = pe.fetch_all(paths)
    miss = [i for i, r in enumerate(res) if r is None]
    if miss:
        for i, r in zip(miss, pe.fetch_all([paths[i] for i in miss])):
            res[i] = r
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--top", type=int, default=1000, help="the group is this many managers in each gameweek")
    ap.add_argument("--target-from", type=int, default=7, help="first gameweek that must reach --target")
    ap.add_argument("--target", type=float, default=0.90, help="coverage at which the pool stops growing")
    ap.add_argument("--max-pool", type=int, default=150000, help="most managers of today's standings to search")
    ap.add_argument("--minutes", type=float, default=120, help="time limit for growing the pool")
    ap.add_argument("--min-found", type=int, default=200, help="skip a gameweek with fewer of the group found")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--pause", type=float, default=0.15)
    a = ap.parse_args()
    pe.WORKERS, pe.PAUSE = a.workers, a.pause
    t0 = time.time()

    boot = pe.get("bootstrap-static/")
    if not boot:
        sys.exit("bootstrap not available")
    weeks = [e["id"] for e in boot["events"] if e.get("finished") and e.get("data_checked")]
    if not weeks:
        print("no finished gameweek: nothing to do")
        return
    targets = [k for k in weeks if k >= a.target_from] or weeks[-1:]
    teams = {t["id"]: t["short_name"] for t in boot["teams"]}
    info = {e["id"]: (e["web_name"], teams.get(e["team"], ""), pe.POS.get(e["element_type"], "")) for e in boot["elements"]}

    # 1. grow the pool until the group of every target gameweek is found well enough
    group = {k: set() for k in weeks}
    cutoff = {k: None for k in weeks}          # lowest total after gameweek k inside the group found
    now_rank, page, missing_pages, missing_hist = {}, 1, 0, 0
    pool_min_total, reason = None, "end of the standings"
    while True:
        res = fetch_retry([f"leagues-classic/{pe.OVERALL}/standings/?page_standings={p}" for p in range(page, page + CHUNK)])
        if page == 1 and (not res[0] or "overall" not in str((res[0].get("league") or {}).get("name", "")).lower()):
            sys.exit("the overall league has moved: nothing pulled")
        page += CHUNK
        ids, last = [], False
        for j in res:
            if not j:
                missing_pages += 1
                continue
            for r in j["standings"]["results"]:
                if r["entry"] not in now_rank:
                    now_rank[r["entry"]] = r["rank"]
                    ids.append(r["entry"])
                    pool_min_total = r["total"] if pool_min_total is None else min(pool_min_total, r["total"])
            last = last or not j["standings"].get("has_next")
        if not ids:
            reason = "standings unavailable" if missing_pages else reason
            break
        hist = fetch_retry([f"entry/{i}/history/" for i in ids])
        bad = sum(h is None for h in hist)
        missing_hist += bad
        for i, h in zip(ids, hist):
            for ev in (h or {}).get("current", []):
                k, r = ev.get("event"), ev.get("overall_rank")
                if k in group and r and r <= a.top:
                    group[k].add(i)
                    tp = ev.get("total_points")
                    if tp is not None and (cutoff[k] is None or tp < cutoff[k]):
                        cutoff[k] = tp
        cov = {k: min(len(group[k]) / a.top, 1.0) for k in weeks}
        mins = (time.time() - t0) / 60
        print(f"pool {len(now_rank):,} | {mins:.0f} min | pages missing {missing_pages}, histories missing {missing_hist}"
              f" | coverage " + " ".join(f"GW{k} {cov[k]:.0%}" for k in weeks), flush=True)
        if bad > len(ids) // 2:
            reason = "FPL refused most requests"
            break
        if min(cov[k] for k in targets) >= a.target:
            reason = "coverage target reached"
            break
        if last:
            break
        if len(now_rank) >= a.max_pool:
            reason = "pool limit"
            break
        if mins >= a.minutes:
            reason = "time limit"
            break
    print(f"pool stopped at {len(now_rank):,} managers: {reason}", flush=True)

    # 2. the squads and transfers of each gameweek's group
    write = [k for k in weeks if len(group[k]) >= a.min_found]
    for k in weeks:
        if k not in write:
            print(f"GW{k}: only {len(group[k])} of the group found: skipped")
    members = sorted(set().union(*(group[k] for k in write))) if write else []
    moves = {}
    for i, tr in zip(members, fetch_retry([f"entry/{i}/transfers/" for i in members])):
        moves[i] = [(t.get("event"), t.get("element_in"), t.get("element_out")) for t in (tr or [])]
    OUT.mkdir(parents=True, exist_ok=True)
    meta_p = OUT / "meta.json"
    meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {}
    for k in write:
        ids = sorted(group[k])
        squads = [s for s in fetch_retry([f"entry/{i}/event/{k}/picks/" for i in ids]) if s and s.get("picks")]
        if len(squads) < len(ids) // 2:
            print(f"GW{k}: only {len(squads)} of {len(ids)} squads read: skipped", file=sys.stderr)
            continue
        c, summary = pe.tally(squads)
        bought, sold = Counter(), Counter()
        for i in ids:
            for ev, el_in, el_out in moves.get(i, []):
                if ev == k:
                    bought[el_in] += 1
                    sold[el_out] += 1
        els = (set(c["own"]) | set(bought) | set(sold)) - {None}
        rows = [{"element": el, "web_name": info.get(el, ("", "", ""))[0], "team": info.get(el, ("", "", ""))[1],
                 "pos": info.get(el, ("", "", ""))[2], "own": c["own"][el], "start": c["start"][el], "cap": c["cap"][el],
                 "vice": c["vice"][el], "bought": bought[el], "sold": sold[el]} for el in els]
        rows.sort(key=lambda r: (-r["own"], -r["bought"], r["element"]))
        with (OUT / f"gw{k}.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=pe.COLS)
            w.writeheader()
            w.writerows(rows)
        now = [now_rank[i] for i in ids]
        meta[str(k)] = {"managers": len(squads), "found": len(ids), "coverage": round(min(len(ids) / a.top, 1.0), 3),
                        "basis": "asof", "top": a.top, "rank_after_gw": k, "cutoff_total_points": cutoff[k],
                        "pool": len(now_rank), "pool_rank_max": max(now_rank.values()), "pool_total_points_min": pool_min_total,
                        "pool_stopped": reason, "pages_missing": missing_pages, "histories_missing": missing_hist,
                        "now_within": {str(n): sum(r <= n for r in now) for n in (1000, 10000, 100000)},
                        "pulled_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **summary}
        meta_p.write_text(json.dumps(meta, indent=1, sort_keys=True), encoding="utf-8")
        nw = meta[str(k)]["now_within"]
        print(f"GW{k}: {len(squads)} squads, {len(ids)} of the group found ({meta[str(k)]['coverage']:.0%}); "
              f"in today's top 1,000 / 10,000 / 100,000: {nw['1000']} / {nw['10000']} / {nw['100000']}", flush=True)


if __name__ == "__main__":
    main()
