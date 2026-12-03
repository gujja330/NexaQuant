"""AEGIS AI shadow · daily paper-tracking of the AI pick model. Both markets.

CEO 2026-11-27: "make this a super AI intelligence product".

The AI pick model (pick_model.py) beat simple momentum in 5 of 5 held-out
USA blocks but missed statistical significance (p=0.17); in India it showed
no edge. Unproven models do not get to change picks. They get to EARN that
right in the open:

  1. RETRAIN every RETRAIN_DAYS on the full point-in-time history.
  2. SCORE every stock every run, and write the AI's ranking to a dated
     paper ledger - reports/research/ai_shadow/<market>/<asof>.json - that
     is never read by R2.
  3. SCOREBOARD: once a ledger day is LABEL_H trading days old, its picks
     are scored with the live exit rule (10-day volatility barrier) against
     the whole universe. That forward record is what will prove or kill it.

The AI score is shown on the workbook only where research found a
consistent lead (USA), and labelled unproven until the scoreboard says
otherwise. It never admits, rejects, sizes or exits anything.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from backend.research import exit_policy_replay as R
from backend.research.ai import pick_model as PM
from backend.research.exit_rule_robustness import load_universe

RETRAIN_DAYS = 5
LABEL_H = PM.LABEL_POLICY["h"]
FEATS = [c + "_r" for c in PM.FEATURES]          # ranks-only: the variant that led


def _dir(root: Path, market: str) -> Path:
    return Path(root) / "reports" / "research" / "ai_shadow" / market


def _age(d: str, asof: str) -> int:
    return (date.fromisoformat(asof[:10]) - date.fromisoformat(str(d)[:10])).days


def train(root: Path, market: str, asof: str) -> dict:
    import lightgbm as lgb

    ds = PM.build_dataset(root, market, asof)
    if ds.empty:
        return {"trained": False, "why": "no data"}
    mdl = lgb.LGBMClassifier(n_estimators=300, learning_rate=0.03, num_leaves=31,
                             min_child_samples=200, subsample=0.8, subsample_freq=1,
                             colsample_bytree=0.8, reg_lambda=1.0, verbose=-1)
    mdl.fit(ds[FEATS], ds["y"])
    d = _dir(root, market)
    d.mkdir(parents=True, exist_ok=True)
    mdl.booster_.save_model(str(d / "model.txt"))
    meta = {"market": market, "trained_asof": asof, "rows": int(len(ds)),
            "dates": int(ds["date"].nunique()), "features": FEATS,
            "label": PM.LABEL_POLICY,
            "trained_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    (d / "model_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return {"trained": True, **meta}


def declared_universe(root: Path, market: str, uni: dict) -> dict:
    """Only the stocks the market actually trades.

    CEO 2026-11-27: the raw folders also hold index files - India's AI top
    list included NSEI, the NIFTY index - and delisted names (USA scored
    514 against a 493-name universe). The declared universe is the one the
    run contract already uses; if it cannot be read, nothing is filtered
    rather than guessing.
    """
    from backend.pipeline.contract.readiness import _universe_list
    norm = lambda t: str(t).upper().removesuffix(".NS").removesuffix(".BO")
    names = _universe_list(Path(root), market)
    if not names:
        return uni
    keep = {norm(t) for t in names}
    return {t: df for t, df in uni.items() if norm(t) in keep}


def _today_features(uni: dict, asof: str) -> pd.DataFrame:
    mk = PM.market_series(uni)
    rows = []
    for t, df in uni.items():
        f = PM.ticker_features(df, mk["mkt_ret"])
        f = f[f.index <= asof[:10]]
        if f.empty or (asof[:10] > f.index[-1] and _age(f.index[-1], asof) > 5):
            continue                      # no recent bar: do not score a stale name
        row = f.iloc[-1].to_dict()
        row.update({"ticker": t, "bar_date": f.index[-1]})
        rows.append(row)
    x = pd.DataFrame(rows)
    for col in PM.FEATURES:
        x[col + "_r"] = x[col].rank(pct=True)
    return x


def score(root: Path, market: str, asof: str) -> dict:
    import lightgbm as lgb

    d = _dir(root, market)
    booster = lgb.Booster(model_file=str(d / "model.txt"))
    meta = json.loads((d / "model_meta.json").read_text(encoding="utf-8"))
    uni = declared_universe(root, market, load_universe(root, market))
    x = _today_features(uni, asof)
    x["ai"] = booster.predict(x[FEATS])
    x = x.sort_values("ai", ascending=False).reset_index(drop=True)
    k = max(1, int(round(len(x) * PM.TOP_FRAC)))
    out = {"market": market, "asof": asof[:10], "model_trained_asof": meta["trained_asof"],
           "n_scored": int(len(x)), "top_frac": PM.TOP_FRAC,
           "top_decile": x["ticker"].head(k).tolist(),
           "scores": {t: round(float(p), 4) for t, p in zip(x["ticker"], x["ai"])},
           "percentile": {t: round(1 - i / max(len(x) - 1, 1), 4) for i, t in enumerate(x["ticker"])}}
    (d / ("%s.json" % asof[:10])).write_text(json.dumps(out), encoding="utf-8")
    (d / "latest.json").write_text(json.dumps(out), encoding="utf-8")
    return out


def scoreboard(root: Path, market: str, asof: str) -> dict:
    """Forward record: every ledger day old enough to be resolved."""
    d = _dir(root, market)
    cost = R.COST_BPS.get(market, 10.0)
    cache, days = {}, []
    for f in sorted(d.glob("20*.json")):
        led = json.loads(f.read_text(encoding="utf-8"))
        ld = led["asof"]
        res = {}
        for t in led["scores"]:
            if t not in cache:
                cache[t] = R.load_bars(root, market, t)
            df = cache[t]
            if df is None:
                continue
            on, fwd = df[df.index <= ld], df[(df.index > ld) & (df.index <= asof[:10])]
            if on.empty or len(fwd) < LABEL_H:
                continue                  # not resolved yet
            sigma, atr = R.pit_sigma_atr(df, ld)
            if sigma is None:
                continue
            ep = R.Episode(oid="", ticker=t, entry_date=ld, entry=float(on["close"].iloc[-1]),
                           sigma=sigma, atr=atr, o=fwd["open"].tolist()[:LABEL_H],
                           h=fwd["high"].tolist()[:LABEL_H], l=fwd["low"].tolist()[:LABEL_H],
                           c=fwd["close"].tolist()[:LABEL_H], dates=list(fwd.index[:LABEL_H]),
                           base_ret=0.0, base_days=0, base_open=False)
            res[t] = R.simulate(ep, PM.LABEL_POLICY, cost).ret
        if len(res) < 30:
            continue
        top = [res[t] for t in led["top_decile"] if t in res]
        days.append({"asof": ld, "ai_top": float(np.mean(top)) if top else None,
                     "universe": float(np.mean(list(res.values()))), "n": len(res)})
    good = [x for x in days if x["ai_top"] is not None]
    board = {"market": market, "asof": asof[:10], "resolved_days": len(good),
             "ai_top_mean": round(float(np.mean([x["ai_top"] for x in good])), 3) if good else None,
             "universe_mean": round(float(np.mean([x["universe"] for x in good])), 3) if good else None,
             "days_ai_beats_universe_pct": round(100.0 * float(np.mean(
                 [x["ai_top"] > x["universe"] for x in good])), 1) if good else None,
             "days": days}
    (d / "scoreboard.json").write_text(json.dumps(board, indent=2), encoding="utf-8")
    return board


def run(root: Path, market: str, asof: str) -> dict:
    d = _dir(root, market)
    meta_p = d / "model_meta.json"
    trained = None
    try:
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        stale = _age(meta["trained_asof"], asof) >= RETRAIN_DAYS
    except Exception:
        stale = True
    if stale:
        trained = train(root, market, asof)
    s = score(root, market, asof)
    b = scoreboard(root, market, asof)
    return {"trained": trained, "scored": s["n_scored"], "top_decile": s["top_decile"][:10],
            "scoreboard": {k: b[k] for k in ("resolved_days", "ai_top_mean", "universe_mean",
                                             "days_ai_beats_universe_pct")}}
