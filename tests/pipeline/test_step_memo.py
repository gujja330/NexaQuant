"""CEO 2026-12-03: same-day reruns recomputed everything a late failure had
not invalidated. A step is reused only when every file it read and every
folder it listed is byte-identical; network steps are never reused."""
import json
import shutil
import sys

from backend.shared import step_memo

STEP = """
import pathlib, sys
src = pathlib.Path("data/in.txt").read_text()
names = sorted(p.name for p in pathlib.Path("data/many").iterdir())
pathlib.Path("out").mkdir(exist_ok=True)
pathlib.Path("out/result.txt").write_text(src.upper() + "|" + ",".join(names))
print("computed")
"""
NET = """
import socket
try:
    socket.create_connection(("127.0.0.1", 9), timeout=0.2)
except OSError:
    pass
open("out.txt", "w").write("x")
"""


def _attempt(storage, name, scope="india", asof="2026-12-03", seed=None):
    folder = storage / name
    ws = folder / "work"
    if seed is not None:
        shutil.copytree(seed, ws, ignore=shutil.ignore_patterns("out"))
    else:
        (ws / "data" / "many").mkdir(parents=True)
        (ws / "data" / "in.txt").write_text("hello")
        (ws / "data" / "many" / "a.csv").write_text("1")
        (ws / "step.py").write_text(STEP)
        (ws / "net.py").write_text(NET)
    (folder / "attempt.json").write_text(json.dumps({"scope": scope, "asof": asof}))
    return ws


def _run(ws, script="step.py"):
    return step_memo.run([sys.executable, script], cwd=ws, capture_output=True, text=True)


def test_unchanged_step_is_restored_not_rerun(tmp_path):
    storage = tmp_path / ".aegis-local"
    first = _attempt(storage, "20261203T080000Z-india-a")
    r1 = _run(first)
    assert r1.returncode == 0 and r1.memo is None and "computed" in r1.stdout
    second = _attempt(storage, "20261203T090000Z-india-b", seed=first)
    r2 = _run(second)
    assert r2.memo == "20261203T080000Z-india-a"
    assert (second / "out" / "result.txt").read_text() == "HELLO|a.csv"


def test_changed_input_or_new_file_in_listed_folder_forces_a_real_run(tmp_path):
    storage = tmp_path / ".aegis-local"
    first = _attempt(storage, "20261203T080000Z-india-a")
    _run(first)
    second = _attempt(storage, "20261203T090000Z-india-b", seed=first)
    (second / "data" / "in.txt").write_text("changed")
    assert _run(second).memo is None
    assert (second / "out" / "result.txt").read_text() == "CHANGED|a.csv"
    third = _attempt(storage, "20261203T100000Z-india-c", seed=first)
    (third / "data" / "many" / "b.csv").write_text("2")
    assert _run(third).memo is None
    assert (third / "out" / "result.txt").read_text() == "HELLO|a.csv,b.csv"


def test_other_day_other_market_and_network_steps_are_never_reused(tmp_path):
    storage = tmp_path / ".aegis-local"
    first = _attempt(storage, "20261203T080000Z-india-a")
    _run(first)
    assert _run(_attempt(storage, "20261204T080000Z-india-b", asof="2026-12-04", seed=first)).memo is None
    assert _run(_attempt(storage, "20261203T090000Z-usa-c", scope="usa", seed=first)).memo is None
    _run(first, "net.py")
    assert _run(_attempt(storage, "20261203T110000Z-india-d", seed=first), "net.py").memo is None


def test_outside_a_run_copy_it_is_plain_subprocess(tmp_path):
    (tmp_path / "s.py").write_text("print('hi')")
    r = step_memo.run([sys.executable, "s.py"], cwd=tmp_path, capture_output=True, text=True)
    assert r.memo is None and "hi" in r.stdout
    assert not (tmp_path / "memo").exists()


def test_prune_keeps_only_today(tmp_path):
    (tmp_path / "memo" / "india-2026-12-02").mkdir(parents=True)
    (tmp_path / "memo" / "india-2026-12-03").mkdir(parents=True)
    assert step_memo.prune(tmp_path, "2026-12-03") == 1
    assert (tmp_path / "memo" / "india-2026-12-03").exists()


ORCH = """
import subprocess, sys, pathlib
from backend.shared.step_memo import run
run([sys.executable, "step.py"], cwd=pathlib.Path.cwd(), capture_output=True, text=True)
"""


def test_a_stage_running_reuse_inside_itself_is_never_reused_whole(tmp_path):
    """The outer recording cannot see its inner steps' reads."""
    import os
    from pathlib import Path
    storage = tmp_path / ".aegis-local"
    first = _attempt(storage, "20261203T080000Z-india-a")
    (first / "orch.py").write_text(ORCH)
    env = dict(os.environ, PYTHONPATH=str(Path(step_memo.__file__).resolve().parents[2]))
    r = step_memo.run([sys.executable, "orch.py"], cwd=first, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    second = _attempt(storage, "20261203T090000Z-india-b", seed=first)
    r2 = step_memo.run([sys.executable, "orch.py"], cwd=second, env=env, capture_output=True, text=True)
    assert r2.memo is None                                   # whole stage re-ran ...
    assert (second / "out" / "result.txt").read_text() == "HELLO|a.csv"   # ... inner step reused
