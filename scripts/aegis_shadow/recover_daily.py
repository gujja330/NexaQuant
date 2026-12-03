"""Apply evidenced simulated missed-session exits to a private attempt only."""
import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

from backend.research import opportunity_registry
from scripts.aegis_local_state import contained, digest
from scripts.aegis_shadow.pipeline import _atomic, _json
from scripts.aegis_shadow.effective_risk import stop_levels
from scripts.aegis_shadow.replay import replay
from scripts.aegis_shadow.risk_intervals import resolve


def _ledger(work, market):
    return contained(work, Path(f"reports/context/shadow_recovery_events_{market}.json"))


def _complete_bars(work, market, position, ticker, sessions, *, acquire=False):
    """Read missing observations from a reviewed immutable price snapshot."""
    source = position.get("bar_source")
    if not source or all(day in position["bars"] for day in sessions):
        return
    if market == "india":
        ticker = ticker.removesuffix(".NS").removesuffix(".BO")
    folder = "data/raw/india" if market == "india" else "usa/data/raw/us"
    path = contained(work, Path(folder) / f"{ticker}_D1.parquet")
    basis = source.get("price_basis")
    if not basis:
        return
    file_matches = path.is_file() and bool(source.get("sha256")) and digest(path) == source["sha256"]
    if not file_matches and not source.get("closes_sha256"):
        return
    import pandas as pd

    selected = {}
    if path.is_file():
        prices = pd.read_parquet(path)
        index = pd.to_datetime(prices.index, errors="raise").strftime("%Y-%m-%d")
        if not index.is_unique:
            raise ValueError("reviewed historical price file has duplicate sessions")
        closes = prices["close" if "close" in prices.columns else "Close"]
        selected = {day: float(close) for day, close in zip(index, closes, strict=True) if day in sessions}
    missing = sorted(set(sessions) - selected.keys())
    if acquire and missing and source.get("closes_sha256") and source.get("provider"):
        selected.update(_targeted_closes(source["provider"], missing))
        file_matches = False
    if not file_matches:
        payload = json.dumps({"market": market, "ticker": ticker, "price_basis": basis, "closes": selected},
                             sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if hashlib.sha256(payload).hexdigest() != source["closes_sha256"]:
            return
    for day, close in selected.items():
        position["bars"].setdefault(day, {"close": close, "price_basis": basis})


def _targeted_closes(provider, missing):
    """Acquire only authorized Yahoo observations; the caller checks the close digest."""
    import re

    import yfinance as yf

    if (provider.get("name") != "yahoo"
            or not re.fullmatch(r"[A-Za-z0-9.^=_-]{1,40}", provider.get("symbol") or "")
            or type(provider.get("auto_adjust")) is not bool):
        raise ValueError("recovery provider requires a reviewed Yahoo alias and adjustment convention")
    end = date.fromisoformat(missing[-1]) + timedelta(days=1)
    try:
        history = yf.Ticker(provider["symbol"]).history(start=missing[0], end=end.isoformat(), interval="1d",
                                                       auto_adjust=provider["auto_adjust"], raise_errors=True)
    except Exception as error:
        raise ValueError(f"targeted price acquisition failed: {type(error).__name__}") from error
    observed = history.index.strftime("%Y-%m-%d")
    if not observed.is_unique or "Close" not in history.columns:
        raise ValueError("targeted provider history has ambiguous or absent closes")
    return {day: float(close) for day, close in zip(observed, history["Close"], strict=True) if day in missing}


def reconstruct_trailing(work, market, episode, dates, position, rules):
    """Reconstruct only an explicitly authorized, versioned ATR rule on verified OHLC."""
    from math import isfinite

    import yaml
    from backend.risk.dynamic_risk_v2 import _atr
    from scripts.aegis_shadow.effective_risk import _bars
    from backend.research._paths import price_parquet_path

    config = contained(work, Path("configs/opportunity_registry.yaml"))
    config_digest = digest(config)
    policy = yaml.safe_load(config.read_text(encoding="utf-8"))["risk_engine"]
    policy = dict(policy, monotonic=policy["monotonic_stops"].get(market) is True)
    ticker = episode.ticker.removesuffix(".NS").removesuffix(".BO") if market == "india" else episode.ticker
    path = price_parquet_path(work, market, ticker)
    if path is None:
        raise ValueError("missing reviewed ATR bar history")
    checksum = digest(contained(work, path.relative_to(work)))
    bars = _bars(work, market, episode.ticker)
    if digest(path) != checksum or episode.created_date not in bars.index:
        raise ValueError("ATR history changed or lacks the entry anchor")
    entry = float(bars.loc[episode.created_date, "close"])
    previous, revision, proposal = None, None, None
    for session in dates:
        authorization = rules.get(session)
        if not authorization:
            previous, revision, proposal = session, None, None
            continue
        if (authorization.get("method") != "AUTHORIZED_ATR_V1"
                or authorization.get("policy_sha256") != config_digest or authorization.get("ohlcv_sha256") != checksum):
            raise ValueError(f"trailing policy or full OHLCV evidence differs on {session}")
        row = position["levels"][session]
        if revision == row.get("revision_id") and proposal is not None:
            row["stop"] = proposal
            row["generated_from_session"] = previous
        observed = position["bars"].get(session)
        if session not in bars.index:
            raise ValueError(f"missing reviewed ATR close on {session}")
        close = float(bars.loc[session, "close"])
        if not isfinite(close) or close <= 0 or observed != {"close": close, "price_basis": row["price_basis"]}:
            raise ValueError(f"ATR and close evidence use different bases on {session}")
        row["trailing_authorized"] = True
        if close <= row["stop"] or (row.get("target") is not None and close >= row["target"]):
            break
        day = bars.loc[:session].tail(15)
        if (len(day) != 15 or day.index[-1] != session or not isfinite(entry) or entry <= 0
                or any(not isfinite(float(value)) or float(value) <= 0
                       for field in ("high", "low", "close") for value in day[field])):
            raise ValueError(f"insufficient historical ATR observation on {session}")
        atr = _atr(day)
        if atr is None or not isfinite(atr) or atr < 0:
            raise ValueError(f"invalid historical ATR on {session}")
        proposal, kind = stop_levels(close, atr, entry, row["stop"], policy)
        if proposal is None:
            raise ValueError(f"nonpositive historical proposal on {session}")
        row["next_stop_proposal"] = proposal
        row["proposal_type"] = kind
        previous, revision = session, row.get("revision_id")


def restore_accepted_proposal(work, market, previous, session, episode, position, discovery):
    """Join the accepted next-session proposal to independently reviewed target and basis."""
    from zoneinfo import ZoneInfo

    from scripts.aegis_shadow.effective_risk import _price
    from scripts.aegis_shadow.position_history import read

    authority = position["levels"].get(session, {})
    accepted = discovery.get("accepted_risk", {})
    if (_price(authority.get("stop")) or "target" not in authority or not isinstance(authority.get("authorized_on"), str)
            or not authority.get("price_basis")
            or accepted.get("proposal_effective_from") != session or not discovery.get("position_journal")):
        return
    path = contained(work, Path(f"reports/context/dynamic_risk_{market}.json"))
    if digest(path) != accepted["sha256"]:
        raise ValueError("accepted stop proposal checksum changed")
    payload = _json(path)
    if (payload.get("market"), payload.get("calculation_session"), payload.get("proposal_effective_from_session")) != (
            market, previous, session):
        raise ValueError("accepted stop proposal identity differs")
    stamp = datetime.fromisoformat(payload["authorized_utc"])
    zone = ZoneInfo("Asia/Kolkata" if market == "india" else "America/New_York")
    if stamp.utcoffset() is None or stamp.astimezone(zone).date().isoformat() >= session:
        return
    proposals = [item for item in payload["updates"] if item["opportunity_id"] == episode.opportunity_id]
    journal = read(work, market, previous)["positions"].get(episode.opportunity_id, {})
    if len(proposals) != 1:
        return
    proposal = proposals[0]
    anchor = position["bars"].get(previous, {})
    if (proposal["ticker"] == journal.get("ticker") == episode.ticker and journal.get("entry_date") == episode.created_date
            and _price(proposal.get("proposed_stop")) and proposal["proposed_stop"] == journal.get("proposed_stop")
            and journal.get("proposal_effective_from") == session and anchor.get("close") == proposal.get("current_price")
            and anchor.get("price_basis") == authority["price_basis"]):
        level_day = stamp.astimezone(zone).date().isoformat()
        if authority.get("authorized_on"):
            level_day = max(level_day, authority["authorized_on"])
        authority.update(stop=proposal["proposed_stop"], authorized_on=level_day,
                         policy_version=payload["policy_sha256"], source="accepted risk and position journal",
                         revision_id=accepted["sha256"])


def recover(work, market, previous, sessions):
    if work.name != "work" or ".aegis-local" not in work.parts or "unified" not in work.parts:
        raise ValueError("missed-session writes require a private unified work tree")
    fixture = contained(work, Path(".shadow-recovery-input.json"))
    evidence = _json(fixture)
    authority_path = contained(work, Path(".shadow-risk-intervals.json"))
    authority = _json(authority_path) if authority_path.is_file() else None
    archive_path = contained(work, Path(".shadow-archive-risk.json"))
    archived = _json(archive_path) if archive_path.is_file() else []
    discovery_path = contained(work, Path(".shadow-recovery-discovery.json"))
    discovery = _json(discovery_path) if discovery_path.is_file() else {}
    if (evidence["market"], evidence["last_committed"], evidence["sessions"],
            evidence["completed_through"]) != (market, previous, sessions, sessions[-1]):
        raise ValueError("historical evidence does not match the missing session range")
    registry = opportunity_registry.load_all(work)
    active = {opp.opportunity_id: opp for group in registry.values()
              for opp in group if opp.market == market and opp.is_active()
              and opp.created_date < sessions[-1]}
    supplied = {row["opportunity_id"]: row for row in evidence["positions"]}
    if len(supplied) != len(evidence["positions"]) or any(
            pid not in active or row["admitted"] != active[pid].created_date for pid, row in supplied.items()):
        raise ValueError("historical evidence contains duplicate or inconsistent episode identities")
    # The carry-forward input is only for positions active at the prior
    # checkpoint. Caller-supplied closures cannot truncate their review.
    evidence["positions"] = []
    rejected = {}
    for pid, episode in active.items():
        position = dict(supplied.get(pid, {}), opportunity_id=pid, admitted=episode.created_date, closed_on=None)
        position.setdefault("bars", {})
        position.setdefault("levels", {})
        try:
            trailing = {}
            if authority or archived:
                interval_sources = {}
                for session in sessions:
                    if session <= episode.created_date:
                        continue
                    approved = resolve(authority, market, pid, episode.ticker, session) if authority else None
                    if approved is None and not position["levels"].get(session):
                        candidates = [match for document in archived
                                      if (match := resolve(document, market, pid, episode.ticker, session))]
                        if candidates and any(candidate != candidates[0] for candidate in candidates[1:]):
                            raise ValueError(f"certified historical risk records disagree on {session}")
                        if candidates:
                            approved = candidates[0]
                    if approved is None:
                        continue
                    level = {key: approved[key] for key in ("stop", "target", "price_basis", "authorized_on", "policy_version")}
                    old = position["levels"].get(session)
                    if old and any(old.get(key) != level[key] for key in ("stop", "target", "price_basis")):
                        raise ValueError(f"direct and interval risk evidence disagree on {session}")
                    position["levels"][session] = dict(level, revision_id=approved["revision_id"], source=approved["source"])
                    if approved.get("trailing"):
                        trailing[session] = approved["trailing"]
                    if approved.get("bar_source"):
                        key = json.dumps(approved["bar_source"], sort_keys=True)
                        interval_sources.setdefault(key, []).append(session)
                for source, covered in interval_sources.items():
                    verified = {"bar_source": json.loads(source), "bars": {}}
                    _complete_bars(work, market, verified, episode.ticker, covered, acquire=True)
                    for session, bar in verified["bars"].items():
                        if session in position["bars"] and position["bars"][session] != bar:
                            raise ValueError(f"historical price sources disagree on {session}")
                        position["bars"][session] = bar
            _complete_bars(work, market, position, episode.ticker, sessions, acquire=True)
            restore_accepted_proposal(work, market, previous, sessions[0], episode, position, discovery)
            if trailing:
                reconstruct_trailing(work, market, episode, sessions, position, trailing)
        except (KeyError, OSError, TypeError, ValueError) as error:
            rejected[pid] = str(error)
            position["bars"], position["levels"] = {}, {}
        evidence["positions"].append(position)
    report = replay(evidence)
    report["trailing_levels"] = {row["opportunity_id"]: {
        session: level for session, level in row["levels"].items() if level.get("trailing_authorized")
    } for row in evidence["positions"] if any(level.get("trailing_authorized") for level in row["levels"].values())}
    report["rejected_evidence"] = rejected
    if discovery:
        report["evidence_discovery"] = discovery
    receipt = ".shadow-recovery-result.json"
    _atomic(work, receipt, json.dumps(report, indent=2).encode())
    if report["pending"]:
        # Keep every supported replay result for review while withholding
        # registry mutation until the entire checkpoint can be accepted.
        return
    ledger = _ledger(work, market)
    retained = _json(ledger) if ledger.exists() else []
    seen = {tuple(row["event_id"]) for row in retained}
    detected = datetime.now(timezone.utc).isoformat()
    by_id = {row["opportunity_id"]: row for row in evidence["positions"]}
    for row in report["events"]:
        opp = opportunity_registry.close(
            work, row["opportunity_id"], row["session"],
            reason=f"{row['rule']} | SHADOW HISTORICAL SIMULATION | close={row['trigger_close']}",
            registry=registry,
        )
        if opp is None or opp.status != "CLOSED" or opp.closed_date != row["session"]:
            raise ValueError("private registry rejected the evidenced historical transition")
        key = tuple(row["event_id"])
        if key not in seen:
            levels = by_id[row["opportunity_id"]]["levels"][row["session"]]
            retained.append(dict(row, detected_utc=detected, policy_version=levels.get("policy_version"),
                                 authority_revision=levels.get("revision_id"), authority_source=levels.get("source")))
            seen.add(key)
    if report["events"]:
        _atomic(ledger.parent, ledger.name, json.dumps(retained, indent=2).encode())


def annotate_lifecycle(context):
    """Keep simulated observations out of the common realized-return population."""
    work, market = context["work"], context["market"]
    ledger = _ledger(work, market)
    events = {(row["opportunity_id"], row["session"]): row for row in _json(ledger)} if ledger.is_file() else {}
    path = contained(work, Path(f"reports/context/canonical_lifecycle_{market}.json"))
    lifecycle = _json(path)
    for row in lifecycle["exits"]:
        trigger = row.get("exit_trigger") or ""
        if trigger.startswith(("EXIT_STOP | SHADOW_UNCONFIRMED | ", "EXIT_TARGET | SHADOW_UNCONFIRMED | ")):
            risk_event = trigger.split(" | ", 1)[0]
            row.update(record_type="UNCONFIRMED STOP EXIT" if risk_event == "EXIT_STOP" else "UNCONFIRMED TARGET EXIT",
                       source="shadow:point-in-time-exit",
                       trigger_session=trigger.rsplit(" | ", 1)[1], exit_price=None, realized_pnl_pct=None,
                       observation_price=row.get("exit_price"), execution_status="UNCONFIRMED")
        if (event := events.get((row.get("position_id"), row.get("exit_date")))) is not None:
            row.update(record_type="SIMULATED OBSERVATION", source="shadow:historical-risk-replay",
                       trigger_session=event["session"], exit_price=None, realized_pnl_pct=None,
                       observation_price=event["trigger_close"], execution_status=event["execution_status"],
                       recovered_during_gap=True, recovery_detected_utc=event["detected_utc"],
                       policy_version=event.get("policy_version"))
    _atomic(path.parent, path.name, json.dumps(lifecycle, indent=2).encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=("india", "usa"))
    parser.add_argument("previous")
    parser.add_argument("sessions", nargs="+")
    args = parser.parse_args()
    recover(Path(__file__).resolve().parents[2], args.market, args.previous, args.sessions)


if __name__ == "__main__":
    main()
