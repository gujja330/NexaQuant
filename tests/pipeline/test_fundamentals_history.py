"""CEO 2026-12-03: fundamentals were overwritten daily, so no past date could
be answered and fundamental signals were never validated point-in-time."""
import json
import sys
import types

import pandas as pd

from backend.ingest import fundamentals_history as fh


def test_snapshot_rows_only_when_values_change(tmp_path):
    a = {"AAA": {"debtToEquity": 40.0, "eps_observed_at_utc": "t1"}, "BBB": {"debtToEquity": 10.0}}
    assert fh.record_snapshot(tmp_path, "india", a, "2026-12-01") == 2
    same = {"AAA": {"debtToEquity": 40.0, "eps_observed_at_utc": "t2"}, "BBB": {"debtToEquity": 10.0}}
    assert fh.record_snapshot(tmp_path, "india", same, "2026-12-02") == 0   # fetch time ignored
    moved = {"AAA": {"debtToEquity": 55.0}, "BBB": {"debtToEquity": 10.0}}
    assert fh.record_snapshot(tmp_path, "india", moved, "2026-12-03") == 1
    assert len(fh.load(tmp_path, "india")) == 3


def test_as_of_never_sees_the_future(tmp_path):
    fh.record_snapshot(tmp_path, "india", {"AAA": {"debtToEquity": 40.0}}, "2026-09-01")
    fh.record_snapshot(tmp_path, "india", {"AAA": {"debtToEquity": 90.0}}, "2026-11-01")
    sept = fh.as_of(tmp_path, "india", "2026-10-15").set_index("ticker")
    assert sept.loc["AAA", "snapshot"]["debtToEquity"] == 40.0
    assert fh.as_of(tmp_path, "india", "2026-08-01").empty


def test_quarter_is_usable_only_after_its_legal_publication_date(tmp_path):
    q = {"2026-06-30": {"total_debt": 100.0, "equity": 50.0},
         "2026-03-31": {"total_debt": 90.0, "equity": 50.0}}
    assert fh.record_quarters(tmp_path, "india", "AAA", q, "2026-12-03") == 2
    assert fh.record_quarters(tmp_path, "india", "AAA", q, "2026-12-04") == 0      # no duplicates
    hist = fh.load(tmp_path, "india").set_index("period_end")
    assert hist.loc["2026-03-31", "available_from"] == "2026-05-30"     # March quarter: 60 days
    assert hist.loc["2026-06-30", "available_from"] == "2026-08-14"     # other quarters: 45 days
    view = fh.as_of(tmp_path, "india", "2026-08-01").set_index("ticker")
    assert view.loc["AAA", "quarter_end"] == "2026-03-31"               # June not public yet


def test_quarterly_step_derives_leverage_from_statements(tmp_path, monkeypatch):
    from backend.ingest import fundamentals_quarterly as fq
    cols = [pd.Timestamp("2026-09-30")]
    bs = pd.DataFrame({cols[0]: [200.0, 100.0]}, index=["Total Debt", "Stockholders Equity"])
    inc = pd.DataFrame({cols[0]: [30.0, -6.0]}, index=["EBIT", "Interest Expense"])
    cf = pd.DataFrame({cols[0]: [12.0]}, index=["Operating Cash Flow"])
    fake = types.SimpleNamespace(Ticker=lambda s: types.SimpleNamespace(
        quarterly_balance_sheet=bs, quarterly_income_stmt=inc, quarterly_cashflow=cf))
    monkeypatch.setitem(sys.modules, "yfinance", fake)
    monkeypatch.setattr("backend.ingest.ticker_health.yahoo_symbol", lambda root, m, s: s)
    q = fq.quarters_for("AAA", "usa")["2026-09-30"]
    assert q["debt_to_equity"] == 2.0 and q["interest_coverage"] == 5.0
    assert q["operating_cash_flow"] == 12.0


def test_history_file_belongs_to_one_market(tmp_path):
    assert fh.path(tmp_path, "india").name == "fundamentals_india.parquet"
    assert fh.path(tmp_path, "usa").name == "fundamentals_usa.parquet"
    assert json.loads(json.dumps(fh._clean({"x": float("nan")}))) == {"x": None}
