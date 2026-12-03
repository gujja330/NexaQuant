"""AEGIS India · Backend Data Foundation Validator v1.0.

Sprint 1 · runs the shared backend/validation framework over India's
dataset registry (datasets.yaml). Emits:

  reports/backend_validation.json           — full result
  reports/backend_validation_summary.json   — compact summary
  reports/backend_validation_history.jsonl  — append-only ledger

Exit 0 unless verdict is FAIL. Verdict is consumed by scripts/aegis_ops_check.py.
"""
from __future__ import annotations

import io
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

try:
    import yaml
except ImportError:
    print("FATAL: PyYAML required. pip install pyyaml")
    sys.exit(1)


_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from backend.validation.pipeline import BackendValidationPipeline                      # noqa: E402


def main() -> int:
    t0 = time.time()
    print("=" * 72)
    print("  AEGIS INDIA · Backend Data Foundation Validator v1.0")
    print("=" * 72)

    registry_path = Path(__file__).parent / "datasets.yaml"
    cfg = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    datasets = cfg.get("datasets") or []

    # CEO 2026-12-03 · pre-flight scope. The daily orchestrator runs this
    # check BEFORE scoring (it guards source data), but ~20 registry entries
    # are produced LATER in that same run (macro_intel, the ai_*_narrative
    # files, ...). Graded early, they always carry the previous run's age:
    # after a 2+ trading-day gap the pre-flight failed, India was never
    # promoted, and the next run started from the same stale files - a
    # lock-in that blocked India and, through the shared macro context,
    # USA. The orchestrator names the producers still to run; their outputs
    # are deferred to the post-production check (backend-final:india), which
    # validates all datasets after they exist.
    if "--defer-producers" in sys.argv:
        raw = sys.argv[sys.argv.index("--defer-producers") + 1]
        later = {x.strip().replace("\\", "/") for x in raw.split(",") if x.strip()}
        deferred = [d["name"] for d in datasets
                    if str(d.get("producer") or "").replace("\\", "/") in later]
        datasets = [d for d in datasets if d["name"] not in deferred]
        print(f"  pre-flight: {len(deferred)} dataset(s) deferred to the "
              f"post-production check (produced later this run)")

    pipeline = BackendValidationPipeline(
        market="india", datasets=datasets, root=_ROOT,
    )
    full = pipeline.run()
    summary = pipeline.summary(full)

    reports_dir = _ROOT / "reports"
    reports_dir.mkdir(exist_ok=True)
    (reports_dir / "backend_validation.json").write_text(
        json.dumps(full, indent=2, default=str), encoding="utf-8")
    (reports_dir / "backend_validation_summary.json").write_text(
        json.dumps(summary, indent=2, default=str), encoding="utf-8")
    pipeline.append_history(summary, reports_dir / "backend_validation_history.jsonl")

    # ── Human-readable console output
    print(f"\n  datasets:     {full['n_datasets']}")
    print(f"  verdict:      {full['verdict']}")
    print(f"  confidence:   {full['confidence']:.3f}")
    print(f"  counts:       PASS={full['counts']['PASS']}  "
          f"WARN={full['counts']['WARNING']}  "
          f"FAIL={full['counts']['FAIL']}  "
          f"N/A={full['counts']['NOT_APPLICABLE']}")
    print(f"  elapsed:      {full['elapsed_s']}s")

    if summary["top_issues"]:
        print("\n  Top issues:")
        for iss in summary["top_issues"][:8]:
            print(f"    [{iss['severity']:8s}] {iss['dataset']:<30s} · "
                  f"{iss['validator']:<12s} · {iss['message'][:80]}")

    print(f"\n  written: reports/backend_validation{{.json,.summary.json,_history.jsonl}}")
    print(f"  total elapsed: {time.time() - t0:.2f}s")

    return 1 if full["verdict"] == "FAIL" else 0


if __name__ == "__main__":
    sys.exit(main())
