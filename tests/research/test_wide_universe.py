"""CEO 2026-12-03: Nifty 500 shadow gates - data-derived, unknown never passes."""
import pandas as pd

from backend.research import wide_universe as w


def _bars(root, sym, n, value=1e9, last="2026-12-02"):
    d = root / w.WIDE_DIR
    d.mkdir(parents=True, exist_ok=True)
    idx = pd.bdate_range(end=last, periods=n)
    pd.DataFrame({"close": [100.0] * n, "volume": [value / 100] * n}, index=idx).to_parquet(d / f"{sym}_D1.parquet")


TH = {"min_traded_value": 5e8, "max_debt_to_equity": 1.5, "min_interest_coverage": 3.0}


def test_eligible_only_when_every_gate_passes(tmp_path):
    _bars(tmp_path, "GOOD", 300)
    q = {"debt_to_equity": 0.4, "interest_coverage": 9.0, "operating_cash_flow": 10.0}
    assert w.gate(tmp_path, "GOOD", "Capital Goods", TH, q, "2026-12-02")["verdict"] == "ELIGIBLE"


def test_debt_heavy_and_thin_names_fail(tmp_path):
    _bars(tmp_path, "DEBT", 300)
    q = {"debt_to_equity": 4.0, "interest_coverage": 9.0, "operating_cash_flow": 10.0}
    r = w.gate(tmp_path, "DEBT", "Capital Goods", TH, q, "2026-12-02")
    assert r["verdict"] == "FAIL" and r["gates"]["debt"] == "FAIL"
    _bars(tmp_path, "THIN", 300, value=1e6)
    assert w.gate(tmp_path, "THIN", "Capital Goods", TH, q | {"debt_to_equity": 0.1},
                  "2026-12-02")["gates"]["liquidity"] == "FAIL"


def test_missing_fundamentals_are_pending_not_passed(tmp_path):
    _bars(tmp_path, "NEW", 300)
    assert w.gate(tmp_path, "NEW", "Capital Goods", TH, None, "2026-12-02")["verdict"] == "PENDING"


def test_banks_are_exempt_from_debt_gates(tmp_path):
    _bars(tmp_path, "BANK", 300)
    r = w.gate(tmp_path, "BANK", "Financial Services", TH, None, "2026-12-02")
    assert r["verdict"] == "ELIGIBLE" and r["gates"]["debt"] == "EXEMPT"
