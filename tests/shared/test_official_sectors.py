"""CEO 2026-12-04: sectors must be the official classification in both
markets - NSE industry (India), S&P GICS (USA) - for models AND display."""
from datetime import date
from types import SimpleNamespace

import pandas as pd

from backend.feature_store.features import sector as S
from backend.shared import official_sectors as O


def _ref(root):
    nse = root / O.INDIA_LIST
    nse.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"Company Name": ["a", "b", "c"], "Industry": ["Financial Services", "Information Technology",
                                                                 "Automobile and Auto Components"],
                  "Symbol": ["HDFCBANK", "LTM", "M&M"]}).to_csv(nse, index=False)
    (root / O.INDIA_SYMBOL_CHANGES).write_text(
        "NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\n"
        "x,LTI,LTIM,05-DEC-2022\nx,LTIM,LTM,27-FEB-2026\n", encoding="utf-8")
    usa = root / O.USA_LISTS["sp500"][0]
    usa.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"Symbol": ["ADP", "BRK.B", "FIS"], "Security": ["a", "b", "c"],
                  "GICS Sector": ["Industrials", "Financials", "Financials"],
                  "GICS Sub-Industry": ["HR", "Multi-Sector Holdings", "Transaction Services"]}).to_csv(usa, index=False)


def test_india_official_industry_follows_renames_and_aliases(tmp_path):
    _ref(tmp_path)
    c = O.classification(tmp_path, "india")
    assert c["HDFCBANK"]["sector"] == "Financial Services"
    assert c["LTIM"]["sector"] == "Information Technology"          # LTIM -> LTM
    assert c["MM"]["sector"] == "Automobile and Auto Components"     # stored as MM, listed as M&M
    assert O.display_sector(tmp_path, "india", "HDFCBANK.NS")[0] == "Financial Services"


def test_usa_gics_for_models_and_people(tmp_path):
    _ref(tmp_path)
    m = O.model_sector_map(tmp_path, "usa", ["ADP", "BRK.B", "FIS"])
    assert m == {"ADP": "Industrials", "BRK.B": "Financials", "FIS": "Financials"}
    assert set(m.values()) <= set(S._USA_SECTOR_TO_ETF)              # every label has an ETF
    assert O.display_sector(tmp_path, "usa", "FIS")[0] == "Financial Services"   # standard 11 spelling


def test_india_sector_return_is_a_real_peer_return_and_needs_three_members():
    rows = []
    for sym, end in (("A", 110.0), ("B", 120.0), ("C", 130.0), ("D", 90.0)):
        for i in range(25):
            rows.append(SimpleNamespace(symbol=sym, date=date(2026, 1, 1) + pd.Timedelta(days=i),
                                        close=100.0 if i < 5 else end))   # 20 bars before the last = 100
    canon = {"bar": SimpleNamespace(rows=rows)}
    sec = {"A": "Power", "B": "Power", "C": "Power", "D": "Realty"}
    out = S._india_peer_returns(canon, sec, None)
    assert round(out["Power"], 2) == 20.0                            # mean of +10/+20/+30
    assert "Realty" not in out                                       # 1 member: null, not its own return
