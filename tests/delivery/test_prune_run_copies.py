"""CEO 2026-12-03 · old run copies (.aegis-local/<run>/work) filled the C: drive."""
import json

from scripts.aegis_local_state import prune_workspaces


def _run(storage, name, asof, journal=None):
    f = storage / name
    (f / "work" / "data").mkdir(parents=True)
    (f / "work" / "data" / "x.bin").write_bytes(b"0" * 1000)
    (f / "attempt.json").write_text(json.dumps({"asof": asof, "status": "failed"}), encoding="utf-8")
    if journal:
        (f / "publication.json").write_text(json.dumps({"status": journal}), encoding="utf-8")
    return f


def test_old_copies_go_records_stay(tmp_path):
    old = _run(tmp_path, "20261127T061402Z-india-aaaa", "2026-11-27", journal="committed")
    n, freed = prune_workspaces(tmp_path, "2026-12-03")
    assert n == 1 and freed == 1000
    assert not (old / "work").exists()
    assert (old / "attempt.json").exists() and (old / "publication.json").exists()


def test_todays_copies_and_unfinished_publications_are_kept(tmp_path):
    today = _run(tmp_path, "20261203T080020Z-india-bbbb", "2026-12-03")
    pending = _run(tmp_path, "20261126T051853Z-india-cccc", "2026-11-26", journal="publishing")
    assert prune_workspaces(tmp_path, "2026-12-03") == (0, 0)
    assert (today / "work").exists() and (pending / "work").exists()
