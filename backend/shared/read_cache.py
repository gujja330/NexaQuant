"""Per-process read cache for files that many checks re-read unchanged.

CEO 2026-12-03: profiling the USA workbook stage (731s) showed most of it
was re-reading the same unchanged files: 42,224 parquet reads of ~500 price
files and dozens of openpyxl loads of the same workbooks by different checks.

`install()` wraps pandas.read_parquet in the current process only:
  * the key is the file's exact state (resolved path, size, mtime in ns) plus
    the call's arguments - a file rewritten during the run is read again;
  * parquet results are returned as deep copies, so no caller can see
    another caller's edits;
  * workbooks are NOT cached: measured 2026-12-03, deep-copying a cached
    workbook per caller cost far more than re-reading it.
Results are identical to uncached reads; only repetition is removed.
"""
from __future__ import annotations

import os
from pathlib import Path

_INSTALLED = False
_PARQUET: dict = {}
MAX_PARQUET = 4000


def _state(path):
    try:
        if not isinstance(path, (str, os.PathLike)):
            return None
        p = Path(path)
        st = p.stat()
        return (str(p.resolve()), st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def install() -> None:
    global _INSTALLED
    if _INSTALLED or os.environ.get("AEGIS_NO_READ_CACHE") == "1":
        return
    import pandas as pd

    real_parquet = pd.read_parquet

    def read_parquet(path, *args, **kwargs):
        st = _state(path)
        if st is None:
            return real_parquet(path, *args, **kwargs)
        key = (st, repr(args), repr(sorted(kwargs.items())))
        hit = _PARQUET.get(key)
        if hit is None:
            hit = real_parquet(path, *args, **kwargs)
            if len(_PARQUET) >= MAX_PARQUET:
                _PARQUET.clear()
            _PARQUET[key] = hit
        return hit.copy(deep=True)

    pd.read_parquet = read_parquet
    import pandas.io.parquet as _pq
    _pq.read_parquet = read_parquet
    _INSTALLED = True
