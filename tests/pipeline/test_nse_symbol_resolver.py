"""CEO 2026-12-03 · tickers are resolved against NSE's own lists, not hand-typed aliases."""
import os
from pathlib import Path

import pytest

from backend.ingest import nse_symbols
from backend.ingest.ticker_health import resolve_alias, yahoo_symbol

CHANGES = """NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE
LTIMindtree Limited,LTI,LTIM,05-DEC-2022
LTM Limited,LTIM,LTM,27-FEB-2026
Tata Motors Limited,TELCO,TATAMOTORS,26-DEC-2003
Tata Motors Passenger Vehicles Limited,TATAMOTORS,TMPV,24-OCT-2025
Piramal Enterprises Limited,PIRHEALTH,PEL,21-SEP-2012
Recycled Co,OLDCO,RECYCLED,01-JAN-2020
"""
LISTED = "SYMBOL,NAME OF COMPANY, SERIES\n" + "\n".join(
    f"{s},x,EQ" for s in ["LTM", "TMPV", "M&M", "RELIANCE", "OLDCO", "RECYCLED"]) + "\n" + "x" * 1000


@pytest.fixture
def root(tmp_path, monkeypatch):
    d = tmp_path / "data" / "reference" / "nse"
    d.mkdir(parents=True)
    (d / "symbolchange.csv").write_text(CHANGES, encoding="latin-1")
    (d / "EQUITY_L.csv").write_text(LISTED, encoding="latin-1")
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "ticker_aliases.yaml").write_text("india:\n  MM: \"M&M\"\n", encoding="utf-8")
    nse_symbols._MEMO.clear()
    monkeypatch.setattr(nse_symbols.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    yield tmp_path
    nse_symbols._MEMO.clear()


def test_rename_chain_is_followed_to_todays_symbol(root):
    assert nse_symbols.resolve(root, "LTI") == ("LTM", "RENAMED")
    assert nse_symbols.resolve(root, "TATAMOTORS.NS") == ("TMPV", "RENAMED")


def test_merged_or_delisted_name_is_reported_not_guessed(root):
    assert nse_symbols.resolve(root, "PEL") == ("PEL", "NOT_LISTED")


def test_a_symbol_still_listed_is_never_remapped(root):
    # NSE recycles symbols: OLDCO trades today even though it once changed.
    assert nse_symbols.resolve(root, "OLDCO") == ("OLDCO", "LISTED")


def test_shared_resolver_uses_nse_and_operator_override_wins(root):
    assert yahoo_symbol(root, "india", "TATAMOTORS") == "TMPV.NS"
    assert yahoo_symbol(root, "india", "MM") == "M&M.NS"
    assert resolve_alias(root, "india", "RELIANCE") == "RELIANCE"
    assert resolve_alias(root, "india", "PEL") == "PEL"
    assert resolve_alias(root, "usa", "TATAMOTORS") == "TATAMOTORS"


def test_no_exchange_list_means_no_remapping(tmp_path, monkeypatch):
    nse_symbols._MEMO.clear()
    monkeypatch.setattr(nse_symbols.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    assert nse_symbols.resolve(tmp_path, "TATAMOTORS") == ("TATAMOTORS", "UNKNOWN")
    nse_symbols._MEMO.clear()
