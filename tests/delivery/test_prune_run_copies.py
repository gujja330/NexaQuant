"""CEO 2026-12-03 · old run copies (.aegis-local/<run>/work) filled the C: drive."""
import json

from scripts.aegis_local_state import prune_workspaces


def _run(storage, name, asof, journal=None, status="failed"):
    f = storage / name
    (f / "work" / "data").mkdir(parents=True)
    (f / "work" / "data" / "x.bin").write_bytes(b"0" * 1000)
    scope = name.split("-")[1]
    (f / "attempt.json").write_text(json.dumps({"asof": asof, "status": status, "scope": scope}),
                                    encoding="utf-8")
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


def test_same_day_copy_goes_once_a_later_run_of_that_market_exists(tmp_path):
    """11 GB after ~10 reruns in one day: only the newest copy per market is
    needed (it already carries what reuse reads)."""
    first = _run(tmp_path, "20261203T080020Z-india-aaaa", "2026-12-03")
    second = _run(tmp_path, "20261203T112805Z-india-bbbb", "2026-12-03")
    usa = _run(tmp_path, "20261203T083337Z-usa-cccc", "2026-12-03")
    assert prune_workspaces(tmp_path, "2026-12-03") == (1, 1000)
    assert not (first / "work").exists() and (first / "attempt.json").exists()
    assert (second / "work").exists() and (usa / "work").exists()


def test_staged_india_run_stays_until_a_later_run_is_delivered(tmp_path):
    staged = _run(tmp_path, "20261203T080020Z-india-aaaa", "2026-12-03", status="completed")
    later = _run(tmp_path, "20261203T112805Z-india-bbbb", "2026-12-03", status="failed")
    assert prune_workspaces(tmp_path, "2026-12-03") == (0, 0)
    json.dump({"asof": "2026-12-03", "status": "delivered", "scope": "india"},
              open(later / "attempt.json", "w", encoding="utf-8"))
    assert prune_workspaces(tmp_path, "2026-12-03") == (1, 1000)
    assert not (staged / "work").exists()
