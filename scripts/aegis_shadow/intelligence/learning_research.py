"""Owner-operated chronological challengers and historical attribution."""
from collections import defaultdict
from math import sqrt
from random import Random
from statistics import correlation, mean, median, stdev

from scripts.aegis_shadow.intelligence.learning import (
    calibration, cohort_groups, contextualize, context_key, matured, net, summary, visible,
)
from scripts.aegis_shadow.intelligence.lab import day, forecasts, number
from scripts.aegis_shadow.intelligence.models import FEATURES, features, fit_predict
from scripts.aegis_shadow.intelligence.strategy_replay import evaluate_management


def feature_attribution(train, test, minimum):
    if min(len(train), len(test)) < minimum:
        return {"status": "INSUFFICIENT_EVIDENCE", "train_n": len(train), "test_n": len(test)}
    from sklearn.linear_model import Ridge
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    x, y = [features(row) for row in train], [net(row) for row in train]
    z, truth = [features(row) for row in test], [net(row) for row in test]
    columns = list(range(len(FEATURES)))

    def design(matrix, selected):
        return [[row[i] for i in selected] for row in matrix]

    def fit(selected):
        return make_pipeline(StandardScaler(), Ridge(alpha=1)).fit(design(x, selected), y)

    def errors(predictions):
        return [abs(actual - pred) for actual, pred in zip(truth, predictions, strict=True)]

    model = fit(columns)
    baseline = errors(model.predict(z))
    coefficient = model[-1].coef_
    blocks = defaultdict(list)
    for index, row in enumerate(test):
        blocks[row["session"], row.get("regime")].append(index)
    output = {}
    for i, name in enumerate(FEATURES):
        selected = [j for j in columns if j != i]
        omitted = errors(fit(selected).predict(design(z, selected)))
        effects = defaultdict(list)
        for row, full, reduced in zip(test, baseline, omitted, strict=True):
            effects[row.get("regime") or "UNKNOWN"].append(reduced - full)
        shuffled = [vector.copy() for vector in z]
        rng = Random(i)
        for indices in blocks.values():
            values = [z[index][i] for index in indices]
            rng.shuffle(values)
            for index, value in zip(indices, values, strict=True):
                shuffled[index][i] = value
        output[name] = {"standardized_coefficient": float(coefficient[i]),
                        "ablation_mae_increase": mean(omitted) - mean(baseline),
                        "permutation_mae_increase": mean(errors(model.predict(shuffled))) - mean(baseline)
                        if any(len(group) > 1 for group in blocks.values()) else None,
                        "ablation_by_regime": {key: summary(values) for key, values in effects.items()}}
    redundancy = {}
    for i in columns:
        for j in range(i):
            a, b = [row[i] for row in x], [row[j] for row in x]
            if len(set(a)) > 1 and len(set(b)) > 1:
                redundancy[f"{FEATURES[j]}/{FEATURES[i]}"] = correlation(a, b)
    return {"status": "OBSERVED", "train_n": len(train), "test_n": len(test),
            "baseline_mae": mean(baseline), "features": output, "training_correlations": redundancy}


def genome_feedback(train, validation, test, minimum):
    """Compare winner and loser feature buckets on unchanged historical splits."""
    result = {}
    for index, name in enumerate(FEATURES):
        if len(train) < minimum:
            continue
        boundary = median(features(row)[index] for row in train)
        by_split = {}
        for label, rows in (("validation", validation), ("holdout", test)):
            buckets = [[], []]
            for row in rows:
                buckets[features(row)[index] > boundary].append(net(row))
            counts = [summary(values) for values in buckets]
            difference = counts[1]["mean"] - counts[0]["mean"] if all(x["n"] >= minimum for x in counts) else None
            by_split[label] = {"lower": counts[0], "upper": counts[1], "upper_minus_lower": difference}
        result[name] = {"training_median_transformed": boundary, **by_split}
    return result


def _weights(history, regime, minimum):
    if len(history) < minimum:
        return {}
    selected = [item for item in history if item["regime"] == regime]
    prior = mean(abs(item["actual"] - item["empirical"]) for item in history) or 1e-8
    output = {}
    for name, sample, regularization in (("performance", history, 0), ("regularized", history, minimum),
                                         ("regime_conditioned", selected, minimum)):
        if len(sample) < minimum:
            continue
        errors = [(sum(abs(item["actual"] - item[key]) for item in sample) + regularization * prior)
                  / (len(sample) + regularization) for key in ("empirical", "ridge", "boosted")]
        precision = [1 / max(value, 1e-8) for value in errors]
        output[name] = [value / sum(precision) for value in precision]
    return output


def model_trials(rows, start, end, known_through, minimum, frozen):
    history, results = [], []
    outcomes = defaultdict(list)
    for row in rows:
        if row["session"] <= end and row["eligible"] and matured(row, known_through):
            outcomes[row["session"]].append(row)
    for session in sorted(outcomes):
        cutoff = start if frozen and session >= start else session
        estimates = {(r["security_id"], r["horizon"]): r for r in fit_predict(rows, session, minimum, train_before=cutoff)}
        empirical = {(r["security_id"], r["horizon"]): r["net_return_distribution"]
                     for r in forecasts(rows, session, minimum, train_before=cutoff)}
        matured_predictions = defaultdict(list)
        for item in history:
            if item["available_on"] < cutoff:
                matured_predictions[item["horizon"]].append(item)
        for row in outcomes[session]:
            key = row["security_id"], row["horizon"]
            est, dist = estimates.get(key), empirical.get(key)
            if not est or not dist:
                continue
            values = [dist["mean"], est["ridge_net"], est["boosted_net"]]
            weights = _weights(matured_predictions[key[1]], row.get("regime"), minimum)
            widths = [dist["q90"] - dist["q10"], est["q90"] - est["q10"]]
            confidence = [1 / max(width, 1e-8) for width in (widths[0], widths[1], widths[1])]
            weights["confidence"] = [weight / sum(confidence) for weight in confidence]
            predictions = dict(zip(("empirical", "ridge", "boosted"), values, strict=True))
            predictions["equal"] = mean(values)
            predictions.update({name: sum(w * value for w, value in zip(weight, values, strict=True))
                                for name, weight in weights.items()})
            if max(values) - min(values) <= max(widths):
                predictions["disagreement_screened"] = predictions["equal"]
            item = {"session": session, "available_on": row["outcome"]["available_on"],
                    "horizon": key[1], "regime": row.get("regime"), "actual": net(row),
                    "cost": row["outcome"]["round_trip_cost"], "q10": est["q10"], "q90": est["q90"],
                    "probability": est["calibrated_probability_positive_net"],
                    "rank": est["pairwise_rank_score"], **predictions}
            history.append(item)
            if session >= start:
                results.append(item)
    return results


def model_attribution(trials):
    groups = defaultdict(list)
    for item in trials:
        for key in ((item["horizon"], "ALL", "all"), (item["horizon"], item["regime"], "all"),
                    (item["horizon"], "ALL", item["session"][:4])):
            groups[key].append(item)
    result = []
    for key, items in groups.items():
        metrics = {}
        for name in ("empirical", "ridge", "boosted", "rank", "equal", "performance", "regularized", "regime_conditioned",
                     "confidence", "disagreement_screened"):
            scored = [x for x in items if x.get(name) is not None]
            if not scored:
                continue
            by_day = defaultdict(list)
            for item in scored:
                by_day[item["session"]].append(item)
            agreement = []
            for cross_section in by_day.values():
                ordered = sorted(cross_section, key=lambda x: x[name])
                agreement.extend((b["actual"] > a["actual"]) + .5 * (b["actual"] == a["actual"])
                                 for a, b in zip(ordered, ordered[1:]) if a[name] != b[name])
            selected = [item for item in scored if item[name] > 0] if name != "rank" else []
            metrics[name] = {"scored": len(scored), "abstentions": len(items) - len(scored),
                             "mae": mean(abs(x[name] - x["actual"]) for x in scored) if name != "rank" else None,
                             "adjacent_rank_agreement": mean(agreement) if agreement else None,
                             "selected_net": summary([x["actual"] for x in selected]),
                             "selected_double_cost": summary([x["actual"] - x["cost"] for x in selected])}
        result.append({"horizon": key[0], "regime": key[1], "period": key[2], "models": metrics,
                       "scored": len(items), "coverage": mean(x["q10"] <= x["actual"] <= x["q90"] for x in items),
                       "downside_breach": mean(x["actual"] < x["q10"] for x in items),
                       "calibration": calibration([(x["probability"], x["actual"] > 0) for x in items
                                                   if x["probability"] is not None])})
    return result


def strategy_trials(rows, test, start, end, minimum):
    groups = defaultdict(list)
    for row in rows:
        if row["eligible"] and matured(row, start):
            for family, flag in row.get("strategy_flags", {}).items():
                if flag is True:
                    groups[family, *context_key(row)].append((row["session"], net(row)))
    adaptive, static, chosen = [], [], defaultdict(int)
    previous = {}
    last_choice = {}
    known = {(r["security_id"], r["session"], r["horizon"]): net(r) for r in test}
    decisions = [r for r in rows if start <= r["session"] <= end and visible(r)]
    for row in sorted(decisions, key=lambda r: (r["session"], r["security_id"], r["horizon"])):
        if not row["eligible"]:
            continue
        names = [key for key, flag in row.get("strategy_flags", {}).items() if flag is True]
        if not names:
            continue
        ranked = []
        for family in names:
            daily = defaultdict(list)
            for session, value in groups[family, *context_key(row)]:
                daily[session].append(value)
            sample = [mean(v) for v in daily.values()]
            if len(sample) >= minimum:
                lower = mean(sample) - stdev(sample) / sqrt(len(sample))
                if lower > 0:
                    ranked.append((lower, family))
        identity = row["security_id"], row["horizon"]
        candidate = max(ranked, default=(None, None))[1]
        # Require two consecutive observed confirmations before switching families.
        if candidate != last_choice.get(identity) and previous.get(identity) != candidate:
            selected = None
        else:
            selected = candidate
        previous[identity] = candidate
        if selected:
            last_choice[identity] = selected
        actual = known.get((row["security_id"], row["session"], row["horizon"]))
        if actual is None:
            continue
        static.append(actual)
        if selected:
            chosen[selected] += 1
        adaptive.append(actual if selected else 0)
    return {"static_equal_opportunities": summary(static), "adaptive_opportunities_including_cash": summary(adaptive),
            "selected_by_family": dict(chosen), "abstained": len(adaptive) - sum(chosen.values()),
            "basis": "Fixed-horizon opportunity comparison; shared-capital results are in portfolio replay"}


def evaluate_learning(rows, start, end, known_through, minimum, validation_start, *, models=True):
    start, end, known_through, validation_start = map(day, (start, end, known_through, validation_start))
    if not validation_start < start <= end <= known_through:
        raise ValueError("learning validation must precede the independent holdout")
    enriched = contextualize(rows)
    validation = [r for r in enriched if validation_start <= r["session"] < start and matured(r, start)]
    test = [r for r in enriched if start <= r["session"] <= end and matured(r, known_through)]
    feature_reports = {}
    for horizon in sorted({r["horizon"] for r in validation + test}):
        def eligible(population):
            return [r for r in population if r["horizon"] == horizon and r["eligible"] and features(r) is not None]

        train = eligible([r for r in rows if matured(r, validation_start)])
        development = feature_attribution(train, eligible(validation), minimum)
        independent = feature_attribution(train, eligible(test), minimum)
        candidates = [key for key, value in development.get("features", {}).items()
                      if value["ablation_mae_increase"] < 0]
        feature_reports[str(horizon)] = {"validation": development, "holdout": independent,
                                         "winner_genome_feedback": genome_feedback(train, eligible(validation),
                                                                                   eligible(test), minimum),
                                         "candidate_removals_from_validation": candidates,
                                         "stable_ablation_sign": {name: (item["ablation_mae_increase"] > 0) ==
                                             (independent["features"][name]["ablation_mae_increase"] > 0)
                                             for name, item in development.get("features", {}).items()
                                             if name in independent.get("features", {})}}
    trials = model_trials(rows, start, end, known_through, minimum, True) if models else []
    return {"classification": "ADVISORY_OWNER_REVIEW", "validation_start": validation_start,
            "populations": {"validation": len(validation), "holdout": len(test), "model_matched": len(trials),
                            "holdout_rejected": sum(not r["eligible"] for r in test),
                            "holdout_excluded": sum(start <= r["session"] <= end for r in rows) - len(test)},
            "winner_loser_contexts": cohort_groups(test), "feature_attribution": feature_reports,
            "model_attribution": model_attribution(trials), "strategy_selection": strategy_trials(enriched, test, start, end, minimum)}


def management_challengers(rows, start, end, known_through, minimum, validation_start, candidates):
    fields = {"entry_sessions", "holding_sessions", "target_atr", "stop_atr", "trailing_atr",
              "forecast_exit", "booking_fraction"}
    development = []
    for candidate in candidates:
        if (not isinstance(candidate, dict) or not candidate or candidate.keys() - fields
                or any(type(candidate[key]) is not int or candidate[key] < 1
                       for key in candidate.keys() & {"entry_sessions", "holding_sessions"})
                or any(not number(candidate[key]) or candidate[key] <= 0
                       for key in candidate.keys() & {"target_atr", "stop_atr", "trailing_atr", "booking_fraction"})
                or candidate.get("booking_fraction", .5) >= 1
                or type(candidate.get("forecast_exit", True)) is not bool):
            raise ValueError("invalid research-only management challenger")
        # Validation outcomes must already be known before the final holdout.
        evidence = [{key: value for key, value in r.items() if key != "outcome"}
                    if r.get("outcome", {}).get("available_on", "") >= start else r for r in rows]
        validation = evaluate_management(evidence, validation_start, start, start,
                                         minimum, frozen=True, challenger=candidate)
        metrics = {key: item["challenger"] for key, item in validation["metrics_by_horizon"].items()}
        usable = [item for item in metrics.values() if item["paired"] >= minimum]
        development.append({"parameters": candidate, "validation": metrics,
                            "score": mean(item["mean_paired_net_difference"] for item in usable) if usable else None})
    best = max((item for item in development if item["score"] is not None and item["score"] > 0),
               key=lambda item: item["score"], default=None)
    comparisons = {}
    if best:
        for multiplier in (1, 2):
            holdout = evaluate_management(rows, start, end, known_through, minimum, frozen=True,
                                          challenger=dict(best["parameters"], cost_multiplier=multiplier))
            comparisons[str(multiplier)] = {key: item["challenger"]
                                            for key, item in holdout["metrics_by_horizon"].items()}
    return {"status": "OWNER_REVIEW" if best else "INSUFFICIENT_POSITIVE_VALIDATION",
            "validation_candidates": development, "selected_parameters": best["parameters"] if best else None,
            "independent_by_cost_multiplier": comparisons}


def management_attribution(report):
    groups = defaultdict(list)
    unfilled = defaultdict(list)
    paired_effects = defaultdict(list)
    for horizon, trials in report.get("trials_by_horizon", {}).items():
        for trial in trials:
            managed = trial["policies"]["managed"]
            if managed is None:
                immediate = trial["policies"]["immediate"]
                if immediate is not None:
                    unfilled[horizon, trial["entry_action"], trial["regime"]].append(immediate["net_return"])
                continue
            tags = [name for name, present in trial["strategy_flags"].items() if present is True]
            tags += [trial["entry_action"], "positive_net" if managed["net_return"] > 0 else "nonpositive_net"]
            if managed["rebounded_after_exit"]:
                tags.append("post_exit_rebound")
            for event in managed["events"]:
                if event["type"] in {"PARTIAL_NEXT_OPEN", "GAP_STOP", "CLOSE_STOP_NEXT_OPEN"}:
                    tags.append(event["type"])
            for period in ("all", trial["session"][:4]):
                for tag in set(tags):
                    groups[horizon, period, trial["regime"], tag].append(managed)
                for policy in ("managed_no_partial", "managed_fixed_fraction", "atr_trailing", "immediate"):
                    reference = trial["policies"][policy]
                    if reference is not None:
                        paired_effects[horizon, period, trial["regime"], policy].append(
                            managed["net_return"] - reference["net_return"])
    def ordered(items):
        return sorted(items, key=lambda item: repr(item[0]))

    executed = [{"horizon": k[0], "period": k[1], "regime": k[2], "pattern": k[3],
             "net": summary([x["net_return"] for x in v]),
             "giveback_pp": summary([x["giveback_pp"] for x in v]),
             "profit_capture": summary([x["profit_capture"] for x in v if x["profit_capture"] is not None]),
             "close_favorable_excursion": summary([x["close_peak_return"] for x in v]),
             "close_adverse_excursion": summary([x["close_trough_return"] for x in v])}
            for k, v in ordered(groups.items())]
    return {"simulated_managed_patterns": executed, "unfilled_immediate_only": [
                {"horizon": k[0], "entry_action": k[1], "regime": k[2], "reference_net": summary(v)}
                for k, v in ordered(unfilled.items())],
            "paired_management_effects": [
                {"horizon": k[0], "period": k[1], "regime": k[2], "reference_policy": k[3],
                 "managed_minus_reference": summary(v)} for k, v in ordered(paired_effects.items())]}


def portfolio_episodes(report):
    output = {}
    capital = report.get("settings", {}).get("capital")
    for variant, portfolio in report.get("portfolios", {}).items():
        episodes = defaultdict(list)
        for fill in portfolio.get("fills", ()):
            episodes[fill["security_id"], fill["entry_session"]].append(fill)
        output[variant] = []
        for (security, entered), fills in sorted(episodes.items()):
            sold = [fill for fill in fills if fill["side"] == "SELL"]
            net_realized = sum(fill["realized_net"] for fill in sold)
            closed = bool(sold and not sold[-1]["holdings_remaining"])
            entry = fills[0]["entry_price"]
            holding = {} if closed else portfolio.get("closing_holdings", {}).get(security, {})
            peak = max([fill["close_peak"] for fill in fills] + [holding.get("peak", entry)])
            trough = min([fill["close_trough"] for fill in fills] + [holding.get("trough", entry)])
            output[variant].append({"security_id": security, "entry_session": entered,
                                    "classification": "SIMULATED_CLOSED" if closed else "SIMULATED_OPEN",
                                    "entry": fills[0], "last_fill_session": fills[-1]["session"],
                                    "close_favorable_excursion": peak / entry - 1,
                                    "close_adverse_excursion": trough / entry - 1,
                                    "target_reached_on_close": holding.get("target_reached", False)
                                    or any(fill["target_reached_on_close"] for fill in fills),
                                    "realized_net": net_realized, "realized_contribution": net_realized / capital,
                                    "fees": sum(fill["fees"] for fill in fills),
                                    "exit_reasons": dict((key, sum(f["reason"] == key for f in sold))
                                                         for key in sorted({f["reason"] for f in sold}))})
    return output


def rotation_attribution(report, episodes):
    variants = report.get("portfolios", {})
    baseline = variants.get("net_downside", {}).get("metrics", {}).get("net_return")
    rotated = variants.get("net_downside_rotation", {}).get("metrics", {}).get("net_return")
    replacements = [episode for episode in episodes.get("net_downside_rotation", ())
                    if episode["entry"].get("funding_exit")]
    closed = [episode["realized_net"] for episode in replacements if episode["classification"] == "SIMULATED_CLOSED"]
    return {"closed_replacement_net_currency": summary(closed),
            "open_replacements": len(replacements) - len(closed),
            "portfolio_rotation_minus_no_rotation": rotated - baseline if rotated is not None and baseline is not None else None}


def portfolio_challengers(document, start, end, known_through, minimum, validation_start, baseline, candidates):
    from datetime import date, timedelta

    from scripts.aegis_shadow.intelligence.portfolio_replay import replay

    validation_end = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
    permitted = {"cash_floor", "name_cap", "sector_cap", "max_positions", "participation",
                 "turnover_cap", "rotation_buffer", "target_daily_volatility"}

    def paired(window_start, window_end, cutoff, parameters):
        if not any(window_start <= session <= window_end for session in document["calendar"]):
            return dict.fromkeys(("net_downside", "net_downside_rotation"))
        report = replay(document, window_start, window_end, cutoff, minimum, parameters, frozen=True)
        variants = report["portfolios"]
        return {key: variants[key].get("metrics") for key in ("net_downside", "net_downside_rotation")}

    reference = paired(validation_start, validation_end, validation_end, baseline)
    reviewed = []
    for candidate in candidates:
        if not isinstance(candidate, dict) or not candidate or candidate.keys() - permitted:
            raise ValueError("invalid research-only portfolio challenger")
        comparison = paired(validation_start, validation_end, validation_end, {**baseline, **candidate})
        original, alternative = reference["net_downside_rotation"], comparison["net_downside_rotation"]
        reviewed.append({"parameters": candidate, "validation": comparison,
                         "validation_net_difference": alternative["net_return"] - original["net_return"]
                         if original and alternative else None})
    best = max((item for item in reviewed if (item["validation_net_difference"] or 0) > 0),
               key=lambda item: item["validation_net_difference"], default=None)
    return {"validation_baseline": reference, "validation_candidates": reviewed,
            "status": "OWNER_REVIEW" if best else "INSUFFICIENT_POSITIVE_VALIDATION",
            "independent_baseline": paired(start, end, known_through, baseline) if best else None,
            "selected_parameters": best["parameters"] if best else None,
            "independent_challenger": paired(start, end, known_through, {**baseline, **best["parameters"]}) if best else None}
