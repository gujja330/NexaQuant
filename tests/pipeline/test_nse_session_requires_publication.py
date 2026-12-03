"""CEO 2026-12-03 · a 16:06 IST run failed: the session was treated as complete
at the 15:30 close, but NSE publishes the day's archives in the evening."""
from datetime import date, datetime, timezone
from pathlib import Path

from scripts import check_data_freshness as F

ROOT = Path(__file__).resolve().parents[2]
AFTER_CLOSE = datetime(2026, 12, 3, 10, 36, tzinfo=timezone.utc)      # 16:06 IST


def test_live_run_waits_for_nse_publication(monkeypatch):
    monkeypatch.delenv(F.SESSION_ENV, raising=False)
    monkeypatch.setattr(F, "datetime", type("D", (F.datetime,), {"now": staticmethod(lambda tz=None: AFTER_CLOSE)}))
    monkeypatch.setattr(F, "nse_session_published", lambda d: False)
    assert F.completed_nse_session() == date(2026, 12, 2)
    monkeypatch.setattr(F, "nse_session_published", lambda d: True)
    assert F.completed_nse_session() == date(2026, 12, 3)


def test_explicit_time_keeps_the_calendar_rule_and_no_network(monkeypatch):
    def boom(d):
        raise AssertionError("tests and replays must not touch the network")
    monkeypatch.setattr(F, "nse_session_published", boom)
    assert F.completed_nse_session(AFTER_CLOSE) == date(2026, 12, 3)


def test_a_run_pins_one_session_for_every_stage(monkeypatch):
    monkeypatch.setenv(F.SESSION_ENV, "2026-12-02")
    monkeypatch.setattr(F, "nse_session_published", lambda d: True)
    assert F.completed_nse_session() == date(2026, 12, 2)


def test_run_all_pins_the_session_for_india():
    src = (ROOT / "scripts" / "aegis_run_all.py").read_text(encoding="utf-8")
    assert 'os.environ["AEGIS_NSE_SESSION"] = _session().isoformat()' in src
