"""CEO 2026-12-03: forced exits switched on with no check of what happened after."""
import pandas as pd

from backend.research import post_exit as pe


def _prices(root, ticker, closes):
    d = root / "usa" / "data" / "raw" / "us"
    d.mkdir(parents=True, exist_ok=True)
    idx = pd.bdate_range("2026-11-02", periods=len(closes))
    pd.DataFrame({"close": closes}, index=idx).to_parquet(d / f"{ticker}_D1.parquet")
    return idx


def test_move_after_exit_and_unmatured_horizons(tmp_path):
    idx = _prices(tmp_path, "AAA", [100.0] * 3 + [110.0] * 8)
    row = pe.measure(tmp_path, "usa", [("AAA", "R2", idx[2].date().isoformat(), "EXIT_DYNAMIC_TIME · x")])[0]
    assert row["move_5d_pct"] == 10.0 and row["reason"] == "EXIT_DYNAMIC_TIME"
    assert row["move_10d_pct"] is None and row["move_20d_pct"] is None


def test_bookkeeping_closes_never_count_as_evidence():
    assert pe.reason_group("ORPHAN_AUTO_CLOSE") == "ADMINISTRATIVE"
    assert pe.reason_group("ADMIN_PHANTOM_ADMISSION_2026-09-08") == "ADMINISTRATIVE"
    rows = [{"reason": "ADMINISTRATIVE", "closed_date": "2026-11-01", "move_5d_pct": -9.0,
             "move_10d_pct": None, "move_20d_pct": None},
            {"reason": "STOP_LOSS", "closed_date": "2026-11-02", "move_5d_pct": 2.0,
             "move_10d_pct": None, "move_20d_pct": None}]
    s = pe.summarise(rows)
    assert s["ALL"]["n_exits"] == 1 and s["ALL"]["5d"]["mean_move_pct"] == 2.0
    assert s["ALL"]["n_exit_dates"] == 1
