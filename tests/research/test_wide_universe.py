"""CEO 2026-12-03: Nifty 500 shadow gates - data-derived, unknown never passes."""
import pandas as pd

from backend.research import wide_universe as w


def _bars(root, sym, n, value=1e9, last="2026-12-02"):
    d = root / w.WIDE_DIR
    d.mkdir(parents=True, exist_ok=True)
    idx = pd.bdate_range(end=last, periods=n)
    pd.DataFrame({"close": [100.0] * n, "volume": [value / 100] * n}, index=idx).to_parquet(d / f"{sym}_D1.parquet")


TH = {"min_traded_value": 5e8, "max_debt_to_equity": 1.5, "min_interest_coverage": 3.0}
OK = {"series": "EQ", "band": "20", "remarks": ""}


def test_eligible_only_when_every_gate_passes(tmp_path):
    _bars(tmp_path, "GOOD", 300)
    q = {"debt_to_equity": 0.4, "interest_coverage": 9.0, "operating_cash_flow": 10.0}
    assert w.gate(tmp_path, "GOOD", "Capital Goods", TH, q, "2026-12-02", OK)["verdict"] == "ELIGIBLE"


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
    r = w.gate(tmp_path, "BANK", "Financial Services", TH, None, "2026-12-02", OK)
    assert r["verdict"] == "ELIGIBLE" and r["gates"]["debt"] == "EXEMPT"


def test_nse_surveillance_fails_and_a_missing_list_is_pending(tmp_path):
    """CEO 2026-12-04: trade-for-trade, GSM/ASM or a <=5% band = FAIL."""
    _bars(tmp_path, "T2T", 300)
    q = {"debt_to_equity": 0.4, "interest_coverage": 9.0, "operating_cash_flow": 10.0}
    for info in ({"series": "BE", "band": "5", "remarks": ""},
                 {"series": "EQ", "band": "20", "remarks": "GSM STAGE - 0"},
                 {"series": "EQ", "band": "2", "remarks": ""}):
        r = w.gate(tmp_path, "T2T", "Capital Goods", TH, q, "2026-12-02", info)
        assert r["verdict"] == "FAIL" and r["gates"]["surveillance"] == "FAIL"
    assert w.surveillance_status({"series": "EQ", "band": "No Band", "remarks": ""}) == "PASS"
    assert w.gate(tmp_path, "T2T", "Capital Goods", TH, q, "2026-12-02", None)["verdict"] == "PENDING"


def test_usa_checks_have_no_surveillance_gate_and_unknown_sector_is_not_passed(tmp_path):
    _bars(tmp_path, "X", 300)
    df = w._read(tmp_path / w.WIDE_DIR / "X_D1.parquet")
    q = {"debt_to_equity": 0.4, "interest_coverage": 9.0, "operating_cash_flow": 10.0}
    r = w.checks(df, TH, q, False, "2026-12-02")
    assert "surveillance" not in r["gates"] and r["verdict"] == "ELIGIBLE"
    assert w.checks(df, TH, q, None, "2026-12-02")["verdict"] == "PENDING"


def test_a_name_not_downloaded_yet_is_pending_not_failed(tmp_path):
    q = {"debt_to_equity": 0.4, "interest_coverage": 9.0, "operating_cash_flow": 10.0}
    r = w.gate(tmp_path, "NOFILE", "Capital Goods", TH, q, "2026-12-02", OK)
    assert r["verdict"] == "PENDING" and r["gates"]["history"] == "UNKNOWN"
