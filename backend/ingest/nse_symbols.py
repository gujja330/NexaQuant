"""NSE symbol resolver · follows renames from NSE's OWN published lists.

CEO 2026-12-03: "we need a dynamic check on tickers". Yahoo 404'd on
TATAMOTORS, LTIM, GUJGASLTD, MM and PEL every run because the universe holds
symbols NSE has since changed. Hand-typed aliases went stale; this reads the
exchange's files instead:

  symbolchange.csv  every NSE symbol change: OLD SYMBOL -> NEW SYMBOL, date
  EQUITY_L.csv      every symbol listed today

Rules (all derived from those files, nothing fixed):
  * a symbol still listed today is never remapped (NSE recycles old symbols)
  * an unlisted symbol follows its change chain to the newest symbol
    (LTI -> LTIM -> LTM), stopping at cycles
  * an unlisted symbol with no change on record is NOT_LISTED - a merger or
    delisting (PEL -> Piramal Finance changed ISIN). It is reported, never
    guessed.

Operator aliases in configs/ticker_aliases.yaml still win (provider spellings
such as MM -> M&M are not NSE renames). Files are cached under
data/reference/nse/ and refreshed when older than MAX_AGE_DAYS; if NSE cannot
be reached the cache is used, and with no cache nothing is remapped.
"""
from __future__ import annotations

import csv
import io
import time
import urllib.request
from datetime import datetime
from pathlib import Path

MAX_AGE_DAYS = 7
URLS = {"symbolchange.csv": "https://nsearchives.nseindia.com/content/equities/symbolchange.csv",
        "EQUITY_L.csv": "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"}
_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "text/csv,*/*",
            "Referer": "https://www.nseindia.com/"}
_MEMO: dict = {}


def _cache_dir(root: Path) -> Path:
    return Path(root) / "data" / "reference" / "nse"


def _text(root: Path, name: str, refresh: bool = True) -> str:
    p = _cache_dir(root) / name
    fresh = p.is_file() and (time.time() - p.stat().st_mtime) < MAX_AGE_DAYS * 86400
    if refresh and not fresh:
        try:
            body = urllib.request.urlopen(urllib.request.Request(URLS[name], headers=_HEADERS),
                                          timeout=15).read()
            if len(body) > 1000:                 # an error page is not a symbol list
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(body)
        except Exception:
            pass                                 # fall back to the cached copy
    try:
        return p.read_bytes().decode("latin-1")
    except Exception:
        return ""


def _rows(text: str) -> list:
    rd = csv.reader(io.StringIO(text))
    head = [h.strip().upper() for h in next(rd, [])]
    return [dict(zip(head, (c.strip() for c in r))) for r in rd if r]


def tables(root: Path, refresh: bool = True) -> dict:
    """{'changes': {OLD: (NEW, date)}, 'listed': set() or None}."""
    key = str(Path(root).resolve())
    if key in _MEMO:
        return _MEMO[key]
    changes = {}
    for r in _rows(_text(root, "symbolchange.csv", refresh)):
        old, new = r.get("OLD SYMBOL", "").upper(), r.get("NEW SYMBOL", "").upper()
        try:
            when = datetime.strptime(r.get("EFFECTIVE DATE", ""), "%d-%b-%Y").date()
        except ValueError:
            continue
        if old and new and old != new and (old not in changes or when > changes[old][1]):
            changes[old] = (new, when)
    listed = {r["SYMBOL"].upper() for r in _rows(_text(root, "EQUITY_L.csv", refresh))
              if r.get("SYMBOL")}
    out = {"changes": changes, "listed": listed or None}
    _MEMO[key] = out
    return out


def resolve(root: Path, symbol: str, refresh: bool = True) -> tuple:
    """(current_symbol, status) · status is LISTED, RENAMED, NOT_LISTED or UNKNOWN."""
    s = str(symbol).upper().removesuffix(".NS").removesuffix(".BO")
    t = tables(root, refresh)
    listed = t["listed"]
    if listed is None:
        return s, "UNKNOWN"                       # no exchange list available: do not guess
    if s in listed:
        return s, "LISTED"
    cur, seen = s, {s}
    while cur in t["changes"] and t["changes"][cur][0] not in seen:
        cur = t["changes"][cur][0]
        seen.add(cur)
    if cur != s and cur in listed:
        return cur, "RENAMED"
    return s, "NOT_LISTED"
