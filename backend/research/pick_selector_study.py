"""Which ONE or TWO of a day's NEW picks to take · historical study, both markets.

Operator question (2026-12-04): "if I only buy one or two of the day's new
stocks, on what basis do I choose?" - confidence alone has not worked.

Pre-registered 2026-12-04, before any result was seen:
- Population: every R2 BUY-family admission in the opportunity registry.
- Days: only entry days with >= MIN_NEW new picks (a real choice exists).
- Selectors (fixed list, nothing added after looking):
    confidence     highest entry confidence (recorded at admission)
    model_rank     best ensemble rank at admission
    calm           lowest 20-day volatility at entry
    trend          highest 60-day return at entry
    near_high      closest to the 52-week high at entry
    pullback       weakest 5-day return at entry (buy the dip)
    strong_sector  highest 20-day equal-weight return of its official sector
  Every input is computed from bars dated <= the entry date (point-in-time).
- Outcome: return from the entry-day close over the next HORIZON trading
  days (primary 20, check 10), independent of the exit rules.
- Benchmark: the equal-weight average of ALL new picks that day.
- SUPPORTED when the selector's top-2 beats the benchmark in >= 4 of
  N_BLOCKS consecutive date blocks AND on average, AND the 10-day check
  agrees in sign. Seven selectors are tested, so one weak pass can be luck;
  the 4-of-5 consistency bar is there for that.

Research only: never changes picks, the workbook or Telegram.
    python -m backend.research.pick_selector_study --market india|usa
Output: reports/research/pick_selector_study_<market>.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

PRICE_DIRS = {"india": Path("data/raw/india"), "usa": Path("usa/data/raw/us")}
BUY = {"BUY", "STRONG BUY", "STRONG_BUY", "ACCUMULATE", "ADD"}
MIN_NEW, HORIZON, CHECK, N_BLOCKS, NEED_BLOCKS = 3, 20, 10, 5, 4
# selector -> (feature, higher_is_better)
SELECTORS = {
    "confidence": ("confidence", True),
    "model_rank": ("rank", False),
    "calm": ("vol20", False),
    "trend": ("ret60", True),
    "near_high": ("from_high", True),      # 0 = at the high, negative below
    "pullback": ("ret5", False),
    "strong_sector": ("sector20", True),
    # Added 2026-12-04 AFTER the first results (so it is forward-tracked,
    # not a pre-registered winner): rank by vol20 (low=1) + rank by
    # confidence (high=1), lowest total first. This is the rule the
    # workbook note tells the operator to use.
    "swing_plus_conf": ("swing_conf_score", False),
}
TEXT = {
    "confidence": "highest confidence",
    "model_rank": "best model rank",
    "calm": "calmest price (lowest 20-day volatility)",
    "trend": "strongest 60-day trend",
    "near_high": "closest to its 52-week high",
    "pullback": "biggest 5-day dip",
    "strong_sector": "strongest sector over 20 days",
    "swing_plus_conf": "smallest (swing rank + confidence rank)",
}


def _closes(root: Path, market: str) -> dict:
    out = {}
    for p in (root / PRICE_DIRS[market]).glob("*_D1.parquet"):
        try:
            c = pd.read_parquet(p, columns=["close"])["close"]
        except Exception:
            continue
        c.index = pd.to_datetime(c.index).normalize()
        out[p.name[:-len("_D1.parquet")].upper()] = c.sort_index().dropna()
    return out


def _admissions(root: Path, market: str) -> pd.DataFrame:
    from backend.research import opportunity_registry as oreg
    rows = []
    for (m, runner, tk), opps in oreg.load_all(root).items():
        if m != market or runner != "R2":
            continue
        for o in opps:
            if str(o.initial_signal or "").upper().strip() not in BUY:
                continue
            rows.append({"date": str(o.created_date)[:10], "ticker": tk.upper(),
                         "confidence": o.initial_score, "rank": o.initial_rank})
    return pd.DataFrame(rows).drop_duplicates(["date", "ticker"])


def _sector_returns(closes: dict, sectors: dict, day: pd.Timestamp) -> dict:
    """{sector: equal-weight 20-day return of its members, bars <= day}."""
    per = {}
    for t, s in sectors.items():
        c = closes.get(t)
        if c is None or not s:
            continue
        c = c[c.index <= day]
        if len(c) > 20:
            per.setdefault(s, []).append(c.iloc[-1] / c.iloc[-21] - 1)
    return {s: float(np.mean(v)) * 100 for s, v in per.items() if len(v) >= 3}


def features(closes: dict, sectors: dict, adm: pd.DataFrame) -> pd.DataFrame:
    out, cache = [], {}
    for r in adm.itertuples():
        day = pd.Timestamp(r.date)
        c = closes.get(r.ticker)
        if c is None:
            continue
        past, after = c[c.index <= day], c[c.index > day]
        if len(past) < 61:
            continue
        px = past.iloc[-1]
        rets = past.pct_change().dropna()
        if r.date not in cache:
            cache[r.date] = _sector_returns(closes, sectors, day)
        row = {"date": r.date, "ticker": r.ticker,
               "confidence": r.confidence, "rank": r.rank,
               "vol20": float(rets.iloc[-20:].std() * 100),
               "ret60": float(px / past.iloc[-61] - 1) * 100,
               "ret5": float(px / past.iloc[-6] - 1) * 100,
               "from_high": float(px / past.iloc[-252:].max() - 1) * 100,
               "sector20": cache[r.date].get(sectors.get(r.ticker))}
        for h in (HORIZON, CHECK):
            row[f"fwd{h}"] = (float(after.iloc[h - 1] / px - 1) * 100
                              if len(after) >= h else None)
        out.append(row)
    return pd.DataFrame(out)


def evaluate(df: pd.DataFrame, k: int = 2) -> dict:
    df = df.dropna(subset=[f"fwd{HORIZON}", f"fwd{CHECK}"])
    days = sorted(d for d, g in df.groupby("date") if len(g) >= MIN_NEW)
    res = {"n_days": len(days),
           "n_picks": int(df[df["date"].isin(days)].shape[0])}
    if len(days) < N_BLOCKS * 2:
        return {**res, "verdict": f"INSUFFICIENT EVIDENCE ({len(days)} matured days)"}
    res["all_new_avg_20d"] = round(float(np.mean(
        [df[df.date == d][f"fwd{HORIZON}"].mean() for d in days])), 2)
    sel = {}
    for name, (col, high) in SELECTORS.items():
        diffs, diffs10, top_avg = [], [], []
        for d in days:
            g = df[df.date == d]
            if col == "swing_conf_score":           # ranks within the day
                g = g.dropna(subset=["vol20", "confidence"]).copy()
                g[col] = (g["vol20"].rank()
                          + g["confidence"].rank(ascending=False)
                          + g["vol20"].rank() * 1e-3)   # tie -> smaller swing
            g = g.dropna(subset=[col])
            if len(g) < MIN_NEW:
                continue
            top = g.sort_values(col, ascending=not high).head(k)
            diffs.append((d, top[f"fwd{HORIZON}"].mean() - g[f"fwd{HORIZON}"].mean()))
            diffs10.append(top[f"fwd{CHECK}"].mean() - g[f"fwd{CHECK}"].mean())
            top_avg.append(top[f"fwd{HORIZON}"].mean())
        if len(diffs) < N_BLOCKS * 2:
            sel[name] = {"verdict": "INSUFFICIENT EVIDENCE", "n_days": len(diffs)}
            continue
        vals = [x for _, x in diffs]
        blocks = np.array_split(np.array(vals), N_BLOCKS)
        ahead = int(sum(b.mean() > 0 for b in blocks))
        mean, mean10 = float(np.mean(vals)), float(np.mean(diffs10))
        ok = ahead >= NEED_BLOCKS and mean > 0 and mean10 > 0
        sel[name] = {
            "rule": TEXT[name], "n_days": len(vals),
            "top2_avg_20d": round(float(np.mean(top_avg)), 2),
            "edge_vs_all_20d_pp": round(mean, 2),
            "edge_vs_all_10d_pp": round(mean10, 2),
            "blocks_ahead": f"{ahead}/{N_BLOCKS}",
            "beat_all_on_pct_days": round(100 * float(np.mean([v > 0 for v in vals])), 1),
            "verdict": "SUPPORTED" if ok else "NOT SUPPORTED"}
    res["selectors"] = sel
    return res


# Pre-registered 2026-12-04 (CEO: "give us a range to pick / to exit").
SWING_CAP = 2.0                     # entry range: Entry Swing % <= 2.0
EXIT_RATIO = 1.5                    # exit check: Daily Swing >= 1.5x entry


def ranges(closes: dict, adm: pd.DataFrame) -> dict:
    """Entry cap and swing-based exit, both re-judged daily.

    ENTRY: NEW picks with Entry Swing % above SWING_CAP vs at or below it,
    20-day return, 5 consecutive blocks. Cap HOLDS when the in-range picks
    are ahead in >= 4/5 blocks and on average.
    EXIT: every 5 sessions of a holding (days 5..60), Daily Swing % vs
    Entry Swing %; next-10-day return of ratio >= EXIT_RATIO vs below it.
    An exit signal is SUPPORTED only if the high-ratio group is WORSE in
    >= 4/5 blocks and on average. Advisory either way: exits stay on
    Stop/Target.
    """
    ent, hold = [], []
    for r in adm.itertuples():
        c = closes.get(r.ticker)
        if c is None:
            continue
        rets = c.pct_change()
        pos = int(c.index.searchsorted(pd.Timestamp(r.date), side="right")) - 1
        if pos < 21:
            continue
        es = float(rets.iloc[pos - 19:pos + 1].std() * 100)
        if pos + HORIZON < len(c):
            ent.append((r.date, es, float(c.iloc[pos + HORIZON] / c.iloc[pos] - 1) * 100))
        for k in range(5, 61, 5):
            j = pos + k
            if j + CHECK >= len(c):
                break
            ds = float(rets.iloc[j - 19:j + 1].std() * 100)
            hold.append((r.date, ds / es if es else None,
                         float(c.iloc[j + CHECK] / c.iloc[j] - 1) * 100))

    def _blocks(df, flag, col, better_if_flag):
        df = df.sort_values("d")
        parts = np.array_split(df, N_BLOCKS)
        diffs = [p[p[flag]][col].mean() - p[~p[flag]][col].mean() for p in parts
                 if p[flag].any() and (~p[flag]).any()]
        ok = sum((d > 0) == better_if_flag for d in diffs)
        return diffs, ok

    out = {"entry_cap_pct": SWING_CAP, "exit_ratio": EXIT_RATIO}
    E = pd.DataFrame(ent, columns=["d", "es", "f"])
    if len(E) >= 50:
        E["in"] = E["es"] <= SWING_CAP
        diffs, ok = _blocks(E, "in", "f", True)
        mean = float(E[E["in"]]["f"].mean() - E[~E["in"]]["f"].mean())
        out["entry"] = {"n": len(E), "in_range_avg_20d": round(float(E[E["in"]]["f"].mean()), 2),
                        "above_avg_20d": round(float(E[~E["in"]]["f"].mean()), 2),
                        "blocks_in_range_ahead": f"{ok}/{len(diffs)}",
                        "verdict": "CAP HOLDS" if ok >= NEED_BLOCKS and mean > 0 else "CAP NOT SUPPORTED"}
    H = pd.DataFrame(hold, columns=["d", "ratio", "f"]).dropna()
    if len(H) >= 100:
        H["hi"] = H["ratio"] >= EXIT_RATIO
        diffs, ok = _blocks(H, "hi", "f", False)
        mean = float(H[H["hi"]]["f"].mean() - H[~H["hi"]]["f"].mean())
        out["exit"] = {"n": len(H), "swing_up_next10": round(float(H[H["hi"]]["f"].mean()), 2),
                       "others_next10": round(float(H[~H["hi"]]["f"].mean()), 2),
                       "blocks_swing_up_worse": f"{ok}/{len(diffs)}",
                       "verdict": ("EXIT SIGNAL SUPPORTED - operator decision"
                                   if ok >= NEED_BLOCKS and mean < 0
                                   else "NOT AN EXIT SIGNAL - use Stop/Target")}
    return out


def run(root: Path, market: str) -> dict:
    from backend.shared.official_sectors import model_sector_map
    closes = _closes(root, market)
    adm = _admissions(root, market)
    sectors = {str(t).upper(): s for t, s in
               model_sector_map(root, market, sorted(closes)).items()}
    df = features(closes, sectors, adm)
    out = {"schema": "aegis.research.pick_selector_study.v1", "market": market,
           "mode": "RESEARCH ONLY - never changes picks",
           "run_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "question": "which 1-2 of a day's NEW picks to take",
           "pre_registered": {"min_new_per_day": MIN_NEW, "horizon": HORIZON,
                              "check": CHECK, "blocks": N_BLOCKS,
                              "need_blocks": NEED_BLOCKS},
           "first_entry": adm["date"].min() if len(adm) else None,
           "last_entry": adm["date"].max() if len(adm) else None,
           "top2": evaluate(df, 2), "top1": evaluate(df, 1),
           "ranges": ranges(closes, adm)}
    p = root / "reports" / "research" / f"pick_selector_study_{market}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["india", "usa"], required=True)
    a = ap.parse_args()
    try:
        out = run(ROOT, a.market)
        t = out["top2"]
        ok = [k for k, v in (t.get("selectors") or {}).items() if v.get("verdict") == "SUPPORTED"]
        rg = out.get("ranges") or {}
        print(f"  [pick-selector:{a.market}] {t.get('n_days')} days · supported: {ok or 'none'}"
              f" · entry cap {SWING_CAP}%: {(rg.get('entry') or {}).get('verdict')}"
              f" · swing exit: {(rg.get('exit') or {}).get('verdict')}")
    except Exception as error:
        print(f"  [pick-selector:{a.market}] skipped: {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
