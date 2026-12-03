"""AEGIS book study · does exiting sooner make the PORTFOLIO more money?

CEO 2026-12-03: "it's very disturbing to see India stocks holding so many
days ... fix India research on top priority first".

Why a portfolio study. The per-trade exit replay (exit_policy_replay.py)
judged each trade on its own and came back mixed for India: quick exits
earned 6.8x more per day held but less per trade. Which matters depends on
what the freed money does next - and that is only visible in a book with
fixed capital, where a slot freed by an exit can take the next pick.

THE BOOK
  * capital is split into K equal slots; K is AEGIS's own typical number of
    open positions (median concurrent open under its actual history), and
    K/2 is run as a capital-constrained check
  * every R2 pick AEGIS admitted is a candidate on its entry date (bought at
    that close, the same basis as the exit replay), highest entry score
    first; a candidate is taken only if a slot is free
  * a slot is freed on its exit date and can be reused the same day
  * returns are net of round-trip cost (india 20 bps, usa 10 bps)

PRE-REGISTERED (fixed before any result was seen; see POLICIES)
  exit rules  BASELINE (what AEGIS did) · ATR trailing stops at 2x (about
              today's), 3x, 4x · the same plus a dead-money exit (flat
              within +/-3% after 20 or 30 days) · a hard 45-day cap · the
              USA volatility rule · the winners-run variant
  overlays    skip picks whose 6-month trend at entry is negative ·
              at most 30% of slots in one sector
  verdict     entry dates split into 5 blocks. For each block the best exit
              rule is chosen on the OTHER four (by portfolio return) and
              scored on the held-out block. SUPPORTED only if it beats
              BASELINE in >= 3 of 5 held-out blocks, beats it in total, and
              its realized drawdown is no worse by more than 2pp.
              Overlays: SUPPORTED if, on top of the chosen exit rule, they
              improve >= 3 of 5 blocks and the full-period total.
Research only: nothing here changes a position.
"""
from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from backend.research import exit_policy_replay as R

N_BLOCKS = 5
FLAT_BAND = 3.0
SECTOR_CAP = 0.30
MOM_LOOKBACK = 126

POLICIES = [
    {"id": "BASELINE", "kind": "BASELINE"},
    {"id": "ATR2_TRAIL", "kind": "ATR", "k": 2.0},
    {"id": "ATR3_TRAIL", "kind": "ATR", "k": 3.0},
    {"id": "ATR4_TRAIL", "kind": "ATR", "k": 4.0},
    {"id": "ATR2_FLAT20", "kind": "ATR", "k": 2.0, "flat_n": 20},
    {"id": "ATR3_FLAT20", "kind": "ATR", "k": 3.0, "flat_n": 20},
    {"id": "ATR3_FLAT30", "kind": "ATR", "k": 3.0, "flat_n": 30},
    {"id": "ATR3_MAX45", "kind": "ATR", "k": 3.0, "max_hold": 45},
    {"id": "USA_TB10", "kind": "TB", "h": 10, "k_sl": 1.0, "k_tp": 1.0},
    {"id": "RUN_TB10", "kind": "TB_RUN", "h": 10, "k_sl": 1.0, "k_tp": 1.0,
     "k_trail": 3.0, "h_max": 45},
]


# FORWARD TEST · registered 2026-12-03, BEFORE any of these entries existed.
# The 2026-12-03 run (Aug-Nov history) did not validate any India rule: the
# nested choice changed block to block. One fixed rule kept beating AEGIS in
# smaller books (ATR3_FLAT20: 4/5 blocks at 24 and 12 slots, 3/5 at 4) and
# the USA volatility rule did the same (USA_TB10: 4/5 at 17 slots). Those
# looks came AFTER the main result, so they are hypotheses. From here they
# are judged ONLY on picks entered after the registration date.
FORWARD = {"registered": "2026-12-03",
           "candidates": {"india": "ATR3_FLAT20", "usa": "USA_TB10"},
           "min_dates": 10}

# ─────────────────────────── exits ───────────────────────────

def simulate_atr(ep: R.Episode, k: float, cost_bps: float, flat_n=None, max_hold=None) -> R.Result:
    """Stop k*ATR below entry, ratcheted to k*ATR below the highest close."""
    cost = cost_bps / 100.0
    stop, peak = ep.entry - k * ep.atr, ep.entry
    n = len(ep.c)
    for i in range(n):
        o, lo, c = ep.o[i], ep.l[i], ep.c[i]
        if o <= stop:
            return R.Result((o / ep.entry - 1) * 100 - cost, i + 1, "STOP_GAP")
        if lo <= stop:
            return R.Result((stop / ep.entry - 1) * 100 - cost, i + 1, "STOP")
        ret = (c / ep.entry - 1) * 100
        if flat_n and i + 1 == flat_n and abs(ret) < FLAT_BAND:
            return R.Result(ret - cost, i + 1, "FLAT")
        if max_hold and i + 1 == max_hold:
            return R.Result(ret - cost, i + 1, "MAX_HOLD")
        peak = max(peak, c)
        stop = max(stop, peak - k * ep.atr)
    return R.Result((ep.c[-1] / ep.entry - 1) * 100, n, "OPEN")


def exit_result(ep: R.Episode, pol: dict, cost_bps: float) -> R.Result:
    if pol["kind"] == "BASELINE":
        # AEGIS's own outcome, charged the same round-trip cost when closed
        return R.Result(ep.base_ret - (0.0 if ep.base_open else cost_bps / 100.0),
                        ep.base_days, "OPEN" if ep.base_open else "CLOSED")
    if pol["kind"] == "ATR":
        return simulate_atr(ep, pol["k"], cost_bps, pol.get("flat_n"), pol.get("max_hold"))
    return R.simulate(ep, pol, cost_bps)


# ─────────────────────────── candidates ───────────────────────────

def candidates(root: Path, market: str, asof: str) -> list:
    """Episodes plus entry score, sector and point-in-time 6m momentum."""
    from backend.research.opportunity_registry import load_all

    m = market.lower()
    eps = R.build_episodes(root, m, asof)
    score = {o.opportunity_id: o.initial_score for opps in load_all(root).values() for o in opps}
    try:
        sectors = json.loads((Path(root) / "reports" / "sector_cache.json")
                             .read_text(encoding="utf-8")).get(m) or {}
    except Exception:
        sectors = {}
    out, cache = [], {}
    for e in eps:
        if e.ticker not in cache:
            cache[e.ticker] = R.load_bars(root, m, e.ticker)
        df = cache[e.ticker]
        before = df[df.index <= e.entry_date]["close"] if df is not None else []
        mom = (float(before.iloc[-1] / before.iloc[-1 - MOM_LOOKBACK] - 1) * 100
               if len(before) > MOM_LOOKBACK else None)
        s = score.get(e.oid)
        out.append({"ep": e, "score": float(s) if isinstance(s, (int, float)) else 0.0,
                    "sector": sectors.get(e.ticker) or "UNKNOWN", "mom6m": mom})
    return out


def typical_open(cands: list) -> int:
    """Median number of R2 positions AEGIS itself held open across entry dates."""
    spans = [(c["ep"].entry_date, c["ep"].dates[c["ep"].base_days - 1]) for c in cands]
    days = sorted({c["ep"].entry_date for c in cands})
    counts = [sum(1 for a, b in spans if a <= d <= b) for d in days]
    return max(2, int(statistics.median(counts))) if counts else 10


# ─────────────────────────── the book ───────────────────────────

def book(cands: list, results: dict, k: int, mom_filter=False, sector_cap=None) -> dict:
    """Replay a K-slot book. results: {oid: Result}."""
    by_day = defaultdict(list)
    for c in cands:
        by_day[c["ep"].entry_date].append(c)
    held, trades = [], []                    # held: (exit_date, sector)
    for d in sorted(by_day):
        held = [h for h in held if h[0] > d]
        for c in sorted(by_day[d], key=lambda c: (-c["score"], c["ep"].oid)):
            if len(held) >= k:
                break
            if mom_filter and c["mom6m"] is not None and c["mom6m"] < 0:
                continue
            if sector_cap and sum(1 for h in held if h[1] == c["sector"]) >= max(1, math.floor(sector_cap * k)):
                continue
            r, e = results[c["ep"].oid], c["ep"]
            exit_date = e.dates[min(r.days, len(e.dates)) - 1]
            held.append((exit_date, c["sector"]))
            trades.append({"oid": e.oid, "entry": e.entry_date, "exit": exit_date,
                           "ret": r.ret, "days": r.days, "reason": r.reason})
    total = sum(t["ret"] for t in trades) / k          # % of capital
    curve, peak, dd = 0.0, 0.0, 0.0
    for t in sorted(trades, key=lambda t: t["exit"]):
        curve += t["ret"] / k
        peak = max(peak, curve)
        dd = min(dd, curve - peak)
    rets = [t["ret"] for t in trades]
    return {"total_pct": round(total, 3), "n_trades": len(trades),
            "avg_trade": round(statistics.mean(rets), 3) if rets else 0.0,
            "win_rate": round(100.0 * sum(x > 0 for x in rets) / len(rets), 1) if rets else 0.0,
            "avg_days": round(statistics.mean(t["days"] for t in trades), 1) if trades else 0.0,
            "max_dd_pct": round(dd, 3),
            "severe_rate": round(100.0 * sum(x <= R.SEVERE for x in rets) / len(rets), 1) if rets else 0.0,
            "reasons": dict(sorted(((r, sum(1 for t in trades if t["reason"] == r))
                                    for r in {t["reason"] for t in trades}), key=lambda x: -x[1]))}


# ─────────────────────────── study ───────────────────────────

def _blocks(cands: list) -> list:
    dates = sorted({c["ep"].entry_date for c in cands})
    size = math.ceil(len(dates) / N_BLOCKS)
    return [set(dates[i:i + size]) for i in range(0, len(dates), size)]


def run(root: Path, market: str, asof: str) -> dict:
    m = market.lower()
    cost = R.COST_BPS.get(m, 10.0)
    cands = candidates(root, m, asof)
    n_dates = len({c["ep"].entry_date for c in cands})
    if n_dates < N_BLOCKS * 2:
        return {"market": m, "asof": asof, "verdict": "INSUFFICIENT EVIDENCE",
                "candidates": len(cands), "entry_dates": n_dates}
    k = typical_open(cands)
    res = {p["id"]: {c["ep"].oid: exit_result(c["ep"], p, cost) for c in cands} for p in POLICIES}
    full = {p["id"]: book(cands, res[p["id"]], k) for p in POLICIES}
    tight = {p["id"]: book(cands, res[p["id"]], max(2, k // 2)) for p in POLICIES}
    blocks = _blocks(cands)
    per_block = {p["id"]: [book([c for c in cands if c["ep"].entry_date in b], res[p["id"]], k)
                           for b in blocks] for p in POLICIES}

    # nested choice: pick on the other blocks, score on the held-out one
    nested = []
    for i, b in enumerate(blocks):
        train = {pid: sum(x["total_pct"] for j, x in enumerate(v) if j != i)
                 for pid, v in per_block.items()}
        pick = max(train, key=lambda pid: (train[pid], pid == "BASELINE"))
        nested.append({"block": "%s..%s" % (min(b), max(b)), "chosen": pick,
                       "held_out": per_block[pick][i], "baseline": per_block["BASELINE"][i],
                       "improved": per_block[pick][i]["total_pct"] > per_block["BASELINE"][i]["total_pct"]})
    ho_total = sum(x["held_out"]["total_pct"] for x in nested)
    ho_base = sum(x["baseline"]["total_pct"] for x in nested)
    ho_dd = min(x["held_out"]["max_dd_pct"] for x in nested)
    base_dd = min(x["baseline"]["max_dd_pct"] for x in nested)
    n_imp = sum(x["improved"] for x in nested)
    supported = n_imp >= 3 and ho_total > ho_base and ho_dd >= base_dd - 2.0
    choices = defaultdict(int)
    for x in nested:
        choices[x["chosen"]] += 1
    best = max(choices, key=lambda pid: (choices[pid], full[pid]["total_pct"]))

    # overlays on top of the chosen rule (BASELINE when the rule is not supported)
    rule = best if supported else "BASELINE"
    overlays = {}
    for name, kw in (("momentum_filter", {"mom_filter": True}),
                     ("sector_cap_30", {"sector_cap": SECTOR_CAP}),
                     ("both", {"mom_filter": True, "sector_cap": SECTOR_CAP})):
        f = book(cands, res[rule], k, **kw)
        blk = [book([c for c in cands if c["ep"].entry_date in b], res[rule], k, **kw) for b in blocks]
        imp = sum(blk[i]["total_pct"] > per_block[rule][i]["total_pct"] for i in range(len(blocks)))
        overlays[name] = {"on_rule": rule, "full": f, "blocks_improved": imp, "n_blocks": len(blocks),
                          "verdict": "SUPPORTED" if imp >= 3 and f["total_pct"] > full[rule]["total_pct"]
                          else "NOT SUPPORTED"}
    # forward test: only entries after the registration date count
    rule_f = FORWARD["candidates"].get(m)
    fwd = [c for c in cands if c["ep"].entry_date > FORWARD["registered"]]
    n_fd = len({c["ep"].entry_date for c in fwd})
    forward = {"rule": rule_f, "registered": FORWARD["registered"], "entry_dates": n_fd,
               "min_dates": FORWARD["min_dates"]}
    if rule_f and fwd:
        a, b = book(fwd, res[rule_f], k), book(fwd, res["BASELINE"], k)
        forward.update({"rule_book": a, "baseline_book": b})
    forward["status"] = ("ACCUMULATING" if n_fd < FORWARD["min_dates"] else
                         "RULE AHEAD" if forward["rule_book"]["total_pct"] > forward["baseline_book"]["total_pct"]
                         else "BASELINE AHEAD")
    return {
        "market": m, "asof": asof, "study": "book_study v1 (pre-registered)",
        "forward_test": forward,
        "candidates": len(cands), "entry_dates": n_dates, "slots_k": k,
        "cost_bps": cost, "policies": [p["id"] for p in POLICIES],
        "full_period": full, "half_capital": tight,
        "blocks": [{"dates": "%s..%s" % (min(b), max(b)),
                    **{pid: v[i]["total_pct"] for pid, v in per_block.items()}}
                   for i, b in enumerate(blocks)],
        "nested": nested,
        "exit_verdict": {"verdict": "SUPPORTED" if supported else "NOT SUPPORTED",
                         "most_chosen": best, "chosen_counts": dict(choices),
                         "held_out_blocks_improved": n_imp, "n_blocks": len(blocks),
                         "held_out_total_pct": round(ho_total, 3),
                         "baseline_held_out_total_pct": round(ho_base, 3),
                         "held_out_worst_dd": ho_dd, "baseline_worst_dd": base_dd},
        "overlays": overlays,
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
