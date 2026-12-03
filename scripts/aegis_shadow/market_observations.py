"""Seal observed completed-session OHLCV independently of decision stages."""
import json
from math import isfinite
from pathlib import Path
import sys

from scripts.aegis_local_state import contained, digest
from scripts.aegis_shadow.pipeline import _atomic, _json


def collect(work, market, sessions, prior=None):
    import pandas as pd

    folder = contain_market_folder(work, market)
    dates = set(sessions)
    observations, quarantine = {}, {}
    for source in sorted(folder.glob("*_D1.parquet")):
        ticker = source.name.removesuffix("_D1.parquet")
        try:
            path = contained(work, source.relative_to(work))
            before = digest(path)
            previous = (prior or {}).get("observations", {}).get(ticker)
            if previous and previous["source_sha256"] == before and set(previous["sessions"]) == dates:
                observations[ticker] = previous
                continue
            bars = pd.read_parquet(path)
            index = pd.to_datetime(bars.index, errors="raise").strftime("%Y-%m-%d")
            if not index.is_unique:
                raise ValueError("duplicate price sessions")
            bars.index = index
            bars.columns = [str(name).lower() for name in bars.columns]
            completed = {}
            absent = sorted(dates.difference(index))
            if absent:
                quarantine[ticker] = {session: "no observed bar" for session in absent}
            for session in sorted(dates.intersection(index)):
                row = bars.loc[session]
                values = {field: float(row[field]) for field in ("open", "high", "low", "close", "volume")}
                if (not all(isfinite(value) and value >= 0 for value in values.values())
                        or not 0 < values["low"] <= min(values["open"], values["close"])
                        <= max(values["open"], values["close"]) <= values["high"]):
                    quarantine.setdefault(ticker, {})[session] = "invalid OHLCV"
                    continue
                completed[session] = values
            if digest(path) != before:
                raise ValueError("price source changed during snapshot")
            if completed:
                observations[ticker] = {"source": source.relative_to(work).as_posix(), "source_sha256": before,
                                        "sessions": completed}
        except (KeyError, OSError, TypeError, ValueError) as error:
            quarantine[ticker] = {"source": str(error)}
    return {"schema": "aegis.shadow.market_observations.v1", "market": market,
            "sessions": sorted(dates), "observations": observations, "quarantine": quarantine}


def contain_market_folder(work, market):
    folders = {"india": "data/raw/india", "usa": "usa/data/raw/us"}
    return contained(work, Path(folders[market]))


def main():
    market, *sessions = sys.argv[1:]
    work = Path(__file__).resolve().parents[2]
    folder = contained(work, Path("reports/context"))
    folder.mkdir(parents=True, exist_ok=True)
    filename = f"shadow_market_observations_{market}.json"
    target = contained(folder, Path(filename))
    cache = contained(folder, Path(f"shadow_market_observations_{market}.receipt.json"))
    prior = None
    if target.is_file() and cache.is_file():
        try:
            if _json(cache).get("sha256") == digest(target):
                saved = _json(target)
                if (saved.get("schema"), saved.get("market")) == ("aegis.shadow.market_observations.v1", market):
                    prior = saved
        except (OSError, TypeError, ValueError):
            pass
    data = collect(work, market, sessions, prior)
    payload = json.dumps(data, sort_keys=True, allow_nan=False).encode()
    if not target.is_file() or target.read_bytes() != payload:
        _atomic(folder, filename, payload)
    _atomic(folder, cache.name, json.dumps({"sha256": digest(target)}).encode())


if __name__ == "__main__":
    main()
