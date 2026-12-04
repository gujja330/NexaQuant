"""Pick Decision (CEO 2026-12-04): swing + confidence, frozen on the NEW day."""
from __future__ import annotations

import json

from backend.risk import pick_priority as P


def _new(t, swing, conf, pid=None):
    return {"ticker": t, "action": "NEW", "entry_swing_pct": swing, "confidence_pct": conf,
            "sector": "S", "reason": "", "position_id": pid or "ID-" + t, "entry_date": "2026-12-04"}


def _cfg(monkeypatch):
    monkeypatch.setattr(P, "load_config", lambda root: dict(P.DEFAULTS))


def test_low_swing_and_high_confidence_are_the_two_buys(tmp_path, monkeypatch):
    _cfg(monkeypatch)
    rows = [_new("CALM_SURE", 0.8, 70), _new("CALM_UNSURE", 0.7, 50),
            _new("WILD_SURE", 4.0, 72), _new("MID", 1.2, 66)]
    P.rank(tmp_path, "usa", rows)
    g = {r["ticker"]: r["pick_decision"] for r in rows}
    assert g["CALM_SURE"].startswith("BUY · #1")
    assert g["WILD_SURE"].startswith("SKIP"), "highest confidence, but the wildest"
    assert sum(v.startswith("BUY") for v in g.values()) == 2
    by = {r["ticker"]: r for r in rows}
    assert by["CALM_SURE"]["buy_now"] == "1st choice" and by["CALM_SURE"]["entry_grade"] == "A"
    assert sorted(r["buy_now"] for r in rows) == ["", "", "1st choice", "2nd choice"]
    assert by["WILD_SURE"]["entry_grade"] == "C" and by["CALM_UNSURE"]["entry_grade"] == "B"
    assert "low swing + high conf" in g["CALM_SURE"]
    assert "low swing + low conf" in g["CALM_UNSURE"]


def test_tied_confidence_shares_one_percentile():
    pct = P._pct_rank({"a": 66.6, "b": 66.6, "c": 50.0, "d": 70.0})
    assert pct["a"] == pct["b"]


def test_india_skips_any_new_name_above_the_swing_cap(tmp_path, monkeypatch):
    _cfg(monkeypatch)
    rows = [_new("HOT", 2.6, 90), _new("OK1", 1.2, 60), _new("OK2", 1.5, 55)]
    P.rank(tmp_path, "india", rows)
    d = {r["ticker"]: r["pick_decision"] for r in rows}
    assert d["HOT"].startswith("SKIP") and "above 2.0%" in d["HOT"]
    assert next(r for r in rows if r["ticker"] == "HOT")["buy_now"].startswith("Avoid")
    assert d["OK1"].startswith("BUY") and d["OK2"].startswith("BUY")


def test_usa_has_no_hard_cap(tmp_path, monkeypatch):
    _cfg(monkeypatch)
    rows = [_new("HOT", 2.6, 90), _new("OK1", 3.0, 60), _new("OK2", 3.5, 55)]
    P.rank(tmp_path, "usa", rows)
    assert next(r for r in rows if r["ticker"] == "HOT")["pick_decision"].startswith("BUY")


def test_the_decision_is_frozen_on_the_new_day(tmp_path, monkeypatch):
    _cfg(monkeypatch)
    day0 = [_new("AAA", 0.8, 70, "P-A"), _new("BBB", 3.0, 40, "P-B"), _new("CCC", 1.0, 60, "P-C")]
    P.rank(tmp_path, "usa", day0)
    frozen = {r["position_id"]: r["pick_decision"] for r in day0}
    # next day the same positions are ACTIVE+ with different live numbers
    day1 = [dict(r, action="ACTIVE+", confidence_pct=10, entry_swing_pct=9.9,
                 pick_decision=None) for r in day0]
    assert P.carry_forward(tmp_path, "usa", day1) == 3
    assert {r["position_id"]: r["pick_decision"] for r in day1} == frozen
    held = {r["ticker"]: r for r in day1}
    assert held["AAA"]["entry_grade"] == "A" and held["AAA"]["buy_now"] == "",         "a held row keeps its grade but is not a buy today"
    lines = (tmp_path / "reports" / "context" / "pick_decisions_usa.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(lines) == 3 and json.loads(lines[0])["position_id"] == "P-A"


def test_ranking_again_never_rewrites_a_stored_decision(tmp_path, monkeypatch):
    _cfg(monkeypatch)
    P.rank(tmp_path, "usa", [_new("AAA", 0.8, 70, "P-A"), _new("BBB", 3.0, 40, "P-B")])
    P.rank(tmp_path, "usa", [_new("AAA", 5.0, 10, "P-A"), _new("BBB", 0.1, 99, "P-B")])
    assert P.load_decisions(tmp_path, "usa")["P-A"]["pick_decision"].startswith("BUY")


def test_every_visible_column_exists_in_the_sheet():
    """A renamed column would silently vanish from the limited view."""
    from backend.delivery.sheets import workbook_two as w2
    shown = [c for c in w2.INDIA_CURRENT_COLUMNS if c in w2.VISIBLE_CURRENT_COLUMNS]
    assert len(shown) == 17
    for name in ("Ticker", "Buy Now", "Entry Grade", "Entry Swing %", "Daily Swing %",
                 "Confidence %", "Action", "P&L %", "Stop", "Target", "Exit Decision"):
        assert name in shown
    assert set(w2.HIDDEN_EXIT_COLUMNS) <= set(w2.EXIT_COLUMNS)
    assert "P&L %" not in w2.HIDDEN_EXIT_COLUMNS and "Record Type" not in w2.HIDDEN_EXIT_COLUMNS


def test_reader_columns_come_first_for_phone_viewers():
    """Phone/Telegram previews ignore hidden columns: the 17 must lead."""
    from backend.delivery.sheets import workbook_two as w2
    cols = w2.INDIA_CURRENT_COLUMNS
    shown = [cols[i] for i in w2.display_order(cols)]
    assert shown[:17] == [c for c in w2.VISIBLE_CURRENT_COLUMNS if c in cols]
    assert shown[0] == "Ticker" and shown[1] == "Buy Now"
    assert sorted(shown) == sorted(cols), "nothing dropped, only reordered"
    vals = list(range(len(cols)))
    assert w2._permute(vals, w2.display_order(cols)) == w2.display_order(cols)
