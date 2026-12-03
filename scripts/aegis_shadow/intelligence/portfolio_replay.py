"""Portfolio walk-forward replay over recorded private panel observations."""
from collections import defaultdict
from math import isclose, sqrt
from statistics import mean, pstdev

from scripts.aegis_shadow.intelligence.lab import day, forecasts, number
from scripts.aegis_shadow.intelligence.management import entry, position
from scripts.aegis_shadow.intelligence.opportunities import rank
from scripts.aegis_shadow.intelligence.portfolio_allocation import METHODS, allocate, settings, strategies
from scripts.aegis_shadow.intelligence.portfolio_book import Book


def evidence(rows, session, minimum, cfg, *, train_before=None):
    today = {row["security_id"]: row for row in rows if row["session"] == session and row["horizon"] == cfg["horizon"]
             and row.get("available_on", session) <= session}
    predictions = [item for item in forecasts(rows, session, minimum, train_before=train_before, include_ineligible=True)
                   if item["horizon"] == cfg["horizon"]]
    distributions = {item["security_id"]: item["net_return_distribution"] for item in predictions}
    ranked = rank(rows, session, [item for item in predictions if today[item["security_id"]]["eligible"]])
    selected = strategies(rows, session, cfg, train_before=train_before)
    opportunities = {item["security_id"]: item for item in ranked}
    pool = []
    for key, row in sorted(today.items()):
        if not row["eligible"]:
            continue
        estimate, opportunity = distributions.get(key), opportunities.get(key, {})
        plan = entry(row, estimate, opportunity)
        if (not number(row.get("atr14")) or row["atr14"] <= 0 or not number(row.get("signal_close"))
                or row["signal_close"] <= 0 or not number(row.get("modeled_round_trip_cost"))
                or not 0 <= row["modeled_round_trip_cost"] < 2):
            continue
        downside = estimate["mean"] + min(0, estimate["q10"]) if estimate else None
        sector = row.get("sector")
        if not isinstance(sector, str) or sector.strip().casefold() in {"", "unknown", "n/a"}:
            sector = "UNCLASSIFIED"
        pool.append({"security_id": key, "sector": sector, "plan": plan,
                     "strategy": selected.get(key), "forecast": estimate, "utility": downside,
                     "row": row, "volatility": row.get("daily_volatility"), "liquidity": row.get("liquidity_proxy"),
                     "momentum": row.get("momentum_medium") or 0, "daily_returns": row.get("daily_returns", {}),
                     "recorded_weight": row.get("recorded_weight"),
                     "score": opportunity.get("score")})
    return today, distributions, sorted(pool, key=lambda item: (-(item["score"] or 0), item["security_id"]))


def _order(item, weight, *, baseline=False, completion=False, reason="ALLOCATE"):
    row, plan = item["row"], item["plan"]
    cost = row.get("modeled_round_trip_cost")
    if not number(cost) or not 0 <= cost < 2:
        return None
    staged = not baseline and not completion and plan["entry_action"] == "STAGED_ENTRY"
    floor = 0 if baseline else plan["invalidation"]
    return {"side": "BUY", "weight": weight / 2 if staged else weight,
            "staged_target": weight if staged else None, "completes_tranche": completion,
            "zone": [0, None] if baseline else plan["zone"], "invalidation": floor, "cost": cost,
            "liquidity": item["liquidity"], "sector": item["sector"], "atr": row["atr14"],
            "strategy": (item.get("strategy") or {}).get("strategy"), "forecast": item["forecast"],
            "selection_model": (item.get("strategy") or {}).get("selection_model"),
            "entry_rationale": plan.get("reasons", plan.get("reason")),
            "entry_features": {key: row.get(key) for key in ("momentum_short", "momentum_medium", "momentum_long",
                                                             "relative_strength", "daily_volatility", "liquidity_proxy")},
            "sector_regime": row.get("sector_regime"),
            "regime": row.get("regime"), "reason": reason}


def _sell(holding, fraction, reason, *, risk=False):
    return {"side": "SELL", "fraction": fraction, "reason": reason, "cost": holding["cost"],
            "liquidity": holding["liquidity"], "risk": risk}


def _admissible(pool):
    return [item for item in pool if item["strategy"] and item["plan"]["entry_action"] in {"ENTER", "REENTRY", "STAGED_ENTRY"}]


def daily_preview(rows, session, minimum, config, existing, management, *, cash_reference=None):
    cfg = settings(config)
    today, distributions, pool = evidence(rows, session, minimum, cfg)
    candidates = _admissible(pool)
    allocation = allocate(candidates, cfg, "net_downside", cfg["capital"])
    entries = [{"security_id": item["security_id"], "ticker": item["row"].get("ticker"),
                "strategy": item["strategy"], "target_weight": allocation["weights"][item["security_id"]],
                "hold_utility": item["utility"], "expected_net_return": item["forecast"]["mean"],
                "evidence_quality": "MODELED", "entry_action": item["plan"]["entry_action"]}
               for item in candidates if item["security_id"] in allocation["weights"]]
    current = {item["ticker"]: item["weight"] for item in existing}
    available_cash = cash_reference if cash_reference is not None else (1 - sum(current.values()) if existing else None)
    alternatives = [item for item in entries if item["ticker"] not in current and number(item["hold_utility"])]
    rotation = []
    reductions = [{"episode_id": item["episode_id"], "ticker": item.get("ticker"), "action": item["holding_action"],
                   "fraction": item["fraction"], "reason": item["reason"]}
                  for item in management if item["holding_action"] in {"REDUCE_CANDIDATE", "EXIT_CANDIDATE"}]
    if available_cash is not None and alternatives:
        best = max(alternatives, key=lambda item: (item["hold_utility"], item["security_id"]))
        for item in management:
            ticker = item.get("ticker")
            if ticker not in current or item["holding_action"] != "HOLD":
                continue
            matching = [row for row in today.values() if row.get("ticker") == ticker]
            if len(matching) != 1:
                continue
            source = matching[0]
            existing_forecast = distributions.get(source["security_id"])
            if existing_forecast is None:
                continue
            existing_utility = existing_forecast["mean"] + min(0, existing_forecast["q10"])
            destination = today[best["security_id"]]
            costs = [row.get("modeled_round_trip_cost") for row in (source, destination)]
            if not all(number(value) and value >= 0 for value in costs):
                continue
            benefit = best["hold_utility"] - existing_utility - sum(costs) / 2
            if benefit > cfg["rotation_buffer"] and best["target_weight"] > max(0, available_cash - cfg["cash_floor"]):
                rotation.append({"from_episode": item["episode_id"], "replacement": best["security_id"],
                                 "advantage_after_cost": benefit, "evidence_quality": "MODELED"})
    return {"classification": "RESEARCH_ONLY_ALLOCATION", "allocation": allocation, "candidates": entries,
            "rotation_candidates": sorted(rotation, key=lambda item: (-item["advantage_after_cost"], item["from_episode"]))[:1],
            "reduction_candidates": reductions, "existing_cash_weight": available_cash,
            "capital_efficiency": sum(item["target_weight"] * item["expected_net_return"] for item in entries),
            "forecast_coverage": sum(value is not None for value in distributions.values())}


def plan_day(book, today, distributions, pool, marks, cfg, method, *, rotation, baseline=False):
    candidates = (sorted(pool, key=lambda item: (-item["momentum"], item["security_id"])) if method == "momentum"
                  else sorted(pool, key=lambda item: item["security_id"]) if baseline else _admissible(pool))
    allocation = allocate(candidates, cfg, method, book.equity(marks))
    orders, observations, stopped = {}, {}, set()
    choices = {item["security_id"]: item for item in candidates}
    utilities = {}
    equity = book.equity(marks)
    sector_values = book.exposures(marks)
    investable = equity - book.cash
    cash_reduction = max(0, equity * cfg["cash_floor"] - book.cash) / investable if investable else 0
    for key, holding in book.holdings.items():
        close = marks[key]
        holding["peak"] = max(holding["peak"], close)
        holding["trough"] = min(holding.get("trough", holding["entry_price"]), close)
        holding["target_reached"] = holding.get("target_reached", False) or close >= holding["target"]
        row = today.get(key, {})
        forecast = distributions.get(key)
        if number(row.get("liquidity_proxy")) and row["liquidity_proxy"] > 0:
            holding["liquidity"] = row["liquidity_proxy"]
        if baseline:
            weight = holding["quantity"] * close / book.equity(marks)
            target = allocation["weights"].get(key, 0)
            if weight - target > cfg["rotation_buffer"]:
                orders[key] = _sell(holding, (weight - target) / weight, "BASELINE_REBALANCE")
            continue
        decision = position(row, {"price_current": True, "observed_price": close, "entry_price": holding["entry_price"],
                                  "effective_stop": holding["stop"], "stop_effective_for_observation": True,
                                  "target": holding["target"], "target_state": "REACHED" if close >= holding["target"] else "NOT_REACHED"},
                            forecast, holding["peak"])
        observations[key] = decision
        utilities[key] = decision.get("hold_utility")
        if decision["exit_action"] == "AUTHORIZED_RISK_REVIEW":
            orders[key] = _sell(holding, 1, "CLOSE_STOP_NEXT_OPEN", risk=True)
            stopped.add(key)
        elif decision["exit_action"] == "EXIT_RESEARCH":
            orders[key] = _sell(holding, 1, "RESEARCH_EXIT")
        elif decision["profit_booking_action"] == "PARTIAL_BOOKING" and not holding["booked"]:
            orders[key] = _sell(holding, decision["fraction"], "PARTIAL_BOOKING")
        if decision["proposed_stop"] is not None:
            holding["stop"] = max(holding["stop"], decision["proposed_stop"])
        value = holding["quantity"] * close
        sector = sector_values[holding["sector"]]
        trim_fraction = max(0, 1 - equity * cfg["name_cap"] / value,
                            1 - equity * cfg["sector_cap"] / sector, cash_reduction)
        if trim_fraction > cfg["rotation_buffer"] and trim_fraction > orders.get(key, {}).get("fraction", 0):
            orders[key] = _sell(holding, trim_fraction, "CONCENTRATION_OR_CASH_REDUCTION", risk=True)

    rotation_pairs = []
    replacements = [item for item in candidates if item["security_id"] not in book.holdings and
                    item["security_id"] in allocation["weights"] and number(item["utility"])]
    sources = [(value, key) for key, value in utilities.items() if number(value) and key not in orders]
    if rotation and replacements and sources:
        challenger = max(replacements, key=lambda item: (item["utility"], item["security_id"]))
        utility, key = min(sources)
        replacement = challenger["security_id"]
        switch_cost = (challenger["row"]["modeled_round_trip_cost"] + book.holdings[key]["cost"]) / 2
        needed = allocation["weights"][replacement] * book.equity(marks)
        capacity = max(0, book.cash - cfg["cash_floor"] * book.equity(marks))
        if (challenger["utility"] - utility > switch_cost + cfg["rotation_buffer"]
                and (needed > capacity or len(book.holdings) >= cfg["max_positions"])):
            orders[key] = _sell(book.holdings[key], 1, "ROTATION_EXIT")
            rotation_pairs.append({"exits": key, "replacement": replacement,
                                   "net_advantage": challenger["utility"] - utility - switch_cost})

    for key, target in allocation["weights"].items():
        if key in orders or key in stopped:
            continue
        item = choices[key]
        holding = book.holdings.get(key)
        if holding and not baseline:
            thesis = observations.get(key, {})
            if thesis.get("holding_action") != "HOLD" or not number(utilities.get(key)) or utilities[key] <= 0:
                continue
            if holding["booked"]:
                continue
            if holding["staged_target"] is not None:
                flags = item["row"].get("strategy_flags", {})
                if not any(flags.get(name) for name in ("accelerating", "breakout", "pullback_continuation")):
                    continue
                desired = min(target, holding["staged_target"])
                orders[key] = _order(item, desired, completion=True, reason="CONFIRMED_SECOND_TRANCHE")
                continue
        weight = holding["quantity"] * marks[key] / book.equity(marks) if holding else 0
        if target > weight + (cfg["rotation_buffer"] if holding else 0):
            orders[key] = _order(item, target, baseline=baseline, completion=holding is not None,
                                 reason="INCREASE" if holding else "ENTER")
    for pair in rotation_pairs:
        replacement = pair["replacement"]
        if orders.get(replacement):
            orders[replacement]["requires_exit"] = pair["exits"]
    return {"orders": {key: order for key, order in orders.items() if order is not None},
            "allocation": allocation, "rotation_pairs": rotation_pairs, "holding_reviews": observations}


def recorded_bars(document, known_through):
    market_bars, benchmark = defaultdict(dict), {}

    def retain(store, session, bar):
        price = {key: bar[key] for key in ("open", "close")}
        if not all(number(value) and value > 0 for value in price.values()):
            raise ValueError("invalid observed opening or closing mark")
        if session in store and store[session] != price:
            raise ValueError("conflicting observed price revisions require reconciliation")
        store[session] = price

    for row in document["rows"]:
        session = row["session"]
        if row.get("available_on", session) <= known_through:
            if row.get("execution_bar"):
                retain(market_bars[row["security_id"]], session, row["execution_bar"])
            if row.get("benchmark_bar"):
                retain(benchmark, session, row["benchmark_bar"])
        if row.get("outcome", {}).get("available_on", "9999") <= known_through:
            for bar in row.get("execution_path", ()):
                retain(market_bars[row["security_id"]], day(bar["session"]), bar)
    sessions = document.get("calendar")
    if not sessions or sessions != sorted(set(sessions)):
        raise ValueError("portfolio replay requires the reviewed exchange session list")
    return [day(session) for session in sessions], market_bars, benchmark


def _metrics(curve, fills, capital):
    values = [capital] + [item["equity"] for item in curve]
    returns = [right / left - 1 for left, right in zip(values, values[1:])]
    volatility = pstdev(returns) if len(returns) > 1 else 0
    downside = sqrt(mean(min(0, value) ** 2 for value in returns))
    crest, drawdown = capital, 0.0
    for value in values:
        crest = max(crest, value)
        drawdown = max(drawdown, 1 - value / crest)
    realized = [fill["realized_net"] for fill in fills if fill["realized_net"] is not None]
    losses = sum(max(0, -value) for value in realized)
    tail = sorted(returns)[:max(1, (len(returns) + 19) // 20)]
    sold = [fill for fill in fills if fill["side"] == "SELL"]
    capture = [(fill["price"] - fill["entry_price"]) / (fill["close_peak"] - fill["entry_price"])
               for fill in sold if fill["close_peak"] > fill["entry_price"]]
    regime = defaultdict(list)
    for item, daily_return in zip(curve, returns, strict=True):
        regime[item["regime"] or "UNKNOWN"].append(daily_return)
    return {"net_return": values[-1] / capital - 1, "maximum_drawdown": drawdown,
            "sharpe_zero_cash_rate": mean(returns) / volatility * sqrt(252) if volatility else None,
            "sortino_zero_cash_rate": mean(returns) / downside * sqrt(252) if downside else None,
            "daily_expected_shortfall_05": mean(tail), "annualized_volatility": volatility * sqrt(252),
            "profit_factor": sum(max(0, value) for value in realized) / losses if losses else None,
            "mean_capital_utilization": mean(1 - item["cash"] / item["equity"] for item in curve),
            "turnover_to_starting_capital": sum(fill["notional"] for fill in fills) / capital,
            "transaction_costs": sum(fill["fees"] for fill in fills),
            "peak_sector_weight": max(item["largest_sector_weight"] for item in curve),
            "mean_exit_capture": mean(capture) if capture else None,
            "mean_exit_giveback_pp": mean(max(0, (fill["close_peak"] - fill["price"]) / fill["entry_price"] * 100)
                                           for fill in sold) if sold else None,
            "by_regime": {key: {"sessions": len(data), "mean_daily_return": mean(data)} for key, data in sorted(regime.items())}}


def attribution(fills, holdings, closes, capital):
    groups = defaultdict(lambda: {"entry_fills": 0, "exit_fills": 0, "loss_fills": 0,
                                  "realized_net": 0.0, "unrealized": 0.0, "fees": 0.0})
    for fill in fills:
        key = fill["strategy"], fill["regime"] or "UNKNOWN", fill["model_version"], fill["selection_model"]
        group = groups[key]
        group["fees"] += fill["fees"]
        if fill["side"] == "BUY":
            group["entry_fills"] += 1
        else:
            group["exit_fills"] += 1
            group["realized_net"] += fill["realized_net"]
            group["loss_fills"] += int(fill["realized_net"] < 0)
    for symbol, holding in holdings.items():
        key = holding["strategy"], holding["regime"] or "UNKNOWN", holding["model_version"], holding["selection_model"]
        groups[key]["unrealized"] += holding["quantity"] * (closes[symbol] - holding["basis"])
    return [dict(value, strategy=key[0], regime=key[1], model_version=key[2], selection_model=key[3],
                 portfolio_contribution=(value["realized_net"] + value["unrealized"]) / capital)
            for key, value in sorted(groups.items())]


def replay(document, start, end, known_through, minimum, config, *, frozen=False):
    start, end, known_through = map(day, (start, end, known_through))
    if not start <= end <= known_through:
        raise ValueError("invalid portfolio holdout")
    cfg = settings(config)
    calendar, bars, benchmark = recorded_bars(document, known_through)
    sessions = [session for session in calendar if start <= session <= end]
    if not sessions:
        raise ValueError("no reviewed portfolio sessions in the holdout")
    holdout = {session: evidence(document["rows"], session, minimum, cfg, train_before=start if frozen else None)
               for session in sessions}
    variants = [(method, False) for method in METHODS] + [("net_downside", True)]
    results = {}
    for method, rotation in variants:
        key = f"{method}_rotation" if rotation else method
        if method == "recorded_allocation" and not any(number(row.get("recorded_weight"))
                for today, _, _ in holdout.values() for row in today.values()):
            results[key] = {"status": "RESEARCH_INSUFFICIENT_EVIDENCE", "reason": "Recorded portfolio targets unavailable"}
            continue
        book, pending, curve, decisions = Book(cfg["capital"]), {}, [], []
        baseline = method in {"equal", "momentum", "recorded_allocation"}
        try:
            for session in sessions:
                observed = {key: history[session] for key, history in bars.items() if session in history}
                openings = {key: bar["open"] for key, bar in observed.items()}
                closings = {key: bar["close"] for key, bar in observed.items()}
                if not openings:
                    raise ValueError(f"no observed portfolio prices for {session}")
                open_equity = book.equity(openings)
                turnover = cfg["turnover_cap"] * open_equity
                discretionary_notional = 0.0
                for symbol, holding in book.holdings.items():
                    if not baseline and openings[symbol] <= holding["stop"]:
                        pending[symbol] = _sell(holding, 1, "GAP_STOP", risk=True)
                carried = {}
                for symbol, order in sorted(pending.items(), key=lambda item: (item[1]["side"] != "SELL",
                        not item[1].get("risk"), -item[1].get("weight", 0), item[0])):
                    used = book.execute(symbol, order, openings, session, cfg, float("inf") if order.get("risk") else turnover)
                    if not order.get("risk"):
                        discretionary_notional += used
                    turnover = max(0, turnover - used)
                    if order.get("risk") and order.get("fraction") == 1 and symbol in book.holdings:
                        carried[symbol] = order
                    if used and order["reason"] == "PARTIAL_BOOKING" and symbol in book.holdings:
                        book.holdings[symbol]["booked"] = True
                today, predictions, pool = holdout[session]
                if method == "recorded_allocation" and not any(number(row.get("recorded_weight")) for row in today.values()):
                    decision = {"orders": {}, "allocation": {"reason": "Recorded target weights unavailable"},
                                "rotation_pairs": [], "holding_reviews": {}}
                else:
                    decision = plan_day(book, today, predictions, pool, closings, cfg, method, rotation=rotation, baseline=baseline)
                pending = {**decision["orders"], **carried}
                equity = book.equity(closings)
                realized = sum(fill["realized_net"] or 0 for fill in book.fills)
                unrealized = sum(holding["quantity"] * (closings[symbol] - holding["basis"])
                                 for symbol, holding in book.holdings.items())
                if (equity <= 0 or book.cash < -1e-8 or
                        not isclose(equity, cfg["capital"] + realized + unrealized, rel_tol=1e-10, abs_tol=1e-8)):
                    raise ValueError("portfolio accounting conservation failed")
                curve.append({"session": session, "equity": equity, "cash": book.cash,
                              "discretionary_turnover": discretionary_notional / open_equity,
                              "realized_net": realized, "unrealized": unrealized,
                              "regime": next((row.get("regime") for row in today.values()), None),
                              "largest_sector_weight": max(book.exposures(closings).values(), default=0) / equity})
                decisions.append(dict(decision, session=session))
            metrics = _metrics(curve, book.fills, cfg["capital"])
            results[key] = {"metrics": metrics, "curve": curve, "fills": book.fills,
                            "closing_holdings": book.holdings, "closing_cash": book.cash,
                            "strategy_attribution": attribution(book.fills, book.holdings, closings, cfg["capital"]),
                            "unexecuted_at_end": list(pending), "decisions": decisions}
        except ValueError as error:
            results[key] = {"status": "RESEARCH_INSUFFICIENT_EVIDENCE", "reason": str(error)}
    bench = benchmark[sessions[-1]]["close"] / benchmark[sessions[1]]["open"] - 1 if len(sessions) > 1 and all(
        session in benchmark for session in sessions) else None
    reference = document.get("reviewed_r2_equity", {})
    r2 = None
    if (reference.get("market") == document.get("market") and reference.get("source") and reference.get("policy_version")
            and reference.get("initial_capital") == cfg["capital"] and reference.get("available_on")
            and sessions[-1] <= day(reference["available_on"]) <= known_through):
        marks = reference.get("closing_equity", {})
        if set(marks) == set(sessions) and all(number(value) and value > 0 for value in marks.values()):
            r2 = marks[sessions[-1]] / cfg["capital"] - 1
    for result in results.values():
        if "metrics" in result:
            result["metrics"]["benchmark_relative_return"] = result["metrics"]["net_return"] - bench if bench is not None else None
            result["metrics"]["reviewed_r2_relative_return"] = result["metrics"]["net_return"] - r2 if r2 is not None else None
    return {"classification": "RESEARCH_ONLY_PORTFOLIOS", "settings": cfg, "benchmark_return": bench,
            "reviewed_r2_return": r2, "sessions": sessions, "portfolios": results}
