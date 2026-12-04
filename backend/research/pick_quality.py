"""Quality flags on the CURRENT picks, both markets - SHADOW (label + track).

CEO 2026-12-04: the Nifty 500 gates (wide_universe.py) also say something
about the stocks AEGIS already holds. Every ACTIVE R2 position is checked
daily with the same gates and the same data-derived thresholds (taken from
that market's own scored universe):

  liquidity     60-day median traded value in the bottom 10% of the universe
  debt          quarterly debt/equity in the worst 10% of non-financials
  interest      interest cover in the weakest 10% of non-financials
  cash_flow     latest quarterly operating cash flow <= 0
  history       fewer than 250 trading days of prices
  price_data    bad or stale bars
  surveillance  (India only) NSE trade-for-trade, GSM/ASM, price band <= 5%

A pick is FLAGGED when any gate FAILS, CLEAN when all pass, INCOMPLETE when
a gate could not be decided (missing data is never treated as a pass).

Nothing here changes a pick, the workbook or Telegram. The question it
collects evidence for: do FLAGGED picks do worse than CLEAN ones? Each
position is grouped by its status on the first day it was checked, and its
return is measured from that day's close. Distinct first-check DATES are the
evidence unit (many picks on one day are one episode); no verdict is
reported below MIN_DATES.

    python -m backend.research.pick_quality --market india|usa
Output: reports/research/pick_quality_<market>.json and a daily line in
reports/research/pick_quality_<market>_daily.jsonl (always exits 0).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

MIN_DATES = 20


def status_of(gates: dict) -> str:
    vals = set(gates.values())
    return "FLAGGED" if "FAIL" in vals else "INCOMPLETE" if vals & {"UNKNOWN", "STALE"} else "CLEAN"


def _close_on(root: Path, market: str, ticker: str, day=None):
    from backend.research import wide_universe as w
    df = w._read(Path(root) / w.PRICE_DIRS[market] / f"{ticker}_D1.parquet")
    if df is None or df.empty:
        return None
    s = df["close"] if day is None else df.loc[df.index <= pd.Timestamp(day), "close"]
    return float(s.iloc[-1]) if len(s) else None


def check(root: Path, market: str, positions: list) -> list:
    """positions: [(opportunity_id, ticker, created_date)]."""
    from backend.ingest.fundamentals_history import as_of
    from backend.research import wide_universe as w
    tickers = sorted({t for _, t, _ in positions})
    universe = w.current_universe(market)
    sectors = w.sector_info(root, market, universe | set(tickers))
    fin = w.financial_map(root, market, universe | set(tickers), sectors)
    th = w.thresholds(root, market, fin)
    q = as_of(root, market, date.today())
    qmap = {r["ticker"]: r["quarter"] for _, r in q.iterrows()} if len(q) else {}
    session = th.get("latest_session")
    listings = w.surveillance(root) if market == "india" else None
    rows = []
    for oid, ticker, created in positions:
        df = w._read(Path(root) / w.PRICE_DIRS[market] / f"{ticker}_D1.parquet")
        extra = {"listing": (listings or {}).get(ticker)} if market == "india" else {}
        r = w.checks(df, th, qmap.get(ticker), fin.get(ticker), session or "1900-01-01", **extra)
        sec = sectors.get(ticker) or {}
        rows.append({"opportunity_id": oid, "ticker": ticker, "entry_date": created,
                     "sector": sec.get("sector") or "UNKNOWN",
                     "sector_code": sec.get("sector_code"), "sector_detail": sec.get("sector_detail"),
                     "sector_source": sec.get("source"),
                     "status": status_of(r["gates"]),
                     "flags": sorted(k for k, v in r["gates"].items() if v == "FAIL"),
                     "close": round(float(df["close"].iloc[-1]), 4) if df is not None and len(df) else None,
                     **r})
    return rows, th


def outcomes(root: Path, market: str, log: list, registry: dict) -> dict:
    """Group each position by its FIRST checked status; return since that day."""
    first = {}
    for line in log:
        for p in line.get("picks", []):
            first.setdefault(p["opportunity_id"], (line["asof"], p["status"], p["ticker"], p.get("close")))
    groups = {}
    for oid, (day, status, ticker, start) in first.items():
        if not start:
            continue
        opp = registry.get(oid)
        end_day = opp.closed_date if opp is not None and opp.status == "CLOSED" and opp.closed_date else None
        end = _close_on(root, market, ticker, end_day)
        if end is None:
            continue
        g = groups.setdefault(status, {"returns": [], "dates": set()})
        g["returns"].append((end / start - 1) * 100)
        g["dates"].add(day)
    out = {}
    for status, g in sorted(groups.items()):
        s = pd.Series(g["returns"])
        out[status] = {"n_positions": int(len(s)), "n_first_check_dates": len(g["dates"]),
                       "mean_return_pct": round(float(s.mean()), 3),
                       "median_return_pct": round(float(s.median()), 3),
                       "positive_pct": round(100 * float((s > 0).mean()), 1)}
    n_dates = min((v["n_first_check_dates"] for k, v in out.items() if k in ("FLAGGED", "CLEAN")),
                  default=0)
    if {"FLAGGED", "CLEAN"} <= set(out) and n_dates >= MIN_DATES:
        diff = out["FLAGGED"]["mean_return_pct"] - out["CLEAN"]["mean_return_pct"]
        verdict = f"FLAGGED minus CLEAN mean return = {diff:+.2f}pp over >= {n_dates} dates"
    else:
        verdict = f"INSUFFICIENT EVIDENCE (need {MIN_DATES} first-check dates in both groups, have {n_dates})"
    return {"by_status": out, "verdict": verdict}


def run(root: Path, market: str) -> dict:
    from backend.research.opportunity_registry import load_all
    opps = [o for g in load_all(root).values() for o in g if o.market.lower() == market and o.runner == "R2"]
    registry = {o.opportunity_id: o for o in opps}
    active = sorted({(o.opportunity_id, o.ticker, o.created_date) for o in opps if o.status == "ACTIVE"})
    rows, th = check(root, market, active)
    asof = date.today().isoformat()
    daily = Path(root) / "reports" / "research" / f"pick_quality_{market}_daily.jsonl"
    daily.parent.mkdir(parents=True, exist_ok=True)
    log = [json.loads(x) for x in daily.read_text(encoding="utf-8").splitlines() if x.strip()] \
        if daily.is_file() else []
    if not any(line.get("asof") == asof for line in log):     # one line per day
        line = {"asof": asof, "picks": [{k: r[k] for k in ("opportunity_id", "ticker", "sector", "status",
                                                             "flags", "close")} for r in rows]}
        with daily.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line))
            fh.write(chr(10))
        log.append(line)
    counts = pd.Series([r["status"] for r in rows]).value_counts().to_dict() if rows else {}
    by_flag = pd.Series([f for r in rows for f in r["flags"]]).value_counts().to_dict() if rows else {}
    out = {"schema": "aegis.research.pick_quality.v1", "market": market, "mode": "SHADOW",
           "asof": asof, "run_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "reading": ("Labels only - picks, workbook and Telegram are unchanged. FLAGGED = at "
                       "least one gate failed; INCOMPLETE = data missing for a gate."),
           "thresholds": th, "status_counts": counts, "flag_counts": by_flag,
           "outcomes": outcomes(root, market, log, registry), "picks": rows}
    p = Path(root) / "reports" / "research" / f"pick_quality_{market}.json"
    p.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(f"  [pick-quality:{market}] {len(rows)} active picks · {counts} · flags {by_flag} · "
          f"{out['outcomes']['verdict']}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["india", "usa"], required=True)
    args = ap.parse_args()
    try:
        run(ROOT, args.market)
    except Exception as error:
        print(f"  [pick-quality:{args.market}] skipped: {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
