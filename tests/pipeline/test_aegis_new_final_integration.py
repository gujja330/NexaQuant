"""Prepared regressions for sealed resume and final source gates."""
from datetime import date, timedelta
import hashlib
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from scripts.aegis_local_state import digest
from scripts.aegis_shadow.calculation_cache import input_state, mutation_state, restore, save
from scripts.aegis_shadow.daily import Binding, _plan, _verify_history, _worker_env
from scripts.aegis_shadow import worker
from scripts.aegis_shadow.engine_checkpoint import recover, seal, workspace_entries
from scripts.aegis_shadow.pipeline import Stage, _execute
from scripts.aegis_shadow.calendar import exchange_calendar
from scripts.aegis_shadow.flow_evidence import verify_flow_output
from scripts.aegis_shadow.intelligence.integration import simulator_reference
from scripts.aegis_shadow.provider import install_http
from scripts.aegis_shadow.recover_daily import reconstruct_trailing
from scripts.aegis_shadow.sector_context import archive_rows
from scripts.aegis_shadow.simulated_orders import roll_opening, verify_gap_basis
from scripts.aegis_shadow.stage_contracts import Contract, contract_for
from scripts.aegis_shadow.workspace import PrivateAttempt


def test_sector_archive_keeps_other_current_indices_when_one_is_missing():
    pd = pytest.importorskip("pandas")
    names = {"financial": "Nifty Financial Services", "media": "Nifty Media", "health": "Nifty Healthcare Index"}
    frame = pd.DataFrame([
        {"Index Name": name, "Index Date": stamp, "Open Index Value": 100, "High Index Value": 104,
         "Low Index Value": 99, "Closing Index Value": 102}
        for name, stamp in [(names["media"], "27-11-2026"), (names["health"], "26-11-2026")]
    ])
    rows = list(archive_rows(frame, date(2026, 11, 27), names))
    assert [(key, prices["Close"]) for key, prices, _ in rows] == [("media", 102.0)]


def test_fii_successful_duplicate_is_distinct_from_success_exit_after_provider_failure(tmp_path):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    path, log = tmp_path / "fii.parquet", tmp_path / "worker.log"
    pd.DataFrame([{"date": "26-Nov-2026", "FII_net": 1.0, "DII_net": -2.0}]).to_parquet(path)
    calendar = exchange_calendar("india")
    log.write_text("  26-Nov-2026 already recorded.\n", encoding="utf-8")
    verify_flow_output(path, log, calendar, "2026-11-27", unchanged=True)
    log.write_text("  ! NSE fetch failed (URLError); skip.\n", encoding="utf-8")
    with pytest.raises(ValueError, match="verified duplicate"):
        verify_flow_output(path, log, calendar, "2026-11-27", unchanged=True)


def test_windows_worker_keeps_username_and_private_torch_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("USERNAME", "fixture-user")
    env = _worker_env(tmp_path)
    assert env["USERNAME"] == "fixture-user"
    assert Path(env["TORCHINDUCTOR_CACHE_DIR"]).parent == tmp_path / ".shadow-runtime"


def test_momentum_worker_does_not_put_research_directory_on_import_path(tmp_path, monkeypatch):
    stage = tmp_path / "backend/research/short_term_momentum.py"
    stage.parent.mkdir(parents=True)
    stage.touch()
    monkeypatch.setattr(worker, "_ROOT", tmp_path)
    monkeypatch.setattr(worker, "install_boundary", lambda _: None)
    monkeypatch.delenv("AEGIS_NEW_WORKER_CALENDAR", raising=False)
    monkeypatch.delenv("AEGIS_SHADOW_PRICE_PROVIDER", raising=False)
    monkeypatch.setattr(sys, "argv", ["worker.py", "backend/research/short_term_momentum.py", "--market", "usa"])
    monkeypatch.setattr(sys, "path", list(sys.path))
    def capture(path, *, run_name):
        assert Path(path) == stage
        assert str(stage.parent) not in sys.path
        assert sys.argv[1:] == ["--market", "usa"]

    monkeypatch.setattr(worker.runpy, "run_path", capture)
    worker.main()


def test_india_plan_separates_independent_work_and_gates_feature_inputs():
    bindings = {}
    stages = {stage.name: stage for stage in _plan(Path(__file__).resolve().parents[2], "india",
                                                  "2026-11-27", bindings=bindings)}
    assert bindings["sector_context"].command == ("-m", "scripts.aegis_shadow.sector_context")
    assert stages["learning_corpus"].requires == ("freshness",)
    assert stages["short_term_momentum_producer"].requires == ("freshness",)
    assert "market_intelligence" in stages["feature_store"].requires
    assert not stages["market_cap"].required
    assert "sector_context" in stages["certify"].requires


@pytest.mark.parametrize("market", ["india", "usa"])
def test_engine_restart_reuses_clean_prefix_but_rejects_partial_writes(tmp_path, market):
    work = tmp_path / "attempt" / "work"
    work.mkdir(parents=True)
    context = {"market": market, "work": work, "simulator_ready": "verified"}
    key = {"market": market, "session": "2026-11-23", "accepted_sha256": "parent"}
    report = work / "features.json"

    def produce(_):
        report.write_text("features", encoding="utf-8")

    def stop(_):
        raise TimeoutError("interrupted without writes")

    def save(results):
        if all(row["status"] == "PASS" for row in results.values()):
            seal(tmp_path, context, key, results, {})

    stages = (Stage("features", produce), Stage("consumer", stop, ("features",)))
    assert _execute(context, stages, checkpoint=save)["consumer"]["status"] == "FAIL"
    resumed_work, prior, metadata = recover(tmp_path, key, timedelta(hours=1))
    assert resumed_work == work
    assert list(prior) == ["features"] and metadata["simulator_ready"] == "verified"
    assert recover(tmp_path, dict(key, accepted_sha256="new"), None) is None
    report.write_text("partial write", encoding="utf-8")
    assert recover(tmp_path, key, None) is None


def test_calculation_cache_restores_only_declared_side_effects(tmp_path):
    work, cache = tmp_path / "work", tmp_path / "cache"
    work.mkdir()
    cache.mkdir()
    context = {"work": work, "calculation_hashes": {}, "resume_origin": "2026-11-23T12:00:00+00:00"}
    baseline = workspace_entries(work)
    output = work / "features.json"
    output.write_text("scored", encoding="utf-8")
    save(cache, context, "good", baseline, {output})
    output.unlink()
    assert restore(cache, work, "good", lambda path: path == "features.json", None)
    assert output.read_text() == "scored"
    (work / "unlisted-registry.json").write_text("mutation", encoding="utf-8")
    save(cache, context, "unsafe", baseline, {output})
    assert not restore(cache, work, "unsafe", lambda path: path == "features.json", None)


@pytest.mark.parametrize("market, stage", [("india", "short_term_momentum_producer"),
                                           ("usa", "short_term_momentum_producer_usa")])
def test_real_momentum_contract_is_market_scoped(market, stage):
    contract = contract_for(Binding(stage, ()), market)
    assert contract.command == ("backend/research/short_term_momentum.py", "--market", market)
    assert contract.outputs == (f"reports/research/short_term_momentum_{market}.json",)
    assert contract.inputs[0] == ("data/raw/india/*_D1.parquet" if market == "india" else "usa/data/raw/us/*_D1.parquet")
    assert contract_for(Binding("dynamic_exits", ()), market) is None
    assert contract_for(Binding("model_factory", ()), market) is None


def test_selective_key_tracks_declared_inputs_and_disables_changed_readers(tmp_path, monkeypatch):
    script = tmp_path / "engine.py"
    script.write_text("audited source", encoding="utf-8")
    worker = tmp_path / "scripts/aegis_shadow/worker.py"
    worker.parent.mkdir(parents=True)
    worker.write_text("worker", encoding="utf-8")
    prices = tmp_path / "prices"
    prices.mkdir()
    (prices / "A.csv").write_text("one", encoding="utf-8")
    binding = Binding("fixture", ("engine.py",), ("upstream.json",), ("output.json",))
    contract = Contract(binding.command, ("prices/*.csv", "optional.yaml"), binding.outputs,
                        (("engine.py", digest(script)),))
    monkeypatch.setattr("scripts.aegis_shadow.calculation_cache.contract_for", lambda *_: contract)
    context = {"work": tmp_path, "market": "india", "session": "2026-11-23", "asof": "2026-11-23", "env": {},
               "calculation_identity": {"python": "3.12", "packages": [], "live": {"unrelated": "old"}}}
    (tmp_path / "upstream.json").write_text("current", encoding="utf-8")
    def key():
        return input_state(context, binding, observe_mutations=False)

    baseline = key()
    (tmp_path / "unrelated.yaml").write_text("change", encoding="utf-8")
    context["calculation_identity"]["live"]["unrelated"] = "new"
    assert key() == baseline
    (tmp_path / "optional.yaml").write_text("now present", encoding="utf-8")
    assert key() != baseline
    before_upstream = key()
    (tmp_path / "upstream.json").write_text("new", encoding="utf-8")
    assert key() != before_upstream
    before_dataset = key()
    (prices / "B.csv").write_text("new membership", encoding="utf-8")
    assert key() != before_dataset
    script.write_text("changed surface", encoding="utf-8")
    assert key() is None


def test_corrupted_cache_and_same_bytes_undeclared_write_are_refused(tmp_path):
    work, cache = tmp_path / "work", tmp_path / "cache"
    work.mkdir()
    cache.mkdir()
    hidden = work / "state.json"
    hidden.write_text("unchanged bytes", encoding="utf-8")
    output = work / "output.json"
    context = {"work": work, "calculation_hashes": {}, "resume_origin": "2026-11-23T12:00:00+00:00"}
    before = mutation_state(work, context["calculation_hashes"])
    output.write_text("ready", encoding="utf-8")
    save(cache, context, "valid", before, {output}, track_mutations=True)
    checksum = hashlib.sha256(b"ready").hexdigest()
    (cache / "objects" / checksum[:2] / checksum).write_bytes(b"bad")
    output.unlink()
    assert not restore(cache, work, "valid", lambda name: name == "output.json", None)
    assert not output.exists()
    before = mutation_state(work, context["calculation_hashes"])
    stamp = hidden.stat()
    os.utime(hidden, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 10_000_000))
    output.write_text("different", encoding="utf-8")
    save(cache, context, "invalid", before, {output}, track_mutations=True)
    assert not (cache / "invalid.json").exists()


def test_resumed_history_uses_original_baseline_contract(tmp_path, monkeypatch):
    baseline = {Path("registry.jsonl"): "accepted"}
    after = {Path("registry.jsonl"): "updated"}
    observed = []
    monkeypatch.setattr("scripts.aegis_shadow.daily._files", lambda *_: after)
    monkeypatch.setattr("scripts.aegis_shadow.daily.Attempt.validate_history",
                        lambda proof, state: observed.append((proof.baseline, state)))
    context = {"work": tmp_path / "work", "baseline": tmp_path / "prior", "market": "usa",
               "engine_baseline_history": baseline}
    _verify_history(context)
    assert observed == [(baseline, after)]


def test_private_attempt_copies_lifecycle_but_not_publications_or_runtime_caches(tmp_path):
    source, storage = tmp_path / "accepted", tmp_path / "attempts"
    source.mkdir()
    storage.mkdir()
    for name in ("reports/context/canonical_lifecycle_usa.json", "reports/unified/india/published.xlsx",
                 ".shadow-runtime/cache.bin"):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"retained")
    attempt = PrivateAttempt(source, storage, "usa", "2026-11-27")
    assert (attempt.workspace / "reports/context/canonical_lifecycle_usa.json").read_bytes() == b"retained"
    assert not (attempt.workspace / "reports/unified").exists()
    assert not (attempt.workspace / ".shadow-runtime").exists()
    assert (source / "reports/unified/india/published.xlsx").exists()


def test_worker_rejects_an_external_alias_to_a_private_file(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    inside = work / "file.txt"
    inside.touch()
    alias = tmp_path / "legacy.txt"
    try:
        alias.symlink_to(inside)
    except OSError:
        pytest.skip("creating symlinks requires permission on this Windows host")
    worker.check_private_write_path(work.resolve(), inside)
    with pytest.raises(PermissionError, match="outside workspace"):
        worker.check_private_write_path(work.resolve(), alias)


def test_simulator_reference_uses_reconciled_holdings_and_rejects_wrong_session(tmp_path):
    from scripts.aegis_shadow.pipeline import _atomic
    from scripts.aegis_shadow.simulated_orders import BOOK
    import json

    book = {"schema": "aegis.shadow.simulator_book.v1", "market": "usa", "session": "2026-11-27",
            "ending_equity": 200, "ending_cash": 50, "ending_shares": {"ABC": 3}, "ending_marks": {"ABC": 50}}
    _atomic(tmp_path, BOOK.name, json.dumps(book).encode())
    checksum = digest(tmp_path / BOOK)
    assert simulator_reference(tmp_path, "usa", "2026-11-27", checksum)[1] == [{"ticker": "ABC", "weight": .75}]
    assert simulator_reference(tmp_path, "usa", "2026-11-27", "wrong") is None
    with pytest.raises(ValueError, match="market, session"):
        simulator_reference(tmp_path, "usa", "2026-11-26", checksum)


@pytest.mark.parametrize("market", ["india", "usa"])
def test_trailing_rebuild_is_causal_and_requires_exact_policy_and_ohlcv(tmp_path, market):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    pytest.importorskip("yaml")
    folder = tmp_path / ("data/raw/india" if market == "india" else "usa/data/raw/us")
    folder.mkdir(parents=True)
    path = folder / "ABC_D1.parquet"
    index = pd.bdate_range("2026-09-01", periods=18)
    prices = pd.Series(range(100, 118), index=index)
    pd.DataFrame({"close": prices, "high": prices + 1, "low": prices - 1}).to_parquet(path)
    config = tmp_path / "configs/opportunity_registry.yaml"
    config.parent.mkdir()
    config.write_text("risk_engine:\n  high_vol_atr_pct: 50\n  high_vol_scale: 2\n"
                      "  atr_multiplier: 2\n  trailing_lift_min_pct: 1\n"
                      "  monotonic_stops: {india: true, usa: true}\n", encoding="utf-8")
    dates = [day.date().isoformat() for day in index[-2:]]
    position = {"levels": {day: {"stop": 90, "price_basis": "reviewed", "revision_id": "r1"} for day in dates},
                "bars": {day: {"close": float(prices.loc[day]), "price_basis": "reviewed"} for day in dates}}
    rules = {day: {"method": "AUTHORIZED_ATR_V1", "policy_sha256": digest(config),
                   "ohlcv_sha256": digest(path)} for day in dates}
    episode = SimpleNamespace(ticker="ABC", created_date=index[0].date().isoformat())
    reconstruct_trailing(tmp_path, market, episode, dates, position, rules)
    first, second = (position["levels"][day] for day in dates)
    assert first["stop"] == 90
    assert second["stop"] == first["next_stop_proposal"]
    assert second["generated_from_session"] == dates[0]
    rules[dates[0]]["ohlcv_sha256"] = "different"
    with pytest.raises(ValueError, match="OHLCV"):
        reconstruct_trailing(tmp_path, market, episode, dates, position, rules)


def test_http_outage_does_not_open_other_provider_gate(monkeypatch):
    from urllib import request

    requests = pytest.importorskip("requests")
    original_open = request.urlopen
    calls = []

    def send(session, method, url, **options):
        calls.append((url, options["timeout"]))
        return SimpleNamespace(status_code=503 if "failed.example" in url else 200)

    monkeypatch.setattr(request, "urlopen", original_open)
    monkeypatch.setattr(requests.Session, "request", send)
    circuits = install_http({"attempts": 1, "timeout_seconds": 4, "failure_threshold": 1,
                             "cooldown_seconds": 60, "backoff_seconds": 0})
    client = requests.Session()
    assert client.get("https://failed.example", timeout=(10, 20)).status_code == 503
    with pytest.raises(requests.ConnectionError):
        client.get("https://failed.example")
    assert client.get("https://ready.example").status_code == 200
    assert len(calls) == 2 and calls[0][1] == (4, 4)
    assert circuits["failed.example"].counts["CIRCUIT_OPEN"] == 1


@pytest.mark.parametrize("market", ["india", "usa"])
def test_reviewed_split_carries_cost_basis_without_historical_fill(tmp_path, market):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    folder = tmp_path / ("data/raw/india" if market == "india" else "usa/data/raw/us")
    folder.mkdir(parents=True)
    past, missed, current = "2026-10-01", "2026-10-02", "2026-10-05"
    path = folder / "corporate_actions.parquet"
    pd.DataFrame([{"ticker": "ABC", "action_date": current, "split_ratio": 2.0}]).to_parquet(path)
    with pytest.raises(ValueError, match="split reconciliation"):
        verify_gap_basis(tmp_path, market, {"ABC": 2}, past, current)
    authority = {"schema": "aegis.shadow.simulator_splits.v1", "market": market, "price_basis": "UNADJUSTED",
                 "source": "reviewed fixture", "actions_sha256": digest(path),
                 "splits": [{"session": current, "ticker": "ABC", "ratio": 2.0}]}
    splits = verify_gap_basis(tmp_path, market, {"ABC": 2}, past, current, authority)
    book = {"schema": "aegis.shadow.simulator_book.v1", "market": market, "session": past,
            "ending_cash": 50, "ending_shares": {"ABC": 2}, "ending_marks": {"ABC": 100},
            "ending_cost_basis": {"ABC": 90}, "ending_episodes": {}, "ending_sectors": {}}
    opening = roll_opening(book, market, missed, current, lambda _, day: {past: 100, missed: 110}[day],
                           recovered_sessions=[missed], splits=splits)
    assert opening["shares"] == {"ABC": 4} and opening["cost_basis"] == {"ABC": 45}
    assert opening["opening_prices"] == {"ABC": 55} and opening["cash"] == 50
    assert opening["gap_marks"] == {missed: {"ABC": 110}}
