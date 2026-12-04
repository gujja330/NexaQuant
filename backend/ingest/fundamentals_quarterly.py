"""Quarterly statement backfill + archive seeding (pipeline step, both markets).

    python -m backend.ingest.fundamentals_quarterly --market india|usa [--budget 80]

Each run fetches the quarterly balance sheet, income statement and cash flow
for up to `budget` tickers that were not checked in the last RECHECK_DAYS,
and appends quarters not yet stored (backend.ingest.fundamentals_history).
After a few runs every ticker is covered; afterwards each is re-checked
about every three weeks, which picks up new quarters as companies report.

The first run also seeds the dated archive from snapshots already on disk:
today's provider snapshot and, for India, earlier versions kept in git.
Always exits 0: missing fundamentals never block a delivery.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import date
from io import BytesIO
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from backend.ingest import fundamentals_history as fh  # noqa: E402

RECHECK_DAYS = 20
TIME_CAP_S = 90      # per run; a few runs cover the universe
SNAPSHOT_SOURCES = {"india": "data/raw/india/fundamentals.parquet",
                    "usa": "usa/reports/fundamentals.json"}

# provider row label -> stored field (first label present wins)
FIELDS = {
    "total_debt": ("Total Debt",),
    "equity": ("Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest"),
    "cash": ("Cash And Cash Equivalents", "Cash Cash Equivalents And Short Term Investments"),
    "revenue": ("Total Revenue", "Operating Revenue"),
    "ebit": ("EBIT", "Operating Income"),
    "interest_expense": ("Interest Expense", "Interest Expense Non Operating"),
    "net_income": ("Net Income", "Net Income Common Stockholders"),
    "operating_cash_flow": ("Operating Cash Flow", "Cash Flow From Continuing Operating Activities"),
}


def universe(market: str) -> list:
    if market == "india":
        from india.data_nse import UNIVERSE
        names = {s.replace(".NS", "") for s in UNIVERSE if not s.startswith("^")}
        # Nifty 500 shadow names too (NSE's cached list), so their debt /
        # interest / cash-flow gates have quarterly data.
        wide = ROOT / "data" / "reference" / "nse" / "ind_nifty500list.csv"
        if wide.is_file():
            names |= set(pd.read_csv(wide)["Symbol"].astype(str))
        return sorted(names)
    u = json.loads((ROOT / "usa" / "reports" / "universe.json").read_text(encoding="utf-8"))
    names = {str(t.get("symbol")) for t in (u.get("tickers") or []) if t.get("symbol")}
    # S&P 400 mid-cap shadow names too (CEO 2026-12-04), so their gates have data.
    wide = ROOT / "data" / "reference" / "usa" / "sp400_constituents.csv"
    if wide.is_file():
        names |= set(pd.read_csv(wide, dtype=str)["Symbol"].str.strip().str.replace(".", "-", regex=False))
    return sorted(names)


def _pick(frame: pd.DataFrame, labels, col):
    if frame is None or frame.empty:
        return None
    for lab in labels:
        if lab in frame.index:
            v = frame.loc[lab, col]
            if pd.notna(v):
                return float(v)
    return None


def quarters_for(ticker: str, market: str) -> dict:
    import yfinance as yf
    from backend.ingest.ticker_health import yahoo_symbol
    t = yf.Ticker(yahoo_symbol(ROOT, market, ticker))
    frames = [t.quarterly_balance_sheet, t.quarterly_income_stmt, t.quarterly_cashflow]
    periods = sorted({c for f in frames if f is not None and not f.empty for c in f.columns})
    out = {}
    for pe in periods:
        rec = {}
        for field, labels in FIELDS.items():
            rec[field] = next((v for v in (_pick(f, labels, pe) if pe in f.columns else None
                                           for f in frames if f is not None and not f.empty)
                               if v is not None), None)
        eq, debt = rec.get("equity"), rec.get("total_debt")
        rec["debt_to_equity"] = round(debt / eq, 4) if debt is not None and eq and eq > 0 else None
        ie, ebit = rec.get("interest_expense"), rec.get("ebit")
        rec["interest_coverage"] = round(ebit / abs(ie), 2) if ebit is not None and ie else None
        out[pd.Timestamp(pe).date().isoformat()] = rec
    return out


def _checked_path(market: str) -> Path:
    return ROOT / "data" / "history" / f"fundamentals_quarterly_checked_{market}.json"


def seed(market: str) -> int:
    """Put snapshots that already exist on disk into the archive (once)."""
    if len(fh.load(ROOT, market)):
        return 0
    added = 0
    src = SNAPSHOT_SOURCES[market]
    versions = []
    if market == "india":
        try:
            log = subprocess.run(["git", "log", "--format=%H %ad", "--date=short", "--", src],
                                 cwd=ROOT, capture_output=True, text=True, timeout=60).stdout.split("\n")
            for line in reversed([l for l in log if l.strip()]):
                sha, day = line.split()
                blob = subprocess.run(["git", "show", f"{sha}:{src}"], cwd=ROOT,
                                      capture_output=True, timeout=60).stdout
                if blob:
                    versions.append((day, pd.read_parquet(BytesIO(blob))))
        except Exception as error:
            print(f"  git history not read: {type(error).__name__}")
    p = ROOT / src
    if p.is_file():
        day = date.fromtimestamp(p.stat().st_mtime).isoformat()
        if market == "india":
            versions.append((day, pd.read_parquet(p)))
        else:
            tick = json.loads(p.read_text(encoding="utf-8")).get("tickers") or {}
            versions.append((day, {k: v for k, v in tick.items() if v.get("available")}))
    for day, data in versions:
        if isinstance(data, pd.DataFrame):
            data = data.drop(columns=[c for c in ("quality_score",) if c in data.columns]).to_dict("index")
        added += fh.record_snapshot(ROOT, market, data, day)
    return added


def run(market: str, budget: int) -> dict:
    seeded = seed(market)
    cp = _checked_path(market)
    checked = json.loads(cp.read_text(encoding="utf-8")) if cp.is_file() else {}
    today = date.today()
    due = [t for t in universe(market)
           if (today - date.fromisoformat(checked.get(t, "1900-01-01"))).days >= RECHECK_DAYS]
    t0, done, added, failed = time.time(), 0, 0, 0
    for ticker in due[:budget]:
        if time.time() - t0 > TIME_CAP_S:
            break
        try:
            added += fh.record_quarters(ROOT, market, ticker, quarters_for(ticker, market),
                                        today.isoformat())
            checked[ticker] = today.isoformat()
        except Exception:
            failed += 1
        done += 1
        time.sleep(0.1)
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text(json.dumps(checked, indent=1, sort_keys=True), encoding="utf-8")
    left = max(0, len(due) - done)
    print(f"  [fundamentals:{market}] seeded {seeded} snapshot row(s) · checked {done} ticker(s) "
          f"· +{added} quarter(s) · {failed} failed · {left} still due")
    return {"seeded": seeded, "checked": done, "added": added, "failed": failed, "left": left}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["india", "usa"], required=True)
    ap.add_argument("--budget", type=int, default=80)
    args = ap.parse_args()
    try:
        run(args.market, args.budget)
    except Exception as error:
        print(f"  [fundamentals:{args.market}] skipped: {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
