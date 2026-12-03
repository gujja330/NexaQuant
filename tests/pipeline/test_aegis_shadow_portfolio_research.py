import hashlib
import json

import pytest

from scripts.aegis_shadow.intelligence.integration import portfolio_learning
from scripts.aegis_shadow.intelligence.portfolio_allocation import allocate, settings, strategies
from scripts.aegis_shadow.intelligence.portfolio_book import Book
from scripts.aegis_shadow.intelligence.portfolio_replay import plan_day, replay


SESSIONS = [f"2026-12-{day:02}" for day in range(7, 12)]
CONFIG = {"capital": 1000, "cash_floor": .1, "name_cap": .35, "sector_cap": .5, "max_positions": 2,
          "participation": .1, "turnover_cap": .9, "horizon": 5, "strategy_minimum": 2,
          "target_daily_volatility": .1, "rotation_buffer": .02}


def row(key, session, regime, opening=100, close=100):
    return {"security_id": key, "ticker": key, "session": session, "available_on": session, "eligible": True,
            "horizon": 5, "regime": regime, "sector": "SHARED", "signal_close": close, "atr14": 1,
            "trend_reference": close, "trend_support": close - 3, "daily_volatility": .02,
            "modeled_round_trip_cost": .002, "momentum_short": .3, "momentum_medium": .2, "momentum_long": .1,
            "strategy_flags": {"accelerating": True}, "liquidity_proxy": 10000,
            "execution_bar": {"open": opening, "close": close}, "benchmark_bar": {"open": 100, "close": 100}}


@pytest.mark.parametrize("market,tickers", [("india", ("ITC", "SBIN")), ("usa", ("BRK.B", "AAPL"))])
def test_portfolio_holdout_runs_actual_books_and_conserves_capital(market, tickers):
    rows = []
    for regime, returns in {"good": (.08, .10), "weak": (-.04, .06), "bad": (-.12, -.08)}.items():
        for i, value in enumerate(returns):
            sample = row(f"{regime}-{i}", "2026-11-10", regime)
            sample["outcome"] = {"matured_on": "2026-11-20", "available_on": "2026-11-20",
                                 "gross_return": value, "round_trip_cost": .002, "benchmark_return": 0}
            rows.append(sample)
    for index, ticker in enumerate(tickers):
        key = f"{market}:{ticker}"
        for session, regime, opening, close in zip(
                SESSIONS, ["good", "weak", "good", "bad", "bad"],
                [100, 100, 106, 106 if index == 0 else 103, 106.5], [100, 105, 106, 107, 106]):
            observed = row(key, session, regime, opening, close)
            observed["ticker"] = ticker
            if regime == "bad":
                observed["strategy_flags"]["exhaustion"] = True
            rows.append(observed)
    document = {"market": market, "rows": rows, "calendar": SESSIONS}
    report = replay(document, SESSIONS[0], SESSIONS[-1], SESSIONS[-1], 2, CONFIG, frozen=True)
    managed = report["portfolios"]["net_downside"]
    assert set(fill["session"] for fill in managed["fills"] if fill["reason"] == "ENTER") == {SESSIONS[1]}
    assert len([fill for fill in managed["fills"] if fill["reason"] == "ENTER"]) == 2
    assert any(fill["reason"] == "PARTIAL_BOOKING" and fill["holdings_remaining"] for fill in managed["fills"])
    assert any(fill["reason"] == "GAP_STOP" and fill["price"] == 103 for fill in managed["fills"])
    assert any(fill["reason"] == "RESEARCH_EXIT" for fill in managed["fills"])
    assert not managed["closing_holdings"]
    assert all(mark["cash"] >= 0 for mark in managed["curve"])
    assert managed["closing_cash"] == pytest.approx(1000 + managed["curve"][-1]["realized_net"])
    assert sum(item["portfolio_contribution"] for item in managed["strategy_attribution"]) == pytest.approx(
        managed["metrics"]["net_return"])
    assert replay(document, SESSIONS[0], SESSIONS[-1], SESSIONS[-1], 2, CONFIG, frozen=True) == report


def candidate(key, *, action="ENTER", utility=.09):
    return {"security_id": key, "sector": "SHARED", "strategy": {"strategy": "accelerating"},
            "plan": {"entry_action": action, "zone": [95, 105], "invalidation": 90},
            "forecast": {"mean": .1, "q10": -.01, "q50": .09, "q90": .2},
            "row": row(key, SESSIONS[0], "good"), "utility": utility,
            "volatility": .02, "liquidity": 10000, "momentum": .2}


def test_rotation_needs_material_benefit_and_a_completed_sale():
    cfg = settings(dict(CONFIG, max_positions=1))
    book = Book(800, {"old": {"quantity": 2, "basis": 100, "entry_price": 100, "peak": 100,
                              "stop": 90, "target": 130, "sector": "SHARED", "cost": .002,
                              "liquidity": 10000, "strategy": "early", "forecast": None, "regime": "good",
                              "model_version": "fixture", "staged_target": None, "booked": False}})
    current = {"old": row("old", SESSIONS[0], "good")}
    estimate = {"old": {"mean": .04, "q10": -.01, "q50": .03, "q90": .05}}
    marks = {"old": 100, "new": 100}
    weak = plan_day(book, current, estimate, [candidate("new", utility=.035)], marks, cfg, "net_downside", rotation=True)
    assert not weak["rotation_pairs"]
    strong = plan_day(book, current, estimate, [candidate("new")], marks, cfg, "net_downside", rotation=True)
    assert strong["orders"]["old"]["reason"] == "ROTATION_EXIT"
    assert strong["orders"]["new"]["requires_exit"] == "old"
    assert book.execute("new", strong["orders"]["new"], marks, SESSIONS[1], cfg, 900) == 0
    book.execute("old", strong["orders"]["old"], marks, SESSIONS[1], cfg, 900)
    book.execute("new", strong["orders"]["new"], marks, SESSIONS[1], cfg, 900)
    assert set(book.holdings) == {"new"}


def test_second_tranche_uses_new_confirmed_observation_and_remaining_cash():
    cfg = settings(CONFIG)
    book = Book(1000)
    marks = {"one": 100}
    first = candidate("one", action="STAGED_ENTRY")
    plan = plan_day(book, {}, {}, [first], marks, cfg, "net_downside", rotation=False)
    book.execute("one", plan["orders"]["one"], marks, SESSIONS[1], cfg, 900)
    initial = book.holdings["one"]["quantity"]
    unconfirmed = candidate("one")
    unconfirmed["row"]["strategy_flags"] = {"early": True}
    forecast = first["forecast"]
    review = plan_day(book, {"one": unconfirmed["row"]}, {"one": forecast}, [unconfirmed], marks, cfg, "net_downside", rotation=False)
    assert not review["orders"]
    confirmed = candidate("one")
    review = plan_day(book, {"one": confirmed["row"]}, {"one": forecast}, [confirmed], marks, cfg, "net_downside", rotation=False)
    order = review["orders"]["one"]
    assert order["reason"] == "CONFIRMED_SECOND_TRANCHE"
    book.execute("one", order, marks, SESSIONS[2], cfg, 900)
    assert book.holdings["one"]["quantity"] > initial
    assert book.cash >= cfg["cash_floor"] * book.equity(marks)


def test_correlation_budget_penalizes_a_duplicate_return_path():
    cfg = settings(dict(CONFIG, max_positions=3, name_cap=.7, sector_cap=.8))
    path = {str(i): (i - 10) / 1000 for i in range(20)}
    inputs = [dict(candidate("first"), daily_returns=path), dict(candidate("copy"), daily_returns=path),
              dict(candidate("hedgeless"), daily_returns={key: -value for key, value in path.items()})]
    report = allocate(inputs, cfg, "correlation", 1000)
    assert report["weights"]["copy"] < report["weights"]["hedgeless"]
    assert sum(report["weights"].values()) <= cfg["sector_cap"]


def test_adaptive_selector_excludes_future_labels_and_keeps_losing_evidence():
    cfg = settings(CONFIG)
    records = [row("candidate", SESSIONS[0], "good")]
    for index, (value, available) in enumerate([(.10, "2026-11-20"), (-.02, "2026-11-20"), (8, SESSIONS[-1])]):
        item = row(f"historical-{index}", "2026-11-10", "good")
        item["outcome"] = {"gross_return": value, "round_trip_cost": .002, "available_on": available}
        records.append(item)
    selected = strategies(records, SESSIONS[0], cfg)["candidate"]
    assert selected["observations"] == 2
    assert selected["average_net"] == pytest.approx(.038)
    assert selected["downside"] > 0
    regularized = strategies(records, SESSIONS[0], dict(cfg, strategy_model="ridge"))["candidate"]
    assert regularized["selection_model"] == "ridge"
    assert regularized["observations"] == 2


def test_daily_learning_reads_only_prior_verified_hypothetical_outcomes(tmp_path):
    folder = tmp_path / "research/intelligence/usa/holdouts"
    folder.mkdir(parents=True)
    report = {"market": "usa", "holdout": {"known_through": SESSIONS[1]}, "portfolio_frozen_holdout": {
        "classification": "RESEARCH_ONLY_PORTFOLIOS", "portfolios": {"net_downside": {
            "strategy_attribution": [{"strategy": "early", "loss_fills": 1}]}}}}
    payload = json.dumps(report).encode()
    checksum = hashlib.sha256(payload).hexdigest()
    artifact = folder / f"{checksum}.json"
    artifact.write_bytes(payload)
    (folder / "portfolio-learning.json").write_text(json.dumps({"market": "usa", "known_through": SESSIONS[1],
                                                               "sha256": checksum}), encoding="utf-8")
    assert portfolio_learning(tmp_path, "usa", SESSIONS[1]) is None
    prior = portfolio_learning(tmp_path, "usa", SESSIONS[2])
    assert prior["classification"] == "HYPOTHETICAL_PORTFOLIO_LEARNING"
    assert prior["by_variant"]["net_downside"][0]["loss_fills"] == 1
    artifact.write_bytes(b"tampered")
    assert portfolio_learning(tmp_path, "usa", SESSIONS[2]) is None
