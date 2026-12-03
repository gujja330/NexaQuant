"""Research-only strategy selection and constrained allocation."""
from collections import defaultdict
from math import sqrt
from statistics import correlation, mean

from scripts.aegis_shadow.intelligence.lab import number


METHODS = ("equal", "momentum", "inverse_volatility", "risk_budget", "confidence", "net_downside", "correlation", "expected_shortfall", "recorded_allocation")
FAMILIES = ("early", "small_persistent", "accelerating", "high", "quality_momentum", "pullback_continuation",
            "breakout", "low_volatility", "defensive")


def settings(document):
    defaults = {"capital": 1000000, "cash_floor": .1, "name_cap": .1, "sector_cap": .3, "max_positions": 12,
                "participation": .01, "turnover_cap": .25, "rotation_buffer": .01, "horizon": 5,
                "strategy_minimum": 12, "strategy_shrinkage": 20, "target_daily_volatility": .01}
    defaults["strategy_model"] = "shrunk"
    if not isinstance(document, dict) or document.keys() - defaults.keys():
        raise ValueError("unknown portfolio research setting")
    cfg = {**defaults, **document}
    integers = ("max_positions", "horizon", "strategy_minimum")
    if any(type(cfg[key]) is not int or cfg[key] < 1 for key in integers):
        raise ValueError("portfolio counts must be positive integers")
    fractions = ("cash_floor", "name_cap", "sector_cap", "participation", "turnover_cap", "target_daily_volatility")
    if any(not number(cfg[key]) or not 0 < cfg[key] < 1 for key in fractions):
        raise ValueError("portfolio limits must be fractions strictly between zero and one")
    if any(not number(cfg[key]) or cfg[key] <= 0 for key in ("capital", "rotation_buffer", "strategy_shrinkage")):
        raise ValueError("invalid capital, rotation buffer, or shrinkage")
    if cfg["strategy_model"] not in {"shrunk", "ridge"}:
        raise ValueError("unknown adaptive strategy model")
    return cfg


def families(row, volatility_reference):
    flags = row.get("strategy_flags", {})
    result = [name for name in FAMILIES if flags.get(name) is True]
    vol = row.get("daily_volatility")
    if number(vol) and number(volatility_reference) and 0 < vol <= volatility_reference:
        result.append("low_volatility")
        if row.get("regime") == "BENCHMARK_NONPOSITIVE" and flags.get("quality_momentum") is True:
            result.append("defensive")
    return set(result)


def strategies(rows, session, cfg, *, train_before=None):
    cutoff = min(session, train_before or session)
    eligible = [row for row in rows if row["horizon"] == cfg["horizon"] and row["eligible"]]
    current = [row for row in eligible if row["session"] == session and row.get("available_on", session) <= session]
    history = [row for row in eligible if row.get("available_on", row["session"]) <= row["session"]
               and row.get("outcome", {}).get("available_on", cutoff) < cutoff]
    by_day = defaultdict(list)
    for row in eligible:
        if row["session"] > session or row.get("available_on", row["session"]) > row["session"]:
            continue
        if number(row.get("daily_volatility")) and row["daily_volatility"] > 0:
            by_day[row["session"]].append(row["daily_volatility"])
    refs = {day: sorted(values)[(len(values) - 1) // 2] for day, values in by_day.items()}
    outcomes = defaultdict(list)
    for row in history:
        net = row["outcome"]["gross_return"] - row["outcome"]["round_trip_cost"]
        for family in families(row, refs.get(row["session"])):
            outcomes[row.get("regime"), family].append(net)
    predictor = None
    if cfg["strategy_model"] == "ridge" and outcomes:
        from sklearn.feature_extraction import DictVectorizer
        from sklearn.linear_model import Ridge

        def vector(regime, family):
            return {f"regime={regime}": 1, f"family={family}": 1, f"interaction={regime}/{family}": 1}

        keys = list(outcomes)
        encoder = DictVectorizer(sparse=False)
        design = encoder.fit_transform(vector(*key) for key in keys)
        model = Ridge(alpha=cfg["strategy_shrinkage"]).fit(design, [
            mean(values) - mean(max(0, -value) for value in values) for values in outcomes.values()],
            sample_weight=[len(values) for values in outcomes.values()])

        def predictor(regime, family):
            return float(model.predict(encoder.transform([vector(regime, family)]))[0])

    result = {}
    for row in current:
        candidates = []
        for family in sorted(families(row, refs.get(session))):
            sample = outcomes[row.get("regime"), family]
            count = len(sample)
            if count < cfg["strategy_minimum"]:
                continue
            downside = mean(max(0, -value) for value in sample)
            score = (predictor(row.get("regime"), family) if predictor else
                     (mean(sample) - downside) * count / (count + cfg["strategy_shrinkage"]))
            if score > 0:
                candidates.append({"strategy": family, "score": score, "observations": count,
                                   "average_net": mean(sample), "downside": downside,
                                   "selection_model": cfg["strategy_model"]})
        if candidates:
            result[row["security_id"]] = max(candidates, key=lambda item: (item["score"], item["strategy"]))
    return result


def _paired(left, right):
    a, b = left.get("daily_returns", {}), right.get("daily_returns", {})
    common = sorted(a.keys() & b.keys())[-60:]
    if len(common) < 15:
        return None
    first, second = [a[key] for key in common], [b[key] for key in common]
    if not all(number(value) for value in first + second) or len(set(first)) < 2 or len(set(second)) < 2:
        return None
    return correlation(first, second)


def allocate(candidates, cfg, method, equity):
    if method not in METHODS or not number(equity) or equity <= 0:
        raise ValueError("invalid portfolio allocation method or equity")
    selected = []
    weights = {}
    for item in candidates:
        if item["security_id"] in weights or not all(number(item.get(key)) and item[key] > 0 for key in ("volatility", "liquidity")):
            continue
        vol = item["volatility"]
        forecast = item.get("forecast") or {}
        downside = max(0, -forecast.get("q10", 0))
        uncertainty = forecast.get("q90", 0) - forecast.get("q10", 0)
        expected = forecast.get("mean", 0)
        if method == "recorded_allocation":
            weight = item.get("recorded_weight", 0)
            if not number(weight):
                continue
        elif method == "equal":
            weight = 1
        elif method == "momentum":
            weight = max(0, item.get("momentum", 0))
        elif method == "inverse_volatility":
            weight = 1 / vol
        elif method == "risk_budget":
            weight = 1 / (vol + downside / sqrt(cfg["horizon"]))
        elif method == "confidence":
            weight = max(0, forecast.get("probability_positive_net", .5) - .5) / (vol + uncertainty)
        elif method == "expected_shortfall":
            if not number(forecast.get("expected_shortfall_10")):
                continue
            weight = max(0, expected) / (max(0, -forecast["expected_shortfall_10"]) + vol)
        else:
            weight = max(0, expected) / (downside + uncertainty + vol)
        if weight <= 0:
            continue
        if method == "correlation":
            correlations = [_paired(item, other) for other in selected]
            if any(value is None for value in correlations):
                continue
            weight /= 1 + sum(max(0, value) for value in correlations)
        weights[item["security_id"]] = weight
        selected.append(item)
        if len(selected) >= cfg["max_positions"]:
            break
    if not selected:
        return {"weights": {}, "cash_weight": 1.0, "estimated_daily_volatility": None, "reason": "No qualified portfolio evidence"}
    budget = 1 - cfg["cash_floor"]
    total = sum(weights.values())
    output, sectors = {}, defaultdict(float)
    for item in selected:
        key, sector = item["security_id"], item.get("sector") or "UNCLASSIFIED"
        requested = weights[key] * min(1, budget / total) if method == "recorded_allocation" else budget * weights[key] / total
        weight = min(requested, cfg["name_cap"], max(0, cfg["sector_cap"] - sectors[sector]),
                     item["liquidity"] * cfg["participation"] / equity)
        if weight > 0:
            output[key] = weight
            sectors[sector] += weight
    weighted = [(item, output.get(item["security_id"], 0) * item["volatility"]) for item in selected]
    variance = sum(value ** 2 for _, value in weighted)
    missing_pairs = 0
    for i, (left, a) in enumerate(weighted):
        for right, b in weighted[i + 1:]:
            if a == 0 or b == 0:
                continue
            rho = _paired(left, right)
            missing_pairs += int(rho is None)
            variance += 2 * a * b * (1 if rho is None else rho)
    # Pairwise samples may not define a coherent covariance matrix. Retain
    # the conservative sum-of-volatilities bound for risk-budget enforcement.
    upper_bound = sum(value for _, value in weighted)
    scale = min(1, cfg["target_daily_volatility"] / upper_bound) if upper_bound else 1
    return {"weights": {key: value * scale for key, value in output.items()}, "cash_weight": 1 - sum(output.values()) * scale,
            "estimated_daily_volatility": sqrt(variance) * scale if variance >= 0 and not missing_pairs else None,
            "conservative_daily_volatility_bound": upper_bound * scale, "missing_correlation_pairs": missing_pairs,
            "reason": "Residual cash reflects exposure, volatility, liquidity and concentration limits"}
