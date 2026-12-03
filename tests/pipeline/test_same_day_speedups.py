"""CEO 2026-12-03: five reruns in one day each re-downloaded and re-scanned
everything. Same-day reruns reuse what is provably unchanged."""
import json

import pandas as pd

from backend.shared import session_reuse as sr


def _bars(days):
    idx = pd.DatetimeIndex(pd.to_datetime(days), name="date")
    return pd.DataFrame({"close": [100.0 + i for i in range(len(days))]}, index=idx)


def _attempt(storage, name, scope, asof, files):
    w = storage / name / "work" / sr.PRICE_DIRS[scope]
    w.mkdir(parents=True)
    (storage / name / "attempt.json").write_text(json.dumps({"scope": scope, "asof": asof}))
    for fname, df in files.items():
        df.to_parquet(w / fname)


def test_prices_carried_only_when_they_extend_saved_history(tmp_path, monkeypatch):
    monkeypatch.setattr(sr, "_session", lambda scope: pd.Timestamp("2026-12-02").date())
    old = ["2026-11-25", "2026-11-26"]
    new = old + ["2026-11-27", "2026-12-01", "2026-12-02"]
    _attempt(tmp_path, "a-usa-1", "usa", "2026-12-03", {
        "GOOD_D1.parquet": _bars(new),
        "EDITED_D1.parquet": _bars(new).assign(close=lambda d: d.close + 1),   # history changed
        "AHEAD_D1.parquet": _bars(new + ["2026-12-03"]),                       # past the session
    })
    ws = tmp_path / "me" / "work" / sr.PRICE_DIRS["usa"]
    ws.mkdir(parents=True)
    for n in ("GOOD", "EDITED", "AHEAD"):
        _bars(old).to_parquet(ws / f"{n}_D1.parquet")
    assert sr.seed_prices(tmp_path, tmp_path / "me" / "work", "usa", "2026-12-03", "me") == 1
    assert len(pd.read_parquet(ws / "GOOD_D1.parquet")) == 5
    assert len(pd.read_parquet(ws / "EDITED_D1.parquet")) == 2
    assert len(pd.read_parquet(ws / "AHEAD_D1.parquet")) == 2


def test_other_day_attempts_are_never_used(tmp_path, monkeypatch):
    monkeypatch.setattr(sr, "_session", lambda scope: pd.Timestamp("2026-12-02").date())
    _attempt(tmp_path, "a-usa-1", "usa", "2026-12-02",
             {"X_D1.parquet": _bars(["2026-11-26", "2026-12-01", "2026-12-02"])})
    ws = tmp_path / "me" / "work" / sr.PRICE_DIRS["usa"]
    ws.mkdir(parents=True)
    _bars(["2026-11-26"]).to_parquet(ws / "X_D1.parquet")
    assert sr.seed_prices(tmp_path, tmp_path / "me" / "work", "usa", "2026-12-03", "me") == 0


def test_usa_refresh_skips_provider_when_session_already_saved(monkeypatch):
    import usa.scripts.refresh_market_data as rmd
    saved = _bars(["2026-12-01", "2026-12-02"])
    monkeypatch.setattr(rmd, "_completed_bar_date", lambda now: pd.Timestamp("2026-12-02").date())
    monkeypatch.setattr(rmd, "yahoo_symbol", lambda *a: "X")

    class Boom:
        def __init__(self, *a, **k):
            raise AssertionError("provider must not be called")
    monkeypatch.setattr(rmd.yf, "Ticker", Boom)
    assert rmd._fetch_one("X", saved) is saved


def test_consumer_audit_reads_sources_once(tmp_path):
    from backend.decision_intelligence import consumer_audit as ca
    (tmp_path / "a.py").write_text("open('reports/x.json')")
    (tmp_path / "b.py").write_text("pass")
    assert ca._find_py_references(tmp_path, "x.json") == ["a.py"]
    (tmp_path / "c.py").write_text("x.json")          # cache: same run, same snapshot
    assert ca._find_py_references(tmp_path, "x.json") == ["a.py"]
