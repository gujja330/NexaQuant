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
            surveillance  NSE's daily security list (sec_list.csv): FAIL when
                          NSE moved the stock to trade-for-trade (series
                          BE/BZ), put it in GSM/ASM, or cut its price band to
                          5% or less. (Added 2026-12-04. NSE's full ASM list
                          is only on its blocked API, so ASM is caught only
                          where NSE also notes it in this file.)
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
SEC_LIST_URL = "https://nsearchives.nseindia.com/content/equities/sec_list.csv"
SEC_LIST_CACHE = Path("data/reference/nse/sec_list.csv")
SEC_LIST_REFRESH_H = 18
SEC_LIST_MAX_AGE_DAYS = 4        # older than this = surveillance UNKNOWN
SURVEILLANCE_SERIES = {"BE", "BZ"}
MIN_BARS = 250
FINANCIALS = {"Financial Services"}
PRICE_DIRS = {"india": Path("data/raw/india"), "usa": Path("usa/data/raw/us")}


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


def current_universe(market: str = "india") -> set:
    if market == "usa":
        u = json.loads((ROOT / "usa" / "reports" / "universe.json").read_text(encoding="utf-8"))
        return {str(t["symbol"]) for t in (u.get("tickers") or []) if t.get("symbol")}
    from india.data_nse import UNIVERSE
    return {s.replace(".NS", "") for s in UNIVERSE if not s.startswith("^")}


def surveillance(root: Path):
    """{symbol: {series, band, remarks}} from NSE's daily security list, or
    None when no list newer than SEC_LIST_MAX_AGE_DAYS is available."""
    p = Path(root) / SEC_LIST_CACHE
    if not (p.is_file() and time.time() - p.stat().st_mtime < SEC_LIST_REFRESH_H * 3600):
        try:
            body = urllib.request.urlopen(urllib.request.Request(
                SEC_LIST_URL, headers={"User-Agent": "Mozilla/5.0"}), timeout=30).read()
            df = pd.read_csv(io.BytesIO(body))
            df.columns = [str(c).strip() for c in df.columns]
            if {"Symbol", "Series", "Band", "Remarks"} <= set(df.columns) and len(df) >= 1000:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(body)
        except Exception as error:
            print(f"  NSE security list not refreshed ({type(error).__name__}); using cache")
    if not p.is_file() or time.time() - p.stat().st_mtime > SEC_LIST_MAX_AGE_DAYS * 86400:
        return None
    df = pd.read_csv(p, dtype=str)
    df.columns = [str(c).strip() for c in df.columns]
    out = {}
    for r in df.itertuples(index=False):
        sym = str(r.Symbol).strip()
        info = {"series": str(r.Series).strip(), "band": str(r.Band).strip(),
                "remarks": str(r.Remarks).strip().strip("-").strip()}
        # a symbol can appear in several series; keep the most restrictive
        if sym not in out or surveillance_status(info) == "FAIL":
            out[sym] = info
    return out


def surveillance_status(info) -> str:
    if not info:
        return "UNKNOWN"
    remarks = info.get("remarks", "").upper()
    try:
        band = float(info.get("band"))
    except (TypeError, ValueError):
        band = None                                    # "No Band" = derivatives names
    if (info.get("series") in SURVEILLANCE_SERIES or "GSM" in remarks or "ASM" in remarks
            or (band is not None and band <= 5)):
        return "FAIL"
    return "PASS"


def sector_info(root: Path, market: str, names) -> dict:
    """{ticker: {sector, sector_code, sector_detail, source}}.

    sector  the SAME name the workbook shows - the official classification
            (backend/shared/official_sectors.py): NSE industry for India,
            GICS sector for USA; Yahoo's sector only where neither list has
            the name.
    detail  USA: GICS sub-industry, plus the SEC filing's SIC code.
    Unknown stays None - never guessed."""
    from backend.delivery.lifecycle.canonical_daily_lifecycle import (
        SECTOR_UNAVAILABLE, _norm_sector, _norm_ticker, _sector_cache)
    from backend.shared.official_sectors import classification, display_sector
    names = sorted(names)
    official = classification(Path(root), market)
    cache = _sector_cache(Path(root), market)
    def _canon(t):
        s, src = display_sector(Path(root), market, t, official)
        if s:
            return s, src
        v = _norm_sector(cache.get(_norm_ticker(t)))
        return (None, None) if v == SECTOR_UNAVAILABLE else (v, "Yahoo (fallback)")
    if market == "usa":
        from backend.shared.usa_sector_resolver import resolve_many
        res = resolve_many(Path(root), names)
        out = {}
        for t in names:
            s, src = _canon(t)
            o = official.get(t.replace(".", "-").upper()) or {}
            out[t] = {"sector": s, "sector_code": getattr(res.get(t), "sic_code", None) or None,
                      "sector_detail": o.get("industry") or getattr(res.get(t), "sic_description", None) or None,
                      "sec_sector": getattr(res.get(t), "sector", None) or None, "source": src}
        return out
    out = {}
    for t in names:
        s, src = _canon(t)
        out[t] = {"sector": s, "sector_code": None, "sector_detail": None, "source": src}
    return out


def financial_map(root: Path, market: str, names, sectors: dict | None = None) -> dict:
    """{ticker: True/False}, or None when no source knows the sector.
    Financial if the workbook sector is Financial Services, or NSE's
    industry (India) / the SEC classification (USA) says so."""
    sectors = sectors if sectors is not None else sector_info(root, market, names)
    out = {}
    for t in sorted(names):
        i = sectors.get(t) or {}
        votes = [i.get("sector") == "Financial Services" if i.get("sector") else None]
        if market == "usa":
            votes.append(i["sec_sector"] == "Financials" if i.get("sec_sector") else None)
        known = [v for v in votes if v is not None]
        out[t] = (any(known) if known else None)
    return out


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


def thresholds(root: Path, market: str = "india", fin: dict | None = None) -> dict:
    """Gate levels from today's scored universe of `market` (never hand-set).
    Debt and interest levels come from non-financial names only: banks'
    debt is their raw material and would loosen the bar for everyone else."""
    from backend.ingest.fundamentals_history import as_of
    names = current_universe(market)
    frames = {s: _read(Path(root) / PRICE_DIRS[market] / f"{s}_D1.parquet") for s in sorted(names)}
    tv = pd.Series([v for v in (_traded_value(df) for df in frames.values()) if v])
    last = pd.Series([df.index.max() for df in frames.values() if df is not None and not df.empty])
    q = as_of(root, market, date.today())
    fin = fin if fin is not None else financial_map(root, market, names)
    core = q[q["ticker"].isin({t for t in names if fin.get(t) is False})] if len(q) else q
    def _vals(key):
        return pd.Series([r["quarter"].get(key) for _, r in core.iterrows()
                          if r["quarter"] and r["quarter"].get(key) is not None], dtype=float) \
            if len(core) else pd.Series([], dtype=float)
    de, ic = _vals("debt_to_equity"), _vals("interest_coverage")
    return {"min_traded_value": float(tv.quantile(0.10)) if len(tv) else None,
            "max_debt_to_equity": float(de.quantile(0.90)) if len(de) >= 30 else None,
            "min_interest_coverage": float(ic.quantile(0.10)) if len(ic) >= 30 else None,
            "latest_session": last.mode().iloc[0].date().isoformat() if len(last) else None,
            "basis": {"traded_value_names": int(len(tv)), "debt_names": int(len(de)),
                      "interest_names": int(len(ic))}}


_NOT_APPLICABLE = object()


def checks(df, th: dict, quarter: dict | None, financial, session, listing=_NOT_APPLICABLE) -> dict:
    """The gates for one name. financial: True/False, or None if unknown.
    listing: NSE security-list row (India), None if unavailable, or left out
    where no surveillance list applies (USA)."""
    g = {}
    if df is None:                       # not downloaded yet: undecided, not failed
        g["history"] = g["price_data"] = "UNKNOWN"
    else:
        g["history"] = "PASS" if len(df) >= MIN_BARS else "FAIL"
    tv = _traded_value(df)
    g["liquidity"] = ("UNKNOWN" if tv is None or th["min_traded_value"] is None
                      else "PASS" if tv >= th["min_traded_value"] else "FAIL")
    if df is not None:
        g["price_data"] = ("FAIL" if df.empty or (df["close"] <= 0).any()
                           else "PASS" if df.index.max() >= pd.Timestamp(session) else "STALE")
    de = (quarter or {}).get("debt_to_equity")
    ic = (quarter or {}).get("interest_coverage")
    ocf = (quarter or {}).get("operating_cash_flow")
    def _fund(value, limit, ok):
        if financial is True:
            return "EXEMPT"
        if value is None or limit is None or financial is None:
            return "UNKNOWN"
        return "PASS" if ok(value, limit) else "FAIL"
    g["debt"] = _fund(de, th["max_debt_to_equity"], lambda v, l: v <= l)
    g["interest"] = _fund(ic, th["min_interest_coverage"], lambda v, l: v >= l)
    g["cash_flow"] = _fund(ocf, 0.0, lambda v, l: v > l)
    if listing is not _NOT_APPLICABLE:
        g["surveillance"] = surveillance_status(listing)
    vals = set(g.values())
    verdict = "FAIL" if "FAIL" in vals else "PENDING" if vals & {"UNKNOWN", "STALE"} else "ELIGIBLE"
    return {"gates": g, "verdict": verdict, "traded_value": round(tv, 0) if tv else None,
            "debt_to_equity": de, "interest_coverage": ic, "operating_cash_flow": ocf}


def gate(root: Path, sym: str, industry: str, th: dict, quarter: dict | None, session,
         listing=None) -> dict:
    df = _read(Path(root) / WIDE_DIR / f"{sym}_D1.parquet")
    r = checks(df, th, quarter, industry in FINANCIALS, session, listing)
    return {"symbol": sym, "industry": industry, **r}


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
    listings = surveillance(root)
    rows = [gate(root, r.Symbol, r.Industry, th, qmap.get(r.Symbol), session,
                 (listings or {}).get(r.Symbol))
            for r in extra.itertuples()]
    counts = pd.Series([r["verdict"] for r in rows]).value_counts().to_dict() if rows else {}
    out = {"schema": "aegis.research.wide_universe.v1", "market": "india", "mode": "SHADOW",
           "asof": date.today().isoformat(), "session": session.isoformat(),
           "nifty500_names": int(len(lst)), "already_scored": int(len(lst) - len(extra)),
           "extra_names": int(len(extra)), "verdicts": counts, "thresholds": th,
           "surveillance_list": "loaded" if listings is not None else "UNAVAILABLE (gate UNKNOWN)",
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
