"""AI shadow: paper-tracks the AI, never steers picks. CEO 2026-11-27."""
from __future__ import annotations

import json
from pathlib import Path

from backend.risk import pick_priority as P

_ROOT = Path(__file__).resolve().parents[2]


def _research(root, market, blocks, n_blocks=5, latest=None, board=None):
    rs = root / "reports" / "research"
    (rs / "ai_shadow" / market).mkdir(parents=True, exist_ok=True)
    (rs / ("ai_pick_model_%s.json" % market)).write_text(json.dumps(
        {"variants": {"ranks_only": {"blocks_ai_beats_baseline": blocks, "n_blocks": n_blocks}}}))
    (rs / "ai_shadow" / market / "latest.json").write_text(json.dumps(
        {"percentile": latest or {"AAA": 0.95}}))
    if board:
        (rs / "ai_shadow" / market / "scoreboard.json").write_text(json.dumps(board))


def test_ai_is_shown_only_where_research_found_a_consistent_lead(tmp_path):
    _research(tmp_path, "usa", blocks=5)
    _research(tmp_path, "india", blocks=2)
    assert P.ai_view(tmp_path, "usa")[0] == {"AAA": 0.95}
    assert P.ai_view(tmp_path, "india") == ({}, None)


def test_it_stays_labelled_unproven_until_the_forward_record_is_long_enough(tmp_path):
    _research(tmp_path, "usa", blocks=5, board={"resolved_days": 7, "days_ai_beats_universe_pct": 70})
    assert P.ai_view(tmp_path, "usa")[1] == "unproven"
    _research(tmp_path, "usa", blocks=5, board={"resolved_days": 25, "days_ai_beats_universe_pct": 64})
    assert "forward 64" in P.ai_view(tmp_path, "usa")[1]


def test_ai_does_not_change_the_ranking(tmp_path, monkeypatch):
    """Displayed beside the pick, never a vote, while it is unproven."""
    monkeypatch.setattr(P, "load_config", lambda root: dict(P.DEFAULTS))
    monkeypatch.setattr(P, "_momentum_6m", lambda root, m, t: None)
    rows = lambda: [{"ticker": t, "action": "NEW", "confidence_pct": c, "sector": s, "reason": ""}
                    for t, c, s in (("AAA", 40, "A"), ("BBB", 60, "B"))]
    plain = rows()
    P.rank(tmp_path, "usa", plain)
    _research(tmp_path, "usa", blocks=5, latest={"AAA": 0.99, "BBB": 0.01})
    with_ai = rows()
    P.rank(tmp_path, "usa", with_ai)
    assert [r["ticker"] for r in sorted(plain, key=lambda r: r["pick_rank"])] == \
           [r["ticker"] for r in sorted(with_ai, key=lambda r: r["pick_rank"])]
    assert "AI 99/100" in next(r for r in with_ai if r["ticker"] == "AAA")["pick_detail"]


def test_the_stage_runs_in_the_daily_pipeline_before_the_contract():
    src = (_ROOT / "scripts" / "aegis_run_all.py").read_text(encoding="utf-8")
    assert 'run_stage(f"ai-shadow:{market}"' in src
    assert src.find('"ai-shadow:') < src.find('f"contract:{market}"')


def test_a_shadow_failure_cannot_block_delivery():
    s = (_ROOT / "scripts" / "ai_shadow.py").read_text(encoding="utf-8")
    tail = s[s.find('if __name__ == "__main__":'):]
    assert "except Exception" in tail and "SystemExit(0)" in tail


def test_r2_never_reads_the_shadow_ledger():
    for f in (_ROOT / "backend" / "recommendation").rglob("*.py"):
        assert "ai_shadow" not in f.read_text(encoding="utf-8", errors="ignore"), f
