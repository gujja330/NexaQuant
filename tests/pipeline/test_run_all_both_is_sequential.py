"""CEO 2026-12-03 · `--market both` runs India, then USA, each as its own complete run.

The combined mode published once, at the end, only if every market passed:
USA graded India's freshly rebuilt shared context as the stale prism/ copy,
blocked, and India's good run was then neither published nor sent.
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("aegis_run_all_t", ROOT / "scripts" / "aegis_run_all.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(monkeypatch, argv, codes):
    mod = _load()
    calls = []

    def fake_call(cmd, cwd=None):
        calls.append(cmd)
        return codes[len(calls) - 1]

    monkeypatch.setattr(mod.subprocess, "call", fake_call)
    monkeypatch.setattr(sys, "argv", ["aegis_run_all.py", *argv])
    return mod.main(), calls


def test_both_runs_india_then_usa_as_separate_runs(monkeypatch):
    rc, calls = _run(monkeypatch, ["--market", "both", "--no-send"], [0, 0])
    assert rc == 0
    assert [c[c.index("--market") + 1] for c in calls] == ["india", "usa"]
    assert all("--no-send" in c and "both" not in c for c in calls)


def test_usa_still_runs_when_india_fails_and_the_result_reports_failure(monkeypatch):
    rc, calls = _run(monkeypatch, ["--market=both"], [1, 0])
    assert rc == 1 and len(calls) == 2
    assert calls[1][-1] == "--market=usa" or "--market=usa" in calls[1]
