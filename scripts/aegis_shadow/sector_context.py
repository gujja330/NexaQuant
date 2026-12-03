"""Run India sector research with per-sector evidence checks in the private worker."""
from datetime import datetime
from io import BytesIO
from math import isfinite
from pathlib import Path
import runpy
from zipfile import BadZipFile


def archive_rows(frame, session, index_names):
    names = frame["Index Name"].str.strip()
    for key, name in index_names.items():
        matches = frame.loc[names.eq(name)]
        if len(matches) != 1:
            continue
        row = matches.iloc[0]
        try:
            if datetime.strptime(row["Index Date"], "%d-%m-%Y").date() != session:
                continue
            prices = {field: float(row[column]) for field, column in (
                ("Open", "Open Index Value"), ("High", "High Index Value"),
                ("Low", "Low Index Value"), ("Close", "Closing Index Value"),
            )}
        except (KeyError, TypeError, ValueError):
            continue
        if (not all(isfinite(value) and value > 0 for value in prices.values())
                or not prices["Low"] <= min(prices["Open"], prices["Close"])
                <= max(prices["Open"], prices["Close"]) <= prices["High"]):
            continue
        yield key, prices, row.get("Volume")


def main():
    import pandas as pd
    import requests

    work = Path(__file__).resolve().parents[2]
    runner = runpy.run_path(str(work / "research/sector_intelligence/run.py"))
    from scripts.check_data_freshness import completed_nse_session
    from sector_intelligence.ingest import nse_index_archive

    engine = runner["compute_engine"]
    publisher = runner["publish"]
    fetch = nse_index_archive.fetch
    csv_observations = nse_index_archive._session_observations
    press_observations = nse_index_archive._press_observations
    series_for = engine.series_for
    build_bundle = publisher.build_bundle
    latest = completed_nse_session()
    index = pd.read_parquet(work / "data/raw/india/NSEI_D1.parquet", columns=[]).index
    reference = set(sorted({stamp.date() for stamp in pd.to_datetime(index) if stamp.date() <= latest})[-205:])
    excluded = {}

    def available_csv(session, revision):
        url = nse_index_archive.URL.format(session)
        response = requests.get(url, timeout=(6, 12), headers={"User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
        frame = pd.read_csv(BytesIO(response.content))
        rows = []
        for key, prices, volume in archive_rows(frame, session, nse_index_archive.INDEX_NAMES):
            parsed = pd.to_numeric(volume, errors="coerce")
            rows.append(nse_index_archive.RawObservation(
                variable_key=key + ".close", asof_utc=session.strftime("%Y-%m-%dT00:00:00.000000Z"),
                value=prices["Close"], unit="index_pts", source_id=nse_index_archive.SOURCE, code_sha=revision,
                source_row={**prices, "Volume": float(parsed) if pd.notna(parsed) and isfinite(parsed) else None},
                retrieval_url=url,
            ))
        if not rows:
            raise ValueError(f"official index CSV has no verified rows for {session}")
        present = {row.variable_key for row in rows}
        if len(present) < len(nse_index_archive.INDEX_NAMES):
            try:
                rows.extend(row for row in press_observations(session, revision) if row.variable_key not in present)
            except (requests.RequestException, BadZipFile, KeyError, StopIteration, ValueError):
                pass
        return rows

    def fetch_available(root, raw, code_sha):
        # The inherited batch raises after fetching when one index misses
        # coverage. Keep the validated rows from the successful sessions.
        collected = []

        def collect(source):
            def wrapped(session, revision):
                try:
                    rows = source(session, revision)
                except BadZipFile as error:
                    raise ValueError(f"invalid official archive for {session}") from error
                collected.extend(rows)
                return rows
            return wrapped

        nse_index_archive._session_observations = collect(available_csv)
        nse_index_archive._press_observations = collect(press_observations)
        try:
            return fetch(root, raw, code_sha)
        except ValueError as error:
            if not str(error).startswith("official NSE archive is incomplete for "):
                raise
            print(f"NSE sector archive incomplete | {error} | checking retained official evidence per sector")
            return sorted(collected, key=lambda row: (row.asof_utc, row.variable_key)), {}
        finally:
            nse_index_archive._session_observations = csv_observations
            nse_index_archive._press_observations = press_observations

    def verified_series(raw, key):
        series = series_for(raw, key)
        if not key.startswith("sector.india.") or not key.endswith(".close"):
            return series
        official = key.removesuffix(".close") in nse_index_archive.INDEX_NAMES
        dates = {stamp.date() for stamp in series.index}
        sufficient = len(dates & reference) >= 200 if official else len(dates) >= 30
        if latest not in dates or not sufficient:
            excluded[key] = "Missing completed-session observation or insufficient comparable history"
            return series.iloc[:0]
        return series

    def publish_available(result, *args, **kwargs):
        if not result["sectors_computed"]:
            raise ValueError("No India sector has current, comparable evidence")
        bundle = build_bundle(result, *args, **kwargs)
        if excluded:
            bundle["shadow_sector_coverage"] = {"session": latest.isoformat(), "excluded": excluded}
            print(f"India sector coverage | {len(excluded)} series excluded because evidence is unavailable")
        return bundle

    nse_index_archive.fetch = fetch_available
    engine.series_for = verified_series
    publisher.build_bundle = publish_available
    return runner["main"]()


if __name__ == "__main__":
    raise SystemExit(main())
