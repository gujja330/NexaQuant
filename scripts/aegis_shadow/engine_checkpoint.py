"""Durable clean-prefix resume for a single unpublished engine attempt."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

from scripts.aegis_local_state import contained, digest
from scripts.aegis_shadow.freshness import refresh_due
from scripts.aegis_shadow.pipeline import _atomic, _json

FILE = "engine-ready.json"
FIELDS = ("previous_session", "missed_sessions", "recovered_sessions", "recovered_events", "simulator_ready", "resume_origin")


def workspace_entries(work, memo=None):
    memo = {} if memo is None else memo
    entries = {}
    def entries_below_root():
        def walk_error(error):
            raise error

        for folder, directories, filenames in os.walk(work, onerror=walk_error, followlinks=False):
            directory = Path(folder)
            if directory == work and ".shadow-runtime" in directories:
                runtime = directory / ".shadow-runtime"
                if runtime.is_symlink() or getattr(runtime, "is_junction", lambda: False)():
                    raise ValueError("linked attempt runtime directory")
                directories.remove(".shadow-runtime")
            for name in sorted((*directories, *filenames)):
                path = directory / name
                if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                    raise ValueError(f"linked attempt artifact: {path.relative_to(work)}")
                yield path

    for path in entries_below_root():
        relative = path.relative_to(work)
        if path.is_dir():
            entries[relative.as_posix()] = "directory"
            continue
        stat = path.stat()
        if not path.is_file() or stat.st_nlink != 1:
            raise ValueError(f"non-private attempt artifact: {relative}")
        token = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        cached = memo.get(relative)
        value = cached[1] if cached and cached[0] == token else digest(path)
        after = path.stat()
        if token != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError(f"attempt artifact changed during checkpoint: {relative}")
        memo[relative] = (token, value)
        entries[relative.as_posix()] = value
    return entries


def workspace_identity(work, memo=None):
    return hashlib.sha256(json.dumps(workspace_entries(work, memo), sort_keys=True).encode()).hexdigest()


def seal(private, context, identity, results, memo):
    value = {"identity": identity, "workspace": context["work"].relative_to(private).as_posix(),
             "sha256": workspace_identity(context["work"], memo),
             "recorded_utc": context.get("resume_origin", datetime.now(timezone.utc).isoformat()),
             "stages": list(results.items()),
             "stage_context": {key: context[key] for key in FIELDS if key in context}}
    _atomic(private, FILE, json.dumps(value).encode())


def recover(private, identity, max_age):
    try:
        receipt = _json(contained(private, Path(FILE)))
        if (receipt["identity"] != identity or refresh_due(max_age, receipt["recorded_utc"], datetime.now(timezone.utc))):
            return None
        relative = Path(receipt["workspace"])
        if len(relative.parts) != 2 or relative.name != "work":
            return None
        work = contained(private, relative)
        if not work.is_dir() or workspace_identity(work) != receipt["sha256"]:
            return None
        stages = dict(receipt["stages"])
        if (len(stages) != len(receipt["stages"]) or any(result["status"] not in {
                "PASS", "RESEARCH_INSUFFICIENT_EVIDENCE"} for result in stages.values())):
            return None
        if not isinstance(receipt["stage_context"], dict) or receipt["stage_context"].keys() - set(FIELDS):
            return None
        return work, stages, receipt["stage_context"]
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None
