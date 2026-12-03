"""Dynamic exit EXECUTION is wired, switched off, and gated. CEO 2026-11-27.

Dry run on 2026-11-27 with the switch on: USA would close 53 positions
(10 volatility stops, 8 targets, 35 time exits); India 0, because its
replay calibration is NOT SUPPORTED.
"""
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
SRC = (_ROOT / "scripts" / "apply_dynamic_exits.py").read_text(encoding="utf-8")


def test_usa_executes_and_india_does_not():
    # CEO 2026-12-03 verbatim "override the sprint m lock": USA on, India off
    # (India's book study is NOT SUPPORTED).
    d = yaml.safe_load((_ROOT / "configs" / "opportunity_registry.yaml").read_text(encoding="utf-8"))
    assert d["risk_engine"]["exit_advisor"]["enforce"] == {"usa": True, "india": False}


def test_execution_also_requires_a_supported_calibration():
    assert '_dyn_enforce = bool((_ea_cfg.get("enforce") or {}).get(market.lower(), False)' in SRC
    assert 'and _dyn_cfg.get("enabled"))' in SRC


def test_it_only_fires_when_no_existing_exit_rule_did():
    assert "if event is None and _dyn_enforce:" in SRC


def test_closes_use_the_registry_in_the_exit_stage_before_the_lifecycle():
    run_all = (_ROOT / "scripts" / "aegis_run_all.py").read_text(encoding="utf-8")
    assert run_all.find('"dynamic-exits:usa"') < run_all.find('f"contract:{market}"')


def test_each_close_is_named_by_its_rule():
    for ev in ("EXIT_DYNAMIC_STOP", "EXIT_DYNAMIC_TARGET", "EXIT_DYNAMIC_TIME"):
        assert ev in SRC


# ── CEO 2026-12-03 · point-in-time evidence for every dynamic call ──
def test_a_dynamic_call_carries_the_evidence_it_used(monkeypatch):
    import numpy as np
    import pandas as pd
    from backend.research import exit_policy_replay as R
    from backend.risk import exit_advisor as ea

    idx = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-09-01", periods=60)]
    close = 100 * np.exp(np.cumsum(np.r_[np.tile([0.01, -0.01], 20), np.full(20, 0.02)]))
    df = pd.DataFrame({"open": close, "high": close, "low": close, "close": close}, index=idx)
    monkeypatch.setattr(R, "load_bars", lambda *a, **k: df)
    ed = idx[39]
    adv = ea._dynamic({"ticker": "X", "entry_price": float(close[39]),
                       "current_price": float(close[-1]), "entry_date": ed},
                      {"h": 10, "k_sl": 1.0, "k_tp": 1.0, "params_source": "test"},
                      _ROOT, "usa", idx[-1])
    ev = adv["evidence"]
    assert adv["exit_advice"] == ea.ADVICE_DYN_TP
    assert ev["sigma_window"][1] <= ed                 # volatility only from bars up to entry
    assert ev["entry_date"] == ed and ev["mark_session"] == idx[-1]
    assert ev["target"] < ev["mark"] and ev["params_source"] == "test"


def test_enforced_dynamic_closes_write_an_append_only_evidence_ledger():
    assert 'exit_evidence_{market.lower()}.jsonl' in SRC
    assert '_led.open("a"' in SRC                         # append, never rewrite
    assert "evidence={_rec['evidence_sha']}" in SRC       # registry reason links to it
    state = (_ROOT / "scripts" / "aegis_local_state.py").read_text(encoding="utf-8")
    assert '"exit_evidence_"' in state                    # publication may never drop it


def test_evidence_never_enters_the_workbook_row():
    src = (_ROOT / "backend" / "risk" / "exit_advisor.py").read_text(encoding="utf-8")
    assert '_ev = a.pop("evidence", None)' in src


def test_the_exit_stage_script_actually_compiles():
    # 2026-12-03: a shell edit put a raw newline inside a string literal; every
    # source-text test above still passed while the script could not run.
    compile(SRC, "apply_dynamic_exits.py", "exec")


def test_retired_runner_positions_are_closed_as_governed_exits():
    assert "EXIT_RUNNER_RETIRED" in SRC and '"action": "ENFORCED"' in SRC
    d = yaml.safe_load((_ROOT / "configs" / "opportunity_registry.yaml").read_text(encoding="utf-8"))
    assert d["risk_engine"]["exit_advisor"]["close_retired_runners"] is True


def test_summary_print_survives_retired_runner_decisions(monkeypatch, capsys):
    """2026-12-03 run: 83 closes decided, then the summary print raised
    KeyError('stop_price') on an EXIT_RUNNER_RETIRED row and failed the step."""
    import sys as _sys
    import scripts.apply_dynamic_exits as ade
    rows = [{"ticker": "SBIN", "event": "EXIT_RUNNER_RETIRED", "action": "ENFORCED",
             "current_price": None},
            {"ticker": "AAPL", "event": "EXIT_DYNAMIC_TIME", "current_price": 201.5,
             "stop_price": 190.0, "stop_source": "dynamic_risk_v2:atr"}]
    monkeypatch.setattr(ade, "apply_market", lambda *a, **k: {
        "mode": "enforce", "n_decisions": 2, "n_enforced": 2, "n_audit_only": 0,
        "decisions": rows})
    monkeypatch.setattr(_sys, "argv", ["x", "--market", "usa", "--enforce"])
    assert ade.main() == 0
    out = capsys.readouterr().out
    assert "EXIT_RUNNER_RETIRED" in out and "201.50" in out
