"""Skip a pipeline step on a same-day rerun when nothing it read has changed.

CEO 2026-12-03 (about ten reruns in one day, each recomputing ~25 minutes of
work that a failure late in the run had not invalidated).

How it decides - from evidence, never from a list of step names:
  * A step runs with a recorder (_memo_trace/sitecustomize.py, Python's audit
    hook): every run-folder file it READ, hashed at the moment of reading
    (its own compiled code included), every folder it LISTED, and every file
    it wrote, renamed or deleted.
  * Never reused: a step that used the network, wrote outside its run folder,
    ran a non-Python program, removed folders, failed, or whose recorder did
    not report.
  * On a later attempt of the SAME market and SAME as-of day, the step is
    skipped only if every recorded read and listing is byte-identical; its
    outputs are then restored exactly as they were written.
Only active inside run copies (.aegis-local/<run>/work). AEGIS_NO_MEMO=1 turns
it off. Saved results live in .aegis-local/memo/<scope>-<asof>/ and go with
the next day's cleanup.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TRACER = Path(__file__).resolve().parent / "_memo_trace"
_KEY_ENV = ("AEGIS_NSE_SESSION",)


def context(workspace: Path):
    """(storage, scope, asof) when `workspace` is a run copy, else None."""
    ws = Path(workspace).resolve()
    if os.environ.get("AEGIS_NO_MEMO") == "1" or ws.name != "work" or ws.parent.parent.name != ".aegis-local":
        return None
    try:
        meta = json.loads((ws.parent / "attempt.json").read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    scope, asof = meta.get("scope"), meta.get("asof")
    if not scope or not asof:
        return None
    return ws.parent.parent, scope, asof


def _sha_file(p: Path):
    if not p.is_file():
        return None
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _listing(p: Path):
    try:
        return hashlib.sha256("\n".join(sorted(os.listdir(p))).encode()).hexdigest()
    except FileNotFoundError:
        return None
    except Exception:
        return "?"


def _key(cmd: list, workspace: Path) -> str:
    ws = str(Path(workspace).resolve())
    argv = [str(c).replace(ws, "<ws>") for c in cmd[1:]]       # interpreter path excluded
    env = {k: os.environ.get(k) for k in _KEY_ENV}
    return hashlib.sha256(json.dumps([argv, env, sys.version], sort_keys=True).encode()).hexdigest()[:20]


def _day_dir(storage: Path, scope: str, asof: str) -> Path:
    return Path(storage) / "memo" / f"{scope}-{asof}"


def lookup(cmd: list, workspace: Path):
    """Restore a matching earlier result. Returns (stdout, source_run) or None."""
    ctx = context(workspace)
    if not ctx:
        return None
    storage, scope, asof = ctx
    folder = _day_dir(storage, scope, asof) / _key(cmd, workspace)
    ws = Path(workspace)
    for rec_path in sorted(folder.glob("*.json"), reverse=True):
        try:
            rec = json.loads(rec_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if any(_sha_file(ws / rel) != sha for rel, sha in rec["reads"].items()):
            continue
        if any(_listing(ws / rel if rel else ws) != h for rel, h in rec["dirs"].items()):
            continue
        blobs = _day_dir(storage, scope, asof) / "blobs"
        if not all((blobs / sha).is_file() for sha in rec["outputs"].values()):
            continue
        for rel, sha in rec["outputs"].items():
            dst = ws / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".memo.tmp")
            shutil.copyfile(blobs / sha, tmp)            # fresh mtime: produced now
            os.replace(tmp, dst)
        for rel in rec["deleted"]:
            (ws / rel).unlink(missing_ok=True)
        return rec.get("stdout", ""), rec.get("run", "")
    return None


def run(cmd: list, *, cwd: Path, **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run with recording, or a restored result. The returned
    object has `.memo` = source run id when restored, else None."""
    parent = os.environ.get("AEGIS_MEMO_TRACE")
    if parent:
        # Running inside a recorded stage (an orchestrator stage of
        # aegis_run_all): that stage's own recording cannot see what these
        # child steps read, so it must never be reused as a whole.
        try:
            Path(parent).mkdir(parents=True, exist_ok=True)
            (Path(parent) / f"trace_nested_{os.getpid()}.json").write_text(json.dumps(
                {"reads": {}, "writes": [], "deleted": [], "dirs": {}, "flags": ["nested_memo"]}),
                encoding="utf-8")
        except Exception:
            pass
    hit = lookup(cmd, cwd)
    if hit is not None:
        stdout, source = hit
        r = subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        r.memo = source or "earlier run"
        return r
    ctx = context(cwd)
    if not ctx:
        r = subprocess.run(cmd, cwd=str(cwd), **kwargs)
        r.memo = None
        return r
    trace = Path(tempfile.mkdtemp(prefix="aegis_memo_"))
    env = dict(kwargs.pop("env", None) or os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(TRACER)] + [p for p in [env.get("PYTHONPATH")] if p])
    env["AEGIS_MEMO_TRACE"] = str(trace)
    env["AEGIS_MEMO_ROOT"] = str(Path(cwd).resolve())
    try:
        r = subprocess.run(cmd, cwd=str(cwd), env=env, **kwargs)
        r.memo = None
        if r.returncode == 0:
            try:
                _record(cmd, Path(cwd), ctx, trace, r.stdout if isinstance(r.stdout, str) else "")
            except Exception:
                pass                                   # recording never affects the run
        return r
    finally:
        shutil.rmtree(trace, ignore_errors=True)


def _record(cmd, ws: Path, ctx, trace: Path, stdout: str) -> bool:
    storage, scope, asof = ctx
    traces = []
    for f in sorted(trace.glob("trace_*.json")):
        traces.append(json.loads(f.read_text(encoding="utf-8")))
    if not traces or any(t["flags"] for t in traces):
        return False
    reads, dirs, writes, deleted = {}, {}, set(), set()
    for t in traces:
        writes |= set(t["writes"])
        deleted |= set(t["deleted"])
        for rel, sha in t["reads"].items():
            reads.setdefault(rel, sha)
        for rel, h in t["dirs"].items():
            dirs.setdefault(rel, h)
    if "?" in reads.values() or "?" in dirs.values():
        return False
    day =_day_dir(storage, scope, asof)
    blobs = day / "blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    outputs = {}
    for rel in sorted(writes):
        p = ws / rel
        if not p.is_file():
            continue
        sha = _sha_file(p)
        if not (blobs / sha).is_file():
            shutil.copyfile(p, blobs / (sha + ".tmp"))
            os.replace(blobs / (sha + ".tmp"), blobs / sha)
        outputs[rel] = sha
    deleted = sorted(rel for rel in deleted if not (ws / rel).exists())
    folder = day / _key(cmd, ws)
    folder.mkdir(parents=True, exist_ok=True)
    rec = {"run": ws.parent.name, "recorded": time.strftime("%Y-%m-%dT%H:%M:%S"),
           "reads": reads, "dirs": dirs, "outputs": outputs, "deleted": deleted,
           "stdout": stdout[-200000:]}
    out = folder / f"{time.time_ns()}.json"
    out.with_suffix(".tmp").write_text(json.dumps(rec), encoding="utf-8")
    os.replace(out.with_suffix(".tmp"), out)
    return True


def prune(storage: Path, asof: str) -> int:
    """Remove saved results from other days."""
    n = 0
    for d in (Path(storage) / "memo").glob("*-*"):
        if d.is_dir() and not d.name.endswith(asof):
            shutil.rmtree(d, ignore_errors=True)
            n += 1
    return n
