"""CEO 2026-12-03 · portfolio-level exit study (backend/research/book_study.py)."""
from pathlib import Path

from backend.research import book_study as B
from backend.research import exit_policy_replay as R

ROOT = Path(__file__).resolve().parents[2]


def _ep(oid, entry_date, closes, base_ret=0.0, base_days=None, atr=1.0, dates=None):
    n = len(closes)
    dates = dates or ["2026-01-%02d" % (int(entry_date[-2:]) + i + 1) for i in range(n)]
    return R.Episode(oid=oid, ticker=oid, entry_date=entry_date, entry=100.0, sigma=0.01, atr=atr,
                     o=list(closes), h=[c + 0.5 for c in closes], l=[c - 0.5 for c in closes],
                     c=list(closes), dates=dates, base_ret=base_ret,
                     base_days=base_days or n, base_open=False)


def test_atr_stop_ratchets_up_and_never_down():
    ep = _ep("A", "2026-01-01", [101, 104, 108, 106, 103.5, 103])
    r = B.simulate_atr(ep, 2.0, 0.0)
    # stop starts at 98, is raised to 106 by the 108 close and is never
    # lowered; day 4 opens AT 106 -> exits on the open, locking +6%
    assert r.reason == "STOP_GAP" and r.days == 4 and round(r.ret, 2) == 6.0


def test_flat_exit_fires_only_when_still_flat():
    flat = _ep("F", "2026-01-01", [100.5] * 25)
    assert B.simulate_atr(flat, 3.0, 0.0, flat_n=20).reason == "FLAT"
    up = _ep("U", "2026-01-01", [100 + i for i in range(25)])
    assert B.simulate_atr(up, 3.0, 0.0, flat_n=20).reason != "FLAT"


def test_book_respects_slots_and_reuses_a_freed_slot():
    a = _ep("a", "2026-01-01", [101, 102], base_ret=2.0, base_days=1)
    b = _ep("b", "2026-01-01", [99, 98], base_ret=-1.0)
    c = _ep("c", "2026-01-02", [103, 104], base_ret=3.0, dates=["2026-01-03", "2026-01-04"])
    cands = [{"ep": e, "score": s, "sector": "X", "mom6m": 1.0} for e, s in ((a, 9), (b, 1), (c, 5))]
    res = {e.oid: B.exit_result(e, {"kind": "BASELINE"}, 0.0) for e in (a, b, c)}
    out = B.book(cands, res, k=1)
    # slot taken by best-scored a; a exits 2026-01-02, c enters that day; b never fits
    assert out["n_trades"] == 2 and out["total_pct"] == 5.0


def test_baseline_pays_the_same_cost_as_every_rule():
    ep = _ep("x", "2026-01-01", [101], base_ret=1.0)
    assert B.exit_result(ep, {"kind": "BASELINE"}, 20.0).ret == 0.8


def test_forward_candidates_are_fixed_and_dated():
    assert B.FORWARD["registered"] == "2026-12-03"
    assert B.FORWARD["candidates"] == {"india": "ATR3_FLAT20", "usa": "USA_TB10"}
    ids = {p["id"] for p in B.POLICIES}
    assert set(B.FORWARD["candidates"].values()) <= ids


def test_stage_runs_in_the_pipeline_and_never_fails_it():
    run_all = (ROOT / "scripts" / "aegis_run_all.py").read_text(encoding="utf-8")
    assert run_all.find('f"book-study:{market}"') < run_all.find('f"contract:{market}"')
    src = (ROOT / "scripts" / "book_study.py").read_text(encoding="utf-8")
    assert "research must never break delivery" in src and "return 0" in src
