"""What happened AFTER each exit (both markets, every exit reason).

CEO 2026-12-03: USA started closing positions automatically (time, target,
stop) and nothing checked afterwards whether closing was right. For every
CLOSED position in the canonical registry this measures the stock's move
from the exit close to the close 5, 10 and 20 trading days later:

  move > 0   the stock kept rising after we sold (sold early, by that much)
  move < 0   it kept falling (the exit saved that much)

Grouped by exit reason. Rows are not evidence on their own: the report also
counts distinct exit DATES per group (many closes on one day are one
episode, not many observations). Measurement only - nothing here changes
an exit rule.

    python -m backend.research.post_exit --market india|usa
Output: reports/research/post_exit_<market>.json (always exits 0)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

HORIZONS = (5, 10, 20)
PRICE_DIRS = {"india": "data/raw/india", "usa": "usa/data/raw/us"}


def reason_group(reason: str) -> str:
    r = str(reason or "").upper()
    # Bookkeeping closes are not trading exits (2026-09-10 audit: 463+ USA
    # orphan auto-closes) - kept apart and out of the ALL totals.
    if r.startswith(("ORPHAN", "ADMIN", "REGISTRY-SYNC")):
        return "ADMINISTRATIVE"
    if r.startswith("→") or "BETTER CANDIDATE" in r or "ALPHA" in r:
        return "ROTATION"
    m = re.match(r"(EXIT_[A-Z_]+)", r)
    if m:
        return m.group(1)
    for key, label in (("STOP", "STOP_LOSS"), ("TARGET", "TARGET"), ("HORIZON", "HORIZON"),
                       ("ROTATION", "ROTATION"), ("SWAP", "ROTATION")):
        if key in r:
            return label
    return "OTHER"


def _closes(root: Path, market: str, ticker: str):
    p = Path(root) / PRICE_DIRS[market] / f"{ticker.replace('^', '_IDX_')}_D1.parquet"
    if not p.is_file():
        return None
    df = pd.read_parquet(p)
    col = next((c for c in df.columns if str(c).lower() == "close"), None)
    if col is None:
        return None
    s = pd.to_numeric(df[col], errors="coerce").dropna()
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


def measure(root: Path, market: str, positions) -> list:
    """positions: iterable of (ticker, runner, closed_date, reason)."""
    rows = []
    for ticker, runner, closed, reason in positions:
        s = _closes(root, market, ticker)
        if s is None or not closed:
            continue
        at = s[s.index <= pd.Timestamp(closed)]
        if at.empty:
            continue
        exit_px, exit_day = float(at.iloc[-1]), at.index[-1]
        after = s[s.index > exit_day]
        row = {"ticker": ticker, "runner": runner, "closed_date": str(closed)[:10],
               "reason": reason_group(reason), "exit_close": round(exit_px, 4)}
        for h in HORIZONS:
            row[f"move_{h}d_pct"] = (round((float(after.iloc[h - 1]) / exit_px - 1) * 100, 3)
                                     if len(after) >= h else None)
        rows.append(row)
    return rows


def summarise(rows: list) -> dict:
    groups = {}
    for key in sorted({r["reason"] for r in rows} | {"ALL"}):
        sub = [r for r in rows if (key == "ALL" and r["reason"] != "ADMINISTRATIVE")
               or r["reason"] == key]
        g = {"n_exits": len(sub), "n_exit_dates": len({r["closed_date"] for r in sub})}
        for h in HORIZONS:
            moves = [r[f"move_{h}d_pct"] for r in sub if r[f"move_{h}d_pct"] is not None]
            dates = {r["closed_date"] for r in sub if r[f"move_{h}d_pct"] is not None}
            g[f"{h}d"] = ({"n": len(moves), "n_dates": len(dates),
                           "rose_after_pct": round(100 * sum(m > 0 for m in moves) / len(moves), 1),
                           "mean_move_pct": round(sum(moves) / len(moves), 3),
                           "median_move_pct": round(float(pd.Series(moves).median()), 3)}
                          if moves else {"n": 0, "n_dates": 0})
        groups[key] = g
    return groups


def run(root: Path, market: str) -> dict:
    from backend.research.opportunity_registry import load_all
    closed = [(o.ticker, o.runner, o.closed_date, o.closed_reason)
              for group in load_all(root).values() for o in group
              if o.market.lower() == market and o.status == "CLOSED" and o.closed_date]
    rows = measure(root, market, closed)
    out = {"schema": "aegis.research.post_exit.v1", "market": market,
           "generated": date.today().isoformat(), "horizons_trading_days": list(HORIZONS),
           "reading": ("move = stock's change from the exit close; positive = it kept rising "
                       "after the sale, negative = the exit avoided that fall. n_dates is the "
                       "number of distinct exit days (the real evidence count)."),
           "by_reason": summarise(rows), "exits": rows}
    p = Path(root) / "reports" / "research" / f"post_exit_{market}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1), encoding="utf-8")
    a = out["by_reason"]["ALL"]
    print(f"  [post-exit:{market}] {a['n_exits']} exits on {a['n_exit_dates']} dates · "
          + " · ".join(f"{h}d: n={a[f'{h}d']['n']} rose={a[f'{h}d'].get('rose_after_pct')}% "
                       f"mean={a[f'{h}d'].get('mean_move_pct')}%" for h in HORIZONS))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["india", "usa"], required=True)
    args = ap.parse_args()
    try:
        run(ROOT, args.market)
    except Exception as error:
        print(f"  [post-exit:{args.market}] skipped: {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
