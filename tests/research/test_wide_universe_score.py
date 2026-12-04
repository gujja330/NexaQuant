"""Nifty 500 shadow phase 2: report a ranking only when the shadow reproduces
production's own top 10 exactly."""
import json
from datetime import date

import pandas as pd

from backend.research import wide_universe_score as ws


def _setup(tmp_path, monkeypatch, prod_top, shadow_scores, eligible):
    monkeypatch.setattr(ws, "ROOT", tmp_path)
    (tmp_path / "reports" / "research").mkdir(parents=True)
    (tmp_path / "reports" / "ensemble.json").write_text(json.dumps(
        {"asof": date.today().isoformat(),
         "top_10": [{"ticker": f"{t}.NS", "ensemble_score": s} for t, s in prod_top]}))
    (tmp_path / "reports" / "research" / "wide_universe_india.json").write_text(json.dumps(
        {"names": [{"symbol": s, "verdict": "ELIGIBLE"} for s in eligible]}))
    monkeypatch.setattr(ws, "_shadow_root", lambda extra: tmp_path / "shadow")

    def fake_score(shadow, asof):
        rows = [(t, s) for t, s in shadow_scores if fake_score.with_extra or t not in eligible]
        fake_score.with_extra = True
        return pd.DataFrame({"ticker": [f"{t}.NS" for t, _ in rows], "ensemble_score": [s for _, s in rows],
                             "ensemble_confidence": 0.6, "n_models_scoring": 11})
    fake_score.with_extra = False
    monkeypatch.setattr(ws, "score", fake_score)


def test_ranks_extra_names_when_shadow_matches_production(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [("AAA", 0.3), ("BBB", 0.2)],
           [("NEW1", 0.35), ("AAA", 0.3), ("BBB", 0.2)], ["NEW1"])
    out = ws.run()
    assert out["faithful"] and out["extra_in_top"]["10"] == 1
    assert out["top_20"][0]["ticker"] == "NEW1" and out["top_20"][0]["extra"]


def test_no_ranking_when_shadow_does_not_reproduce_production(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [("AAA", 0.3), ("BBB", 0.2)],
           [("AAA", 0.3), ("CCC", 0.25)], ["NEW1"])
    out = ws.run()
    assert not out["faithful"] and "top_20" not in out


def _px(root, folder, sym, closes):
    d = root / "data" / "raw" / folder
    d.mkdir(parents=True, exist_ok=True)
    idx = pd.bdate_range("2026-01-01", periods=len(closes))
    pd.DataFrame({"close": closes}, index=idx).to_parquet(d / f"{sym}_D1.parquet")
    return idx


def test_decision_rule_keeps_until_enough_matured_dates_then_needs_blocks(tmp_path, monkeypatch):
    """Pre-registered 2026-12-04: ADD only with >= MIN_DATES matured dates and
    the extras list ahead in >= 3 of 4 blocks and on average."""
    monkeypatch.setattr(ws, "ROOT", tmp_path)
    n = 60
    idx = _px(tmp_path, "india", "CORE", [100.0 + 0.1 * i for i in range(n)])
    _px(tmp_path, "india_wide", "XTRA", [100.0 * 1.01 ** i for i in range(n)])
    line = lambda d: {"asof": str(d.date()), "session": str(d.date()), "faithful": True,
                      "top_20": ["XTRA"], "core_top_20": ["CORE"]}
    few = ws.decision([line(d) for d in idx[:5]])
    assert few["verdict"].startswith("KEEP") and few["matured_dates"] == 5
    many = ws.decision([line(d) for d in idx[:30]])
    assert many["matured_dates"] == 30 and many["verdict"].startswith("ADD")
    unfaithful = [dict(line(d), faithful=False) for d in idx[:30]]
    assert ws.decision(unfaithful)["matured_dates"] == 0
