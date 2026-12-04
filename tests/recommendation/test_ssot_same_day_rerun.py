"""Same-day rerun of the SSoT step (USA blocked 2026-12-04).

An earlier stage overwrote recommendations.json with the 502-row universe
scan; the SSoT step refused (today's snapshot exists) and left that file in
place, so the guard fell back to yesterday. The refusal must republish
today's snapshot, and must never replace today's picks with anything else.
"""
from __future__ import annotations

import json
import sys

import pytest

from backend.recommendation.ssot import run as R

TODAY = "2026-12-04"


def _setup(tmp_path, monkeypatch, published):
    reports = tmp_path / "usa" / "reports"
    hist = reports / "recommendations_history" / "usa"
    hist.mkdir(parents=True)
    snap = {"asof": TODAY, "universe_role": "selected_candidates", "n": 2,
            "recommendations": [{"ticker": "NEE"}, {"ticker": "CHRW"}]}
    (hist / f"{TODAY}.json").write_text(json.dumps(snap), encoding="utf-8")
    (reports / "recommendations.json").write_text(json.dumps(published), encoding="utf-8")
    monkeypatch.setattr(R, "_ROOT", tmp_path)
    monkeypatch.setattr(R, "_reports_dir", lambda m: reports)
    monkeypatch.setattr(R, "expected_session", lambda root, m, d: None)
    monkeypatch.setattr(sys, "argv", ["run", "--market", "usa", "--asof", TODAY])
    return reports / "recommendations.json", snap


def test_a_rerun_restores_todays_picks_over_the_universe_scan(tmp_path, monkeypatch):
    out, snap = _setup(tmp_path, monkeypatch,
                       {"asof": "", "universe_role": "universe_scan", "recommendations": [{}] * 502})
    assert R.main() == 2                                # still REFUSED: picks unchanged
    got = json.loads(out.read_text(encoding="utf-8"))
    assert got["asof"] == TODAY and got["universe_role"] == "selected_candidates"
    assert [r["ticker"] for r in got["recommendations"]] == ["NEE", "CHRW"]


def test_correct_published_picks_are_left_untouched(tmp_path, monkeypatch):
    mine = {"asof": TODAY, "universe_role": "selected_candidates", "marker": "keep",
            "recommendations": [{"ticker": "X"}]}
    out, _ = _setup(tmp_path, monkeypatch, mine)
    R.main()
    assert json.loads(out.read_text(encoding="utf-8"))["marker"] == "keep"


def test_a_snapshot_from_another_day_is_never_republished(tmp_path, monkeypatch):
    out, _ = _setup(tmp_path, monkeypatch, {"asof": "", "universe_role": "universe_scan"})
    hist = tmp_path / "usa" / "reports" / "recommendations_history" / "usa" / f"{TODAY}.json"
    hist.write_text(json.dumps({"asof": "2026-12-03", "universe_role": "selected_candidates",
                                "recommendations": [{"ticker": "OLD"}]}), encoding="utf-8")
    R.main()
    assert json.loads(out.read_text(encoding="utf-8"))["universe_role"] == "universe_scan"
