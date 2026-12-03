"""CEO 2026-12-03 · same-session reuse of provider downloads (idea from the retired _new pipeline)."""
import json
import os
import time
from pathlib import Path

from backend.shared import session_reuse as R

ROOT = Path(__file__).resolve().parents[2]


def _attempt(storage, name, asof, verdicts, files, age_h=1.0):
    f = storage / name
    w = f / "work"
    (w / "usa/reports").mkdir(parents=True)
    (f / "attempt.json").write_text(json.dumps({"scope": "usa", "asof": asof}), encoding="utf-8")
    steps = [{"name": n, "verdict": v} for n, v in verdicts.items()]
    (w / "usa/reports/usa_daily_history.jsonl").write_text(json.dumps({"steps": steps}) + "\n", encoding="utf-8")
    for rel in files:
        p = w / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(name, encoding="utf-8")
        t = time.time() - age_h * 3600
        os.utime(p, (t, t))
    return f


EARN = ["usa/data/raw/us/earnings.parquet", "usa/reports/earnings_summary.json"]


def test_steps_and_windows_come_from_the_orchestrators():
    usa = R.reusable_steps(ROOT, "usa")
    assert usa["ingest_sec_13f"][0] == 48.0 and "ingest_earnings" in usa
    assert "refresh_market_data" not in usa          # not opted in: always runs
    assert R.reusable_steps(ROOT, "research") == {}


def test_reuses_a_successful_same_session_download(tmp_path):
    st, ws = tmp_path / "s", tmp_path / "ws"
    _attempt(st, "20261203T060000Z-usa-aaaa", "2026-12-03", {"ingest_earnings": "SUCCESS"}, EARN)
    got = R.seed(ROOT, st, ws, "usa", "2026-12-03", "me")
    assert ("ingest_earnings", "20261203T060000Z-usa-aaaa") in got
    assert (ws / EARN[0]).read_text() == "20261203T060000Z-usa-aaaa"


def test_never_reuses_a_failed_step_another_session_or_a_stale_file(tmp_path):
    st, ws = tmp_path / "s", tmp_path / "ws"
    _attempt(st, "20261203T060000Z-usa-fail", "2026-12-03", {"ingest_earnings": "FAILURE"}, EARN)
    _attempt(st, "20261202T060000Z-usa-old", "2026-12-02", {"ingest_earnings": "SUCCESS"}, EARN)
    _attempt(st, "20261203T050000Z-usa-stale", "2026-12-03", {"ingest_earnings": "SUCCESS"}, EARN, age_h=30)
    assert R.seed(ROOT, st, ws, "usa", "2026-12-03", "me") == []


def test_partial_outputs_are_not_reused(tmp_path):
    st, ws = tmp_path / "s", tmp_path / "ws"
    _attempt(st, "20261203T060000Z-usa-half", "2026-12-03", {"ingest_earnings": "SUCCESS"}, EARN[:1])
    assert R.seed(ROOT, st, ws, "usa", "2026-12-03", "me") == []


def test_newest_attempt_wins(tmp_path):
    st, ws = tmp_path / "s", tmp_path / "ws"
    _attempt(st, "20261203T060000Z-usa-a", "2026-12-03", {"ingest_earnings": "SUCCESS"}, EARN, age_h=3)
    _attempt(st, "20261203T090000Z-usa-b", "2026-12-03", {"ingest_earnings": "SUCCESS"}, EARN, age_h=1)
    R.seed(ROOT, st, ws, "usa", "2026-12-03", "me")
    assert (ws / EARN[0]).read_text() == "20261203T090000Z-usa-b"
