"""India wide-universe shadow (Nifty 500), phase 1: collect + gate, daily.

CEO 2026-12-03: India scores only the Nifty 200 (~228 names). Before letting
the next ~270 Nifty 500 names anywhere near a pick, they are collected and
screened every day in SHADOW (recorded, never sent), so evidence on them
starts accumulating now.

  universe  NSE's own published list (ind_nifty500list.csv, cached; refreshed
            weekly) minus the names India already scores. Never hand-listed.
  prices    data/raw/india_wide/<SYMBOL>_D1.parquet, append-only, kept apart
            from data/raw/india so no production engine sees them.
  gates     every threshold is taken from the CURRENT India universe's own
            distribution, not picked by hand:
              history     >= 250 trading days of bars
              liquidity   median 60-day traded value >= the 10th percentile
                          of today's scored universe
              price data  no non-positive closes, last bar = latest session
              debt        quarterly debt/equity <= 90th percentile of today's
                          universe (financial-services names exempt: debt is
                          their raw material)
              interest    interest cover >= 10th percentile of today's
                          universe (financials exempt)
              cash        latest quarterly operating cash flow > 0
            Fundamentals come from the dated archive
            (backend.ingest.fundamentals_history); a name with no quarter yet
            is UNKNOWN for that gate, never silently passed.
Phase 2 (separate): score the names that pass with the same R2 models.

    python -m backend.research.wide_universe [--budget-seconds 120]
Output: reports/research/wide_universe_india.json (always exits 0)
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

LIST_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"
LIST_CACHE = Path("data/reference/nse/ind_nifty500list.csv")
WIDE_DIR = Path("data/raw/india_wide")
LIST_MAX_AGE_DAYS = 7
MIN_BARS = 250
FINANCIALS = {"Financial Services"}


def nifty500(root: Path) -> pd.DataFrame:
    p = Path(root) / LIST_CACHE
    fresh = p.is_file() and (time.time() - p.stat().st_mtime) < LIST_MAX_AGE_DAYS * 86400
    if not fresh:
        try:
            body = urllib.request.urlopen(urllib.request.Request(
                LIST_URL, headers={"User-Agent": "Mozilla/5.0"}), timeout=30).read()
            df = pd.read_csv(io.BytesIO(body))
            if {"Symbol", "Industry"} <= set(df.columns) and len(df) >= 400:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(body)
        except Exception as error:
            print(f"  Nifty 500 list not refreshed ({type(error).__name__}); using cache")
    return pd.read_csv(p) if p.is_file() else pd.DataFrame(columns=["Symbol", "Industry"])


def current_universe() -> set:
    from india.data_nse import UNIVERSE
    return {s.replace(".NS", "") for s in UNIVERSE if not s.startswith("^")}


def _read(p: Path):
    if not p.is_file():
        return None
    df = pd.read_parquet(p)
    df.index = pd.to_datetime(df.index)
    df.columns = [str(c).lower() for c in df.columns]
    if "volume" not in df.columns and "tick_volume" in df.columns:   # India raw bars
        df = df.rename(columns={"tick_volume": "volume"})
    return df.sort_index()


def refresh_prices(root: Path, symbols: list, budget_s: float) -> dict:
    """Append new daily bars (yfinance, .NS). Oldest-updated first, time-capped."""
    import yfinance as yf
    from scripts.check_data_freshness import completed_nse_session
    session = pd.Timestamp(completed_nse_session())
    folder = Path(root) / WIDE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    def age(s):
        df = _read(folder / f"{s}_D1.parquet")
        return pd.Timestamp("1900-01-01") if df is None or df.empty else df.index.max()
    order = sorted(symbols, key=age)
    t0, n_ok, n_fail = time.time(), 0, 0
    for sym in order:
        if time.time() - t0 > budget_s:
            break
        p = folder / f"{sym}_D1.parquet"
        saved = _read(p)
        if saved is not None and not saved.empty and saved.index.max() >= session:
            continue
        try:
            period = "1mo" if saved is not None and len(saved) >= MIN_BARS else "5y"
            raw = yf.Ticker(f"{sym}.NS").history(period=period, auto_adjust=True)
            raw.index = pd.to_datetime(raw.index).tz_localize(None)
            raw.columns = [str(c).lower() for c in raw.columns]
            raw = raw.loc[raw.index <= session, [c for c in ("open", "high", "low", "close", "volume") if c in raw]]
            raw = raw[raw["close"] > 0]
            if saved is not None and not saved.empty:
                raw = pd.concat([saved, raw.loc[raw.index > saved.index.max(), saved.columns]])
            if raw.empty:
                raise ValueError("empty")
            tmp = p.with_suffix(".tmp.parquet")
            raw.to_parquet(tmp)
            tmp.replace(p)
            n_ok += 1
        except Exception:
            n_fail += 1
        time.sleep(0.05)
    return {"updated": n_ok, "failed": n_fail, "seconds": round(time.time() - t0, 1)}


def _traded_value(df) -> float | None:
    if df is None or len(df) < 60 or "volume" not in df:
        return None
    tail = df.tail(60)
    return float((tail["close"] * tail["volume"]).median())


def thresholds(root: Path) -> dict:
    """Gate levels from today's scored India universe (never hand-set)."""
    from backend.ingest.fundamentals_history import as_of
    tv = [_traded_value(_read(Path(root) / "data/raw/india" / f"{s}_D1.parquet"))
          for s in sorted(current_universe())]
    tv = pd.Series([v for v in tv if v])
    q = as_of(root, "india", date.today())
    core = q[q["ticker"].isin(current_universe())] if len(q) else q
    de = pd.Series([r["quarter"].get("debt_to_equity") for _, r in core.iterrows()
                    if r["quarter"] and r["quarter"].get("debt_to_equity") is not None]) if len(core) else pd.Series([], dtype=float)
    ic = pd.Series([r["quarter"].get("interest_coverage") for _, r in core.iterrows()
                    if r["quarter"] and r["quarter"].get("interest_coverage") is not None]) if len(core) else pd.Series([], dtype=float)
    return {"min_traded_value": float(tv.quantile(0.10)) if len(tv) else None,
            "max_debt_to_equity": float(de.quantile(0.90)) if len(de) >= 30 else None,
            "min_interest_coverage": float(ic.quantile(0.10)) if len(ic) >= 30 else None,
            "basis": {"traded_value_names": int(len(tv)), "debt_names": int(len(de)),
                      "interest_names": int(len(ic))}}


def gate(root: Path, sym: str, industry: str, th: dict, quarter: dict | None, session) -> dict:
    df = _read(Path(root) / WIDE_DIR / f"{sym}_D1.parquet")
    g = {}
    g["history"] = "PASS" if df is not None and len(df) >= MIN_BARS else "FAIL"
    tv = _traded_value(df)
    g["liquidity"] = ("UNKNOWN" if tv is None or th["min_traded_value"] is None
                      else "PASS" if tv >= th["min_traded_value"] else "FAIL")
    g["price_data"] = ("FAIL" if df is None or df.empty or (df["close"] <= 0).any()
                       else "PASS" if df.index.max() >= pd.Timestamp(session) else "STALE")
    fin = industry in FINANCIALS
    de = (quarter or {}).get("debt_to_equity")
    ic = (quarter or {}).get("interest_coverage")
    ocf = (quarter or {}).get("operating_cash_flow")
    g["debt"] = ("EXEMPT" if fin else "UNKNOWN" if de is None or th["max_debt_to_equity"] is None
                 else "PASS" if de <= th["max_debt_to_equity"] else "FAIL")
    g["interest"] = ("EXEMPT" if fin else "UNKNOWN" if ic is None or th["min_interest_coverage"] is None
                     else "PASS" if ic >= th["min_interest_coverage"] else "FAIL")
    g["cash_flow"] = ("EXEMPT" if fin else "UNKNOWN" if ocf is None else "PASS" if ocf > 0 else "FAIL")
    vals = set(g.values())
    verdict = "FAIL" if "FAIL" in vals else "PENDING" if vals & {"UNKNOWN", "STALE"} else "ELIGIBLE"
    return {"symbol": sym, "industry": industry, "gates": g, "verdict": verdict,
            "traded_value": round(tv, 0) if tv else None, "debt_to_equity": de,
            "interest_coverage": ic, "operating_cash_flow": ocf}


def run(root: Path, budget_s: float) -> dict:
    from backend.ingest.fundamentals_history import as_of
    from scripts.check_data_freshness import completed_nse_session
    lst = nifty500(root)
    core = current_universe()
    extra = lst[~lst["Symbol"].isin(core)]
    prices = refresh_prices(root, sorted(extra["Symbol"]), budget_s)
    th = thresholds(root)
    q = as_of(root, "india", date.today())
    qmap = {r["ticker"]: r["quarter"] for _, r in q.iterrows()} if len(q) else {}
    session = completed_nse_session()
    rows = [gate(root, r.Symbol, r.Industry, th, qmap.get(r.Symbol), session)
            for r in extra.itertuples()]
    counts = pd.Series([r["verdict"] for r in rows]).value_counts().to_dict() if rows else {}
    out = {"schema": "aegis.research.wide_universe.v1", "market": "india", "mode": "SHADOW",
           "asof": date.today().isoformat(), "session": session.isoformat(),
           "nifty500_names": int(len(lst)), "already_scored": int(len(lst) - len(extra)),
           "extra_names": int(len(extra)), "verdicts": counts, "thresholds": th,
           "price_refresh": prices, "names": rows}
    p = Path(root) / "reports" / "research" / "wide_universe_india.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    hist = Path(root) / "reports" / "research" / "wide_universe_india_daily.jsonl"
    with hist.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"asof": out["asof"], "session": out["session"], "verdicts": counts,
                             "eligible": [r["symbol"] for r in rows if r["verdict"] == "ELIGIBLE"]}))
        fh.write(chr(10))
    print(f"  [wide-universe:india] Nifty 500 {len(lst)} · extra {len(extra)} · prices +{prices['updated']} "
          f"({prices['failed']} failed, {prices['seconds']}s) · {counts}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget-seconds", type=float, default=120)
    args = ap.parse_args()
    try:
        run(ROOT, args.budget_seconds)
    except Exception as error:
        print(f"  [wide-universe:india] skipped: {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
