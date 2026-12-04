"""CEO 2026-12-04: quality flags on current picks are labels, tracked by
first-check status; no verdict below MIN_DATES dates in both groups."""
from types import SimpleNamespace

import pandas as pd

from backend.delivery.lifecycle.canonical_daily_lifecycle import _norm_sector
from backend.research import pick_quality as pq


def test_status_from_gates():
    assert pq.status_of({"a": "PASS", "b": "EXEMPT"}) == "CLEAN"
    assert pq.status_of({"a": "PASS", "b": "UNKNOWN"}) == "INCOMPLETE"
    assert pq.status_of({"a": "FAIL", "b": "UNKNOWN"}) == "FLAGGED"


def _prices(root, ticker, closes):
    d = root / "usa/data/raw/us"
    d.mkdir(parents=True, exist_ok=True)
    idx = pd.bdate_range(end="2026-12-03", periods=len(closes))
    pd.DataFrame({"close": closes, "volume": [1e6] * len(closes)}, index=idx).to_parquet(d / f"{ticker}_D1.parquet")


def test_outcomes_use_first_checked_status_and_refuse_thin_evidence(tmp_path):
    _prices(tmp_path, "GOOD", [100.0, 110.0])
    _prices(tmp_path, "BAD", [100.0, 90.0])
    log = [{"asof": "2026-12-02", "picks": [
               {"opportunity_id": "g", "ticker": "GOOD", "status": "CLEAN", "close": 100.0},
               {"opportunity_id": "b", "ticker": "BAD", "status": "FLAGGED", "close": 100.0}]},
           {"asof": "2026-12-03", "picks": [
               {"opportunity_id": "b", "ticker": "BAD", "status": "CLEAN", "close": 90.0}]}]
    reg = {"g": SimpleNamespace(status="ACTIVE", closed_date=""),
           "b": SimpleNamespace(status="ACTIVE", closed_date="")}
    out = pq.outcomes(tmp_path, "usa", log, reg)
    assert out["by_status"]["FLAGGED"]["mean_return_pct"] == -10.0     # first status kept
    assert out["by_status"]["CLEAN"]["mean_return_pct"] == 10.0
    assert out["verdict"].startswith("INSUFFICIENT EVIDENCE")


def test_old_usa_sector_short_names_get_one_spelling():
    assert _norm_sector("Consumer Disc") == "Consumer Cyclical"
    assert _norm_sector("Staples") == "Consumer Defensive"
    assert _norm_sector("Communication") == "Communication Services"
    assert _norm_sector("Materials") == "Basic Materials"
    assert _norm_sector("Tech") == "Technology"
