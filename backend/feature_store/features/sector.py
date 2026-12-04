"""Sector features from CanonicalFlowProxy + universe sector metadata.

USA universe carries per-ticker sector in usa/reports/universe.json.
India universe carries sector via `india/sectors.py` — we import lazily.
Sector return proxy comes from ETF (USA) or sector_context (India).
"""
from __future__ import annotations

from datetime import date

from backend.canonical.schemas import CanonicalDataset


# USA sector → sector-ETF ticker used as the proxy
_USA_SECTOR_TO_ETF = {
    "Technology":                "XLK",
    "Financials":                "XLF",
    "Healthcare":                "XLV",
    "Energy":                    "XLE",
    "Industrials":               "XLI",
    "Consumer Discretionary":    "XLY",
    "Consumer Staples":          "XLP",
    "Utilities":                 "XLU",
    "Materials":                 "XLB",
    "Real Estate":               "XLRE",
    "Communication Services":    "XLC",
}


def _ticker_sector_map(repo_root, market_name: str, universe=()) -> dict[str, str]:
    """Return {ticker: sector} from each market's OFFICIAL classification.

    CEO 2026-12-04 · backend/shared/official_sectors.py. USA previously read
    usa/reports/universe.json, whose sector was 'Unknown' for every name, so
    all USA sector features were empty; India read a hand-kept 17-sector
    list that disagreed with NSE on ~25 names. Now: USA = GICS sector (ETF
    vocabulary), India = NSE industry; fallbacks only for names the official
    lists lack."""
    from backend.shared.official_sectors import model_sector_map
    try:
        m = model_sector_map(repo_root, market_name, list(universe))
    except Exception as e:
        print("    | WARN official sector map unavailable: %s: %s" % (type(e).__name__, e))
        return {}
    out = {}
    for t, s in m.items():
        if s:
            out[t] = s
            out[t.split(".")[0] if market_name == "india" else t] = s
    return out


def _india_peer_returns(canon, ticker_sector: dict, asof, window: int = 20,
                        min_members: int = 3) -> dict:
    """{sector: equal-weight mean `window`-day return % of its universe members}.

    CEO 2026-12-04 · India's sector "return" used to be a 0-100 sector score
    rescaled to look like a return, and existed only where an NSE sector
    index could be aliased (120 of 228 names). This is a real return, from
    the same canonical bars (cut at the as-of date) that give each stock its
    own return_20d_pct, for every sector with >= min_members names; a sector
    with fewer stays null rather than echoing one stock's own return."""
    import pandas as pd
    bars = canon.get("bar")
    if not bars or not bars.rows:
        return {}
    df = pd.DataFrame([{"symbol": b.symbol, "date": b.date, "close": float(b.close)}
                       for b in bars.rows if b.close is not None])
    df["date"] = pd.to_datetime(df["date"])
    if asof is not None:
        df = df[df["date"] <= pd.Timestamp(asof)]
    rets: dict[str, list] = {}
    for sym, g in df.groupby("symbol", sort=True):
        sec = ticker_sector.get(sym) or ticker_sector.get(str(sym).split(".")[0])
        if not sec:
            continue
        c = g.drop_duplicates("date", keep="last").sort_values("date")["close"]
        if len(c) > window and c.iloc[-1 - window] > 0:
            rets.setdefault(sec, []).append((c.iloc[-1] / c.iloc[-1 - window] - 1) * 100)
    return {s: round(sum(v) / len(v), 4) for s, v in rets.items() if len(v) >= min_members}


def _index_aliases(repo_root) -> dict:
    """sector-name -> sector-INDEX-label, from validated config.

    Only `aliases` is honoured. `proposed_aliases` is deliberately NOT
    read: each one is a modelling claim awaiting approval, and reading
    it here would enable it silently.
    """
    if repo_root is None:
        return {}
    from pathlib import Path as _P
    p = _P(repo_root) / "configs" / "india_sector_index_aliases.yaml"
    if not p.exists():
        return {}
    try:
        import yaml
        cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        out = cfg.get("aliases") or {}
        if not isinstance(out, dict):
            return {}
        return {str(k): str(v) for k, v in out.items()
                if isinstance(v, (str, int, float))}
    except Exception as e:
        print("    | WARN sector alias config unreadable: %s: %s"
              % (type(e).__name__, e))
        return {}


def compute(canon: dict[str, CanonicalDataset], universe: list[str],
             asof: date, market_name: str,
             repo_root=None) -> dict[str, dict]:
    ticker_sector = _ticker_sector_map(repo_root, market_name, universe) if repo_root else {}

    # Build sector -> return_pct map from flow_proxy (USA: ETF ticker; India: sector name)
    sec_return: dict[str, float] = {}
    fp = canon.get("flow_proxy")
    if fp and fp.rows:
        if market_name == "usa":
            # USA flow_proxy is keyed by ETF ticker; invert via _USA_SECTOR_TO_ETF
            etf_to_return = {r.symbol: r.return_pct for r in fp.rows}
            for sec, etf in _USA_SECTOR_TO_ETF.items():
                if etf in etf_to_return:
                    sec_return[sec] = etf_to_return[etf]

    if market_name != "usa":
        # India · real peer returns over the official NSE industries
        # (replaces the score-derived sector_context proxy; see
        # _india_peer_returns). The index-alias table no longer applies.
        sec_return = _india_peer_returns(canon, ticker_sector, asof)

    # Rank sectors (1 = leader)
    ranked = sorted(sec_return.items(), key=lambda kv: kv[1], reverse=True)
    sec_rank: dict[str, int] = {s: i + 1 for i, (s, _) in enumerate(ranked)}
    n_sec = len(ranked)

    # 2026-07-27 fix: normalize ticker lookup. `ticker_sector` from india/sectors.py
    # keys are BARE symbols (RELIANCE), but universe may include NSE-suffix form
    # (RELIANCE.NS). Try both.
    def _lookup_sector(t: str) -> str:
        # CEO 2026-11-04 · a placeholder is not a classification.
        # usa/reports/universe.json carries the literal string 'Unknown'
        # for all 516 names, and this returned it as the sector - so a
        # column with zero information read as 100% populated and the
        # quality checker had to recognise it as PLACEHOLDER_ONLY after
        # the fact. One canonical missing representation, matched
        # case-insensitively so 'Unknown'/'UNKNOWN'/'unknown' cannot
        # become three pseudo-sectors.
        from backend.shared.sector_map import is_placeholder
        for cand in (t, t.split(".")[0] if "." in t else t):
            s = ticker_sector.get(cand, "")
            if s and not is_placeholder(s):
                return s
        return ""

    # CEO 2026-11-04 · the ticker classification and the sector-index
    # labels are two vocabularies that only agree on 7 of 17 names, so a
    # correctly classified ticker can still have no sector return. The
    # alias table encodes label variance ONLY; a sector with no
    # defensible index stays unmapped and its features stay null.
    alias = {}   # 2026-12-04: India uses peer returns per NSE industry; USA labels already match the ETF map

    out: dict[str, dict] = {}
    for t in universe:
        sec = _lookup_sector(t)
        idx = alias.get(sec, sec) if sec else None
        ret = sec_return.get(idx) if idx else None
        rank = sec_rank.get(idx) if idx else None
        # An unknown rank is NOT "not a leader". Returning 0 here claimed
        # 133 of 228 India tickers were measured and found ordinary, when
        # no sector return existed for them at all. Missing and weak are
        # different answers and must not share an encoding.
        if rank is None:
            is_leader = None
            is_lag = None
        else:
            is_leader = 1 if rank <= 3 else 0
            is_lag    = 1 if (n_sec > 0 and rank > n_sec - 3) else 0
        out[t] = {
            "sector":                 sec or None,
            "sector_return_1m_pct":   ret,
            "sector_rank":            rank,
            "sector_is_leader":       is_leader if rank is not None else None,
            "sector_is_laggard":      is_lag if rank is not None else None,
        }
    return out
