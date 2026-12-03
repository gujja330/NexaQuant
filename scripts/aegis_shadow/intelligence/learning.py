"""Point-in-time research cohorts and lightweight daily monitoring."""
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median, stdev

from scripts.aegis_local_state import contained, digest
from scripts.aegis_shadow.closed_learning import evaluate as confirmed_metrics
from scripts.aegis_shadow.intelligence.lab import forecasts, momentum_state, number
from scripts.aegis_shadow.intelligence.models import FEATURES
from scripts.aegis_shadow.pipeline import _atomic, _json

SCHEMA = "aegis.shadow.continuous_learning.v1"


def net(row):
    label = row["outcome"]
    return label["gross_return"] - label["round_trip_cost"]


def visible(row):
    return row.get("available_on", row["session"]) <= row["session"]


def matured(row, cutoff):
    return visible(row) and row.get("outcome", {}).get("available_on", cutoff) < cutoff


def context_key(row):
    return (row["horizon"], row.get("regime"), row.get("sector_regime") or row.get("sector"), momentum_state(row),
            row.get("volatility_band"), row.get("liquidity_band"))


def contextualize(rows):
    sections = defaultdict(list)
    for row in rows:
        if visible(row):
            sections[row["session"], row["horizon"]].append(row)
    output = []
    for section in sections.values():
        cuts = {}
        for field in ("daily_volatility", "liquidity_proxy"):
            values = [row[field] for row in section if row["eligible"] and number(row.get(field))]
            if len(values) > 1:
                cuts[field] = median(values)
        for row in section:
            enriched = dict(row)
            for field, band in (("daily_volatility", "volatility_band"), ("liquidity_proxy", "liquidity_band")):
                if band not in enriched and field in cuts and number(row.get(field)):
                    enriched[band] = "ABOVE_MEDIAN" if row[field] > cuts[field] else "AT_OR_BELOW_MEDIAN"
            output.append(enriched)
    return output


def summary(values):
    return {"n": len(values), "mean": mean(values) if values else None,
            "wins": sum(x > 0 for x in values), "losses": sum(x < 0 for x in values)}


def cohort_groups(rows):
    groups = defaultdict(list)
    for row in rows:
        families = [name for name, flag in row.get("strategy_flags", {}).items() if flag is True]
        for name in families or ["UNCLASSIFIED"]:
            for period in ("all", row["session"][:4]):
                groups[period, name, *context_key(row), row["eligible"]].append(net(row))
    return [{"period": k[0], "strategy": k[1], "context": k[2:-1], "eligible": k[-1], **summary(v)}
            for k, v in sorted(groups.items(), key=lambda item: repr(item[0]))]


def calibration(pairs):
    if not pairs:
        return {"n": 0, "brier": None, "bins": []}
    bins = defaultdict(list)
    for probability, actual in pairs:
        bins[min(4, int(probability * 5))].append((probability, actual))
    return {"n": len(pairs), "brier": mean((p - y) ** 2 for p, y in pairs),
            "bins": [{"bin": k, "n": len(v), "forecast": mean(p for p, _ in v),
                      "observed": mean(y for _, y in v)} for k, v in sorted(bins.items())]}


def shift(reference, recent, minimum):
    if min(len(reference), len(recent)) < minimum:
        return {"status": "INSUFFICIENT_EVIDENCE", "reference_n": len(reference), "recent_n": len(recent)}
    left, right = mean(reference), mean(recent)
    scale = max(stdev(reference), stdev(recent))
    return {"status": "REVIEW" if abs(right - left) > scale else "OBSERVED",
            "reference_n": len(reference), "recent_n": len(recent), "reference_mean": left,
            "recent_mean": right, "standardized_shift": (right - left) / scale if scale else None}


def forecast_health(rows, sessions, cutoff, minimum):
    scored = defaultdict(list)
    index = {(r["security_id"], r["session"], r["horizon"]): r for r in rows
             if r["session"] in sessions and r["eligible"] and matured(r, cutoff)}
    for session in sessions:
        for prediction in forecasts(rows, session, minimum):
            row = index.get((prediction["security_id"], session, prediction["horizon"]))
            distribution = prediction["net_return_distribution"]
            if row is not None and distribution:
                scored[row["horizon"]].append((net(row), distribution))
    return {str(horizon): {"n": len(items), "mae": mean(abs(y - d["mean"]) for y, d in items),
                           "forecast_mean": mean(d["mean"] for _, d in items),
                           "coverage": mean(d["q10"] <= y <= d["q90"] for y, d in items),
                           "q10_breach_rate": mean(y < d["q10"] for y, d in items),
                           "calibration": calibration([(d["probability_positive_net"], y > 0) for y, d in items])}
            for horizon, items in scored.items()}


def monitor(rows, session, minimum):
    observed = [row for row in rows if visible(row) and row["session"] <= session]
    sessions = sorted({row["session"] for row in observed})
    reference, recent = set(sessions[-40:-20]), set(sessions[-20:])
    windows = [[row for row in observed if row["session"] in days] for days in (reference, recent)]
    features = {name: shift(*[[row[name] for row in window if number(row.get(name))] for window in windows], minimum)
                for name in FEATURES}
    # Historical re-scoring is bounded and uses the existing empirical estimator.
    matured_days = sorted({row["session"] for row in observed if row["eligible"] and matured(row, session)})
    forecast = [forecast_health(rows, days, session, minimum) for days in (matured_days[-10:-5], matured_days[-5:])]
    signals = [f"Review feature drift: {name}" for name, item in features.items() if item["status"] == "REVIEW"]
    for horizon in sorted(forecast[0].keys() & forecast[1].keys()):
        first, last = (window[horizon] for window in forecast)
        if min(first["n"], last["n"]) >= minimum:
            for metric, left, right in (
                    ("forecast drift", first["forecast_mean"], last["forecast_mean"]),
                    ("forecast error", first["mae"], last["mae"]),
                    ("probability calibration", first["calibration"]["brier"], last["calibration"]["brier"])):
                changed = abs(right - left) > first["mae"] if metric == "forecast drift" else right > left * 1.25
                if changed:
                    signals.append(f"Review {metric} at horizon {horizon}")
    prior, current = [[row for row in window if matured(row, session)] for window in windows]
    performance = shift([net(row) for row in prior if row["eligible"]],
                        [net(row) for row in current if row["eligible"]], minimum)
    if performance["status"] == "REVIEW" and performance["recent_mean"] < performance["reference_mean"]:
        signals.append("Review deterioration in eligible opportunity returns")
    family_returns = []
    for window in (prior, current):
        by_family = defaultdict(list)
        for row in window:
            if row["eligible"]:
                for name, flag in row.get("strategy_flags", {}).items():
                    if flag is True:
                        by_family[name, row["horizon"]].append(net(row))
        family_returns.append(by_family)
    strategy_health = []
    for name, horizon in sorted(family_returns[0].keys() | family_returns[1].keys()):
        comparison = shift(family_returns[0][name, horizon], family_returns[1][name, horizon], minimum)
        strategy_health.append({"strategy": name, "horizon": horizon, **comparison})
        if comparison["status"] == "REVIEW" and comparison["recent_mean"] < comparison["reference_mean"]:
            signals.append(f"Review deteriorating {name} opportunity returns at horizon {horizon}")
    return {"feature_health": features, "forecast_health": {"reference": forecast[0], "recent": forecast[1]},
            "strategy_health": strategy_health,
            "eligible_return_shift": performance, "regimes": [dict(Counter(row.get("regime") or "UNKNOWN"
                                                                         for row in window)) for window in windows],
            "candidate_reviews": signals}


def confirmed_outcomes(corpus, market, session, minimum):
    result = confirmed_metrics(corpus, market, session)
    groups = defaultdict(list)
    paired = defaultdict(lambda: ([], []))
    for row in corpus["confirmed"]:
        decision = row["decision"]
        actual = row["gross_return_pct"]
        groups[decision.get("strategy"), decision.get("regime"), decision.get("sector_regime")].append(actual)
        for name, value in decision["features"].items():
            if number(value):
                paired[name][actual > 0].append(value)
    result["gross_strategy_outcomes"] = [
        {"strategy": key[0], "regime": key[1], "sector_regime": key[2], **summary(values)}
        for key, values in sorted(groups.items(), key=lambda item: repr(item[0]))]
    result["gross_winner_loser_features"] = {name: shift(loss, win, minimum)
                                            for name, (loss, win) in paired.items()}
    result["episode_revisions"] = sorted(row["revision_sha256"] for row in corpus["confirmed"])
    return result


def daily(work, market, session, rows, minimum, positions, checksum, prior):
    corpus_path = contained(work, Path("reports/research") / market / "shadow_closed_corpus.json")
    confirmed = {"status": "INSUFFICIENT_EVIDENCE", "confirmed_consumed": 0}
    if corpus_path.is_file():
        try:
            corpus = _json(corpus_path)
            confirmed = confirmed_outcomes(corpus, market, session, minimum)
            confirmed["corpus_sha256"] = digest(corpus_path)
        except (KeyError, OSError, TypeError, ValueError):
            confirmed["status"] = "CONFIRMED_CORPUS_UNAVAILABLE_OR_INVALID"
    mature = [row for row in rows if matured(row, session)]
    groups = cohort_groups(row for row in contextualize([row for row in rows if row["session"] < session])
                           if row["eligible"] and matured(row, session))
    ranked = sorted((g for g in groups if g["period"] == "all" and g["n"] >= minimum),
                    key=lambda g: g["mean"])
    open_returns = [p["observed_return"] for p in positions if number(p.get("observed_return"))]
    health = monitor(rows, session, minimum)
    if prior:
        for key, item in prior.get("management", {}).items():
            if item["paired"] >= minimum and number(item["managed"].get("mean_giveback_pp")):
                if number(item.get("baseline_giveback_pp")) and item["managed"]["mean_giveback_pp"] > item["baseline_giveback_pp"]:
                    health["candidate_reviews"].append(f"Review simulated profit giveback at horizon {key}")
        portfolio = prior.get("portfolio_metrics", {})
        limits = prior.get("portfolio_settings", {})
        if portfolio.get("peak_sector_weight", 0) > limits.get("sector_cap", 1):
            health["candidate_reviews"].append("Review simulated sector concentration")
        if prior.get("peak_discretionary_turnover", 0) > limits.get("turnover_cap", 1) + 1e-8:
            health["candidate_reviews"].append("Review simulated discretionary turnover")
    return {"schema": SCHEMA, "classification": "ADVISORY_OWNER_REVIEW", "market": market, "session": session,
            "panel_sha256": checksum, "confirmed_execution": confirmed, "open_observations": summary(open_returns),
            "fixed_horizon": {"eligible": sum(row["eligible"] for row in mature),
                              "rejected": sum(not row["eligible"] for row in mature),
                              "unavailable_or_unmatured": len(rows) - len(mature)},
            "strategy_contexts": {"best": ranked[-1] if ranked else None, "worst": ranked[0] if ranked else None},
            "independent_research": prior, **health}


def persist(folder, report):
    directory = contained(folder, Path("learning_history") / report["session"])
    directory.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, sort_keys=True, indent=2, allow_nan=False).encode()
    path = contained(directory, Path(hashlib.sha256(payload).hexdigest() + ".json"))
    if path.is_file():
        if path.read_bytes() != payload:
            raise ValueError("retained learning observation checksum mismatch")
    else:
        _atomic(directory, path.name, payload)
    return path
