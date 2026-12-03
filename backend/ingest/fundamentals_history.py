"""Dated, append-only fundamentals history (both markets).

CEO 2026-12-03: fundamentals were kept only as the latest snapshot and
overwritten on every refresh, so no past date could be answered ("what was
this company's debt/equity in September?") and fundamental signals could
never be validated point-in-time.

One file per market, data/history/fundamentals_<market>.parquet, long form:

    ticker · observed_date · source · period_end · available_from · values · values_sha

  source = "snapshot"   what the provider showed on observed_date (daily,
                        written only when the values changed)
  source = "quarterly"  one row per reported quarter, from the provider's
                        quarterly statements; available_from is the date the
                        quarter was legally due to be public (India 45 days
                        after quarter end, 60 for the March quarter; USA 60),
                        so a lookup never uses a number before it existed.

`as_of(root, market, day)` returns, per ticker, the latest snapshot observed on
or before `day` and the latest quarter available on or before `day`.
Rows are never rewritten; history only grows.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

COLUMNS = ["ticker", "observed_date", "source", "period_end", "available_from",
           "values", "values_sha"]
# Provider bookkeeping that changes on every fetch without the company changing.
_VOLATILE = ("observed_at", "fetched", "_utc", "timestamp")


def path(root: Path, market: str) -> Path:
    return Path(root) / "data" / "history" / f"fundamentals_{market}.parquet"


def _clean(values: dict) -> dict:
    out = {}
    for k, v in (values or {}).items():
        if any(tag in str(k).lower() for tag in _VOLATILE):
            continue
        if hasattr(v, "item"):
            v = v.item()
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            v = None
        if isinstance(v, (int, float, str, bool)) or v is None:
            out[str(k)] = v
        else:
            out[str(k)] = str(v)
    return dict(sorted(out.items()))


def _sha(values: dict) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()[:16]


def load(root: Path, market: str) -> pd.DataFrame:
    p = path(root, market)
    if not p.is_file():
        return pd.DataFrame(columns=COLUMNS)
    return pd.read_parquet(p)


def _append(root: Path, market: str, rows: list) -> int:
    if not rows:
        return 0
    p = path(root, market)
    p.parent.mkdir(parents=True, exist_ok=True)
    new = pd.DataFrame(rows, columns=COLUMNS)
    old = load(root, market)
    out = pd.concat([old, new], ignore_index=True) if len(old) else new
    tmp = p.with_suffix(".tmp.parquet")
    out.to_parquet(tmp, index=False)
    tmp.replace(p)
    return len(rows)


def record_snapshot(root: Path, market: str, table: dict, observed: str) -> int:
    """Append today's provider snapshot; a ticker gets a row only if its values
    differ from its latest stored snapshot. Returns rows added."""
    hist = load(root, market)
    last = {}
    if len(hist):
        snap = hist[hist["source"] == "snapshot"].sort_values("observed_date")
        last = snap.groupby("ticker")["values_sha"].last().to_dict()
    rows = []
    for ticker, values in sorted((table or {}).items()):
        clean = _clean(values)
        if not clean:
            continue
        sha = _sha(clean)
        if last.get(str(ticker)) == sha:
            continue
        rows.append([str(ticker), str(observed), "snapshot", None, str(observed),
                     json.dumps(clean, default=str), sha])
    return _append(root, market, rows)


def publication_lag_days(market: str, period_end: date) -> int:
    if market == "india":
        return 60 if period_end.month == 3 else 45
    return 60


def record_quarters(root: Path, market: str, ticker: str, quarters: dict, observed: str) -> int:
    """quarters = {period_end (date or str): {field: value}}; only periods not
    already stored for the ticker are appended."""
    hist = load(root, market)
    have = set()
    if len(hist):
        q = hist[(hist["source"] == "quarterly") & (hist["ticker"] == str(ticker))]
        have = set(q["period_end"].astype(str))
    rows = []
    for pe, values in sorted(quarters.items(), key=lambda kv: str(kv[0])):
        pe_d = pd.Timestamp(pe).date()
        if pe_d.isoformat() in have:
            continue
        clean = _clean(values)
        if not any(v is not None for v in clean.values()):
            continue
        avail = pe_d + timedelta(days=publication_lag_days(market, pe_d))
        rows.append([str(ticker), str(observed), "quarterly", pe_d.isoformat(), avail.isoformat(),
                     json.dumps(clean, default=str), _sha(clean)])
    return _append(root, market, rows)


def as_of(root: Path, market: str, day) -> pd.DataFrame:
    """Per ticker: what AEGIS could have known on `day` (no look-ahead).
    Columns: ticker, snapshot (dict|None), snapshot_date, quarter (dict|None),
    quarter_end."""
    day = pd.Timestamp(day).date().isoformat()
    hist = load(root, market)
    if not len(hist):
        return pd.DataFrame(columns=["ticker", "snapshot", "snapshot_date", "quarter", "quarter_end"])
    snap = hist[(hist["source"] == "snapshot") & (hist["observed_date"] <= day)]
    snap = snap.sort_values("observed_date").groupby("ticker").last()
    qtr = hist[(hist["source"] == "quarterly") & (hist["available_from"] <= day)]
    qtr = qtr.sort_values("period_end").groupby("ticker").last()
    out = []
    for t in sorted(set(snap.index) | set(qtr.index)):
        s = snap.loc[t] if t in snap.index else None
        q = qtr.loc[t] if t in qtr.index else None
        out.append({"ticker": t,
                    "snapshot": json.loads(s["values"]) if s is not None else None,
                    "snapshot_date": s["observed_date"] if s is not None else None,
                    "quarter": json.loads(q["values"]) if q is not None else None,
                    "quarter_end": q["period_end"] if q is not None else None})
    return pd.DataFrame(out)
