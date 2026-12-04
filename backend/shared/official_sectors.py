"""Official sector classification, one source per market (CEO 2026-12-04).

"Sectors to be defined correctly at any cost - this plays a major role for
both countries." Audit on 2026-12-04 found:
  * USA: usa/reports/universe.json carried sector 'Unknown' for all 502
    names, so every USA sector feature (sector return, rank, leader,
    laggard) was empty for every stock; the workbook used Yahoo's
    classification, which disagreed with S&P's own GICS sector on 21 names
    (ADP, FIS, CPAY, BALL, AVY, ...).
  * India: the model used a hand-kept 17-sector list (india/sectors.py)
    that disagreed with NSE's own industry on ~25 names, and sector returns
    existed for only 120 of 228 names.

Authority, per market (current classification; no point-in-time history
exists for either):
  india  NSE's industry from the Nifty 500 constituent file
         (nsearchives.nseindia.com/.../ind_nifty500list.csv). Names not on
         the list fall back to india/sectors.py, labelled as such.
  usa    GICS sector and sub-industry from the S&P 500 and S&P 400
         constituent tables. Names not on either fall back to Yahoo's sector
         in the sector cache, labelled as such.
Lists are cached under data/reference/ and refreshed weekly by
`python -m backend.shared.official_sectors --market X --refresh`
(pipeline stage sectors:<market>); every reader works offline from cache.
"""
from __future__ import annotations

import argparse
import io
import sys
import time
import urllib.request
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]

INDIA_LIST = Path("data/reference/nse/ind_nifty500list.csv")
INDIA_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"
# Wider official list (same NSE industry vocabulary, ~750 names): covers
# AEGIS names that have dropped out of the Nifty 500.
INDIA_WIDE_LIST = Path("data/reference/nse/ind_niftytotalmarket_list.csv")
INDIA_WIDE_URL = "https://nsearchives.nseindia.com/content/indices/ind_niftytotalmarket_list.csv"
INDIA_SYMBOL_CHANGES = Path("data/reference/nse/symbolchange.csv")
# AEGIS stores M&M as MM (file-name safe); same exchange symbol.
INDIA_TICKER_ALIASES = {"MM": "M&M"}
# Last resort for names on neither NSE list: the hand-kept label mapped to
# NSE's vocabulary - only where the mapping is one-to-one. Ambiguous labels
# (Consumer, Industrials, Infra, Transport) are left as they are.
LEGACY_TO_NSE = {"Financials": "Financial Services", "Auto": "Automobile and Auto Components",
                 "IT": "Information Technology", "Energy": "Oil Gas & Consumable Fuels",
                 "Metal": "Metals & Mining", "Pharma": "Healthcare", "Healthcare": "Healthcare",
                 "FMCG": "Fast Moving Consumer Goods", "Cement": "Construction Materials",
                 "Realty": "Realty", "Power": "Power", "Telecom": "Telecommunication",
                 "Chemicals": "Chemicals"}
USA_LISTS = {
    "sp500": (Path("data/reference/usa/sp500_constituents.csv"),
              "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", 480),
    "sp400": (Path("data/reference/usa/sp400_constituents.csv"),
              "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies", 350),
}
MAX_AGE_DAYS = 7

# GICS sector -> the vocabulary of the USA sector-ETF map
# (backend/feature_store/features/sector.py::_USA_SECTOR_TO_ETF).
GICS_TO_MODEL = {
    "Information Technology": "Technology", "Health Care": "Healthcare",
    "Financials": "Financials", "Consumer Discretionary": "Consumer Discretionary",
    "Consumer Staples": "Consumer Staples", "Materials": "Materials",
    "Communication Services": "Communication Services", "Industrials": "Industrials",
    "Energy": "Energy", "Utilities": "Utilities", "Real Estate": "Real Estate",
}


def _bare(t) -> str:
    t = str(t or "").strip().upper()
    for suf in (".NS", ".BO"):
        t = t.removesuffix(suf)
    return t.replace(".", "-")                    # BRK.B -> BRK-B (one spelling)


def _fresh(p: Path) -> bool:
    return p.is_file() and time.time() - p.stat().st_mtime < MAX_AGE_DAYS * 86400


def _get(url: str) -> bytes:
    return urllib.request.urlopen(urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30).read()


def refresh(root: Path, market: str, force: bool = False) -> dict:
    """Fetch the official lists when older than MAX_AGE_DAYS. Never raises."""
    root, status = Path(root), {}
    if market == "india":
        for key, rel, url, minimum in (("nifty500", INDIA_LIST, INDIA_URL, 400),
                                       ("total_market", INDIA_WIDE_LIST, INDIA_WIDE_URL, 600)):
            p = root / rel
            if not force and _fresh(p):
                status[key] = "fresh"
                continue
            try:
                body = _get(url)
                df = pd.read_csv(io.BytesIO(body))
                if {"Symbol", "Industry"} <= set(df.columns) and len(df) >= minimum:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(body)
                    status[key] = f"refreshed {len(df)}"
                else:
                    status[key] = "rejected (unexpected shape); kept cache"
            except Exception as error:
                status[key] = f"not refreshed ({type(error).__name__}); kept cache"
        return status
    for key, (rel, url, minimum) in USA_LISTS.items():
        p = root / rel
        if not force and _fresh(p):
            status[key] = "fresh"
            continue
        try:
            t = pd.read_html(io.BytesIO(_get(url)))[0]
            if {"Symbol", "GICS Sector"} <= set(t.columns) and len(t) >= minimum:
                p.parent.mkdir(parents=True, exist_ok=True)
                t[["Symbol", "Security", "GICS Sector", "GICS Sub-Industry"]].to_csv(p, index=False)
                status[key] = f"refreshed {len(t)}"
            else:
                status[key] = "rejected (unexpected shape); kept cache"
        except Exception as error:
            status[key] = f"not refreshed ({type(error).__name__}); kept cache"
    return status


def classification(root: Path, market: str) -> dict:
    """{bare ticker: {sector, industry, source}} from the cached official lists.
    india: sector = NSE industry. usa: sector = GICS sector (official name),
    industry = GICS sub-industry."""
    root, out = Path(root), {}
    if market == "india":
        for rel, label in ((INDIA_WIDE_LIST, "NSE Total Market industry"),
                           (INDIA_LIST, "NSE Nifty 500 industry")):        # Nifty 500 wins
            p = root / rel
            if p.is_file():
                df = pd.read_csv(p, dtype=str)
                for r in df.itertuples(index=False):
                    out[_bare(r.Symbol)] = {"sector": str(r.Industry).strip(), "industry": None,
                                            "source": label}
        # old ticker -> its current NSE symbol (renames, demergers)
        renames = {}
        sc = root / INDIA_SYMBOL_CHANGES
        if sc.is_file():
            try:
                d = pd.read_csv(sc, dtype=str, encoding="latin-1")
                d.columns = [c.strip().upper() for c in d.columns]
                d["_d"] = pd.to_datetime(d["EFFECTIVE DATE"], format="%d-%b-%Y", errors="coerce")
                for r in d.sort_values("_d").itertuples(index=False):
                    renames[_bare(r[1])] = _bare(r[2])
            except Exception:
                renames = {}
        def _current(t):
            seen = set()
            while t in renames and t not in seen and t not in out:
                seen.add(t)
                t = renames[t]
            return t
        for old, new in INDIA_TICKER_ALIASES.items():
            if _bare(new) in out and old not in out:
                out[old] = dict(out[_bare(new)], source=out[_bare(new)]["source"] + f" (as {new})")
        for old in list(renames):
            cur = _current(old)
            if old not in out and cur in out:
                out[old] = dict(out[cur], source=out[cur]["source"] + f" (renamed to {cur})")
        return out
    for key in ("sp400", "sp500"):                     # S&P 500 wins on overlap
        p = root / USA_LISTS[key][0]
        if p.is_file():
            df = pd.read_csv(p, dtype=str)
            for r in df.itertuples(index=False):
                out[_bare(r.Symbol)] = {"sector": str(r[2]).strip(), "industry": str(r[3]).strip(),
                                        "source": f"GICS ({key.upper()})"}
    return out


def model_sector_map(root: Path, market: str, tickers) -> dict:
    """{ticker (as given): sector label the feature store uses}.
    USA labels are in the sector-ETF vocabulary; India labels are NSE
    industries. Fallbacks are used only for names the official list lacks."""
    off = classification(root, market)
    out = {}
    tickers = list(tickers or ())
    if not tickers:                       # no list given: every name we can classify
        tickers = sorted(off)
        if market == "india":
            try:
                from backend.shared.sector_map import india_ticker_sector
                tickers = sorted(set(tickers) | set(india_ticker_sector(root)))
            except Exception:
                pass
    if market == "india":
        try:
            from backend.shared.sector_map import india_ticker_sector
            legacy = india_ticker_sector(root)
        except Exception:
            legacy = {}
        for t in tickers:
            o = off.get(_bare(t))
            if o:
                out[t] = o["sector"]
            else:
                lab = legacy.get(_bare(t)) or legacy.get(t) or ""
                out[t] = LEGACY_TO_NSE.get(lab, lab)
        return out
    from backend.delivery.lifecycle.canonical_daily_lifecycle import _norm_sector, _sector_cache
    yahoo = _sector_cache(Path(root), "usa")
    to_model = {"Technology": "Technology", "Financial Services": "Financials",
                "Healthcare": "Healthcare", "Consumer Cyclical": "Consumer Discretionary",
                "Consumer Defensive": "Consumer Staples", "Basic Materials": "Materials",
                "Communication Services": "Communication Services", "Industrials": "Industrials",
                "Energy": "Energy", "Utilities": "Utilities", "Real Estate": "Real Estate"}
    try:
        import json as _json
        _u = _json.loads((Path(root) / "usa" / "reports" / "universe.json").read_text(encoding="utf-8"))
        uni = {_bare(x.get("symbol")): str(x.get("sector") or "") for x in _u.get("tickers", [])}
    except Exception:
        uni = {}
    from backend.shared.sector_map import is_placeholder
    for t in tickers:
        o = off.get(_bare(t))
        u = uni.get(_bare(t), "")
        if o:
            out[t] = GICS_TO_MODEL.get(o["sector"], "")
        elif u and not is_placeholder(u):
            out[t] = GICS_TO_MODEL.get(u, u if u in GICS_TO_MODEL.values() else
                                       to_model.get(_norm_sector(u), ""))
        else:
            y = _norm_sector(yahoo.get(_bare(t).replace("-", ".")) or yahoo.get(_bare(t)))
            out[t] = to_model.get(y, "")
    return out


def display_sector(root: Path, market: str, ticker, cache: dict | None = None):
    """(sector name for people, source) or (None, None). India: NSE
    industry. USA: GICS sector in the standard 11-name spelling."""
    off = cache if cache is not None else classification(root, market)
    o = off.get(_bare(ticker))
    if not o:
        return None, None
    if market == "india":
        return o["sector"], o["source"]
    from backend.delivery.lifecycle.canonical_daily_lifecycle import _norm_sector
    return _norm_sector(o["sector"]), o["source"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["india", "usa"], required=True)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    try:
        st = refresh(ROOT, a.market, a.force) if a.refresh else {}
        n = len(classification(ROOT, a.market))
        print(f"  [sectors:{a.market}] official classification for {n} names · {st}")
    except Exception as error:
        print(f"  [sectors:{a.market}] skipped: {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
