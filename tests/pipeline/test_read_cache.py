"""CEO 2026-12-03: the workbook stage re-read unchanged files thousands of
times. Cached reads must be indistinguishable from fresh ones."""
import json
import os
import time

import pandas as pd


def test_parquet_cache_returns_independent_copies_and_sees_rewrites(tmp_path):
    from backend.shared import read_cache
    read_cache.install()
    p = tmp_path / "x.parquet"
    pd.DataFrame({"close": [1.0, 2.0]}).to_parquet(p)
    a = pd.read_parquet(p)
    a.loc[0, "close"] = 99.0                      # a caller edits its copy
    assert pd.read_parquet(p)["close"].tolist() == [1.0, 2.0]
    time.sleep(0.01)
    pd.DataFrame({"close": [5.0]}).to_parquet(p)   # file rewritten mid-run
    assert pd.read_parquet(p)["close"].tolist() == [5.0]


def test_registry_cache_gives_fresh_objects_and_sees_appends(tmp_path):
    from backend.research import opportunity_registry as oreg
    p = oreg._registry_path(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    row = {"opportunity_id": "X1", "market": "usa", "runner": "R2", "ticker": "AAA",
           "created_date": "2026-12-01", "status": "ACTIVE", "ts_utc": "1"}
    p.write_text(json.dumps(row) + "\n", encoding="utf-8")
    a = oreg.load_all(tmp_path)
    a[("usa", "R2", "AAA")][0].status = "MUTATED"
    assert oreg.load_all(tmp_path)[("usa", "R2", "AAA")][0].status == "ACTIVE"
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(row, status="CLOSED", ts_utc="2")) + "\n")
    assert oreg.load_all(tmp_path)[("usa", "R2", "AAA")][0].status == "CLOSED"
