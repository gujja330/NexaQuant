"""Would skipping quality-FLAGGED picks have made the book more money?

CEO 2026-12-04: "quality flags: drop flagged picks or not - fix at any cost".
Waiting ~4 weeks for the forward log (pick_quality.py) is not the only
evidence: every past R2 pick can be flagged with what was known ON ITS ENTRY
DAY and replayed through the same fixed-capital book as book_study.py.

PRE-REGISTERED (fixed before any result was seen)
  flags at entry date, point-in-time:
    liquidity  60-day median traded value below the 10th percentile of the
               market's universe on that date
    debt       latest quarterly debt/equity AVAILABLE on that date (quarter
               end + publication lag) above the 90th percentile of the
               non-financial universe on that date
    interest   interest cover below the 10th percentile of non-financials
    cash_flow  latest available quarterly operating cash flow <= 0
    Financials are exempt from debt/interest/cash_flow. A flag that cannot be
    decided (no data) is NOT a flag - the overlay only skips proven failures.
    NSE surveillance has no history and is not part of this test.
  primary overlay: skip any pick with at least one flag, on the BASELINE exit
    rule (book_study found no exit rule better than BASELINE).
  verdict: SUPPORTED only if the overlay
    * beats BASELINE in >= 3 of 5 entry-date blocks,
    * beats it over the full period, and
    * its drawdown is no worse by more than 2pp;
    INSUFFICIENT EVIDENCE when fewer than 10 flagged picks on 5 distinct
    entry dates were in reach of the book.
  Single-flag overlays are reported for information only (several tests on
  one dataset; only the primary decides).

    python -m backend.research.quality_flag_study --market india|usa [--fund-root DIR]
Output: reports/research/quality_flag_study_<market>.json (always exits 0)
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

FLAGS = ("liquidity", "debt", "interest", "cash_flow")
MIN_FLAGGED, MIN_FLAGGED_DATES = 10, 5


def _traded_value_panel(root: Path, market: str, names) -> pd.DataFrame:
    from backend.research import wide_universe as w
    cols = {}
    for t in sorted(names):
        df = w._read(Path(root) / w.PRICE_DIRS[market] / f"{t}_D1.parquet")
        if df is None or "volume" not in df:
            continue
        cols[t] = (df["close"] * df["volume"]).rolling(60, min_periods=60).median()
    return pd.DataFrame(cols).sort_index()


def flags_at_entry(root: Path, fund_root: Path, market: str, cands: list) -> dict:
    """{oid: {flag: True/False/None}} using only data known on the entry date."""
    from backend.ingest.fundamentals_history import as_of
    from backend.research import wide_universe as w
    universe = w.current_universe(market) | {c["ep"].ticker for c in cands}
    fin = w.financial_map(root, market, universe)
    tv = _traded_value_panel(root, market, universe)
    out = {}
    for d in sorted({c["ep"].entry_date for c in cands}):
        row = tv[tv.index <= pd.Timestamp(d)]
        row = row.iloc[-1] if len(row) else pd.Series(dtype=float)
        tv_floor = row.dropna().quantile(0.10) if row.notna().sum() >= 30 else None
        q = as_of(fund_root, market, d)
        qmap = {r["ticker"]: r["quarter"] for _, r in q.iterrows() if r["quarter"]} if len(q) else {}
        nonfin = [qmap[t] for t in qmap if fin.get(t) is False]
        def _pct(key, p):
            vals = pd.Series([x.get(key) for x in nonfin if x.get(key) is not None], dtype=float)
            return float(vals.quantile(p)) if len(vals) >= 30 else None
        de_max, ic_min = _pct("debt_to_equity", 0.90), _pct("interest_coverage", 0.10)
        for c in (c for c in cands if c["ep"].entry_date == d):
            t = c["ep"].ticker
            v = row.get(t) if len(row) else None
            f = {"liquidity": (None if tv_floor is None or v is None or pd.isna(v) else bool(v < tv_floor))}
            qt = qmap.get(t) or {}
            if fin.get(t) is True:
                f.update(debt=False, interest=False, cash_flow=False)
            elif fin.get(t) is None:
                f.update(debt=None, interest=None, cash_flow=None)
            else:
                de, ic, ocf = qt.get("debt_to_equity"), qt.get("interest_coverage"), qt.get("operating_cash_flow")
                f["debt"] = None if de is None or de_max is None else bool(de > de_max)
                f["interest"] = None if ic is None or ic_min is None else bool(ic < ic_min)
                f["cash_flow"] = None if ocf is None else bool(ocf <= 0)
            out[c["ep"].oid] = f
    return out


def _overlay(cands, res, k, blocks, base_full, base_blocks, skip: set) -> dict:
    from backend.research.book_study import book
    kept = [c for c in cands if c["ep"].oid not in skip]
    full = book(kept, res, k)
    blk = [book([c for c in kept if c["ep"].entry_date in b], res, k) for b in blocks]
    improved = sum(blk[i]["total_pct"] > base_blocks[i]["total_pct"] for i in range(len(blocks)))
    dd_ok = full["max_dd_pct"] >= base_full["max_dd_pct"] - 2.0
    return {"skipped_picks": len(skip), "full": full, "blocks_improved": improved,
            "n_blocks": len(blocks), "block_totals": [b["total_pct"] for b in blk],
            "drawdown_ok": dd_ok,
            "verdict": ("SUPPORTED" if improved >= 3 and full["total_pct"] > base_full["total_pct"] and dd_ok
                        else "NOT SUPPORTED")}


def run(root: Path, market: str, asof: str, fund_root: Path | None = None) -> dict:
    from backend.research import book_study as B
    fund_root = Path(fund_root or root)
    m = market.lower()
    cands = B.candidates(root, m, asof)
    n_dates = len({c["ep"].entry_date for c in cands})
    out = {"schema": "aegis.research.quality_flag_study.v1", "market": m, "asof": asof,
           "candidates": len(cands), "entry_dates": n_dates}
    if n_dates < B.N_BLOCKS * 2:
        return {**out, "verdict": "INSUFFICIENT EVIDENCE", "why": "too few entry dates"}
    k = B.typical_open(cands)
    base = next(p for p in B.POLICIES if p["id"] == "BASELINE")
    res = {c["ep"].oid: B.exit_result(c["ep"], base, R_cost(m)) for c in cands}
    blocks = B._blocks(cands)
    base_full = B.book(cands, res, k)
    base_blocks = [B.book([c for c in cands if c["ep"].entry_date in b], res, k) for b in blocks]
    fl = flags_at_entry(root, fund_root, m, cands)
    any_flag = {oid for oid, f in fl.items() if any(f.get(x) is True for x in FLAGS)}
    coverage = {x: {"flagged": sum(f.get(x) is True for f in fl.values()),
                    "clean": sum(f.get(x) is False for f in fl.values()),
                    "unknown": sum(f.get(x) is None for f in fl.values())} for x in FLAGS}
    flagged_dates = {c["ep"].entry_date for c in cands if c["ep"].oid in any_flag}
    # per-pick comparison (every candidate, not only those the book took)
    def _grp(ids):
        r = pd.Series([res[c["ep"].oid].ret for c in cands if c["ep"].oid in ids], dtype=float)
        return ({"n": int(len(r)), "mean_ret_pct": round(float(r.mean()), 3),
                 "win_rate": round(100 * float((r > 0).mean()), 1),
                 "severe_rate": round(100 * float((r <= B.R.SEVERE).mean()), 1)} if len(r) else {"n": 0})
    all_ids = {c["ep"].oid for c in cands}
    primary = _overlay(cands, res, k, blocks, base_full, base_blocks, any_flag)
    if len(any_flag) < MIN_FLAGGED or len(flagged_dates) < MIN_FLAGGED_DATES:
        verdict = (f"INSUFFICIENT EVIDENCE ({len(any_flag)} flagged picks on {len(flagged_dates)} "
                   f"dates; need {MIN_FLAGGED} on {MIN_FLAGGED_DATES})")
    else:
        verdict = primary["verdict"]
    single = {x: _overlay(cands, res, k, blocks, base_full, base_blocks,
                          {oid for oid, f in fl.items() if f.get(x) is True}) for x in FLAGS}
    return {**out, "slots_k": k, "exit_rule": "BASELINE", "flag_coverage": coverage,
            "flagged_picks": len(any_flag), "flagged_entry_dates": len(flagged_dates),
            "per_pick": {"flagged": _grp(any_flag), "clean_or_unknown": _grp(all_ids - any_flag)},
            "baseline_book": base_full, "baseline_block_totals": [b["total_pct"] for b in base_blocks],
            "primary_skip_any_flag": primary, "verdict": verdict,
            "single_flag_info_only": single,
            "flags": {c["ep"].oid: {"ticker": c["ep"].ticker, "entry": c["ep"].entry_date, **fl[c["ep"].oid]}
                      for c in cands},
            "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def R_cost(market: str) -> float:
    from backend.research import exit_policy_replay as R
    return R.COST_BPS.get(market, 10.0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["india", "usa"], required=True)
    ap.add_argument("--asof", default=date.today().isoformat())
    ap.add_argument("--fund-root", default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    try:
        r = run(ROOT, a.market, a.asof, a.fund_root)
        p = Path(a.out) if a.out else ROOT / "reports" / "research" / f"quality_flag_study_{a.market}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
        pr = r.get("primary_skip_any_flag", {})
        print(f"  [quality-study:{a.market}] {r.get('candidates')} picks · {r.get('entry_dates')} dates · "
              f"flagged {r.get('flagged_picks')} · skip-flagged {pr.get('blocks_improved')}/{pr.get('n_blocks')} "
              f"blocks · {r.get('verdict')}")
    except Exception as error:
        print(f"  [quality-study:{a.market}] skipped: {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
