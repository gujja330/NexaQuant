"""Validate an India index proposal for review in the private daily report."""
from datetime import date
import json
from pathlib import Path
import re

from scripts.aegis_local_state import contained, digest
from scripts.aegis_shadow.pipeline import _atomic, _json


def candidate(document, session):
    if (document.get("schema"), document.get("market")) != ("aegis.shadow.index_proposal.v1", "india"):
        raise ValueError("invalid India index proposal identity")
    known = date.fromisoformat(document["available_on"])
    if known > date.fromisoformat(session) or not all(document.get(key) for key in ("index", "source", "version")):
        raise ValueError("India index proposal lacks timely source evidence")
    symbols = document["members"]
    if (not isinstance(symbols, list) or not symbols or not all(
            isinstance(symbol, str) and re.fullmatch(r"[A-Z0-9&_.-]+", symbol) for symbol in symbols)
            or len(set(symbols)) != len(symbols)):
        raise ValueError("India index proposal has invalid or duplicate members")
    return {"classification": "ADVISORY_MEMBERSHIP_PROPOSAL", "index": document["index"], "source": document["source"],
            "version": document["version"], "available_on": known.isoformat(), "members": sorted(symbols)}


def emit(context):
    path = contained(context["storage"], Path("inputs/india/index_proposal.json"))
    if not path.is_file():
        return "RESEARCH_INSUFFICIENT_EVIDENCE"
    result = candidate(_json(path), context["session"])
    result.update(sha256=digest(path), session=context["session"])
    folder = contained(context["work"], Path("reports/context"))
    folder.mkdir(parents=True, exist_ok=True)
    _atomic(folder, "shadow_index_proposal_india.json", json.dumps(result, sort_keys=True).encode())
