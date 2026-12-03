"""Owner-run fixtures for Windows routing, recovery and private history."""
from datetime import date
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from scripts.aegis_run_new import isolated_markets
from scripts.aegis_shadow import market_observations, platform, sandbox
from scripts.aegis_shadow.calendar import exchange_calendar
from scripts.aegis_shadow.daily import _plan, run_daily
from scripts.aegis_shadow.evidence_archive import certified_artifacts, retain
from scripts.aegis_shadow.replay import replay
from scripts.aegis_shadow.recover_daily import _complete_bars
from scripts.aegis_shadow.simulated_orders import roll_opening
from scripts.aegis_shadow.stage_cache import reuse_prices, seal_prices
from scripts.aegis_shadow.universe_review import candidate


def test_windows_native_launch_requires_guarded_private_worker(tmp_path, monkeypatch):
    work = tmp_path / ".aegis-local/unified/daily/india/attempt with spaces/work"
    worker = work / "scripts/aegis_shadow/worker.py"
    worker.parent.mkdir(parents=True)
    worker.touch()
    monkeypatch.setattr(sandbox.sys, "platform", "win32")
    command = [sys.executable, "-I", "-B", "-X", "utf8", str(worker), "-m", "example.engine"]
    assert sandbox.worker_command(sandbox.launcher(), work, command) == command
    with pytest.raises(ValueError, match="guarded Python worker"):
        sandbox.worker_command(None, work, [*command[:5], str(tmp_path / "worker.py"), *command[6:]])


def test_coordinator_grants_only_declared_private_mounts(tmp_path):
    roots = [tmp_path / "daily/india", tmp_path / "history/india", tmp_path / "reports/unified/india"]
    command = platform.coordinator_command(Path("/usr/bin/bwrap"), tmp_path, roots, ["python", "runner.py"])
    assert command[command.index("--ro-bind") + 1:command.index("--ro-bind") + 3] == ["/", "/"]
    assert [command[i + 1:i + 3] for i, token in enumerate(command) if token == "--bind"] == [
        [str(path), str(path)] for path in roots
    ]
    assert command[-3:] == ["--", "python", "runner.py"]


def test_market_coordinators_have_separate_mount_setup_and_failure_status(tmp_path):
    calls = []

    def route(root, markets, flags, *, mode):
        calls.append((root, markets, flags, mode))
        if markets == ("india",):
            raise OSError("private mount unavailable")
        return 0

    args = SimpleNamespace(frozen=False, research_evaluate=False, force_rerun=True)
    assert isolated_markets(tmp_path, ("india", "usa"), args, route) == 2
    assert calls == [(tmp_path, (m,), ["--market", m, "--force-rerun"], "daily") for m in ("india", "usa")]


@pytest.mark.skipif(sys.platform != "linux", reason="requires owner Linux isolation validation")
def test_native_coordinator_and_worker_namespace_probe():
    platform.probe(Path(__file__).resolve().parents[2])


@pytest.mark.parametrize("market,zone", [("usa", "America/New_York"), ("india", "Asia/Kolkata")])
def test_first_run_without_optional_market_input_directories(tmp_path, market, zone):
    schedule = exchange_calendar(market, tmp_path)
    assert schedule.timezone.key == zone
    assert date(2026, 11, 24) in schedule.closes
    assert list(certified_artifacts(tmp_path, market, ["2026-11-24"], "risk.json")) == []
    assert not (tmp_path / "inputs").exists()


@pytest.mark.parametrize("market,zone", [("usa", "America/New_York"), ("india", "Asia/Kolkata")])
def test_reviewed_calendar_fragments_support_long_gap(tmp_path, market, zone):
    private = tmp_path / "inputs" / market / "exchange_calendars"
    private.mkdir(parents=True)
    for first, last, days in [
        ("2026-12-30", "2026-12-31", ("2026-12-30", "2026-12-31")),
        ("2027-01-01", "2027-03-05", ("2027-01-04", "2027-02-08", "2027-03-05")),
    ]:
        (private / f"{first}.json").write_text(json.dumps({
            "schema": "aegis.exchange_calendar.v1", "market": market, "timezone": zone, "source": "fixture",
            "coverage_start": first, "coverage_end": last,
            "sessions": [{"date": d, "close": "15:30"} for d in days],
        }))
    schedule = exchange_calendar(market, tmp_path)
    assert schedule.missing(date(2026, 12, 30), date(2027, 3, 5)) == [
        "2026-12-31", "2027-01-04", "2027-02-08",
    ]


@pytest.mark.parametrize("market", ["india", "usa"])
def test_gap_preserves_healthy_observations_with_missing_authority(market):
    sessions = ["2026-01-05", "2026-02-02", "2026-03-02"]
    evidence = {"market": market, "completed_through": sessions[-1], "last_committed": "2026-01-02",
                "sessions": sessions, "positions": [
                    {"opportunity_id": "healthy", "admitted": "2026-01-02",
                     "bars": {d: {"close": 90 if d == sessions[-1] else 101, "price_basis": "raw"} for d in sessions},
                     "levels": {d: {"stop": 95, "target": None, "authorized_on": "2026-01-02",
                                    "price_basis": "raw"} for d in sessions}},
                    {"opportunity_id": "pending", "admitted": "2026-01-02", "bars": {}, "levels": {}},
                ]}
    result = replay(evidence)
    assert result == replay(evidence)
    assert result["reviewed_through_by_episode"] == {"healthy": sessions[-1]}
    assert result["events"][0]["event_id"] == [market, "healthy", sessions[-1], "EXIT_STOP"]
    assert result["pending"][0]["opportunity_id"] == "pending"


@pytest.mark.parametrize("market", ["india", "usa"])
def test_observation_worker_quarantines_one_bad_ticker(tmp_path, market):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    folder = market_observations.contain_market_folder(tmp_path, market)
    folder.mkdir(parents=True)
    bars = pd.DataFrame({"open": [100], "high": [110], "low": [95], "close": [105], "volume": [1000]},
                        index=pd.to_datetime(["2026-11-23"]))
    bars.to_parquet(folder / "READY_D1.parquet")
    (folder / "BAD_D1.parquet").write_bytes(b"not parquet")
    result = market_observations.collect(tmp_path, market, ["2026-11-23"])
    assert set(result["observations"]) == {"READY"}
    assert "BAD" in result["quarantine"]
    assert market_observations.collect(tmp_path, market, ["2026-11-23"], result) == result
    stages = {stage.name: stage for stage in _plan(Path(__file__).resolve().parents[2], market, "2026-11-23")}
    assert not stages["market_observations"].required and not stages["market_observations"].requires


def test_certified_history_discovers_only_the_requested_market(tmp_path):
    storage, work = tmp_path / "storage", tmp_path / "work"
    storage.mkdir()
    work.mkdir()
    artifact = work / "risk.json"
    artifact.write_text('{"intervals":[]}')
    info = {"asof": "2026-11-23", "market_data_asof": "2026-11-23", "market": "usa",
            "status": "SHADOW_CERTIFIED", "stages": {}}
    retain(storage, work, info, {"authority": {artifact}})
    assert list(certified_artifacts(storage, "usa", ["2026-11-23"], "risk.json")) == [{"intervals": []}]
    assert list(certified_artifacts(storage, "india", ["2026-11-23"], "risk.json")) == []


def test_both_market_invocation_continues_after_first_market_failure(tmp_path, monkeypatch):
    attempted = []

    def run(root, storage, market, *, force):
        attempted.append((market, force))
        if market == "india":
            raise OSError("fixture outage")
        return True

    monkeypatch.setattr("scripts.aegis_shadow.daily._run_market", run)
    assert run_daily(tmp_path, ("india", "usa"), force=True) == 1
    assert attempted == [("india", True), ("usa", True)]


def test_refresh_cache_checks_both_upstream_identity_and_private_outputs(tmp_path):
    key = {"source": "before", "session": "2026-11-23"}
    checksums = {"prices.parquet": "a"}
    receipt = tmp_path / "cache.json"
    seal_prices(receipt, key, lambda: checksums)
    assert reuse_prices(receipt, key, lambda: checksums, None)
    assert not reuse_prices(receipt, dict(key, source="after"), lambda: checksums, None)
    assert not reuse_prices(receipt, key, lambda: {"prices.parquet": "b"}, None)


@pytest.mark.parametrize("market", ["india", "usa"])
def test_recovery_targeted_fill_requires_the_approved_close_digest(tmp_path, monkeypatch, market):
    pytest.importorskip("pandas")
    session = "2026-11-23"
    closes = {session: 9.5}
    payload = json.dumps({"market": market, "ticker": "ABC", "price_basis": "raw", "closes": closes},
                         sort_keys=True, separators=(",", ":")).encode()
    source = {"price_basis": "raw", "closes_sha256": hashlib.sha256(payload).hexdigest(),
              "provider": {"name": "yahoo", "symbol": "ABC", "auto_adjust": False}}
    monkeypatch.setattr("scripts.aegis_shadow.recover_daily._targeted_closes", lambda _, days: closes)
    position = {"bar_source": source, "bars": {}}
    _complete_bars(tmp_path, market, position, "ABC", [session], acquire=True)
    assert position["bars"] == {session: {"close": 9.5, "price_basis": "raw"}}
    rejected = {"bar_source": dict(source, closes_sha256="0" * 64), "bars": {}}
    _complete_bars(tmp_path, market, rejected, "ABC", [session], acquire=True)
    assert rejected["bars"] == {}


def test_index_candidate_is_optional_and_advisory():
    document = {"schema": "aegis.shadow.index_proposal.v1", "market": "india", "index": "Example",
                "source": "fixture", "version": "1", "available_on": "2026-11-23", "members": ["ABC", "XYZ"]}
    assert candidate(document, "2026-11-23")["classification"] == "ADVISORY_MEMBERSHIP_PROPOSAL"
    with pytest.raises(ValueError):
        candidate(document, "2026-11-22")
    with pytest.raises(ValueError):
        candidate(dict(document, members=["ABC", "ABC"]), "2026-11-23")


def test_simulator_gap_carries_book_with_marks_and_without_trades():
    book = {"schema": "aegis.shadow.simulator_book.v1", "market": "usa", "session": "2026-10-01",
            "ending_cash": 50, "ending_shares": {"ABC": 2}, "ending_marks": {"ABC": 10},
            "ending_cost_basis": {"ABC": 9}, "ending_episodes": {}, "ending_sectors": {}}
    marks = {"2026-10-01": 10, "2026-10-02": 12, "2026-10-05": 11}
    closing = roll_opening(book, "usa", "2026-10-05", "2026-10-06", lambda _, day: marks[day],
                           recovered_sessions=["2026-10-02", "2026-10-05"])
    assert closing["cash"] == 50 and closing["shares"] == {"ABC": 2}
    assert closing["opening_prices"] == {"ABC": 11}
    assert closing["gap_marks"] == {"2026-10-02": {"ABC": 12}, "2026-10-05": {"ABC": 11}}
    with pytest.raises(ValueError):
        roll_opening(book, "usa", "2026-10-05", "2026-10-06", lambda _, day: marks[day])
