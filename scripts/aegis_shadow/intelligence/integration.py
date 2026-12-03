"""Isolated daily research report and owner-operated holdout evaluation."""
import hashlib
import json
from pathlib import Path

from scripts.aegis_local_state import contained, digest
from scripts.aegis_shadow.intelligence.assembly import assemble
from scripts.aegis_shadow.intelligence.lab import day, evaluate, forecasts, momentum_state, number, validate
from scripts.aegis_shadow.intelligence.learning import daily as daily_learning, persist as persist_learning
from scripts.aegis_shadow.intelligence.management import entry, position
from scripts.aegis_shadow.intelligence.opportunities import rank
from scripts.aegis_shadow.intelligence.portfolio_replay import daily_preview, replay as portfolio_replay
from scripts.aegis_shadow.intelligence.strategy_replay import evaluate_management
from scripts.aegis_shadow.pipeline import _atomic, _json
from scripts.aegis_shadow.position_history import read
from scripts.aegis_shadow.simulated_orders import BOOK


def _panel(path, market):
    payload = path.read_bytes()
    document = json.loads(payload)
    rows = validate(document, market)
    minimum = document.get("minimum_observations")
    if type(minimum) is not int or minimum < 2:
        raise ValueError("research panel requires a minimum observation count of at least two")
    return document, rows, minimum, hashlib.sha256(payload).hexdigest()


def panel(storage, market):
    return _panel(contained(storage, Path("inputs") / market / "research_panel.json"), market)


def accepted_panel(storage, market):
    private = contained(storage, Path("daily") / market)
    checkpoint = _json(contained(private, Path("accepted.json")))
    if checkpoint.get("market") != market or checkpoint.get("runner") != "new":
        raise ValueError("accepted research workspace identity mismatch")
    workspace = contained(private, Path(checkpoint["workspace"]))
    relative = Path(f"reports/research/intelligence/{market}/prepared_panel.json")
    result = _panel(contained(workspace, relative), market)
    if result[-1] != checkpoint.get("certification_state", {}).get(relative.as_posix()):
        raise ValueError("prepared research panel does not match accepted checkpoint")
    return result


def portfolio_settings(storage, market, document):
    path = contained(storage, Path("inputs") / market / "portfolio_research.json")
    defaults = {"capital": document["paper_starting_capital"]} if number(document.get("paper_starting_capital")) else {}
    return {**defaults, **(_json(path) if path.is_file() else {})}


def _prior_report(storage, market, session, name):
    folder = contained(storage, Path("research/intelligence") / market / "holdouts")
    if not folder.is_dir():
        return None
    pointer = contained(folder, Path(name))
    if not pointer.is_file():
        return None
    receipt = _json(pointer)
    if receipt.get("market") != market or not receipt.get("known_through"):
        return None
    try:
        known_through = day(receipt["known_through"])
    except ValueError:
        return None
    if known_through >= session:
        return None
    if (not isinstance(receipt.get("sha256"), str) or len(receipt["sha256"]) != 64
            or any(character not in "0123456789abcdef" for character in receipt["sha256"])):
        return None
    artifact = contained(folder, Path(receipt["sha256"] + ".json"))
    if not artifact.is_file() or digest(artifact) != receipt["sha256"]:
        return None
    report = _json(artifact)
    if (report.get("market"), report.get("holdout", {}).get("known_through")) != (market, receipt["known_through"]):
        return None
    return receipt, report


def portfolio_learning(storage, market, session):
    prior = _prior_report(storage, market, session, "portfolio-learning.json")
    if prior is None:
        return None
    receipt, report = prior
    simulated = report.get("portfolio_frozen_holdout", {})
    if simulated.get("classification") != "RESEARCH_ONLY_PORTFOLIOS":
        return None
    return {"classification": "HYPOTHETICAL_PORTFOLIO_LEARNING", "holdout_sha256": receipt["sha256"],
            "known_through": receipt["known_through"], "by_variant": {
                key: value["strategy_attribution"] for key, value in simulated["portfolios"].items()
                if "strategy_attribution" in value}}


def independent_learning(storage, market, session):
    try:
        prior = _prior_report(storage, market, session, "continuous-learning.json")
    except (KeyError, OSError, TypeError, ValueError):
        return None
    if prior is None:
        return None
    receipt, report = prior
    learning = report.get("continuous_learning", {})
    if learning.get("classification") != "ADVISORY_OWNER_REVIEW":
        return None
    portfolio = report.get("portfolio_frozen_holdout", {})
    variant = portfolio.get("portfolios", {}).get("net_downside_rotation", {})
    management = report.get("management_frozen_holdout", {}).get("metrics_by_horizon", {})
    return {"sha256": receipt["sha256"], "known_through": receipt["known_through"],
            "populations": learning["populations"],
            "candidate_features": {key: item["candidate_removals_from_validation"]
                                   for key, item in learning["feature_attribution"].items()},
            "model_attribution": [item for item in learning["model_attribution"]
                                  if item["regime"] == "ALL" and item["period"] == "all"],
            "strategy_selection": learning["strategy_selection"],
            "management_candidate": learning.get("management_challengers", {}).get("selected_parameters"),
            "portfolio_candidate": learning.get("portfolio_challengers", {}).get("selected_parameters"),
            "portfolio_metrics": variant.get("metrics", {}),
            "portfolio_settings": portfolio.get("settings", {}),
            "peak_discretionary_turnover": max((row.get("discretionary_turnover", 0)
                                                 for row in variant.get("curve", ())), default=0),
            "management": {key: {"paired": item["paired"], "managed": item["policies"]["managed"],
                                 "baseline_giveback_pp": item["policies"]["immediate"]["mean_giveback_pp"]}
                           for key, item in management.items()}}


def review(positions):
    output = []
    for episode, row in sorted(positions.items()):
        entry, price, stop = (row.get(key) for key in ("entry_price", "observed_price", "effective_stop"))
        valid = row.get("price_current") and all(number(value) and value > 0 for value in (entry, price))
        risk_valid = valid and row.get("stop_effective_for_observation") is True and number(stop) and stop > 0
        output.append({"episode_id": episode, "ticker": row.get("ticker"), "classification": "OBSERVATION_ONLY",
                       "observed_return": price / entry - 1 if valid else None,
                       "indicative_return_at_effective_stop": stop / entry - 1 if risk_valid else None,
                       "profit_giveback_pp": max(0, (price - stop) / entry * 100) if risk_valid and price > entry else None,
                       "target_state": row.get("target_state"), "effective_stop_evidence": bool(risk_valid)})
    return output


def management_reviews(journal, rows, session, minimum, previous_exits, open_research):
    entries = []
    holdings = []
    current = {(row["security_id"], row["horizon"]): row for row in rows if row["session"] == session
               and row.get("available_on", session) <= session}
    eligible = forecasts(rows, session, minimum)
    opportunities = {(item["security_id"], item["horizon"]): item for item in rank(rows, session, eligible)}
    held = {row.get("ticker") for row in journal["positions"].values()}
    for estimate in eligible:
        key = estimate["security_id"], estimate["horizon"]
        row = current[key]
        if row.get("ticker") not in held:
            candidate = entry(row, estimate["net_return_distribution"], opportunities[key],
                              can_reenter=row.get("ticker") in previous_exits)
            entries.append(dict(candidate, classification="RESEARCH_ONLY", score=opportunities[key].get("score")))
    history = {(item["security_id"], item["horizon"]): item["net_return_distribution"]
               for item in forecasts(rows, session, minimum, include_ineligible=True)}
    prior_day = max((row["session"] for row in rows if row["session"] < session), default=None)
    prior_rows = {(row["security_id"], row["horizon"]): row for row in rows if row["session"] == prior_day
                  and row.get("available_on", prior_day) <= prior_day}
    prior_forecasts = {(item["security_id"], item["horizon"]): item["net_return_distribution"]
                       for item in forecasts(rows, prior_day, minimum, include_ineligible=True)} if prior_day else {}
    by_ticker = {}
    for key, row in sorted(current.items(), key=lambda item: (abs(item[0][1] - 20), item[0])):
        by_ticker.setdefault(row.get("ticker"), (row, history.get(key)))
    for episode, observed in sorted(journal["positions"].items()):
        row, forecast = by_ticker.get(observed.get("ticker"), ({}, None))
        earlier = open_research.get(episode, {})
        peak = None
        if (earlier.get("entry_reference") == observed.get("entry_price") and not earlier.get("entry_reference_conflict")
                and number(earlier.get("max_observed_return_pct")) and number(observed.get("entry_price"))):
            peak = observed["entry_price"] * (1 + earlier["max_observed_return_pct"] / 100)
        key = row.get("security_id"), row.get("horizon")
        alternatives = [item["expected_net_return"] - item["downside"] for item in opportunities.values()
                        if item["status"] == "RESEARCH_CANDIDATE" and item["horizon"] == key[1]
                        and item["security_id"] != key[0] and current[(item["security_id"], item["horizon"])].get("ticker") not in held]
        holdings.append(dict(position(row, observed, forecast, peak, previous=prior_rows.get(key),
                                      previous_forecast=prior_forecasts.get(key), alternative=max(alternatives, default=None)),
                             episode_id=episode, ticker=observed.get("ticker"),
                             momentum_state=momentum_state(row) if row else None,
                             classification="RESEARCH_ONLY", proposal_timing="AFTER_OBSERVATION_CLOSE"))
    return entries, holdings


def simulator_reference(work, market, session, checksum):
    path = contained(work, BOOK)
    if not checksum or not path.is_file() or digest(path) != checksum:
        return None
    book = _json(path)
    if (book.get("market"), book.get("session"), book.get("schema")) != (market, session, "aegis.shadow.simulator_book.v1"):
        raise ValueError("simulator reference market, session or schema mismatch")
    equity, cash = book["ending_equity"], book["ending_cash"]
    shares, marks = book["ending_shares"], book["ending_marks"]
    if not all(number(value) for value in (equity, cash)) or equity <= 0 or not 0 <= cash <= equity:
        raise ValueError("simulator reference equity or cash is invalid")
    if set(shares) != set(marks) or not all(number(shares[t]) and shares[t] > 0 and number(marks[t]) and marks[t] > 0
                                             for t in shares):
        raise ValueError("simulator reference shares or closing marks are invalid")
    return book, [{"ticker": ticker, "weight": shares[ticker] * marks[ticker] / equity} for ticker in sorted(shares)]


def emit(context):
    work, storage, market, session = (context[key] for key in ("work", "storage", "market", "session"))
    journal = read(work, market, session)
    research = {"market": market, "session": session, "schema": "aegis.shadow.strategy_research.v1",
                "classification": "RESEARCH_ONLY", "forecast_status": "PANEL_UNAVAILABLE", "forecasts": [],
                "position_reviews": review(journal["positions"])}
    simulator_sha = context.get("simulator_ready")
    simulated_ref = simulator_reference(work, market, session, simulator_sha)
    warnings = []
    try:
        document, rows, minimum, checksum = panel(storage, market)
    except FileNotFoundError:
        document = assemble(context, journal=journal)
        if document is not None:
            prepared = contained(work, Path(f"reports/research/intelligence/{market}/prepared_panel.json"))
            document, rows, minimum, checksum = _panel(prepared, market)
    if document is not None:
        predictions = forecasts(rows, session, minimum)
        research.update(forecast_status="RESEARCH_ESTIMATES" if any(item["net_return_distribution"] for item in predictions)
                        else "INSUFFICIENT_EVIDENCE", forecasts=predictions, panel_sha256=checksum,
                        opportunities=rank(rows, session, predictions),
                        benchmark_id=document["benchmark_id"], minimum_observations=minimum)
    lifecycle_path = contained(work, Path(f"reports/context/canonical_lifecycle_{market}.json"))
    lifecycle = _json(lifecycle_path) if lifecycle_path.is_file() else {}
    eligible_exits = {row.get("ticker") for row in lifecycle.get("exits", ()) if row.get("exit_date")
                      and row["exit_date"] < session and row.get("record_type") == "REALIZED EXIT"}
    history_path = contained(work, Path(f"reports/research/{market}/shadow_open_episode_research.json"))
    receipt_path = contained(work, Path(".shadow-open-cohort-cache.json"))
    history = {}
    if receipt_path.is_file() and history_path.is_file():
        try:
            receipt = _json(receipt_path)
            chain = receipt.get("inputs", {}).get("chain", [])
            if chain and chain[0] == journal.get("observation_path") and receipt.get("output_sha256") == digest(history_path):
                history = _json(history_path)
        except (AttributeError, OSError, TypeError, ValueError):
            warnings.append("Retained open-episode research could not be verified")
    peaks = history.get("current_cohort", {}) if (history.get("market"), history.get("session")) == (market, session) else {}
    entries, holdings = management_reviews(journal, rows if document is not None else [], session,
                                           minimum if document is not None else 30, eligible_exits, peaks)
    research.update(entry_candidates=entries, management_reviews=holdings)
    if document is not None:
        path = contained(work, Path("reports/portfolio_v3.json" if market == "india" else "usa/reports/portfolio_v3.json"))
        held_portfolio = _json(path) if path.is_file() else {}
        existing = held_portfolio.get("snapshot", {}).get("positions", []) if (
            held_portfolio.get("market"), held_portfolio.get("asof")) == (market, context["asof"]) else []
        if (not all(number(item.get("weight")) and 0 <= item["weight"] <= 1 for item in existing)
                or len({item["ticker"] for item in existing}) != len(existing) or sum(item["weight"] for item in existing) > 1):
            existing = []
        cash = None
        basis = "DAILY_PORTFOLIO_TARGETS" if existing else "NO_ACCOUNT_REFERENCE"
        if simulated_ref:
            book, existing = simulated_ref
            cash = book["ending_cash"] / book["ending_equity"]
            basis = "RECONCILED_HYPOTHETICAL_HOLDINGS"
        research["portfolio_research"] = dict(
            daily_preview(rows, session, minimum, portfolio_settings(storage, market, document), existing, holdings,
                          cash_reference=cash), position_reference=basis)
        try:
            previous_learning = portfolio_learning(storage, market, session)
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            previous_learning = None
            warnings.append("Prior portfolio research could not be verified")
        if previous_learning is not None:
            research["prior_portfolio_learning"] = previous_learning
    folder = contained(work, Path("reports/research/intelligence") / market)
    folder.mkdir(parents=True, exist_ok=True)
    try:
        prior_learning = independent_learning(storage, market, session)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        prior_learning = None
        warnings.append("Prior continuous-learning research could not be verified")
    learning = daily_learning(work, market, session, rows if document is not None else [],
                              minimum if document is not None else 30, research["position_reviews"],
                              checksum if document is not None else None, prior_learning)
    if simulated_ref:
        book, _ = simulated_ref
        simulated = book["report"]
        learning["simulated_execution"] = {"classification": "HYPOTHETICAL_SESSION_ACCOUNTING",
            "book_sha256": simulator_sha, "fills": len(simulated["fills"]),
            "realized_pnl": simulated["realized_pnl"], "cash": book["ending_cash"], "equity": book["ending_equity"]}
    if warnings:
        research["evidence_warnings"] = warnings
    research["continuous_learning"] = learning
    research["learning_observation"] = persist_learning(folder, learning).relative_to(work).as_posix()
    history = contained(folder, Path("management_history") / session)
    history.mkdir(parents=True, exist_ok=True)
    snapshot = json.dumps({"classification": "RESEARCH_ONLY", "market": market, "session": session,
                           "journal_observation": journal.get("observation_path"), "entry_candidates": entries,
                           "management_reviews": holdings, "portfolio_research": research.get("portfolio_research")},
                          sort_keys=True, indent=2, allow_nan=False).encode()
    revision = hashlib.sha256(snapshot).hexdigest() + ".json"
    path = contained(history, Path(revision))
    if path.is_file() and path.read_bytes() != snapshot:
        raise ValueError("retained management observation checksum mismatch")
    if not path.exists():
        _atomic(history, revision, snapshot)
    research["management_observation"] = path.relative_to(work).as_posix()
    _atomic(folder, "strategy_research.json", json.dumps(research, sort_keys=True, indent=2, allow_nan=False).encode())


def run_holdout(root, markets):
    storage = contained(root, Path(".aegis-local/unified"))
    failed = False
    for market in markets:
        try:
            try:
                document, rows, minimum, checksum = panel(storage, market)
            except FileNotFoundError:
                document, rows, minimum, checksum = accepted_panel(storage, market)
            holdout_path = contained(storage, Path("inputs") / market / "research_holdout.json")
            holdout = _json(holdout_path) if holdout_path.is_file() else document["holdout"]
            settings = (rows, holdout["start"], holdout["end"], holdout["known_through"], minimum)
            report = evaluate(*settings)
            report["frozen_holdout"] = evaluate(*settings, frozen=True)
            report["management_walk_forward"] = evaluate_management(*settings)
            report["management_frozen_holdout"] = evaluate_management(*settings, frozen=True)
            if document.get("calendar"):
                config = portfolio_settings(storage, market, document)
                portfolio_args = (document, *settings[1:], config)
                report["portfolio_walk_forward"] = portfolio_replay(*portfolio_args)
                report["portfolio_frozen_holdout"] = portfolio_replay(*portfolio_args, frozen=True)
                if holdout.get("compare_ridge_strategy") is True:
                    report["portfolio_ridge_strategy_holdout"] = portfolio_replay(
                        *portfolio_args[:-1], dict(config, strategy_model="ridge"), frozen=True)
            else:
                report["portfolio_status"] = "REVIEWED_EXCHANGE_CALENDAR_UNAVAILABLE"
            if holdout.get("evaluate_models") is True:
                from scripts.aegis_shadow.intelligence.models import evaluate_models

                report["model_challengers"] = evaluate_models(*settings)
                report["frozen_model_challengers"] = evaluate_models(*settings, frozen=True)
            if holdout.get("learning_validation_start"):
                from scripts.aegis_shadow.intelligence.learning_research import (
                    evaluate_learning, management_attribution, management_challengers, portfolio_challengers, portfolio_episodes,
                    rotation_attribution,
                )

                validation_start = holdout["learning_validation_start"]
                report["continuous_learning"] = evaluate_learning(*settings, validation_start)
                report["continuous_learning"]["management_attribution"] = management_attribution(report["management_frozen_holdout"])
                portfolio = report.get("portfolio_frozen_holdout", {})
                episodes = portfolio_episodes(portfolio)
                report["continuous_learning"]["portfolio_episodes"] = episodes
                report["continuous_learning"]["rotation_attribution"] = rotation_attribution(portfolio, episodes)
                if holdout.get("management_challengers"):
                    report["continuous_learning"]["management_challengers"] = management_challengers(
                        *settings, validation_start, holdout["management_challengers"])
                if holdout.get("portfolio_challengers") and document.get("calendar"):
                    report["continuous_learning"]["portfolio_challengers"] = portfolio_challengers(
                        document, *settings[1:], validation_start, config, holdout["portfolio_challengers"])
            report.update(market=market, holdout=holdout, panel_sha256=checksum, benchmark_id=document["benchmark_id"],
                          minimum_observations=minimum, method="conditional_empirical_net_return_v1")
            payload = json.dumps(report, sort_keys=True, indent=2, allow_nan=False).encode()
            folder = contained(storage, Path("research/intelligence") / market / "holdouts")
            folder.mkdir(parents=True, exist_ok=True)
            name = hashlib.sha256(payload).hexdigest() + ".json"
            destination = contained(folder, Path(name))
            if destination.is_file() and destination.read_bytes() != payload:
                raise ValueError("retained holdout result checksum mismatch")
            if not destination.exists():
                _atomic(folder, name, payload)
            for field, pointer in (("portfolio_frozen_holdout", "portfolio-learning.json"),
                                   ("continuous_learning", "continuous-learning.json")):
                if field in report:
                    _atomic(folder, pointer, json.dumps({
                        "market": market, "known_through": holdout["known_through"], "sha256": destination.stem,
                    }, sort_keys=True).encode())
            print(f"{market} research holdout {destination}")
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
            print(f"{market} research holdout unavailable | {error}")
            failed = True
    return int(failed)
