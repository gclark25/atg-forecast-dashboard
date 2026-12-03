"""
Pull askthegrid Nowcasts (SCED-level BESS SOC / base point estimates) so they
can be compared against HEN's own telemetry.

Run from the repo root. Needs ASKTHEGRID_API_KEY in the environment (same var as
orchestrator.py). Output goes to data_nowcast/, which is gitignored: this repo is
public and these pulls cover HEN's own resources, so keep them local.

IMPORTANT API LIMIT: the history window is at most 48 hours per call and covers
ONE metric per call. The API cannot backfill 60 days. To build a 60-day record,
run `pull` at least once every 48 hours (daily is safer) and let the logs
accumulate. Each row keeps `as_of` and `pulled_at`, so successive vintages of
the same timestamp are retained rather than overwritten.

Commands:

  spec    Download the nowcast OpenAPI spec and print the operations.
  assets  List batteries the model serves to data_nowcast/nowcast_assets.csv.
  probe   Print the SCED field ids (metric names) available for one battery.
  pull    Append latest values + 5-minute history to the logs.

Typical session:

  python scripts/pull_nowcasts.py assets
  python scripts/pull_nowcasts.py probe --asset <id from the CSV>
  python scripts/pull_nowcasts.py pull --only <id> --metrics soc_mwh --hours 48
  python scripts/pull_nowcasts.py pull --metrics soc_mwh,<base point field> --hours 48

Use --mode example to test the plumbing with fictional resources (no model
access needed).
"""

import argparse
import csv
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from integrations.askthegrid import AskTheGridError  # noqa: E402
from integrations.askthegrid_nowcast import (  # noqa: E402
    NowcastHTTPError,
    get_nowcast,
    get_spec,
    list_assets,
    summarize_spec,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pull_nowcasts")

OUT_DIR = ROOT / "data_nowcast"
LATEST_FIELDS = ["pulled_at", "as_of", "source", "status", "asset_id", "asset_name", "field_id", "unit", "p10", "p50", "p90"]
HISTORY_FIELDS = ["pulled_at", "as_of", "source", "asset_id", "asset_name", "metric", "unit", "interval_minutes", "ts", "p10", "p50", "p90"]
FATAL_STATUS = (400, 401, 403)  # bad request, bad key, org not granted model output: no point continuing


def append_csv(path: Path, fieldnames: list, rows: list) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists() or path.stat().st_size == 0
    with open(path, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        if new_file:
            w.writeheader()
        w.writerows(rows)
    return len(rows)


def resolve_assets(args) -> list:
    ids = list(args.only or [])
    if args.ids_file:
        ids += [ln.strip() for ln in Path(args.ids_file).read_text().splitlines() if ln.strip()]
    if ids:
        return [{"id": i, "name": ""} for i in ids]
    assets = list(list_assets(args.kind, args.match, args.mode))
    log.info("catalog returned %d %s assets", len(assets), args.kind)
    return assets


def cmd_spec(args):
    spec = get_spec()
    out = OUT_DIR / "nowcast_openapi.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(spec, indent=2))
    print(f"Saved spec to {out}\n")
    print(summarize_spec(spec))


def cmd_assets(args):
    rows = [{"kind": a["kind"], "id": a["id"], "name": a.get("name", "")} for a in list_assets(args.kind, args.match, args.mode)]
    out = OUT_DIR / "nowcast_assets.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["kind", "id", "name"])
        w.writeheader()
        w.writerows(rows)
    print(f"Wrote {len(rows)} assets to {out}")


def cmd_probe(args):
    resp = get_nowcast(args.kind, args.asset, mode=args.mode)
    a = resp.get("asset", {})
    print(f"asset: {a.get('id')} ({a.get('name')})  source={resp.get('source')}  asOf={resp.get('asOf')}  status={resp.get('status')}")
    print(f"{'field id':32} {'unit':5} {'p10':>10} {'p50':>10} {'p90':>10}")
    for f in resp.get("latest", []):
        q = f.get("quantiles") or {}
        fmt = lambda v: "-" if v is None else f"{v:.3f}"  # noqa: E731
        print(f"{f['id']:32} {f['unit']:5} {fmt(q.get('p10')):>10} {fmt(q.get('p50')):>10} {fmt(q.get('p90')):>10}")


def cmd_pull(args):
    assets = resolve_assets(args)
    metrics = [m.strip() for m in args.metrics.split(",") if m.strip()]
    discover = metrics == ["all"]
    pulled_at = datetime.now(timezone.utc).isoformat()
    latest_rows, history_rows, failures = [], [], []

    def take_history(resp, base):
        h = resp.get("history")
        if not h:
            return
        for p in h.get("points", []):
            history_rows.append({**base, "metric": h["id"], "unit": h["unit"], "interval_minutes": h["intervalMinutes"],
                                 "ts": p["ts"], "p10": p["p10"], "p50": p["p50"], "p90": p["p90"]})

    for i, a in enumerate(assets, 1):
        aid = a["id"]
        try:
            first_metric = None if discover else metrics[0]
            resp = get_nowcast(args.kind, aid, first_metric, args.hours, args.mode)
            info = resp.get("asset", {})
            base = {"pulled_at": pulled_at, "as_of": resp.get("asOf"), "source": resp.get("source"),
                    "asset_id": info.get("id", aid), "asset_name": info.get("name", a.get("name", ""))}
            for f in resp.get("latest", []):
                q = f.get("quantiles") or {}
                latest_rows.append({**base, "status": resp.get("status"), "field_id": f["id"], "unit": f["unit"],
                                    "p10": q.get("p10"), "p50": q.get("p50"), "p90": q.get("p90")})
            take_history(resp, base)

            todo = [f["id"] for f in resp.get("latest", [])] if discover else metrics[1:]
            for m in todo:
                take_history(get_nowcast(args.kind, aid, m, args.hours, args.mode), base)
                time.sleep(args.sleep)
            log.info("[%d/%d] %s ok", i, len(assets), aid)
        except NowcastHTTPError as e:
            if e.status in FATAL_STATUS:
                sys.exit(f"Stopping: {e}")
            log.error("[%d/%d] %s skipped: %s", i, len(assets), aid, e)
            failures.append(aid)
        time.sleep(args.sleep)

    n_l = append_csv(OUT_DIR / "nowcast_latest_log.csv", LATEST_FIELDS, latest_rows)
    n_h = append_csv(OUT_DIR / "nowcast_history_log.csv", HISTORY_FIELDS, history_rows)
    print(f"Appended {n_l} latest rows and {n_h} history rows under {OUT_DIR}")
    if failures:
        print(f"{len(failures)} assets skipped: {', '.join(failures)}")
        sys.exit(1)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--kind", default="battery", choices=["battery", "generator", "load"])
        sp.add_argument("--mode", default="model", choices=["model", "example"])

    sub.add_parser("spec", help="download + summarise the nowcast OpenAPI spec").set_defaults(fn=cmd_spec)

    a = sub.add_parser("assets", help="list resources to CSV")
    common(a)
    a.add_argument("--match", help="name/ID substring filter (the API's q param)")
    a.set_defaults(fn=cmd_assets)

    pr = sub.add_parser("probe", help="show the SCED field ids available for one asset")
    common(pr)
    pr.add_argument("--asset", required=True)
    pr.set_defaults(fn=cmd_probe)

    pl = sub.add_parser("pull", help="append latest + history to the logs")
    common(pl)
    pl.add_argument("--match", help="name/ID substring filter when pulling from the catalog")
    pl.add_argument("--only", action="append", help="skip the catalog; pull just these ids (repeatable)")
    pl.add_argument("--ids-file", help="text file, one asset id per line")
    pl.add_argument("--metrics", default="soc_mwh", help="comma list of SCED fields for history, or 'all' (default soc_mwh)")
    pl.add_argument("--hours", type=int, default=48, choices=range(1, 49), metavar="1-48", help="history window (API max 48)")
    pl.add_argument("--sleep", type=float, default=0.2, help="seconds between calls")
    pl.set_defaults(fn=cmd_pull)

    args = p.parse_args()
    try:
        args.fn(args)
    except AskTheGridError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
