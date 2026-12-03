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
    n = seed_prices(storage, workspace, scope, asof, own)
    if n:
        reused.append((f"price_bars({n})", "earlier attempts today"))
    return reused


PRICE_DIRS = {"india": "data/raw/india", "usa": "usa/data/raw/us"}


def _session(scope: str):
    from datetime import datetime, timezone
    if scope == "india":
        from scripts.check_data_freshness import completed_nse_session
        return completed_nse_session()          # honours the run's pinned session
    from backend.research.evidence.trading_calendars import completed_nyse_session
    return completed_nyse_session(datetime.now(timezone.utc))


def _extends(prior, mine) -> bool:
    """prior = mine + later sessions, with every shared row identical."""
    if mine is None or mine.empty:
        return False
    if not (prior.index.is_unique and prior.index.is_monotonic_increasing):
        return False
    if prior.index.max() <= mine.index.max() or list(prior.columns) != list(mine.columns):
        return False
    head = prior.loc[prior.index <= mine.index.max()]
    return len(head) == len(mine) and head.index.equals(mine.index) and head.equals(mine)


def seed_prices(storage: Path, workspace: Path, scope: str, asof: str, own: str) -> int:
    """Carry daily bars an earlier attempt today already downloaded.

    CEO 2026-12-03 (five reruns in a day): a failed attempt publishes nothing,
    so each rerun downloaded every ticker again. A file is taken only when it
    extends this run's saved history unchanged and ends no later than the
    completed session this run uses; anything else is left for the refresh."""
    import pandas as pd
    rel = PRICE_DIRS.get(scope)
    if not rel:
        return 0
    try:
        session = pd.Timestamp(_session(scope))
    except Exception:
        return 0
    done = set()
    for prior in _prior_attempts(storage, scope, asof, own):
        for src in sorted((prior / "work" / rel).glob("*_D1.parquet")):
            if src.name in done:
                continue
            dst = workspace / rel / src.name
            try:
                theirs = pd.read_parquet(src)
                if theirs.empty or pd.Timestamp(theirs.index.max()) > session:
                    continue
                mine = pd.read_parquet(dst) if dst.is_file() else None
                if not _extends(theirs, mine):
                    continue
            except Exception:
                continue
            tmp = dst.with_suffix(".reuse.tmp")
            shutil.copy2(src, tmp)
            tmp.replace(dst)
            done.add(src.name)
    return len(done)
