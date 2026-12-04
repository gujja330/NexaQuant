"""India wide-universe shadow (Nifty 500), phase 2: score with the SAME models.

The extra Nifty 500 names that passed phase 1's gates (wide_universe.py) are
scored together with the current universe by the unchanged R2 stack: the
same feature store, the same 11 models, the same adaptive ensemble weights.
Everything is built in a temporary shadow root; production features, model
outputs and registries are never written.

Fidelity check first: the current universe alone is re-scored in the shadow
root and must reproduce today's production top 10 (reports/ensemble.json)
exactly. If it does not, the run is recorded as NOT FAITHFUL and no ranking
is reported - a shadow that does not match production measures nothing.

    python -m backend.research.wide_universe_score
Output: reports/research/wide_universe_score_india.json and a daily line in
reports/research/wide_universe_score_india_daily.jsonl (always exits 0).
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

TOP = (10, 20, 50)
# Pre-registered 2026-12-04 (decision rule for "add the extras or not"):
# each logged day compares the top-20 list WITH the extras against the
# top-20 of the current universe alone, by equal-weight return over the
# next HORIZON trading days. ADD is supported only when, with >= MIN_DATES
# matured dates split into N_BLOCKS consecutive blocks, the list with
# extras is ahead in >= 3 of 4 blocks AND ahead on average; otherwise KEEP.
HORIZON, MIN_DATES, N_BLOCKS = 10, 20, 4


def _shadow_root(extra: list) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="aegis_wide_"))
    (tmp / "data" / "raw").mkdir(parents=True)
    shutil.copytree(ROOT / "data" / "raw" / "india", tmp / "data" / "raw" / "india")
    shutil.copytree(ROOT / "configs", tmp / "configs")
    # official sector lists (2026-12-04): the feature store's sector comes
    # from them, so the shadow must see the same ones as production.
    if (ROOT / "data" / "reference").is_dir():
        shutil.copytree(ROOT / "data" / "reference", tmp / "data" / "reference")
    for sym in extra:
        src = ROOT / "data" / "raw" / "india_wide" / f"{sym}_D1.parquet"
        if src.is_file():
            df = pd.read_parquet(src)
            if "volume" in df.columns and "tick_volume" not in df.columns:
                df = df.rename(columns={"volume": "tick_volume"})   # India raw-bar schema
            df.to_parquet(tmp / "data" / "raw" / "india" / f"{sym}_D1.parquet")
    return tmp


def score(shadow: Path, asof: date) -> pd.DataFrame:
    from backend.canonical.model import INDIA_PROFILE
    from backend.certification.adaptive_weights import load_ensemble_weights_config
    from backend.feature_store.feature_history import read_snapshot
    from backend.feature_store.feature_snapshot import build_and_persist
    from backend.model_factory import EnsembleWeights, ModelFactory, ensemble_predict
    build_and_persist(shadow, INDIA_PROFILE, asof=asof, out_root=shadow / "out")
    df = read_snapshot(shadow / "out", "india", asof)
    sel_p = ROOT / "reports" / "selected_features.json"
    selected = json.loads(sel_p.read_text(encoding="utf-8")).get("selected", []) if sel_p.is_file() else []
    identity = {"market", "ticker", "asof", "sector", "currency"}
    keep = (identity | set(selected) | {"return_20d_pct"}) & set(df.columns) if selected else set(df.columns)
    sub = df[[c for c in df.columns if c in keep]]
    factory = ModelFactory(ROOT, "india")
    factory.train_all(sub, target=None, cutoff=asof)
    preds = factory.predict_all(sub, cutoff=asof)
    adaptive = load_ensemble_weights_config(ROOT / "configs" / "ensemble_weights_adaptive.yaml")
    weights = EnsembleWeights(weights=adaptive, strategy="adaptive_ic_weighted") if adaptive else None
    ens = ensemble_predict(preds, weights=weights, market="india", asof=asof)
    return ens.predictions[["ticker", "ensemble_score", "ensemble_confidence", "n_models_scoring"]].copy()


def _bare(t) -> str:
    return str(t).replace(".NS", "")


def faithful(asof: date) -> tuple[bool, str, list]:
    """(matches production top 10, why, current-universe-only top 20)."""
    prod_p = ROOT / "reports" / "ensemble.json"
    if not prod_p.is_file():
        return False, "no production ensemble.json", []
    prod = json.loads(prod_p.read_text(encoding="utf-8"))
    if prod.get("asof") != asof.isoformat():
        return False, f"production ensemble is for {prod.get('asof')}, not {asof}", []
    shadow = _shadow_root([])
    try:
        core = score(shadow, asof)
    finally:
        shutil.rmtree(shadow, ignore_errors=True)
    mine = core.head(10)
    want = [(_bare(r["ticker"]), round(r["ensemble_score"], 6)) for r in prod.get("top_10", [])]
    got = [(_bare(t), round(s, 6)) for t, s in zip(mine["ticker"], mine["ensemble_score"])]
    ok = want == got
    return ok, ("matches production top 10" if ok else f"differs: {got[:3]} vs {want[:3]}"),         [_bare(t) for t in core.head(20)["ticker"]]


def _closes(sym: str):
    for folder in ("india", "india_wide"):
        p = ROOT / "data" / "raw" / folder / f"{sym}_D1.parquet"
        if p.is_file():
            c = pd.read_parquet(p)["close"]
            c.index = pd.to_datetime(c.index)
            return c.sort_index()
    return None


def _fwd(sym: str, day: str):
    c = _closes(sym)
    if c is None:
        return None
    at = c[c.index <= pd.Timestamp(day)]
    after = c[c.index > pd.Timestamp(day)]
    if at.empty or len(after) < HORIZON:
        return None
    return float(after.iloc[HORIZON - 1] / at.iloc[-1] - 1) * 100


def decision(lines: list) -> dict:
    """Apply the pre-registered rule to the daily log."""
    rows = []
    for ln in lines:
        if not ln.get("faithful") or not ln.get("top_20") or not ln.get("core_top_20"):
            continue
        a = [_fwd(t, ln["session"]) for t in ln["top_20"]] if ln.get("session") else []
        b = [_fwd(t, ln["session"]) for t in ln["core_top_20"]] if ln.get("session") else []
        if not a or not b or any(x is None for x in a + b):
            continue                                   # not matured yet
        rows.append({"asof": ln["asof"], "with_extras": sum(a) / len(a), "core_only": sum(b) / len(b)})
    out = {"rule": f"top-20 with extras vs current-universe top-20, {HORIZON}-day return; "
                   f"ADD if ahead in >= 3 of {N_BLOCKS} blocks and on average, >= {MIN_DATES} dates",
           "matured_dates": len(rows)}
    if len(rows) < MIN_DATES:
        return {**out, "verdict": f"KEEP (evidence accumulating: {len(rows)}/{MIN_DATES} matured dates)"}
    size = -(-len(rows) // N_BLOCKS)
    blocks = [rows[i:i + size] for i in range(0, len(rows), size)]
    ahead = sum(sum(r["with_extras"] - r["core_only"] for r in b) > 0 for b in blocks)
    mean_diff = sum(r["with_extras"] - r["core_only"] for r in rows) / len(rows)
    add = ahead >= 3 and mean_diff > 0
    return {**out, "blocks_ahead": ahead, "n_blocks": len(blocks),
            "mean_diff_pp": round(mean_diff, 3),
            "verdict": "ADD SUPPORTED - operator decision" if add else "KEEP (extras not ahead)"}


def run() -> dict:
    asof = date.today()
    gated_p = ROOT / "reports" / "research" / "wide_universe_india.json"
    gated = json.loads(gated_p.read_text(encoding="utf-8")) if gated_p.is_file() else {"names": []}
    eligible = [r["symbol"] for r in gated.get("names", []) if r.get("verdict") == "ELIGIBLE"]
    ok, why, core_top = faithful(asof)
    session = gated.get("session")
    out = {"schema": "aegis.research.wide_universe_score.v1", "market": "india", "mode": "SHADOW",
           "asof": asof.isoformat(), "run_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "faithful": ok, "fidelity": why, "n_eligible_extra": len(eligible),
           "session": session, "core_top_20": core_top}
    if ok and eligible:
        shadow = _shadow_root(eligible)
        try:
            ranked = score(shadow, asof).reset_index(drop=True)
        finally:
            shutil.rmtree(shadow, ignore_errors=True)
        ranked["ticker"] = ranked["ticker"].map(_bare)
        ranked["rank"] = ranked.index + 1
        ranked["extra"] = ranked["ticker"].isin(set(eligible))
        out["n_ranked"] = int(len(ranked))
        out["extra_in_top"] = {str(k): int(ranked.head(k)["extra"].sum()) for k in TOP}
        out["top_20"] = ranked.head(20).to_dict("records")
        out["extra_ranked"] = ranked[ranked["extra"]].to_dict("records")
    p = ROOT / "reports" / "research" / "wide_universe_score_india.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    daily = ROOT / "reports" / "research" / "wide_universe_score_india_daily.jsonl"
    lines = [json.loads(x) for x in daily.read_text(encoding="utf-8").splitlines() if x.strip()]         if daily.is_file() else []
    if not any(ln.get("asof") == out["asof"] for ln in lines):      # one line per day
        line = {"asof": out["asof"], "session": session, "faithful": ok,
                "extra_in_top": out.get("extra_in_top"),
                "top_20": [r["ticker"] for r in out.get("top_20", [])],
                "top_20_extra": [r["ticker"] for r in out.get("top_20", []) if r["extra"]],
                "core_top_20": core_top}
        with daily.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line))
            fh.write(chr(10))
        lines.append(line)
    out["decision"] = decision(lines)
    p.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(f"  [wide-score:india] fidelity: {why} · eligible extra {len(eligible)} · "
          f"extra in top 10/20/50: {out.get('extra_in_top')} · decision: {out['decision']['verdict']}")
    return out


def main() -> int:
    try:
        run()
    except Exception as error:
        print(f"  [wide-score:india] skipped: {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
