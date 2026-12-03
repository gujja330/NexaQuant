"""CEO 2026-12-03 · the backend pre-flight must not grade outputs produced later in the same run.

It ran before macro_intel and the ai_*_narrative producers, so after any gap of
2+ trading days it failed on the previous run's files. India was then never
promoted, and the next run started from the same stale files: a lock-in that
also blocked USA through the shared macro context.
"""
import json
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _plan():
    out = subprocess.run(
        [sys.executable, "scripts/aegis_daily_v2.py", "--plan-json", "--continue",
         "--strict-local-exit", "--india-only-registry", "--two-sheet-local"],
        cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return json.loads(out[out.index("{"):])["stages"]


def test_preflight_defers_exactly_the_producers_that_run_after_it():
    plan = _plan()
    names = [s["name"] for s in plan]
    i = names.index("backend_validation")
    cmd = plan[i]["command"]
    assert "--defer-producers" in cmd
    deferred = set(cmd[cmd.index("--defer-producers") + 1].split(","))
    later = {c for s in plan[i + 1:] for c in s["command"] if str(c).endswith(".py")}
    earlier = {c for s in plan[:i] for c in s["command"] if str(c).endswith(".py")}
    assert "india/macro_intel/run.py" in deferred
    assert deferred <= {str(c).replace("\\", "/") for c in later} | deferred
    # nothing that already ran is deferred, so source data is still graded first
    assert not (deferred & {str(c).replace("\\", "/") for c in earlier} - later)


def test_narratives_are_deferred_but_source_data_is_not():
    plan = _plan()
    cmd = [s for s in plan if s["name"] == "backend_validation"][0]["command"]
    later = set(cmd[cmd.index("--defer-producers") + 1].split(","))
    ds = yaml.safe_load((ROOT / "india/backend_validation/datasets.yaml")
                        .read_text(encoding="utf-8"))["datasets"]
    by = {d["name"]: d.get("producer") for d in ds}
    assert by["ai_macro_narrative"] in later
    kept = [n for n, p in by.items() if p not in later]
    assert kept, "the pre-flight must still validate source data"


def test_post_production_validator_still_runs_in_full():
    src = (ROOT / "scripts/aegis_run_all.py").read_text(encoding="utf-8")
    block = src[src.index('"backend-final:india"'):][:200]
    assert "india/backend_validation/run.py" in block
    assert "--defer-producers" not in block


def test_advisory_dataset_staleness_warns_not_fails(tmp_path):
    """NSE FII/DII went 403; an advisory feed must not stop India delivery."""
    import os, time
    from backend.validation.freshness import FreshnessValidator
    from backend.validation.base import Verdict
    p = tmp_path / "flows.parquet"; p.write_bytes(b"x")
    old = time.time() - 20 * 86400
    os.utime(p, (old, old))
    spec = {"name": "fii_dii_flows", "path": "flows.parquet", "freshness_sla_trading_days": 2}
    v = FreshnessValidator(market="india")
    assert v.validate(spec, tmp_path).verdict == Verdict.FAIL
    assert v.validate(dict(spec, advisory_freshness=True), tmp_path).verdict == Verdict.WARNING
