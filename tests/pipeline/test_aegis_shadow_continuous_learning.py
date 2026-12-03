"""Static-prepared regression fixtures for the owner-operated learning phase."""
import hashlib
import json
from datetime import date, timedelta

import pytest

from scripts.aegis_shadow.intelligence import integration, learning, learning_research


def session(index):
    return (date(2025, 1, 1) + timedelta(days=index)).isoformat()


def row(market, index, name, outcome, *, regime="UP", eligible=True):
    return {"security_id": f"{market}:{name}", "session": session(index), "horizon": 1,
            "eligible": eligible, "regime": regime, "momentum_short": .12 if name == "A" else .04,
            "momentum_medium": .02, "momentum_long": .01, "relative_strength": .03 if name == "A" else -.02,
            "daily_volatility": .02, "liquidity_proxy": 10000, "strategy_flags": {"early": True},
            "outcome": {"available_on": session(index + 1), "gross_return": outcome + .001,
                        "round_trip_cost": .001}}


@pytest.mark.parametrize("market", ["india", "usa"])
def test_research_consumes_wins_losses_and_rejections_with_independent_attribution(market):
    pytest.importorskip("sklearn")
    rows = [row(market, index, name, target) for index in range(16)
            for name, target in (("A", .10), ("B", -.05))]
    rows += [row(market, 13, "REJECTED", -.2, eligible=False),
             dict(row(market, 13, "LATE", .9), available_on=session(14))]
    result = learning_research.evaluate_learning(rows, session(11), session(15), session(18), 2, session(6), models=False)
    assert result["classification"] == "ADVISORY_OWNER_REVIEW"
    assert result["populations"]["holdout"] == 11
    assert result["populations"]["holdout_rejected"] == result["populations"]["holdout_excluded"] == 1
    attribution = result["feature_attribution"]["1"]
    assert attribution["holdout"]["features"]["momentum_short"]["permutation_mae_increase"] is not None
    assert attribution["winner_genome_feedback"]["momentum_short"]["holdout"]["upper"]["wins"] == 5
    assert sum(group["losses"] for group in result["winner_loser_contexts"] if group["period"] == "all") == 6


@pytest.mark.parametrize("market", ["india", "usa"])
def test_frozen_strategy_abstains_in_losing_regime(market):
    train = [row(market, index, name, target, regime=regime) for index in range(5)
             for name, target, regime in (("A", .10, "UP"), ("B", -.08, "DOWN"))]
    test = [row(market, index, name, .03, regime=regime) for index in (7, 8)
            for name, regime in (("A", "UP"), ("B", "DOWN"))]
    result = learning_research.strategy_trials(train + test, test, session(7), session(8), 2)
    assert result["static_equal_opportunities"]["n"] == 4
    assert result["selected_by_family"] == {"early": 1}
    assert result["abstained"] == 3


@pytest.mark.parametrize("market", ["india", "usa"])
def test_daily_analyzer_flags_drift_and_error_and_deduplicates(tmp_path, market):
    rows = [row(market, index, "A", .10 if index < 34 else -.30) for index in range(40)]
    for value in rows[20:]:
        value["liquidity_proxy"] *= 10
    report = learning.daily(tmp_path, market, session(40), rows, 2, [], "panel", None)
    assert report["feature_health"]["liquidity_proxy"]["status"] == "REVIEW"
    assert any("forecast error" in flag for flag in report["candidate_reviews"])
    assert report["forecast_health"]["recent"]["1"]["calibration"]["n"] == 5
    first = learning.persist(tmp_path, report)
    assert first == learning.persist(tmp_path, report)
    assert len(list(first.parent.glob("*.json"))) == 1
    assert learning.daily(tmp_path, market, session(40), [], 2, [], None, None)["forecast_health"]["recent"] == {}


@pytest.mark.parametrize("market", ["india", "usa"])
def test_model_weights_and_scoring_exclude_unavailable_labels(monkeypatch, market):
    def challenger(rows, day, minimum, *, train_before):
        return [{"security_id": r["security_id"], "horizon": 1, "q10": -.1, "q90": .2,
                 "ridge_net": .05, "boosted_net": -.05, "calibrated_probability_positive_net": .8,
                 "pairwise_rank_score": .5} for r in rows if r["session"] == day]

    monkeypatch.setattr(learning_research, "fit_predict", challenger)
    rows = [row(market, index, "A", .10) for index in range(10)]
    rows[3]["outcome"]["available_on"] = session(15)
    rows[6]["available_on"] = session(7)
    trials = learning_research.model_trials(rows, session(7), session(9), session(13), 2, True)
    assert len(trials) == 3
    assert "performance" in trials[0]
    assert learning_research.model_attribution(trials)[0]["calibration"]["brier"] == pytest.approx(.04)
    late = [dict(r, outcome=dict(r["outcome"], available_on=session(14))) if r["session"] < session(7) else r for r in rows]
    assert learning_research.model_trials(late, session(7), session(9), session(13), 2, True) == []


@pytest.mark.parametrize("market", ["india", "usa"])
def test_independent_daily_consumer_is_advisory_and_rejects_future_or_tampered_artifact(tmp_path, market):
    folder = tmp_path / "research" / "intelligence" / market / "holdouts"
    folder.mkdir(parents=True)
    report = {"market": market, "holdout": {"known_through": session(7)},
              "continuous_learning": {"classification": "ADVISORY_OWNER_REVIEW", "populations": {},
                                      "feature_attribution": {}, "model_attribution": [], "strategy_selection": {},
                                      "active_model_weights": {"injected": 1}}}
    payload = json.dumps(report).encode()
    checksum = hashlib.sha256(payload).hexdigest()
    artifact = folder / f"{checksum}.json"
    artifact.write_bytes(payload)
    (folder / "continuous-learning.json").write_text(json.dumps({
        "market": market, "known_through": session(7), "sha256": checksum,
    }), encoding="utf-8")
    assert integration.independent_learning(tmp_path, market, session(7)) is None
    assert "active_model_weights" not in integration.independent_learning(tmp_path, market, session(8))
    artifact.write_bytes(payload + b" ")
    assert integration.independent_learning(tmp_path, market, session(8)) is None


@pytest.mark.parametrize("market", ["india", "usa"])
def test_confirmed_wins_and_losses_do_not_include_simulated_outcomes(market):
    corpus = {"schema": "aegis.shadow.closed_corpus.v1", "market": market, "session": session(5),
              "confirmed": [], "simulated_observations": [{}], "excluded": [{}]}
    for i, result in enumerate((3, -3, 2, -2)):
        corpus["confirmed"].append({
            "episode_id": str(i), "revision_sha256": str(i), "entry_session": session(0),
            "outcome_session": session(4), "market": market, "classification": "CONFIRMED_EXECUTION",
            "gross_return_pct": result, "decision": {
                "model_version": "reviewed", "policy_version": "policy", "strategy": "pullback",
                "features": {"entry_relative_strength": result > 0 and .08 or .02},
                "probability_positive": .5, "probability_outcome": "POSITIVE_GROSS_RETURN_AT_EXIT",
            }})
    metrics = learning.confirmed_outcomes(corpus, market, session(5), 2)
    assert metrics["confirmed_consumed"] == 4
    assert metrics["simulated_excluded"] == 1
    assert metrics["groups"][0]["brier_score"] == .25
    assert metrics["gross_strategy_outcomes"][0]["losses"] == 2
    assert metrics["gross_winner_loser_features"]["entry_relative_strength"]["status"] == "REVIEW"


def test_only_validation_winner_reaches_final_management_holdout(monkeypatch):
    calls = []

    def evaluated(rows, start, end, cutoff, minimum, *, frozen, challenger):
        calls.append((start, challenger, frozen))
        score = (.1 if challenger["entry_sessions"] == 2 else -.2) if start == session(5) else -.3
        return {"metrics_by_horizon": {"1": {"challenger": {"paired": 4, "mean_paired_net_difference": score}}}}

    monkeypatch.setattr(learning_research, "evaluate_management", evaluated)
    result = learning_research.management_challengers([], session(10), session(15), session(18), 2,
                                                     session(5), [{"entry_sessions": 2}, {"entry_sessions": 3}])
    assert result["selected_parameters"] == {"entry_sessions": 2}
    assert [p["entry_sessions"] for start, p, _ in calls if start == session(10)] == [2, 2]
    assert all(frozen for _, _, frozen in calls)
    assert result["independent_by_cost_multiplier"]["2"]["1"]["mean_paired_net_difference"] == -.3
