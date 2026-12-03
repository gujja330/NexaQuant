"""Reuse calculation outputs under audited private input and mutation contracts."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from scripts.aegis_local_state import contained, digest
from scripts.aegis_shadow.engine_checkpoint import workspace_entries
from scripts.aegis_shadow.evidence_archive import _object
from scripts.aegis_shadow.freshness import refresh_due
from scripts.aegis_shadow.pipeline import _atomic, _json
from scripts.aegis_shadow.stage_contracts import contract_for, input_files, source_matches


def mutation_state(work, memo):
    entries = workspace_entries(work, memo)
    return {name: (value, memo[Path(name)][0]) if value != "directory" else value
            for name, value in entries.items()}


def input_state(context, binding, *, observe_mutations=True):
    work = context["work"]
    contract = contract_for(binding, context["market"])
    if (contract is None or binding.command != contract.command or binding.outputs != contract.outputs
            or not source_matches(work, contract)):
        return None
    runtime = context["calculation_identity"]
    identity = {"schema": 2, "market": context["market"], "session": context["session"], "asof": context["asof"],
                "runtime": {key: runtime[key] for key in ("python", "packages")},
                "timezone": context["env"].get("TZ"), "stage": binding.name, "command": binding.command,
                "worker": digest(contained(work, Path("scripts/aegis_shadow/worker.py"))),
                "sources": contract.sources, "outputs": contract.outputs,
                "inputs": input_files(work, (*contract.inputs, *binding.inputs))}
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    entries = mutation_state(work, context.setdefault("calculation_hashes", {})) if observe_mutations else None
    return key, entries


def restore(cache, work, key, allowed, max_age, *, required=()):
    try:
        receipt = _json(contained(cache, Path(key + ".json")))
        if (not isinstance(receipt, dict) or receipt.get("key") != key or not isinstance(receipt.get("outputs"), dict)
                or not receipt["outputs"]
                or (required and set(receipt["outputs"]) != set(required))
                or refresh_due(max_age, receipt["recorded_utc"], datetime.now(timezone.utc))):
            return False
        copies = []
        for name, checksum in receipt["outputs"].items():
            if not allowed(name) or not isinstance(checksum, str) or len(checksum) != 64 or any(
                    c not in "0123456789abcdef" for c in checksum):
                return False
            source = contained(cache, Path("objects") / checksum[:2] / checksum)
            target = contained(work, Path(name))
            payload = source.read_bytes()
            if hashlib.sha256(payload).hexdigest() != checksum or (target.exists() and not target.is_file()):
                return False
            copies.append((payload, target))
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return False
    for payload, target in copies:
        target.parent.mkdir(parents=True, exist_ok=True)
        _atomic(target.parent, target.name, payload)
    return True


def save(cache, context, key, before, declared, *, track_mutations=False):
    work = context["work"]
    after = (mutation_state if track_mutations else workspace_entries)(work, context["calculation_hashes"])
    changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    files = {path.relative_to(work).as_posix(): path for path in declared}
    directories = {parent.as_posix() for name in files for parent in Path(name).parents}
    if not files or any(name not in files and not (name in directories and after.get(name) == "directory")
                        for name in changed):
        return
    outputs = {name: _object(cache, path) for name, path in files.items()}
    _atomic(cache, key + ".json", json.dumps({"key": key, "outputs": outputs,
             "recorded_utc": context["resume_origin"]}, sort_keys=True).encode())
