"""USA wide-universe shadow (S&P 400 mid-caps), phase 1: collect + gate, daily.

CEO 2026-12-04: decide "USA mid-size companies" without waiting from zero.
Scoring them waits for India's Nifty 500 verdict (wide_universe_score.py);
what can start now is collecting their price history and screening them,
so the evidence is ready the day that verdict lands. Shadow only: recorded,
never scored, never sent.

  universe  the S&P 400 constituent table (Wikipedia, with each company's
            GICS sector), cached and refreshed weekly, minus names AEGIS USA
            already scores. Never hand-listed.
  sectors   GICS sector through the canonical one-spelling normaliser, so a
            mid-cap shows the same 11 sector names as the USA workbook.
  prices    usa/data/raw/us_wide/<SYMBOL>_D1.parquet, append-only, kept apart
            from usa/data/raw/us so no production engine sees them.
  gates     the SAME checks as India's (wide_universe.checks) with levels
            from the current USA universe: history, liquidity, price data,
            debt, interest cover, operating cash flow (Financials exempt).
            No surveillance list exists for US listings.

    python -m backend.research.wide_universe_usa [--budget-seconds 120]
Output: reports/research/wide_universe_usa.json (always exits 0)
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

LIST_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies"
LIST_CACHE = Path("data/reference/usa/sp400_constituents.csv")
WIDE_DIR = Path("usa/data/raw/us_wide")
LIST_MAX_AGE_DAYS = 7


def sp400(root: Path) -> pd.DataFrame:
    p = Path(root) / LIST_CACHE
    fresh = p.is_file() and (time.time() - p.stat().st_mtime) < LIST_MAX_AGE_DAYS * 86400
    if not fresh:
        try:
            body = urllib.request.urlopen(urllib.request.Request(
                LIST_URL, headers={"User-Agent": "Mozilla/5.0"}), timeout=30).read()
            t = pd.read_html(io.BytesIO(body))[0]
            if {"Symbol", "GICS Sector"} <= set(t.columns) and len(t) >= 350:
                p.parent.mkdir(parents=True, exist_ok=True)
                t[["Symbol", "Security", "GICS Sector", "GICS Sub-Industry"]].to_csv(p, index=False)
        except Exception as error:
            print(f"  S&P 400 list not refreshed ({type(error).__name__}); using cache")
    if not p.is_file():
        return pd.DataFrame(columns=["Symbol", "Security", "GICS Sector", "GICS Sub-Industry"])
    df = pd.read_csv(p, dtype=str)
    df["Symbol"] = df["Symbol"].str.strip().str.replace(".", "-", regex=False)   # BRK.B -> BRK-B
    return df


def refresh_prices(root: Path, symbols: list, session, budget_s: float) -> dict:
    import yfinance as yf
    from backend.research import wide_universe as w
    session = pd.Timestamp(session)
    folder = Path(root) / WIDE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    def age(s):
        df = w._read(folder / f"{s}_D1.parquet")
        return pd.Timestamp("1900-01-01") if df is None or df.empty else df.index.max()
    t0, n_ok, n_fail = time.time(), 0, 0
    for sym in sorted(symbols, key=age):
        if time.time() - t0 > budget_s:
            break
        p = folder / f"{sym}_D1.parquet"
        saved = w._read(p)
        if saved is not None and not saved.empty and saved.index.max() >= session:
            continue
        try:
            period = "1mo" if saved is not None and len(saved) >= w.MIN_BARS else "5y"
            raw = yf.Ticker(sym).history(period=period, auto_adjust=True)
            raw.index = pd.to_datetime(raw.index).tz_localize(None).normalize()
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


def run(root: Path, budget_s: float) -> dict:
    from backend.delivery.lifecycle.canonical_daily_lifecycle import SECTOR_UNAVAILABLE, _norm_sector
    from backend.ingest.fundamentals_history import as_of
    from backend.research import wide_universe as w
    lst = sp400(root)
    core = w.current_universe("usa")
    extra = lst[~lst["Symbol"].isin(core)]
    th = w.thresholds(root, "usa")
    session = th.get("latest_session")
    prices = refresh_prices(root, sorted(extra["Symbol"]), session, budget_s) if session else \
        {"updated": 0, "failed": 0, "seconds": 0, "note": "no USA session found"}
    q = as_of(root, "usa", date.today())
    qmap = {r["ticker"]: r["quarter"] for _, r in q.iterrows()} if len(q) else {}
    rows = []
    for r in extra.itertuples():
        sector = _norm_sector(getattr(r, "_3", None))                 # GICS Sector
        sector = None if sector == SECTOR_UNAVAILABLE else sector
        df = w._read(Path(root) / WIDE_DIR / f"{r.Symbol}_D1.parquet")
        fin = None if sector is None else sector == "Financial Services"
        c = w.checks(df, th, qmap.get(r.Symbol), fin, session or "1900-01-01")
        rows.append({"symbol": r.Symbol, "name": r.Security, "sector": sector or "UNKNOWN",
                     "sub_industry": getattr(r, "_4", None), **c})
    counts = pd.Series([x["verdict"] for x in rows]).value_counts().to_dict() if rows else {}
    out = {"schema": "aegis.research.wide_universe_usa.v1", "market": "usa", "mode": "SHADOW",
           "asof": date.today().isoformat(), "session": session,
           "scoring": "not started - waits for India's Nifty 500 verdict",
           "sp400_names": int(len(lst)), "already_scored": int(len(lst) - len(extra)),
           "extra_names": int(len(extra)), "verdicts": counts, "thresholds": th,
           "price_refresh": prices, "names": rows}
    p = Path(root) / "reports" / "research" / "wide_universe_usa.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    hist = Path(root) / "reports" / "research" / "wide_universe_usa_daily.jsonl"
    seen = hist.read_text(encoding="utf-8") if hist.is_file() else ""
    if f'"asof": "{out["asof"]}"' not in seen:
        with hist.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"asof": out["asof"], "session": session, "verdicts": counts,
                                 "eligible": [x["symbol"] for x in rows if x["verdict"] == "ELIGIBLE"]}))
            fh.write(chr(10))
    print(f"  [wide-universe:usa] S&P 400 {len(lst)} · extra {len(extra)} · prices +{prices['updated']} "
          f"({prices['failed']} failed, {prices['seconds']}s) · {counts} · scoring waits for India")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget-seconds", type=float, default=120)
    args = ap.parse_args()
    try:
        run(ROOT, args.budget_seconds)
    except Exception as error:
        print(f"  [wide-universe:usa] skipped: {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
