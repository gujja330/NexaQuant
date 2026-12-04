"""New-pick priority, TRAILING and LEGACY R1 labels. CEO 2026-11-27."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.risk import exit_advisor as A
from backend.risk import pick_priority as P


def _evidence(root: Path, market: str, new=(56.5, 1.36), reentry=(28.3, -3.09), dates=12):
    p = root / "reports" / "research" / ("new_opportunity_outcomes_%s.json" % market)
    p.parent.mkdir(parents=True, exist_ok=True)
    outcomes = ([{"cohort": "NEW", "entry_date": "2026-10-%02d" % (d + 1)} for d in range(dates)]
                + [{"cohort": "RE-ENTRY", "entry_date": "2026-09-%02d" % (d + 1)} for d in range(dates)])
    p.write_text(json.dumps({"cohort_metrics": [
        {"cohort": "NEW", "n_observations": 200, "win_rate_20d": new[0], "avg_20d_pct": new[1]},
        {"cohort": "RE-ENTRY", "n_observations": 170, "win_rate_20d": reentry[0], "avg_20d_pct": reentry[1]}],
        "outcomes": outcomes}), encoding="utf-8")


def _rows():
    return [{"ticker": t, "action": "NEW", "confidence_pct": c, "entry_class": k, "sector": s, "reason": "r"}
            for t, c, k, s in (("AAA", 60, "NEW", "Fin"), ("BBB", 60, "RE-ENTRY", "Tech"),
                               ("CCC", 50, "NEW", "Fin"), ("DDD", 40, "NEW", "Energy"))]


class TestPickPriority:

    @pytest.fixture(autouse=True)
    def _cfg(self, monkeypatch):
        # these tests exercise the (now opt-in) class/sector features
        monkeypatch.setattr(P, "load_config", lambda root: dict(
            P.DEFAULTS, use_class_adjustment=True, spread_sectors=True))
        monkeypatch.setattr(P, "_momentum_6m", lambda root, m, t: None)

    def test_usa_evidence_ranks_first_time_names_above_reentries(self, tmp_path):
        _evidence(tmp_path, "usa")
        rows = _rows()
        P.rank(tmp_path, "usa", rows)
        r = {x["ticker"]: x for x in rows}
        assert r["AAA"]["pick_rank"] < r["BBB"]["pick_rank"], "same confidence, re-entry penalised in USA"

    def test_the_effect_follows_each_markets_own_evidence(self, tmp_path):
        """India's re-entries did BETTER - a fixed rule would be wrong there."""
        _evidence(tmp_path, "india", new=(39.3, 0.04), reentry=(57.9, 1.19))
        rows = _rows()
        P.rank(tmp_path, "india", rows)
        r = {x["ticker"]: x for x in rows}
        assert r["BBB"]["pick_rank"] < r["AAA"]["pick_rank"]

    def test_thin_evidence_is_not_applied(self, tmp_path):
        _evidence(tmp_path, "usa", dates=3)
        out = P.rank(tmp_path, "usa", _rows())
        assert out["class_evidence"] == "too thin - not applied"

    def test_top_picks_come_from_distinct_sectors(self, tmp_path):
        _evidence(tmp_path, "usa")
        rows = _rows()
        out = P.rank(tmp_path, "usa", rows)
        secs = [x["sector"] for x in rows if x.get("pick_top")]
        assert len(out["top_picks"]) == 2 and len(set(secs)) == 2

    def test_reason_starts_with_the_pick(self, tmp_path):
        _evidence(tmp_path, "usa")
        rows = _rows()
        P.rank(tmp_path, "usa", rows)
        assert all(x["reason"].startswith(("PICK BUY", "PICK SKIP")) for x in rows)

    def test_only_new_rows_are_ranked(self, tmp_path):
        rows = _rows() + [{"ticker": "OLD", "action": "ACTIVE+", "confidence_pct": 90, "reason": "r"}]
        P.rank(tmp_path, "usa", rows)
        assert "pick_rank" not in rows[-1]


class TestTrailingAndLegacyLabels:

    CFG = dict(A.DEFAULTS)

    def test_target_passed_and_held_says_trailing_with_the_locked_profit(self):
        row = {"ticker": "PNB", "entry_price": 112.03, "current_price": 147.5, "stop": 146.14,
               "target": 117.92, "pnl_pct": 31.7, "holding_days": 52}
        a = A.advise(row, {}, {"PNB"}, self.CFG)
        assert a["exit_advice"] == A.ADVICE_TRAIL and "+30.4%" in a["exit_advice_detail"]

    def test_an_r1_row_is_named_legacy_and_its_r2_twin_is_mentioned(self, tmp_path, monkeypatch):
        monkeypatch.setattr(A, "load_config", lambda root: dict(A.DEFAULTS))
        rows = [{"ticker": "CRM", "engine": "R1", "entry_price": 100, "current_price": 101,
                 "stop": 90, "pnl_pct": 1.0, "holding_days": 20, "reason": "x"},
                {"ticker": "CRM", "engine": "R2", "entry_date": "2026-11-23", "entry_price": 99,
                 "current_price": 101, "stop": 95, "pnl_pct": 2.0, "holding_days": 3, "reason": "y"}]
        A.annotate(tmp_path, "usa", "2026-11-26", rows)
        assert rows[0]["exit_advice"] == A.ADVICE_LEGACY
        assert "also held under R2 since 2026-11-23" in rows[0]["exit_advice_detail"]
        assert rows[1]["exit_advice"] != A.ADVICE_LEGACY
