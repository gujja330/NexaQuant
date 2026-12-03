"""Same-session reuse of provider downloads across run attempts.

CEO 2026-12-03 (idea taken from the retired _new pipeline): every attempt
starts from a fresh copy of prism/. When an attempt fails, nothing is
published, so a same-day rerun started again from the old copies and
re-downloaded everything - about 1,100 of USA's 1,670 seconds are slow
provider ingests (earnings, fundamentals, corporate actions, 13F, insider).

A download is reused only when ALL of these hold:
  * it comes from an earlier attempt for the SAME market and SAME as-of date
  * that attempt's own orchestrator history records the step as SUCCESS
  * every file the step declares is present there, within the step's own
    staleness_skip_hours window, and newer than the copy in prism/
Steps, outputs and windows are read from the orchestrators' STEPS tables
(scripts/aegis_daily_v2.py, usa/scripts/usa_daily.py), never listed here.
Only opt-in ingest steps qualify; decisions are always recomputed.
"""
from __future__ import annotations

import ast
import json
import shutil
import time
from pathlib import Path

ORCHESTRATORS = {
    "india": ("scripts/aegis_daily_v2.py", "reports/aegis_daily_v2_history.jsonl"),
    "usa": ("usa/scripts/usa_daily.py", "usa/reports/usa_daily_history.jsonl"),
}
OK = {"SUCCESS", "SUCCESS_CACHED"}


def reusable_steps(root: Path, scope: str) -> dict:
    """{step: (hours, [produces])} for steps that opt in to staleness reuse."""
    spec = ORCHESTRATORS.get(scope)
    if not spec:
        return {}
    tree = ast.parse((Path(root) / spec[0]).read_text(encoding="utf-8"))
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "STEPS" for t in node.targets):
            for item in getattr(node.value, "elts", []):
                if not isinstance(item, ast.Dict):
                    continue
                d = {}
                for k, v in zip(item.keys, item.values):
                    if isinstance(k, ast.Constant) and k.value in ("name", "produces", "staleness_skip_hours"):
                        try:
                            d[k.value] = ast.literal_eval(v)
                        except Exception:
                            pass
                if d.get("name") and d.get("staleness_skip_hours") and d.get("produces"):
                    out[d["name"]] = (float(d["staleness_skip_hours"]), list(d["produces"]))
    return out


def _succeeded(workspace: Path, scope: str) -> set:
    p = workspace / ORCHESTRATORS[scope][1]
    try:
        last = json.loads(p.read_text(encoding="utf-8").strip().splitlines()[-1])
    except Exception:
        return set()
    steps = next((v for v in last.values() if isinstance(v, list)), [])
    return {s.get("name") for s in steps if isinstance(s, dict) and s.get("verdict") in OK}


def _prior_attempts(storage: Path, scope: str, asof: str, own: str) -> list:
    found = []
    for folder in Path(storage).glob(f"*-{scope}-*"):
        if folder.name == own or not (folder / "work").is_dir():
            continue
        try:
            meta = json.loads((folder / "attempt.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        if meta.get("asof") == asof and meta.get("scope") == scope:
            found.append(folder)
    return sorted(found, key=lambda f: f.name, reverse=True)      # newest first


def seed(root: Path, storage: Path, workspace: Path, scope: str, asof: str, own: str) -> list:
    """Copy qualifying same-session downloads into `workspace`. Returns [(step, attempt)]."""
    steps = reusable_steps(root, scope)
    if not steps:
        return []
    now, reused = time.time(), []
    for prior in _prior_attempts(storage, scope, asof, own):
        ok = _succeeded(prior / "work", scope)
        for name, (hours, produces) in list(steps.items()):
            if name not in ok:
                continue
            src = [prior / "work" / rel for rel in produces]
            dst = [workspace / rel for rel in produces]
            if not all(s.is_file() and now - s.stat().st_mtime < hours * 3600 for s in src):
                continue
            if all(d.is_file() and d.stat().st_mtime >= s.stat().st_mtime for s, d in zip(src, dst)):
                continue                      # prism/ already has these or newer
            for s, d in zip(src, dst):
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(s, d)            # keeps the fetch time for the skip check
            reused.append((name, prior.name))
            del steps[name]                   # newest qualifying attempt wins
    return reused
