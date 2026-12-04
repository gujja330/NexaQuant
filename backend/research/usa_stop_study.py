"""USA stop study · should USA use India's stop logic? (CEO 2026-12-04)

"why different logic for india and usa? why not same stop logic like india?"

India's stops are MONOTONIC (never moved down; approved 2026-09-11). USA's
are recomputed from the current price every day, so they walk down with a
falling position - which is why USA can sit at -7% with the stop still 5%
below. USA was kept on that path in September on thin evidence (~6 date
units). This re-tests it on everything since.

PRE-REGISTERED 2026-12-04, before any result was seen
  population  every USA R2 admission (exit_policy_replay episodes)
  method      ONLY the stop changes. Each rule is laid over what AEGIS
              actually did: if the rule's stop is hit before AEGIS's own
              exit day the trade ends there (at the stop, or the open on a
              gap), otherwise it keeps AEGIS's real outcome. Entries, sizes
              and all other exits are identical.
  rules       BASELINE    USA as it runs today
              INDIA_STOP  India's rule: stop = entry - 2.0 x ATR14 (x1.5 when
                          ATR% > 3), never lowered, lifted to close - mult x
                          ATR only while the trade is up >= 5%
              CAP8        today's USA path plus a hard -8% from entry
  verdict     K-slot book (book_study) per 5 consecutive entry-date blocks.
              SUPPORTED when a rule beats BASELINE in >= 4 of 5 blocks AND
              in total AND its drawdown is no worse by more than 2pp.
              Also reported: severe-loss rate and winners cut (trades the
              rule stopped out that AEGIS closed in profit).
Research only: nothing here changes a stop.
    python -m backend.research.usa_stop_study [--out PATH]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from backend.research import book_study as B          # noqa: E402
from backend.research import exit_policy_replay as R  # noqa: E402

MULT, HIGH_VOL_SCALE, HIGH_VOL_ATR_PCT, LIFT_MIN_PCT = 2.0, 1.5, 3.0, 5.0
CAP_PCT = 8.0
NEED_BLOCKS = 4


def _overlay(ep: R.Episode, cost_bps: float, stop_path) -> R.Result:
    """Run a stop over AEGIS's own holding window; keep AEGIS's outcome if
    the stop is never touched. stop_path(i, prior_stop) -> stop for bar i."""
    cost = cost_bps / 100.0
    base = B.exit_result(ep, {"kind": "BASELINE"}, cost_bps)
    stop = None
    for i in range(min(ep.base_days, len(ep.c))):
        stop = stop_path(i, stop)
        o, lo = ep.o[i], ep.l[i]
        if o <= stop:
            return R.Result((o / ep.entry - 1) * 100 - cost, i + 1, "STOP_GAP")
        if lo <= stop:
            return R.Result((stop / ep.entry - 1) * 100 - cost, i + 1, "STOP")
    return base


def india_stop(ep: R.Episode, cost_bps: float) -> R.Result:
    mult = MULT * (HIGH_VOL_SCALE if ep.atr / ep.entry * 100 > HIGH_VOL_ATR_PCT else 1.0)

    def path(i, prior):
        if prior is None:
            return ep.entry - mult * ep.atr
        c = ep.c[i - 1]                                    # last known close
        if (c / ep.entry - 1) * 100 >= LIFT_MIN_PCT:
            return max(prior, c - mult * ep.atr)           # never lowered
        return prior
    return _overlay(ep, cost_bps, path)


def cap8(ep: R.Episode, cost_bps: float) -> R.Result:
    level = ep.entry * (1 - CAP_PCT / 100)
    return _overlay(ep, cost_bps, lambda i, prior: level)


RULES = {"INDIA_STOP": india_stop, "CAP8": cap8}


def run(root: Path, asof: str) -> dict:
    m = "usa"
    cost = R.COST_BPS.get(m, 10.0)
    cands = B.candidates(root, m, asof)
    k = B.typical_open(cands)
    res = {"BASELINE": {c["ep"].oid: B.exit_result(c["ep"], {"kind": "BASELINE"}, cost) for c in cands}}
    for name, fn in RULES.items():
        res[name] = {c["ep"].oid: fn(c["ep"], cost) for c in cands}
    blocks = B._blocks(cands)
    out = {"schema": "aegis.research.usa_stop_study.v1", "market": m, "asof": asof,
           "run_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "mode": "RESEARCH ONLY - no stop is changed",
           "episodes": len(cands), "entry_dates": len({c["ep"].entry_date for c in cands}),
           "slots_k": k, "rules": {}}
    base_full = B.book(cands, res["BASELINE"], k)
    base_blk = [B.book([c for c in cands if c["ep"].entry_date in b], res["BASELINE"], k)
                for b in blocks]
    for name in ["BASELINE", *RULES]:
        full = B.book(cands, res[name], k)
        blk = [B.book([c for c in cands if c["ep"].entry_date in b], res[name], k) for b in blocks]
        trades = list(res[name].values())
        cut = sum(1 for c in cands if res[name][c["ep"].oid].reason.startswith("STOP")
                  and res["BASELINE"][c["ep"].oid].ret > 0
                  and res[name][c["ep"].oid].days < res["BASELINE"][c["ep"].oid].days)
        info = {"book_total_pct": full["total_pct"], "book_max_dd_pct": full["max_dd_pct"],
                "avg_trade_pct": round(sum(t.ret for t in trades) / len(trades), 3),
                "severe_rate_pct": round(100 * sum(t.ret <= R.SEVERE for t in trades) / len(trades), 1),
                "worst_trade_pct": round(min(t.ret for t in trades), 2),
                "winners_cut": cut,
                "blocks_total_pct": [b["total_pct"] for b in blk]}
        if name != "BASELINE":
            ahead = sum(blk[i]["total_pct"] > base_blk[i]["total_pct"] for i in range(len(blocks)))
            ok = (ahead >= NEED_BLOCKS and full["total_pct"] > base_full["total_pct"]
                  and full["max_dd_pct"] >= base_full["max_dd_pct"] - 2.0)
            info.update({"blocks_ahead": f"{ahead}/{len(blocks)}",
                         "verdict": "SUPPORTED - operator decision" if ok else "NOT SUPPORTED"})
        out["rules"][name] = info
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "reports" / "research" / "usa_stop_study.json"))
    a = ap.parse_args()
    out = run(ROOT, date.today().isoformat())
    p = Path(a.out)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    for n, r in out["rules"].items():
        print(f"  {n:<11} book {r['book_total_pct']:+.2f}% dd {r['book_max_dd_pct']:+.2f} "
              f"avg {r['avg_trade_pct']:+.2f}% severe {r['severe_rate_pct']}% worst "
              f"{r['worst_trade_pct']} cut {r['winners_cut']} {r.get('blocks_ahead', '')} "
              f"{r.get('verdict', '')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
