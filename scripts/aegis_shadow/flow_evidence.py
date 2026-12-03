"""Validate the outcome of the inherited NSE flow collector."""
from datetime import datetime
from math import isfinite
import re


def verify_flow_output(path, log, calendar, session, *, unchanged):
    import pandas as pd

    eligible = sorted(day for day in calendar.closes if day.isoformat() <= session)[-2:]
    if unchanged:
        text = log.read_text(encoding="utf-8", errors="replace")
        matches = re.findall(r"^\s*(\d{2}-[A-Za-z]{3}-\d{4}) already recorded\.\s*$", text, re.MULTILINE)
        if len(matches) != 1:
            raise ValueError("NSE flow output unchanged without a verified duplicate observation")
        eligible = [day for day in eligible if day == datetime.strptime(matches[0], "%d-%b-%Y").date()]

    frame = pd.read_parquet(path, columns=["date", "FII_net", "DII_net"])
    dates = pd.to_datetime(frame["date"], format="%d-%b-%Y", errors="coerce").dt.date
    rows = frame.loc[dates.isin(eligible), ["FII_net", "DII_net"]].apply(pd.to_numeric, errors="coerce")
    if rows.empty or not any(all(isfinite(float(value)) for value in row)
                             for row in rows.itertuples(index=False, name=None)):
        raise ValueError("NSE flow output lacks finite flows for a recent completed session")
