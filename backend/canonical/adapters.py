"""Market-agnostic adapters — raw market data → canonical rows.

For every raw dataset (India or USA) the pipeline ingests in Sprint 1B,
there is one adapter here that reads the parquet / JSON off disk and
yields a `CanonicalDataset`. Downstream engines read canonical only.

**Determinism:** adapters are pure functions of (market_root, asof).
They never touch the network. Reading the same raw files always yields
the same canonical rows — that's what makes walk-forward replay valid.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Iterable

import pandas as pd

from backend.canonical.model import MarketProfile, INDIA_PROFILE, USA_PROFILE
from backend.canonical.schemas import (
    CanonicalBar, CanonicalFundamentals, CanonicalNews, CanonicalFlow,
    CanonicalCorporateAction, CanonicalEarnings, CanonicalMacro,
    CanonicalFlowProxy, CanonicalHolding, CanonicalDataset,
)

# Every adapter takes the repo root (Path) + the MarketProfile + optional
# asof cutoff (for walk-forward: "only include rows on or before this date").
# Returns a CanonicalDataset.

# ─── helpers ─────────────────────────────────────────────────────────
def _parse_date(x) -> date | None:
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return None
    if isinstance(x, date) and not isinstance(x, datetime):
        return x
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, pd.Timestamp):
        return x.date()
    try:
        s = str(x).split()[0]
        return datetime.fromisoformat(s).date()
    except Exception:
        try: return datetime.strptime(str(x)[:10], "%Y-%m-%d").date()
        except Exception: return None


def _f(x) -> float | None:
    if x is None: return None
    try:
        f = float(x)
        if pd.isna(f): return None
        return f
    except Exception:
        return None


def _within(dt: date | None, cutoff: date | None) -> bool:
    """Walk-forward filter: keep row only if its date ≤ cutoff (or no cutoff)."""
    if cutoff is None: return True
    if dt is None: return True   # asof-less rows always allowed (adapters set market-level asof)
    return dt <= cutoff


# ─── PRICE / BAR ─────────────────────────────────────────────────────
#: The longest window any declared technical feature needs. `sma_200`
#: and `price_above_sma200` need 200 bars at or before the asof.
MAX_FEATURE_WINDOW_BARS = 200

#: Default bars retained per symbol · one trading year. Must exceed
#: MAX_FEATURE_WINDOW_BARS or the longest feature can never populate.
DEFAULT_LOOKBACK_BARS = 260


def adapt_prices(repo_root: Path, market: MarketProfile,
                  symbols: Iterable[str] | None = None,
                  cutoff: date | None = None,
                  lookback_bars: int = DEFAULT_LOOKBACK_BARS,
                  lookback_days: int | None = None) -> CanonicalDataset:
    """Read raw OHLCV parquets and yield CanonicalBar rows.

    India:  data/raw/india/{SYMBOL}_D1.parquet
    USA:    usa/data/raw/us/{SYMBOL}_D1.parquet

    WINDOW SELECTION · CEO 2026-11-04
    ---------------------------------
    Two defects lived in the three lines this replaces.

    1. The window was 90 bars while the registry declares `sma_200`. A
       200-bar feature behind a 90-bar window can never populate, and it
       never did: 0% in BOTH markets, measured. The raw data was never
       the constraint - India holds a median of 1448 bars per symbol and
       USA 1254, and 230/230 India and 899/908 USA symbols have 200 or
       more. The cap alone produced the zero.

    2. `df.tail(90)` ran BEFORE the cutoff filter. For a current asof
       that is harmless. For a historical one the last 90 rows all sit
       past the cutoff, every one is dropped, and the window collapses
       toward zero - which is why every R3 historical replay wave
       returned INSUFFICIENT HISTORY.

    The order is now: parse dates, sort, de-duplicate, filter to
    `date <= cutoff`, and only THEN take the last `lookback_bars`.
    Symbols that cannot reach MAX_FEATURE_WINDOW_BARS after the cutoff
    are counted and reported on the dataset rather than passed off as
    complete.

    `lookback_days` is the former name and is accepted as a deprecated
    alias; it always counted bars, never days.
    """
    if lookback_days is not None:
        lookback_bars = lookback_days
    if market.name == "india":
        raw_dir = repo_root / "data" / "raw" / "india"
    else:
        raw_dir = repo_root / "usa" / "data" / "raw" / "us"

    if not raw_dir.exists():
        return CanonicalDataset(kind="bar", market=market.name,
                                  asof=cutoff or date.today(), n_rows=0, source=str(raw_dir))

    files = sorted(raw_dir.glob("*_D1.parquet"))
    if symbols:
        symset = set(symbols)
        files = [f for f in files if f.stem.replace("_D1", "") in symset]

    rows: list[CanonicalBar] = []
    short: dict[str, int] = {}      # symbol → bars available at the asof
    undated: list[str] = []         # files with no date column at all
    for f in files:
        sym = f.stem.replace("_D1", "").lstrip("_")
        try:
            df = pd.read_parquet(f)
        except Exception:
            continue
        if df.empty:
            continue
        # normalize column names + index
        df.columns = [c.lower() for c in df.columns]
        if df.index.name and df.index.name.lower() in ("date", "time", "datetime"):
            df = df.reset_index()
            df.columns = [c.lower() for c in df.columns]
        # find date column
        date_col = next((c for c in df.columns if c in ("date", "time", "datetime")), None)
        # normalize field aliases
        vol_col = next((c for c in df.columns if c in ("volume", "tick_volume")), None)

        # ── 1 · parse dates ────────────────────────────────────────
        if date_col is None:
            # Undated bars cannot be ordered, cut at an asof, or trusted
            # in a window. Previously they were emitted stamped with the
            # cutoff, which is a fabricated observation date.
            undated.append(sym)
            continue
        df = df.assign(_d=[_parse_date(v) for v in df[date_col]])
        df = df[df["_d"].notna()]
        if df.empty:
            short[sym] = 0
            continue

        # ── 2 · sort + de-duplicate (keep the last bar for a date) ──
        df = (df.sort_values("_d")
                .drop_duplicates("_d", keep="last"))

        # ── 3 · cut to the asof BEFORE selecting the window ────────
        if cutoff is not None:
            df = df[df["_d"] <= cutoff]
        if df.empty:
            short[sym] = 0
            continue

        # ── 4 · now take the window ────────────────────────────────
        n_avail = len(df)
        df = df.tail(lookback_bars)
        if n_avail < MAX_FEATURE_WINDOW_BARS:
            short[sym] = n_avail

        for _, r in df.iterrows():
            rows.append(CanonicalBar(
                market=market.name, symbol=sym, date=r["_d"],
                open=_f(r.get("open")) or 0.0,
                high=_f(r.get("high")) or 0.0,
                low=_f(r.get("low")) or 0.0,
                close=_f(r.get("close")) or 0.0,
                volume=_f(r.get(vol_col)) or 0.0 if vol_col else 0.0,
                currency=market.currency,
            ))

    # ── 5 · report insufficient history explicitly ─────────────────
    notes = []
    if short:
        worst = sorted(short.items(), key=lambda kv: kv[1])[:6]
        notes.append("%d symbol(s) hold fewer than %d bars at or before the "
                     "asof, so the longest declared features abstain for them "
                     "(e.g. %s)"
                     % (len(short), MAX_FEATURE_WINDOW_BARS,
                        ", ".join("%s=%d" % (s, n) for s, n in worst)))
    if undated:
        notes.append("%d file(s) carry no date column and were SKIPPED rather "
                     "than stamped with the asof (e.g. %s)"
                     % (len(undated), ", ".join(sorted(undated)[:6])))
    return CanonicalDataset(kind="bar", market=market.name,
                              asof=cutoff or date.today(), n_rows=len(rows),
                              rows=rows, source=str(raw_dir),
                              notes=" · ".join(notes))


# ─── FUNDAMENTALS ────────────────────────────────────────────────────
def adapt_fundamentals(repo_root: Path, market: MarketProfile,
                        cutoff: date | None = None) -> CanonicalDataset:
    if market.name == "india":
        p = repo_root / "data" / "raw" / "india" / "fundamentals.parquet"
        source = "india.fundamentals_nse"
        symbol_col = None    # india parquet uses the index as ticker
    else:
        p = repo_root / "usa" / "reports" / "fundamentals.json"
        source = "usa.research.fundamentals"

    rows: list[CanonicalFundamentals] = []
    if not p.exists():
        return CanonicalDataset(kind="fundamentals", market=market.name,
                                  asof=cutoff or date.today(), n_rows=0, source=str(p))

    if p.suffix == ".parquet":
        df = pd.read_parquet(p).reset_index()
        # india fundamentals: index = symbol
        sym_col = df.columns[0]
        asof = cutoff or date.today()   # india parquet has no asof column — use ingestion date
        for _, r in df.iterrows():
            rows.append(CanonicalFundamentals(
                market=market.name, symbol=str(r[sym_col]), asof=asof,
                roe=_f(r.get("returnOnEquity")),
                debt_to_equity=_f(r.get("debtToEquity")),
                profit_margin=_f(r.get("profitMargins")),
                earnings_growth=_f(r.get("earningsGrowth")),
                trailing_pe=_f(r.get("trailingPE")),
                price_to_book=_f(r.get("priceToBook")),
                quality_score=_f(r.get("quality_score")),
                market_cap=None,
                currency=market.currency,
                source=source,
            ))
    else:
        # USA fundamentals.json — `tickers` is a DICT keyed by symbol
        data = json.loads(p.read_text(encoding="utf-8"))
        asof = _parse_date(data.get("run_utc")) or cutoff or date.today()
        tickers = data.get("tickers", {})
        # be tolerant of either dict-of-dicts or list-of-dicts
        rows_iter = tickers.values() if isinstance(tickers, dict) else tickers
        for t in rows_iter:
            if not isinstance(t, dict):
                continue
            rows.append(CanonicalFundamentals(
                market=market.name, symbol=t.get("symbol") or t.get("ticker") or "",
                asof=asof,
                roe=_f(t.get("roe")),
                debt_to_equity=_f(t.get("debt_to_equity")),
                profit_margin=_f(t.get("profit_margin")),
                earnings_growth=_f(t.get("earnings_growth")),
                trailing_pe=_f(t.get("pe_ratio")),
                price_to_book=_f(t.get("price_to_book")),
                quality_score=_f(t.get("fundamental_score")),
                market_cap=_f(t.get("market_cap")),
                currency=market.currency,
                source=source,
            ))
    return CanonicalDataset(kind="fundamentals", market=market.name,
                              asof=cutoff or date.today(), n_rows=len(rows),
                              rows=rows, source=str(p))


# ─── NEWS ────────────────────────────────────────────────────────────
def adapt_news(repo_root: Path, market: MarketProfile,
                cutoff: date | None = None) -> CanonicalDataset:
    if market.name == "india":
        p = repo_root / "data" / "raw" / "india" / "news_sentiment.parquet"
        source = "india.news_sentiment"
    else:
        p = repo_root / "usa" / "data" / "raw" / "us" / "news_sentiment.parquet"
        source = "usa.research.news"

    if not p.exists():
        return CanonicalDataset(kind="news", market=market.name,
                                  asof=cutoff or date.today(), n_rows=0, source=str(p))
    df = pd.read_parquet(p)
    rows: list[CanonicalNews] = []
    for _, r in df.iterrows():
        d = _parse_date(r.get("asof"))
        if not _within(d, cutoff): continue
        rows.append(CanonicalNews(
            market=market.name,
            symbol=str(r.get("symbol") or ""),
            asof=d or (cutoff or date.today()),
            sentiment=_f(r.get("news_sent")) or 0.0,
            n_headlines=int(_f(r.get("n_headlines")) or 0),
            n_positive=int(_f(r.get("pos")) or 0),
            n_negative=int(_f(r.get("neg")) or 0),
            source=source,
        ))
    return CanonicalDataset(kind="news", market=market.name,
                              asof=cutoff or date.today(), n_rows=len(rows),
                              rows=rows, source=str(p))


# ─── FLOWS (institutional) ───────────────────────────────────────────
def adapt_flows(repo_root: Path, market: MarketProfile,
                 cutoff: date | None = None) -> CanonicalDataset:
    rows: list[CanonicalFlow] = []
    if market.name == "india":
        p = repo_root / "data" / "raw" / "india" / "fii_dii.parquet"
        source = "india.fii_dii"
        if p.exists():
            df = pd.read_parquet(p)
            for _, r in df.iterrows():
                d = _parse_date(r.get("date") or r.get("ts"))
                if not _within(d, cutoff): continue
                fii = _f(r.get("FII_net"))
                if fii is None:              # NSE's "FII/FPI" label (2026-12-03)
                    fii = _f(r.get("FII/FPI_net"))
                dii = _f(r.get("DII_net"))
                if fii is not None:
                    rows.append(CanonicalFlow(
                        market=market.name, asof=d or (cutoff or date.today()),
                        kind="foreign_institutional", scope="market", symbol=None,
                        value_native=fii, currency=market.currency, source=source))
                if dii is not None:
                    rows.append(CanonicalFlow(
                        market=market.name, asof=d or (cutoff or date.today()),
                        kind="domestic_institutional", scope="market", symbol=None,
                        value_native=dii, currency=market.currency, source=source))
    else:
        p = repo_root / "usa" / "data" / "raw" / "us" / "insider_transactions.parquet"
        source = "usa.research.insider"
        if p.exists():
            df = pd.read_parquet(p)
            for _, r in df.iterrows():
                d = _parse_date(r.get("date"))
                if not _within(d, cutoff): continue
                txn = str(r.get("transaction") or "").lower()
                if "buy" in txn or "purchase" in txn:
                    kind = "insider_buy"
                elif "sale" in txn or "sell" in txn:
                    kind = "insider_sell"
                else:
                    continue
                val = _f(r.get("value_usd"))
                if val is None: continue
                rows.append(CanonicalFlow(
                    market=market.name, asof=d or (cutoff or date.today()),
                    kind=kind, scope="ticker", symbol=str(r.get("ticker") or ""),
                    value_native=val, currency=market.currency, source=source))
    return CanonicalDataset(kind="flow", market=market.name,
                              asof=cutoff or date.today(), n_rows=len(rows),
                              rows=rows, source=source)


# ─── CORPORATE ACTIONS ───────────────────────────────────────────────
def adapt_corporate_actions(repo_root: Path, market: MarketProfile,
                              cutoff: date | None = None) -> CanonicalDataset:
    if market.name == "india":
        p = repo_root / "data" / "raw" / "india" / "corporate_actions.parquet"
        source = "india.corporate_actions"
        div_col = "dividend"
    else:
        p = repo_root / "usa" / "data" / "raw" / "us" / "corporate_actions.parquet"
        source = "usa.research.corporate_actions"
        div_col = "dividend_usd"

    rows: list[CanonicalCorporateAction] = []
    if p.exists():
        df = pd.read_parquet(p)
        for _, r in df.iterrows():
            d = _parse_date(r.get("action_date"))
            if not _within(d, cutoff): continue
            rows.append(CanonicalCorporateAction(
                market=market.name,
                symbol=str(r.get("ticker") or ""),
                action_date=d or (cutoff or date.today()),
                dividend=_f(r.get(div_col)) or 0.0,
                split_ratio=_f(r.get("split_ratio")) or 0.0,
                currency=market.currency,
                source=source,
            ))
    return CanonicalDataset(kind="corporate_action", market=market.name,
                              asof=cutoff or date.today(), n_rows=len(rows),
                              rows=rows, source=str(p))


# ─── EARNINGS ────────────────────────────────────────────────────────
def adapt_earnings(repo_root: Path, market: MarketProfile,
                    cutoff: date | None = None) -> CanonicalDataset:
    if market.name == "india":
        # India earnings live inside the fundamentals parquet as `next_earnings`
        p = repo_root / "data" / "raw" / "india" / "fundamentals.parquet"
        source = "india.fundamentals_nse"
        rows: list[CanonicalEarnings] = []
        if p.exists():
            df = pd.read_parquet(p).reset_index()
            sym_col = df.columns[0]
            asof = cutoff or date.today()
            for _, r in df.iterrows():
                rows.append(CanonicalEarnings(
                    market=market.name, symbol=str(r[sym_col]), asof=asof,
                    next_earnings_date=_parse_date(r.get("next_earnings")),
                    last_report_date=None, last_reported_eps=None,
                    last_eps_estimate=None, last_surprise_pct=None,
                    source=source,
                ))
        return CanonicalDataset(kind="earnings", market=market.name,
                                  asof=cutoff or date.today(), n_rows=len(rows),
                                  rows=rows, source=str(p))
    else:
        p = repo_root / "usa" / "data" / "raw" / "us" / "earnings.parquet"
        source = "usa.research.earnings"
        rows = []
        if p.exists():
            df = pd.read_parquet(p)
            for _, r in df.iterrows():
                rows.append(CanonicalEarnings(
                    market=market.name, symbol=str(r.get("ticker") or ""),
                    asof=_parse_date(r.get("asof")) or (cutoff or date.today()),
                    next_earnings_date=_parse_date(r.get("next_earnings_date")),
                    last_report_date=_parse_date(r.get("last_report_date")),
                    last_reported_eps=_f(r.get("last_reported_eps")),
                    last_eps_estimate=_f(r.get("last_eps_estimate")),
                    last_surprise_pct=_f(r.get("last_surprise_pct")),
                    source=source,
                ))
        return CanonicalDataset(kind="earnings", market=market.name,
                                  asof=cutoff or date.today(), n_rows=len(rows),
                                  rows=rows, source=str(p))


# ─── MACRO ───────────────────────────────────────────────────────────
def adapt_macro(repo_root: Path, market: MarketProfile,
                 cutoff: date | None = None) -> CanonicalDataset:
    """India uses reports/macro_summary.json (produced by backend.ingest.macro_summary_ingest).
    USA uses usa/data/raw/us/macro.parquet + usa/reports/macro_summary.json."""
    rows: list[CanonicalMacro] = []
    if market.name != "usa":
        # 2026-07-27: India macro adapter · reads reports/macro_summary.json
        sp = repo_root / "reports" / "macro_summary.json"
        if not sp.exists():
            return CanonicalDataset(kind="macro", market=market.name,
                                      asof=cutoff or date.today(), n_rows=0,
                                      source=str(sp) + ":missing")
        # ── PIT REFUSAL · CEO 2026-10-24 ────────────────────────────────
        # AUDIT of the tripwire in tests/pit/test_pit_substrate.py, which
        # said: "India macro source appeared; adapt_macro stamps asof=cutoff
        # at ROW level, so it must be re-audited before use."
        #
        # The audit confirms the concern. reports/macro_summary.json is a
        # CURRENT snapshot - it carries one `run_utc` for the whole file and
        # no per-row observation date. The USA branch can select the latest
        # row ON OR BEFORE a cutoff because its parquet is dated. This branch
        # cannot. It would hand back TODAY's levels wearing a historical
        # asof, which is lookahead of exactly the kind build_all's docstring
        # promises it prevents ("replayed at any historical asof").
        #
        # So it REFUSES rather than downgrades. A research caller gets zero
        # rows and a reason, never a plausible-looking fabrication. Fixing
        # this properly needs a dated India macro history, which does not
        # exist yet - and inventing one would be fabricating PIT history.
        #
        # Production is untouched: it passes cutoff=None or today, and both
        # take the normal path below.
        if cutoff is not None and cutoff < date.today():
            return CanonicalDataset(
                kind="macro", market=market.name, asof=cutoff, n_rows=0,
                source=str(sp) + ":pit-refused",
                notes=("India macro is an undated CURRENT snapshot "
                       "(run_utc only, no per-row observation date). A "
                       "historical cutoff cannot be honoured without "
                       "stamping today's levels with a past date, so this "
                       "adapter refuses instead of fabricating."))
        try:
            data = json.loads(sp.read_text(encoding="utf-8"))
            per_sym = data.get("per_symbol", [])
            for row in per_sym:
                sym = str(row.get("symbol") or "")
                if not sym: continue
                rows.append(CanonicalMacro(
                    market=market.name, symbol=sym,
                    label=str(row.get("label") or ""),
                    asof=cutoff or date.today(),
                    close=float(row.get("last") or 0.0),
                    chg_1d_pct=_f(row.get("chg_1d_pct")),
                    chg_1w_pct=_f(row.get("chg_1w_pct")),
                    chg_1m_pct=_f(row.get("chg_1m_pct")),
                    source="reports/macro_summary.json",
                ))
        except Exception:
            pass
        return CanonicalDataset(kind="macro", market=market.name,
                                  asof=cutoff or date.today(), n_rows=len(rows),
                                  rows=rows, source=str(sp))
    p = repo_root / "usa" / "data" / "raw" / "us" / "macro.parquet"
    source = "usa.research.macro"
    if not p.exists():
        return CanonicalDataset(kind="macro", market=market.name,
                                  asof=cutoff or date.today(), n_rows=0, source=str(p))
    # summary file has richer per-symbol trend fields
    sp = repo_root / "usa" / "reports" / "macro_summary.json"
    per_sym = {}
    if sp.exists():
        try:
            per_sym = {x["symbol"]: x for x in
                        json.loads(sp.read_text(encoding="utf-8")).get("per_symbol", [])
                        if "symbol" in x}
        except Exception:
            per_sym = {}
    df = pd.read_parquet(p)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"]).sort_values(["symbol", "date"])
    for sym, g in df.groupby("symbol", sort=True):
        # PIT 2026-09-15: select the latest observation ON OR BEFORE cutoff.
        # The previous code took g.iloc[-1] (the globally latest row) and THEN
        # tested _within(), so at any historical asof every symbol was dropped
        # instead of falling back to the row that was actually knowable then.
        # At cutoff=None/today this selects the same row as before, so
        # production behaviour is unchanged.
        newest = g.iloc[-1]["date"]
        if cutoff is not None:
            g = g[g["date"].dt.date <= cutoff]
            if g.empty: continue
        latest = g.iloc[-1]
        d = _parse_date(latest["date"])
        if not _within(d, cutoff): continue
        # `per_sym` comes from macro_summary.json, a CURRENT snapshot with no
        # observation date, so it only describes the MOST RECENT observation.
        # Attaching its chg_* fields to an older row would inject present-day
        # trend into the past. Production always selects the newest row, so it
        # keeps the trend fields exactly as before.
        trend = per_sym.get(sym, {}) if latest["date"] == newest else {}
        rows.append(CanonicalMacro(
            market=market.name, symbol=str(sym),
            label=str(latest.get("label") or trend.get("label") or ""),
            asof=d or (cutoff or date.today()),
            close=_f(latest.get("close")) or 0.0,
            chg_1d_pct=_f(trend.get("chg_1d_pct")),
            chg_1w_pct=_f(trend.get("chg_1w_pct")),
            chg_1m_pct=_f(trend.get("chg_1m_pct")),
            source=source,
        ))
    return CanonicalDataset(kind="macro", market=market.name,
                              asof=cutoff or date.today(), n_rows=len(rows),
                              rows=rows, source=str(p))


# ─── FLOW PROXY (ETF for USA, sector composite for India) ────────────
def adapt_flow_proxy(repo_root: Path, market: MarketProfile,
                      cutoff: date | None = None) -> CanonicalDataset:
    rows: list[CanonicalFlowProxy] = []
    if market.name == "usa":
        summary = repo_root / "usa" / "reports" / "etf_flows_summary.json"
        source = "usa.research.etf_flows"
        if summary.exists():
            data = json.loads(summary.read_text(encoding="utf-8"))
            asof = _parse_date(data.get("asof")) or (cutoff or date.today())
            for e in data.get("per_etf", []):
                if "return_pct" not in e: continue
                rows.append(CanonicalFlowProxy(
                    market=market.name, symbol=e.get("ticker", ""),
                    label=e.get("label", ""),
                    asof=asof,
                    period_days=int(e.get("period_days", 0)),
                    return_pct=_f(e.get("return_pct")) or 0.0,
                    avg_dollar_volume=_f(e.get("avg_dollar_volume_usd")),
                    currency=market.currency,
                    source=source,
                ))
    else:
        # India: sector_context.json — DEV018 emits `sectors` as a LIST of
        # {sector_key, display_name, score(0-100), ...}. Legacy shape was a dict
        # of {name: {return_pct, ...}}. Handle both.
        p = repo_root / "reports" / "sector_context.json"
        source = "research.sector_intelligence"
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                asof = _parse_date(data.get("asof_utc")) or (cutoff or date.today())
                sectors = data.get("sectors", {})
                if isinstance(sectors, dict):
                    for name, s in sectors.items():
                        if isinstance(s, dict):
                            rows.append(CanonicalFlowProxy(
                                market=market.name, symbol=str(name),
                                label=str(name), asof=asof,
                                period_days=int(s.get("window_days", 0) or 0),
                                return_pct=_f(s.get("return_pct") or s.get("mean_return_pct")) or 0.0,
                                avg_dollar_volume=None,
                                currency=market.currency,
                                source=source))
                elif isinstance(sectors, list):
                    for s in sectors:
                        if not isinstance(s, dict): continue
                        name = str(s.get("display_name") or s.get("sector_key") or "").strip()
                        if not name: continue
                        # DEV018 score is a 0-100 bullish composite. Map to a
                        # return-like symmetric metric on ~[-20, +20] range
                        # so downstream rank/rotation math is stable.
                        score = _f(s.get("score"))
                        ret_pct = _f(s.get("return_pct") or s.get("mean_return_pct"))
                        if ret_pct is None and score is not None:
                            ret_pct = (score - 50.0) / 2.5
                        if ret_pct is None: continue
                        rows.append(CanonicalFlowProxy(
                            market=market.name, symbol=name,
                            label=name, asof=asof,
                            period_days=int(s.get("window_days", 0) or 0),
                            return_pct=float(ret_pct),
                            avg_dollar_volume=None,
                            currency=market.currency,
                            source=source))
            except Exception:
                pass
    return CanonicalDataset(kind="flow_proxy", market=market.name,
                              asof=cutoff or date.today(), n_rows=len(rows),
                              rows=rows, source="")


# ─── HOLDINGS (SEC 13F view for USA) ────────────────────────────────
def adapt_holdings(repo_root: Path, market: MarketProfile,
                    cutoff: date | None = None) -> CanonicalDataset:
    rows: list[CanonicalHolding] = []
    if market.name != "usa":
        return CanonicalDataset(kind="holding", market=market.name,
                                  asof=cutoff or date.today(), n_rows=0,
                                  source="not-yet-available-india")
    p = repo_root / "usa" / "data" / "raw" / "us" / "institutional_holders.parquet"
    source = "usa.research.sec_13f"
    if p.exists():
        df = pd.read_parquet(p)
        for _, r in df.iterrows():
            d = _parse_date(r.get("date_reported"))
            if not _within(d, cutoff): continue
            rows.append(CanonicalHolding(
                market=market.name,
                symbol=str(r.get("ticker") or ""),
                holder=str(r.get("holder") or ""),
                shares=_f(r.get("shares")),
                pct_out=_f(r.get("pct_out")),
                value_native=_f(r.get("value_usd")),
                date_reported=d,
                currency=market.currency,
                source=source,
            ))
    return CanonicalDataset(kind="holding", market=market.name,
                              asof=cutoff or date.today(), n_rows=len(rows),
                              rows=rows, source=str(p))


# ─── Top-level runner ────────────────────────────────────────────────
def adapt_all(repo_root: Path, market: MarketProfile,
                cutoff: date | None = None,
                include: list[str] | None = None) -> dict[str, CanonicalDataset]:
    """Run every adapter and return a dict keyed by canonical kind.

    `include` lets a caller restrict to specific kinds (e.g. for Market
    Intelligence which only needs bar+macro+flow_proxy).
    `cutoff` is the walk-forward freeze date — every row on or after
    cutoff+1 is silently dropped, so the same repo checkout can be
    replayed at any historical asof.
    """
    all_kinds = {
        "bar":               lambda: adapt_prices(repo_root, market, cutoff=cutoff),
        "fundamentals":      lambda: adapt_fundamentals(repo_root, market, cutoff),
        "news":              lambda: adapt_news(repo_root, market, cutoff),
        "flow":              lambda: adapt_flows(repo_root, market, cutoff),
        "corporate_action":  lambda: adapt_corporate_actions(repo_root, market, cutoff),
        "earnings":          lambda: adapt_earnings(repo_root, market, cutoff),
        "macro":             lambda: adapt_macro(repo_root, market, cutoff),
        "flow_proxy":        lambda: adapt_flow_proxy(repo_root, market, cutoff),
        "holding":           lambda: adapt_holdings(repo_root, market, cutoff),
    }
    if include:
        all_kinds = {k: v for k, v in all_kinds.items() if k in include}
    return {k: fn() for k, fn in all_kinds.items()}
