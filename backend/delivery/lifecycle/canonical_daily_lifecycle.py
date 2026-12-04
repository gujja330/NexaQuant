"""AEGIS · CANONICAL DAILY LIFECYCLE · the single transformation point.

CEO 2026-09-08:
> "The two-sheet lifecycle must be a first-class downstream stage of the
>  canonical daily pipeline, not an independent workbook-only
>  transformation. The pipeline must generate the canonical lifecycle
>  dataset first and the XLSX must render only that dataset."

    R1 ─┐
    R2 ─┼─► CANONICAL LIFECYCLE ─┬─► CURRENT
   MOM ─┘   (this module)        └─► EXIT EVENTS

WHY THIS EXISTS
---------------
Every delivery defect this month came from a renderer independently
reconstructing state:

  · 01_Investments and 01_Portfolio each computed an R2 stop, and
    disagreed - one said "EXIT · stop hit", the other "HOLD", same
    position, same day
  · momentum was read from a source frozen 11 days
  · Registry-CLOSED tickers "disappeared" because a checker rebuilt the
    exit set from a renamed sheet
  · orphaned producers left the outcome dataset 18% populated

The common cause is that the answer to "what is investable today?" was
being derived in several places. It is now derived HERE, once, and the
workbook renders the result. A renderer that cannot compute cannot
disagree.

DOWNSTREAM-ONLY · THE HARD RULE
-------------------------------
This layer READS R1, R2, Momentum, the Registry, canonical positions and
canonical exit records. It writes NOTHING back into any engine:

    R2  ────► lifecycle          lifecycle ──X──► R2
    MOM ────► lifecycle          lifecycle ──X──► Momentum
    R1  ────► lifecycle          lifecycle ──X──► R1

It computes no trading signal, opens nothing, closes nothing and changes
no threshold. It classifies and aggregates what the engines already
decided. `test_lifecycle_is_downstream_only` enforces this mechanically.

OUTPUT
------
reports/context/canonical_lifecycle_{market}.json
    { asof, market, current: [...], exits: [...], counts: {...},
      filtered_out: [...] }
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

# CEO 2026-10-26 · IMPORT ANCHOR. compute() imports both `scripts.*` and
# `backend.*`, but when this file is run as a plain path sys.path[0] is its
# own directory and the repo root is absent - so both raise
# ModuleNotFoundError. Nothing at module level revealed it, because every
# module-level import here is stdlib; the failure waited until line 370,
# inside compute(). Anchoring the root here makes the file correct however
# it is invoked, rather than only under `python -m`.
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Imported AFTER the anchor above · it is a `backend.` import and the
# repo root must already be on sys.path when a path invocation runs.
from backend.delivery.governance import advisory_state as _advisory

SCHEMA_VERSION = "aegis.lifecycle.v1"

ENGINE_R1, ENGINE_R2, ENGINE_MOM = "R1", "R2", "MOMENTUM"
ALLOWED_ENGINES = (ENGINE_R1, ENGINE_R2, ENGINE_MOM)

ACTION_NEW, ACTION_ACTIVE, ACTION_ACTIVE_PLUS = "NEW", "ACTIVE", "ACTIVE+"
ACTION_EXIT = "EXIT"
CURRENT_ACTIONS = (ACTION_NEW, ACTION_ACTIVE_PLUS, ACTION_ACTIVE)

# Canonical strengthening family · legacy sender, verbatim
# (scripts/telegram_command_center_send.py ~1654, ~2128, ~2833).
BUY_FAMILY = {"BUY", "STRONG BUY", "ACCUMULATE", "ADD", "BUY BIG"}

NON_INVESTABLE_STATES = {
    "HOLD", "WATCH", "REVIEW", "AVOID", "IGNORE", "NO SIGNAL", "NO_SIGNAL",
    "PUMP_RISK", "MOMENTUM_WATCH", "NO_EVIDENCE", "REJECTED", "DORMANT",
    "BLOCKED", "RESEARCH", "RESEARCH_ONLY", "INSUFFICIENT_SAMPLE",
    "DATA-REQUIRED", "DATA_REQUIRED", "N/A", "NO_MODEL", "NO-MODEL",
    "NON_INVESTABLE", "SUGGESTED", "SHADOW",
}


def classify_action(status: str, initial_signal: str, created_date: str,
                    asof: str) -> str:
    """Canonical NEW / ACTIVE+ / ACTIVE / EXIT · reused, never invented.

    Order matters and matches the legacy sender: EXIT dominates, a
    same-day entry is NEW, the BUY family is ACTIVE+, else ACTIVE.
    """
    st = str(status or "").upper().strip()
    if st in ("CLOSED", "EXIT"):
        return ACTION_EXIT
    if created_date and asof and str(created_date)[:10] == str(asof)[:10]:
        return ACTION_NEW
    if str(initial_signal or "").upper().strip() in BUY_FAMILY:
        return ACTION_ACTIVE_PLUS
    return ACTION_ACTIVE


def is_investable(action: str, initial_signal: str = "") -> bool:
    """CURRENT is investable-only. For a NEW row that means the SIGNAL too.

    CEO 2026-09-08 · "CURRENT contains only investable names · no
    artificial green stocks."

    The registry creates an entry for EVERY recommendation row, including
    HOLD and EXIT ones. `classify_action` then calls anything created
    today NEW, because NEW is defined by entry date, not by conviction.
    While the permanent exited-set bans were in place this never showed;
    releasing the phantom bans exposed it immediately - India produced 11
    NEW rows of which 10 were HOLD and one was EXIT, every one with no
    stop and 0.0% P&L.

    A NEW row is a new recommendation to BUY. If its signal is not in the
    BUY family it is not one, and HOLD is already a declared
    non-investable state. An EXISTING position on a HOLD signal is
    untouched - it stays visible with its real P&L.
    """
    if action not in CURRENT_ACTIONS:
        return False
    if str(action).upper() in NON_INVESTABLE_STATES:
        return False
    if action == ACTION_NEW:
        sig = str(initial_signal or "").upper().strip()
        return sig in BUY_FAMILY
    return True


BREACH_SOURCE = "lifecycle:stop-breach"

# ── RECORD TYPE · four populations that must never be summed together ──
#
# CEO 2026-09-10, after the lock audit found 463 USA rows carrying
# `source = registry:production` whose reason was "Auto-close · orphaned
# position", 489 of 490 of them with a NON-ZERO realized P&L. The EXIT
# banner therefore presented 517 rows as realized production exits when
# the genuine count was 18. An orphan auto-close is a reconstructed
# record for a position that was never properly tracked; it is
# administrative in nature and must not enter realized performance.
#
# `source` says WHERE the record came from. `record_type` says WHAT IT
# IS, which is the question any performance statistic is really asking.
RT_REALIZED = "REALIZED EXIT"
RT_ADMIN = "ADMINISTRATIVE"
RT_ADVISORY = "ADVISORY/HISTORICAL"
RT_BREACH = "STOP-BREACH MARK"
RT_ORPHAN = "ORPHAN AUTO-CLOSE"

# Only this one counts as realized production performance.
REALIZED_RECORD_TYPES = (RT_REALIZED,)

ORPHAN_MARKERS = ("ORPHAN_AUTO_CLOSE", "ORPHANED", "AUTO-CLOSE")


def _record_type(source: str, raw_reason: str) -> str:
    """Classify one exit record · from the RAW registry reason.

    Keyed off the raw `closed_reason` rather than the normalized display
    string, because the display string is presentation and can be
    rewritten without anyone realising a population moved with it.
    """
    if source == BREACH_SOURCE:
        return RT_BREACH
    r = str(raw_reason or "").upper()
    if any(k in r for k in ORPHAN_MARKERS):
        return RT_ORPHAN
    if source == "registry:administrative":
        return RT_ADMIN
    if source == "registry:advisory":
        return RT_ADVISORY
    return RT_REALIZED


def breach_ledger_path(root: Path, market: str) -> Path:
    return (root / "reports" / "context"
            / f"lifecycle_breach_ledger_{market.lower()}.jsonl")


def load_breach_ledger(root: Path, market: str) -> dict:
    """position_id -> the day its stop was FIRST seen broken.

    A breach is LATCHED, and that is the whole reason this file exists.
    The exit set is rebuilt from scratch on every run, so without a latch
    the transition would be reversible: a position that breached yesterday
    and ticked back above its stop today would silently leave EXIT HISTORY
    and reappear in CURRENT. A permanent record that can un-record an exit
    is not permanent, and that is the same class of silent restatement
    this whole layer exists to remove.

    Recovering back above the stop does not undo the fact that the stop
    was passed. First observation wins and is never rewritten.
    """
    p = breach_ledger_path(root, market)
    out: dict = {}
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue                    # a torn line must not hide a breach
        pid = str(r.get("position_id") or "")
        if pid and pid not in out:
            out[pid] = r
    return out


def record_breaches(root: Path, market: str, rows: list, asof: str) -> int:
    """Append first-time breaches. Idempotent - a position_id is written once.

    This writes lifecycle-owned state only. It opens nothing, closes
    nothing, and touches no engine or registry: the position stays exactly
    as R1/R2 left it.
    """
    known = load_breach_ledger(root, market)
    new = [r for r in rows
           if r.get("position_id") and r["position_id"] not in known]
    if not new:
        return 0
    p = breach_ledger_path(root, market)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        for r in new:
            fh.write(json.dumps({
                "position_id": r["position_id"], "ticker": r["ticker"],
                "market": r["market"], "engine": r["engine"],
                "entry_date": r["entry_date"], "breach_date": str(asof)[:10],
                "stop": r["stop"], "stop_basis": r["stop_basis"],
                "price_at_breach": r["current_price"],
                "pnl_at_breach_pct": r["pnl_pct"],
                "recorded_utc": datetime.now(timezone.utc)
                                .isoformat(timespec="seconds"),
            }, default=str) + "\n")
    return len(new)


def _num(x, nd=4) -> Optional[float]:
    try:
        return round(float(x), nd) if x is not None else None
    except (TypeError, ValueError):
        return None


# Inputs whose staleness would make CURRENT a lie. Each is (label,
# path-template, critical). A CRITICAL input dated before the report's
# as-of means the sheet is presenting old decisions as today's.
_FRESHNESS_INPUTS = (
    ("recommendations_v3", "reports/recommendations_v3.json",
     "usa/reports/recommendations_v3.json", True),
    ("ensemble", "reports/ensemble.json", "usa/reports/ensemble.json", True),
    ("dynamic_risk", "reports/context/dynamic_risk_india.json",
     "reports/context/dynamic_risk_usa.json", True),
)

# ── SUBSTRATE · CEO 2026-09-09 ────────────────────────────────────────
#
# Every input above is an OUTPUT of scoring. None of them is the thing
# scoring reads. A 50-day-old feature store still produces a
# fresh-dated ensemble.json today, so the guard reported FRESH while the
# entire universe was being scored against 2026-07-21 features - and the
# result was "no new stocks", indistinguishable from a quiet market.
#
# Checking the derived artifact and calling it a freshness check is the
# hole. The substrate is checked here.
MAX_SUBSTRATE_AGE_DAYS = 5


def _feature_store_asof(root: Path, market: str):
    """Latest feature snapshot date · the substrate everything scores from."""
    try:
        from backend.feature_store.feature_history import list_snapshots
        snaps = list_snapshots(root, market.lower())
        return snaps[-1].isoformat() if snaps else None
    except Exception:
        return None


_SUBSTRATE_INPUTS = (
    ("feature_store", _feature_store_asof, True),
)


def _artifact_asof(p: Path):
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    for k in ("asof", "as_of", "date", "reporting_date"):
        v = d.get(k)
        if v:
            return str(v)[:10]
    ru = d.get("run_utc") or d.get("generated_utc")
    return str(ru)[:10] if ru else None


def input_freshness(root: Path, market: str, asof: str) -> list:
    """CEO 2026-09-08 · "Reject stale inputs from becoming CURRENT."

    India's recommendation artifact sat at 2026-09-03 for five days while
    CURRENT was rebuilt every cycle and said nothing. A sheet built from a
    five-day-old decision set is not wrong-looking - it looks exactly like
    a correct sheet, which is why this has to be measured rather than
    noticed.
    """
    out = []
    for label, ind_rel, usa_rel, critical in _FRESHNESS_INPUTS:
        rel = usa_rel if market.lower() == "usa" else ind_rel
        p = root / rel
        a = _artifact_asof(p)
        age = None
        if a:
            try:
                age = (date.fromisoformat(str(asof)[:10])
                       - date.fromisoformat(a)).days
            except Exception:
                age = None
        out.append({
            "input": label, "path": rel, "asof": a,
            "age_days": age, "critical": critical,
            "kind": "derived",
            "verdict": ("MISSING" if a is None else
                        "STALE" if (age or 0) > 0 else "FRESH"),
        })
    # The substrate itself · a derived artifact can look current while the
    # data under it is weeks old.
    for label, resolver, critical in _SUBSTRATE_INPUTS:
        a = resolver(root, market)
        age = None
        if a:
            try:
                age = (date.fromisoformat(str(asof)[:10])
                       - date.fromisoformat(a)).days
            except Exception:
                age = None
        out.append({
            "input": label, "path": "features/%s/" % market.lower(),
            "asof": a, "age_days": age, "critical": critical,
            "kind": "substrate",
            "max_age_days": MAX_SUBSTRATE_AGE_DAYS,
            "verdict": ("MISSING" if a is None else
                        "STALE" if (age or 0) > MAX_SUBSTRATE_AGE_DAYS
                        else "FRESH"),
        })
    return out


def blocking_freshness(freshness: list) -> list:
    """Which freshness failures must STOP a delivery.

    The guard already measured staleness today and delivery still shipped:
    it annotated the sheet and the gate allowed the send anyway. A guard
    that reports without gating is a log line, not a guard. Critical
    substrate that is MISSING or beyond its age budget blocks.
    """
    out = []
    for f in freshness or []:
        if not f.get("critical"):
            continue
        if f.get("kind") != "substrate":
            continue
        if f.get("verdict") in ("MISSING", "STALE"):
            out.append("SUBSTRATE:%s" % str(f.get("input", "?")).upper())
    return out


SWING_DAYS = 20


def _daily_swing_pct(root: Path, market: str, ticker: str, asof: str):
    """Typical daily price move (%) over the 20 sessions up to asof
    (the caller passes the ADMISSION date, so the value is frozen).

    CEO 2026-12-04 · "which 1-2 of today's NEW do I buy?". The
    pre-registered pick_selector_study found the calmest NEW names (lowest
    20-day volatility of daily returns) beat the day's average in both
    markets, so the workbook shows it beside the ticker. Bars dated after
    asof are never read, so a rebuild prints the same number.
    """
    try:
        import pandas as pd
        from backend.research._paths import price_parquet_path
        p = price_parquet_path(root, market, str(ticker).upper())
        if not p or not p.exists():
            return None
        c = pd.read_parquet(p, columns=["close"])["close"]
        c.index = pd.to_datetime(c.index)
        c = c[c.index <= pd.to_datetime(asof).normalize()].dropna()
        if len(c) <= SWING_DAYS:
            return None
        return round(float(c.pct_change().iloc[-SWING_DAYS:].std() * 100), 2)
    except Exception:
        return None


def compute(root: Path, market: str, asof: str) -> dict:
    """Build the canonical lifecycle dataset for one market."""
    from scripts.build_aegis_3sheet_workbook import (
        _load_registry, _load_r1_active_for_investments, _load_dynamic_risk,
        _close_on_or_before, _normalize_exit_reason, _target_from_registry,
        _atr14_at_date, _target_from_atr_fallback,
    )
    from backend.delivery.canonical.retirement import retired_runners

    m = market.lower()
    retired = retired_runners(root)
    reg_data = _load_registry(root, m, retired, asof=asof if m == "india" else None)
    # CANONICAL R2 STOP · the one source. Nothing downstream recomputes it.
    dr_by_pid = _load_dynamic_risk(root, m)

    # DECISION PROVENANCE IS NOT INDIA-ONLY. CEO 2026-11-26.
    #
    # These three inputs were loaded `if m == "india"`, so the CURRENT
    # sheet's decision columns - target basis, entry class, stop
    # management, exit decision, decision as-of, price freshness, entry
    # price basis - were populated for India and left empty for USA.
    # Measured 2026-11-26 on the certified USA run: 0 of 163 rows
    # carried any of them, against 97.9-100% of India's 48.
    #
    # Nothing here is India-shaped. load_all() is the generic
    # opportunity registry, and the exit audit is already addressed by
    # market - `dynamic_exit_decisions_usa_2026-11-26.json`, 99,790
    # bytes, was sitting on disk written by this same run's
    # apply_dynamic_exits step. USA computed the evidence and then the
    # lifecycle declined to read it.
    #
    # The position store is the one genuinely India-coupled input, and
    # it feeds only `original_stop`, which is 0/48 in India too. It
    # stays best-effort so a market without a store loses that one cell
    # rather than the whole block.
    position_registry = {}
    position_store = {}
    exit_audits = {}
    from backend.research.opportunity_registry import load_all

    position_registry = load_all(root)
    try:
        from backend.portfolio.position_store.store import load_all_positions

        position_store = load_all_positions(root / "reports", m)
    except Exception:
        position_store = {}
    audit_path = root / "reports" / "audit" / f"dynamic_exit_decisions_{m}_{asof}.json"
    try:
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        if audit.get("asof") == asof:
            exit_audits = {item["opportunity_id"]: item for item in audit.get("decisions", [])}
    except (OSError, ValueError, KeyError):
        pass

    current, exits, filtered, breached = [], [], [], []
    latched = load_breach_ledger(root, m)

    _today_conf = _todays_confidence(root, m)

    def _conf(o):
        c = getattr(o, "initial_score", None)
        if isinstance(c, (int, float)):
            return round(float(c) * 100, 1) if 0 <= c <= 1 else round(float(c), 1)
        # A position OPENED TODAY whose registry entry predates the
        # initial_score field: today's confidence IS its entry confidence,
        # so use it. The twelve USA NEW rows of 2026-09-09 rendered an
        # em-dash while the SSOT held 0.5905 for AMGN - a NEW
        # recommendation cannot be judged without one.
        #
        # Deliberately NOT applied to older positions. Showing today's
        # confidence against an entry made weeks ago would silently
        # restate history, which is the failure this file exists to
        # prevent. Those keep the em-dash.
        if str(getattr(o, "created_date", "") or "")[:10] == str(asof)[:10]:
            v = _today_conf.get(_norm_ticker(getattr(o, "ticker", "")))
            if isinstance(v, (int, float)):
                return round(float(v) * 100, 1) if 0 <= v <= 1 else round(float(v), 1)
        return None

    unavailable = {}
    if m == "india":
        from india.price_availability import unavailable_prices

        unavailable = unavailable_prices(root, asof)

    def _emit_current(o, engine: str):
        action = classify_action(o.status, o.initial_signal,
                                 o.created_date, asof)
        sig = str(o.initial_signal or "")
        if not is_investable(action, o.initial_signal):
            filtered.append({"ticker": _norm_ticker(o.ticker),
                             "engine": engine, "action": action,
                             "signal": sig,
                             "reason": ("NEW without a BUY-family signal"
                                        if action == ACTION_NEW
                                        else "action is not investable")})
            return
        entry = _close_on_or_before(root, o.ticker, m, o.created_date or "")
        curr, close_date = _close_on_or_before(root, o.ticker, m, asof, with_date=True)
        pnl = round((curr / entry - 1.0) * 100, 2) if (entry and curr and entry > 0) else None

        # STOP · engine-bound by governance.
        #   R2 · canonical dynamic_risk_v2, ENFORCED.
        #   R1 · ADVISORY ATR-14 only. R1 carries no dynamic-exit
        #        protection (V2 §18); giving it an enforced stop would turn
        #        R1 into R2. Displayed so the downside is visible, never
        #        enforced.
        stop, basis = None, "none"
        if engine == ENGINE_R2:
            dr = dr_by_pid.get(getattr(o, "opportunity_id", "")) or {}
            stop = _num(dr.get("stop"))
            basis = "dynamic_risk_v2 · ENFORCED" if stop is not None else "none"
        elif engine == ENGINE_R1 and entry:
            atr = _atr14_at_date(root, m, o.ticker, o.created_date or asof)
            if atr and atr > 0:
                stop = _num(float(entry) - 2.0 * float(atr))
                basis = "ATR14 SUGGESTED · advisory · NOT enforced"

        decision = exit_audits.get(o.opportunity_id, {})
        target = _num(decision.get("t1_price"))
        target_basis = "EXIT BRIDGE T1" if target else None
        if not target:
            target = _target_from_registry(o)
            target_basis = "REGISTRY TARGET" if target else None
        if not target and entry:
            target = _target_from_atr_fallback(
                entry, _atr14_at_date(root, m, o.ticker, o.created_date or asof),
                m_target=3.0)
            if target:
                target_basis = "ATR ESTIMATE ? ADVISORY"
        days = None
        try:
            days = (date.fromisoformat(asof)
                    - date.fromisoformat(o.created_date)).days
        except Exception:
            pass
        # STOP STATE · CEO 2026-09-08, from the visual audit of the first
        # generated workbook.
        #
        # Nine R1 rows were ALREADY BELOW their advisory stop and nothing
        # said so (India LUPIN -12.66% at 9.97% past its stop · USA EIX
        # -20.50% at 16.85% past it). R1 carries no enforced exit by
        # governance and that does not change here - but a breach that is
        # invisible is the difference between "advisory" and "unmonitored".
        # The breach is now an explicit column, NOT a new Action value, so
        # the NEW/ACTIVE/ACTIVE+ contract is preserved exactly.
        # CEO 2026-10-30 · ROUNDING INCOHERENCE. This computed dist from
        # the FULL-PRECISION curr, while `current_price` below is persisted
        # as _num(curr, 2). The contract gate recomputes
        # (price - stop) / price * 100 from the PERSISTED price, so the two
        # disagreed by the half-cent the rounding threw away - a shift of
        # stop/price^2 * 100 * 0.005 pp. Above ~$8.80 that sits inside the
        # 0.05pp tolerance and is invisible; below it, it is not.
        #
        # USA ADT blocked three consecutive early runs (10-26, 10-27, 10-28)
        # on exactly this:
        #     price 7.43 · stop 6.5507 · shown 11.78 · recomputed 11.8345
        #     delta 0.0545 > tolerance 0.05
        # Each time, the later run certified only because ADT had left
        # CURRENT - not because anything was fixed.
        #
        # The invariant is about the three numbers AS DISPLAYED ("displayed
        # together, these three numbers are a claim about downside"), so the
        # distance must be derived from the price that is actually shown.
        curr_shown = _num(curr, 2)
        dist = (round((curr_shown - stop) / curr_shown * 100, 2)
                if (stop is not None and curr_shown) else None)
        if stop is None:
            stop_state = "NO STOP"
        elif dist is not None and dist < 0:
            stop_state = "BREACHED"
        else:
            stop_state = "INTACT"

        # `max_loss_if_stop_pct` answers "how much can I still lose if the
        # stop fires?". That question only has meaning while the stop is
        # INTACT. Once price is through it the stop did not protect, and
        # quoting (stop/entry - 1) understates the damage - LUPIN showed
        # -3.95% against an actual -12.66%. When breached the field is
        # therefore None and the real loss is the P&L column.
        worst = None
        if stop is not None and entry and stop_state == "INTACT":
            worst = round((stop / entry - 1.0) * 100, 2)
        row = {
            "market": m.upper(),
            "ticker": _norm_ticker(o.ticker),
            "engine": engine, "action": action,
            "entry_date": o.created_date or "",
            "entry_price": _num(entry, 2), "current_price": curr_shown,
            "pnl_pct": pnl, "confidence_pct": _conf(o),
            # CEO 2026-12-04: Entry Swing % is FROZEN at admission (the value
            # the NEW row was chosen on); Daily Swing % moves every day, so
            # the change from entry to exit can be followed.
            "entry_swing_pct": _daily_swing_pct(root, m, o.ticker,
                                                o.created_date or close_date or asof),
            "daily_swing_pct": _daily_swing_pct(root, m, o.ticker,
                                                close_date or asof),
            "stop": stop, "stop_basis": basis, "stop_state": stop_state,
            "dist_to_stop_pct": dist, "max_loss_if_stop_pct": worst,
            "target": _num(target, 2),
            "target_basis": target_basis, "market_data_asof": close_date,
            "position_id": getattr(o, "opportunity_id", ""),
            "holding_days": days,
            # CEO 2026-10-27 · R2 India advisory notice rides on the
            # EXISTING reason field, exactly as R1's advisory text already
            # does. No new column, no banner change, no scope-label change,
            # so the XLSX and delivery-layer locks are untouched. See
            # backend/delivery/governance/advisory_state.py for the basis.
            "reason": _advisory.decorate_reason(m, engine, (
                ("⚠ STOP BREACHED · REVIEW · " if stop_state == "BREACHED" else "")
                + ("R1 ADVISORY · suggested stop only · never auto-exited"
                   if engine == ENGINE_R1
                   else f"{sig or 'signal'} · held {days if days is not None else '?'}d "
                        f"· stop {basis}"))),
            "source": "registry:active",
        }
        if True:            # both markets · see DECISION PROVENANCE above
            prior = position_registry.get((m, o.runner.upper(), _norm_ticker(o.ticker)), [])
            reentry = any(
                p.status == "CLOSED" and p.closed_date and p.closed_date < o.created_date
                and _record_type("registry:production", p.closed_reason or "") == RT_REALIZED
                for p in prior
            )
            position = position_store.get(o.ticker) or position_store.get(f"{o.ticker}.NS")
            row["entry_class"] = "RE-ENTRY" if reentry else "NEW"
            row["original_stop"] = (
                _num(position.initial_stop, 2)
                if engine == ENGINE_R2 and position and position.first_seen_date == o.created_date
                else None
            )
            row["stop_management"] = decision.get("stop_source")
            row["decision_asof"] = decision.get("asof")
            row["exit_decision"] = decision.get("event")
            if decision.get("reason"):
                row["reason"] += f" ? {decision['reason']}"

        # BREACHED IS AN EXIT TRANSITION - CEO 2026-09-08.
        #
        # > "Breached means EXIT transition, not CURRENT. Keeping a
        # >  breached R1 position in CURRENT was wrong for the
        # >  investor-facing lifecycle."
        #
        # CURRENT answers "what is investable now?". A position trading
        # BELOW its stop is not investable, whatever the engine does with
        # it, so it leaves the sheet. This is lifecycle presentation and
        # nothing else: R1 keeps its advisory status, is still never
        # auto-exited, and no registry record is written. The row carries
        # its breach reason and its P&L into EXIT HISTORY so the loss
        # stays visible rather than merely disappearing from the view.
        _latch = latched.get(row["position_id"])
        if row["ticker"] in unavailable and not _latch:
            row.update(stop_state="STALE DATA", price_freshness="STALE DATA", exit_decision="DATA REVIEW",
                       max_loss_if_stop_pct=None, dist_to_stop_pct=None,
                       reason=unavailable[row["ticker"]]["reason"])
            current.append(row)
        elif stop_state == "BREACHED" or _latch:
            if _latch and stop_state != "BREACHED":
                # Price recovered above the stop after the latch was set.
                # The exit stands - see load_breach_ledger.
                row["stop_state"] = "BREACHED"
                row["breach_recovered"] = True
            breached.append(row)
        else:
            current.append(row)

    for o in (reg_data.get("active") or []):
        _emit_current(o, ENGINE_R2)
    for o in (_load_r1_active_for_investments(root, m) or []):
        _emit_current(o, ENGINE_R1)

    # MOMENTUM · never opens a position. The ledger sets
    # production_impact=null on every entry by design, so a momentum name
    # is investable only once it has become an R2 position - at which
    # point it is already an R2 row above. Nothing is forced in.
    n_mom = 0

    # CEO ruling 2026-09-08 · phantom admissions are registry
    # contamination, not exits.
    #
    # > "They must NOT be recorded as investment exits, stop losses,
    # >  rotation exits, or trading outcomes ... not counted as
    # >  prediction/trading evidence."
    #
    # The 23 HOLD/EXIT positions opened by the admission bug were closed
    # as ADMIN_PHANTOM_ADMISSION_*. They are retained in the registry for
    # audit and excluded from the EXIT HISTORY view, because a position
    # that was never legitimately opened cannot have legitimately exited.
    PHANTOM_CLOSE_PREFIX = "ADMIN_PHANTOM_ADMISSION"
    n_phantom_excluded = 0

    def _emit_exits(opps, engine, source):
        nonlocal n_phantom_excluded
        for o in opps or []:
            if PHANTOM_CLOSE_PREFIX in str(getattr(o, "closed_reason", "") or ""):
                n_phantom_excluded += 1
                continue
            entry = _close_on_or_before(root, o.ticker, m, o.created_date or "")
            exitp = _close_on_or_before(root, o.ticker, m, o.closed_date or "")
            pnl = round((exitp / entry - 1.0) * 100, 2) if (entry and exitp and entry > 0) else None
            days = None
            try:
                days = (date.fromisoformat(o.closed_date)
                        - date.fromisoformat(o.created_date)).days
            except Exception:
                pass
            raw = getattr(o, "closed_reason", "") or ""
            exits.append({
                "exit_date": o.closed_date or "",
                "ticker": _norm_ticker(o.ticker),
                "market": m.upper(), "engine": engine,
                "entry_date": o.created_date or "",
                "entry_price": _num(entry, 2), "exit_price": _num(exitp, 2),
                "realized_pnl_pct": pnl, "holding_days": days,
                "exit_reason": _normalize_exit_reason(raw) if raw else "",
                "entry_confidence_pct": _conf(o),
                "exit_trigger": raw[:60],
                "position_id": getattr(o, "opportunity_id", ""),
                "source": source,
                "record_type": _record_type(source, raw),
            })

    _emit_exits(reg_data.get("closed_90d"), ENGINE_R2, "registry:production")
    _emit_exits(reg_data.get("closed_retired_90d"), ENGINE_R1, "registry:advisory")
    _emit_exits(reg_data.get("closed_admin_90d"), ENGINE_R2, "registry:administrative")

    # BREACHED -> EXIT HISTORY.
    #
    # These are MARKS, not fills. The position is still open in its engine
    # (R1 is advisory and never auto-exits), so `exit_price` is today's
    # close and `realized_pnl_pct` is the live P&L. They therefore carry
    # their OWN source: a breach mark must never be mixed into
    # registry:production or registry:advisory, or it would contaminate
    # the realized win-rate and average-return statistics with positions
    # that have not actually been sold.
    n_breach_new = record_breaches(root, m, breached, asof)
    latched = load_breach_ledger(root, m)         # today's latches included
    _closed_pids = {e["position_id"] for e in exits if e.get("position_id")}
    for row in breached:
        pid = row.get("position_id") or ""
        if pid and pid in _closed_pids:
            continue           # a real registry close outranks a mark
        led = latched.get(pid) or {}
        bdate = str(led.get("breach_date") or asof)[:10]
        bdays = None
        try:
            bdays = (date.fromisoformat(bdate)
                     - date.fromisoformat(row["entry_date"])).days
        except Exception:
            pass
        exits.append({
            "exit_date": bdate,
            "ticker": row["ticker"], "market": row["market"],
            "engine": row["engine"], "entry_date": row["entry_date"],
            "entry_price": row["entry_price"],
            "exit_price": row["current_price"],
            "realized_pnl_pct": row["pnl_pct"], "holding_days": bdays,
            "exit_reason": "Stop breached",
            "entry_confidence_pct": row["confidence_pct"],
            "exit_trigger": ("STOP BREACHED - stop %s - %s - MARK, position "
                             "still open in %s"
                             % (row["stop"], row["stop_basis"],
                                row["engine"]))[:120],
            "position_id": pid, "source": BREACH_SOURCE,
            "record_type": RT_BREACH,
            "stop": row["stop"], "stop_basis": row["stop_basis"],
            "breach_recovered": bool(row.get("breach_recovered")),
        })

    # Deterministic ordering · NEW, ACTIVE+, ACTIVE; R2 > MOMENTUM > R1.
    _a = {ACTION_NEW: 0, ACTION_ACTIVE_PLUS: 1, ACTION_ACTIVE: 2}
    _e = {ENGINE_R2: 0, ENGINE_MOM: 1, ENGINE_R1: 2}
    current.sort(key=lambda r: (_a.get(r["action"], 9), _e.get(r["engine"], 9),
                                -(r["pnl_pct"] or 0), r["ticker"]))
    exits.sort(key=lambda e: (e["exit_date"] or "", e["ticker"]), reverse=True)

    # ── canonical sector · attached HERE, at the single transformation
    #    point, so the renderer keeps computing nothing.
    #
    # A19 failed because no exit or current record ever carried a sector
    # at all - it was never "lost in presentation", it was never
    # propagated. The value comes from reports/sector_cache.json, the
    # same canonical source portfolio_source._sector_lookup already uses;
    # no second source is introduced and nothing is derived here.
    #
    # IMPORTANT · this is the CURRENT classification of the company, not
    # the sector as-of the exit date. No PIT sector history exists, and
    # inventing one to fill the column would be fabricating historical
    # data. Unknown stays NOT_AVAILABLE, never guessed.
    _sect = _sector_cache(root, m)
    # Sector labels arrive from more than one upstream vintage. USA
    # carried BOTH "Technology" (8 rows) and "Tech" (1) on 2026-09-10 -
    # one sector wearing two names, which silently splits any
    # sector-level tally. Normalized at the canonical layer so every
    # consumer sees one spelling.
    # CEO 2026-12-04 · the OFFICIAL classification wins: NSE industry
    # (India) and S&P's GICS sector (USA), from
    # backend/shared/official_sectors.py. Yahoo's sector (sector_cache.json)
    # disagreed with GICS on 21 USA names and is now only the fallback for
    # names neither official list carries.
    try:
        from backend.shared.official_sectors import classification, display_sector
        _official = classification(root, m)
    except Exception:
        _official, display_sector = {}, None
    def _sector_of(ticker):
        if _official and display_sector is not None:
            s, _src = display_sector(root, m, ticker, _official)
            if s:
                return _norm_sector(s)
        return _norm_sector(_sect.get(_norm_ticker(ticker), SECTOR_UNAVAILABLE))
    for _row in current:
        _row["sector"] = _sector_of(_row.get("ticker"))
    for _row in exits:
        _row["sector"] = _sector_of(_row.get("ticker"))

    # ── CURRENT MARKET CAP · only where a source actually exists ───────
    #
    # CEO 2026-09-10: "do not fabricate it · explicitly report
    # MARKET_CAP_UNAVAILABLE · never substitute avg_dv_60d silently."
    # USA consumes the feature snapshot. India uses the dated NSE equity
    # market-cap report once the canonical market data session is known.
    #
    # This is TODAY's capitalisation, not the capitalisation at entry.
    # No PIT cap history exists, so the column is labelled CURRENT and
    # never implies it held on the entry date.
    _caps, _cap_asof = _market_cap_map(root, m) if m != "india" else ({}, None)
    for _row in current:
        _row["market_cap"] = _caps.get(_norm_ticker(_row.get("ticker")))
        _row["market_cap_basis"] = "CURRENT" if _row["market_cap"] else None
        # The cap's OWN as-of, which is the feature snapshot it came from
        # - not the price date and not the workbook date. Stated so the
        # reader cannot infer this capitalisation held at entry: no PIT
        # cap history exists for either market.
        _row["market_cap_asof"] = _cap_asof if _row["market_cap"] else None
        _row["size"] = _size_bucket(_row["market_cap"], m)

    # ── ADMISSION STATUS · why a name admitted yesterday reads ACTIVE+ ──
    #
    # 33 India names were admitted 2026-09-09 and render ACTIVE+ on the
    # 2026-09-10 sheet. Their lifecycle Action is correct, but nothing on
    # the sheet showed the cohort, so yesterday's NEW appeared to vanish.
    for _row in current:
        _ed = str(_row.get("entry_date") or "")[:10]
        _row["admission_status"] = (
            "NEW today" if _ed == str(asof)[:10]
            else ("Admitted %s" % _ed) if _ed else "Admission date unknown")

    freshness = input_freshness(root, m, asof)
    stale = [f for f in freshness if f["verdict"] != "FRESH"]
    stale_critical = [f for f in stale if f["critical"]]

    counts = {
        "current_total": len(current),
        "r1_investable": sum(1 for r in current if r["engine"] == ENGINE_R1),
        "r2_investable": sum(1 for r in current if r["engine"] == ENGINE_R2),
        "momentum_investable": n_mom,
        "new": sum(1 for r in current if r["action"] == ACTION_NEW),
        "active_plus": sum(1 for r in current if r["action"] == ACTION_ACTIVE_PLUS),
        "active": sum(1 for r in current if r["action"] == ACTION_ACTIVE),
        "exit_history_total": len(exits),
        "filtered_non_investable": len(filtered),
        # Invariant, not a statistic: CURRENT is breach-free by
        # construction. Non-zero here means the routing above broke.
        "stop_breached": sum(1 for r in current if r["stop_state"] == "BREACHED"),
        "no_stop": sum(1 for r in current if r["stop_state"] == "NO STOP"),
        "breach_exits": sum(1 for e in exits if e["source"] == BREACH_SOURCE),
        "breach_exits_r1": sum(1 for e in exits if e["source"] == BREACH_SOURCE
                               and e["engine"] == ENGINE_R1),
        "breach_exits_r2": sum(1 for e in exits if e["source"] == BREACH_SOURCE
                               and e["engine"] == ENGINE_R2),
        "breach_exits_new_today": n_breach_new,
        "phantom_admissions_excluded": n_phantom_excluded,
        "stale_inputs": len(stale),
        "stale_inputs_critical": len(stale_critical),
    }
    # ── MARKET DATA AS-OF · the date the prices actually come from ─────
    #
    # The 2026-09-10 workbook showed 2026-09-09 closes under a 2026-09-10
    # header with nothing stating the difference. That is correct data -
    # a 09:15 IST run cannot hold the 09-10 close - but an unlabelled
    # price invites the reader to assume it is today's.
    #
    # Read from the SAME function DATA_READY certifies with, so the sheet
    # and the gate can never disagree about what day the prices are.
    _md_asof, _md_median, _md_scope = None, None, None
    try:
        from backend.pipeline.contract.readiness import (_price_bars_truth,
                                                         _universe_list)
        _b = _price_bars_truth(Path(root), m, _universe_list(Path(root), m))
        _md_asof, _md_median = _b.get("asof"), _b.get("median_asof")
        _md_scope = "%s/%s files (%s)" % (_b.get("n_readable"),
                                          _b.get("n_files"), _b.get("scope"))
    except Exception:
        pass
    # Price freshness and entry-price basis are market-agnostic: both are
    # derived from this row's own market_data_asof against the market's
    # leading bar. Only the exchange NAME differed, which is no reason to
    # leave USA's cells empty. CEO 2026-11-26.
    _exchange = {"india": "NSE", "usa": "US market"}.get(m, m.upper())
    for _row in current:
        price_day = _row.get("market_data_asof") or _md_asof
        _row["market_data_asof"] = _row.get("market_data_asof") or _md_asof
        _row["price_freshness"] = (
            "MARKET DATA UNAVAILABLE" if not price_day or not _md_asof else
            "STALE DATA" if price_day < _md_asof else "CURRENT CLOSE"
        )
        _row["entry_price_basis"] = "AEGIS registry reference price"
        if (_row.get("entry_date") == str(asof)[:10] and price_day
                and price_day < _row["entry_date"] and _row.get("entry_price") is not None
                and _row["entry_price"] == _row.get("current_price")):
            _row["entry_price_basis"] = (
                f"AEGIS reference matches {_exchange} close {price_day}")

    for _row in current:
        _row.update(decision_metrics(_row))

    # ADVISORY EXITS · CEO 2026-11-26 · both markets, never enforced.
    # Signal exit / take profit / profit lock / rotate, recorded on the
    # row and in its Reason text. Nothing is sold and no stop is moved -
    # see backend/risk/exit_advisor.py for why enforcement is withheld.
    from backend.risk import exit_advisor as _exit_advisor

    _exit_advisor.annotate(root, m, asof, current)

    # NEW-PICK PRIORITY · CEO 2026-11-27 · which one or two NEW names first.
    # Presentation only - ranks R2's admissions, never changes them.
    from backend.risk import pick_priority as _pick_priority

    _pick_priority.rank(root, m, current)
    # CEO 2026-12-04 · every held row keeps the decision frozen on its NEW
    # day (Pick Decision column), so the sheet history can be tracked.
    _pick_priority.carry_forward(root, m, current)

    if m == "india" and _md_asof:
        from backend.ingest.ticker_health import resolve_alias
        from india.nse_market_cap import artifact

        cap_file = artifact(root, _md_asof)
        if cap_file.is_file():
            cap_snapshot = json.loads(cap_file.read_text(encoding="utf-8"))
            if cap_snapshot.get("asof") == _md_asof:
                for row in current:
                    symbol = resolve_alias(root, m, _norm_ticker(row.get("ticker")))
                    cap = cap_snapshot["rows"].get(symbol, {}).get("market_cap_inr")
                    if cap:
                        row.update(market_cap=cap, market_cap_basis="NSE dated equity market cap",
                                   market_cap_asof=_md_asof, size=_size_bucket(cap, m))

    return {
        "schema_version": SCHEMA_VERSION,
        "market": m, "asof": asof,
        "market_data_asof": _md_asof,
        "market_data_median_asof": _md_median,
        "market_data_scope": _md_scope,
        "price_basis": "last completed daily close",
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "counts": counts, "current": current, "exits": exits,
        "filtered_out": filtered,
        "input_freshness": freshness,
        "stale_inputs": stale,
    }


# Honest absence · never an empty string, never a guessed sector.
SECTOR_UNAVAILABLE = "NOT_AVAILABLE"


def decision_metrics(row: dict) -> dict:
    """Remaining upside, reward-to-risk and profit give-back for one row.

    Moved here from the workbook renderer (CEO 2026-11-27) so the sheet only
    renders what the lifecycle decided. Same definitions as before:

      remaining_upside_pct  (target / close - 1) * 100, floored at 0
      reward_to_risk        (target - close) / (close - stop), only when
                            target > close > stop > 0
      profit_giveback_pp    profit lost if the stop is hit: min(pnl,
                            max(0, pnl - return_at_stop)), only when in profit
    """
    num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    close, stop, target = num(row.get("current_price")), num(row.get("stop")), num(row.get("target"))
    pnl, ras = num(row.get("pnl_pct")), num(row.get("max_loss_if_stop_pct"))
    out = {"remaining_upside_pct": None, "reward_to_risk": None, "profit_giveback_pp": None}
    if close and close > 0 and target is not None:
        out["remaining_upside_pct"] = round(max(0, (target / close - 1) * 100), 2)
        if stop is not None and target > close > stop > 0:
            out["reward_to_risk"] = round((target - close) / (close - stop), 2)
    if pnl is not None and pnl > 0 and ras is not None:
        out["profit_giveback_pp"] = round(min(pnl, max(0, pnl - ras)), 2)
    return out


def _todays_confidence(root: Path, market: str) -> dict:
    """{ticker: calibrated confidence} from the canonical SSOT, if present."""
    import json
    rel = ("usa/reports/recommendations.json" if market.lower() == "usa"
           else "reports/recommendations.json")
    p = root / rel
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for r in d.get("recommendations") or []:
        v = r.get("calibrated_confidence")
        if not isinstance(v, (int, float)):
            v = r.get("confidence")
        if isinstance(v, (int, float)):
            out[_norm_ticker(r.get("ticker"))] = v
    return out


def _norm_ticker(t) -> str:
    return str(t or "").upper().strip().removesuffix(".NS").removesuffix(".BO")


# One sector, one spelling. Extend deliberately; never guess a mapping.
_SECTOR_ALIASES = {
    "tech": "Technology",
    "technology": "Technology",
    "information technology": "Technology",
    "financials": "Financial Services",
    "financial services": "Financial Services",
    "health care": "Healthcare",
    "healthcare": "Healthcare",
    "consumer staples": "Consumer Defensive",
    "consumer defensive": "Consumer Defensive",
    "consumer discretionary": "Consumer Cyclical",
    "consumer cyclical": "Consumer Cyclical",
    # CEO 2026-12-04 · the older USA vintage (core/usa_sectors.py short
    # names) still sat in sector_cache.json for 128 tickers, so the USA
    # workbook showed "Consumer Disc"/"Staples"/"Communication"/
    # "Materials" beside their full names.
    "consumer disc": "Consumer Cyclical",
    "staples": "Consumer Defensive",
    "communication": "Communication Services",
    "communication services": "Communication Services",
    "materials": "Basic Materials",
    "basic materials": "Basic Materials",
}

# A capitalisation label is NOT a sector, and a liquidity bucket is NOT a
# capitalisation. Both substitutions have been made in this codebase
# before, so they are rejected explicitly rather than by convention.
_NOT_A_SECTOR = ("large-cap", "mid-cap", "small-cap", "micro-cap",
                 "large cap", "mid cap", "small cap", "liquid", "illiquid")


def _norm_sector(v) -> str:
    s = str(v or "").strip()
    if not s:
        return SECTOR_UNAVAILABLE
    if s.lower() in _NOT_A_SECTOR:
        return SECTOR_UNAVAILABLE
    return _SECTOR_ALIASES.get(s.lower(), s)


def _market_cap_map(root: Path, market: str) -> tuple:
    """{ticker: market cap} from the feature snapshot · {} when absent.

    Derived from `fund_market_cap_log`, which is log10(cap). Never from
    `avg_dv_60d` or `liquidity_bucket_60d`: those measure how much of a
    name trades, not how large it is, and the two are not substitutes.
    """
    try:
        from backend.feature_store.feature_history import (list_snapshots,
                                                           read_snapshot)
        snaps = list_snapshots(Path(root), market.lower())
        if not snaps:
            return {}, None
        asof = str(snaps[-1])[:10]
        df = read_snapshot(Path(root), market.lower(), snaps[-1])
        if df is None or not len(df) or "fund_market_cap_log" not in df.columns:
            return {}, asof
        tcol = next((c for c in ("ticker", "symbol", "Ticker")
                     if c in df.columns), None)
        if tcol is None:
            return {}, asof
        out = {}
        for t, lg in zip(df[tcol], df["fund_market_cap_log"]):
            try:
                if lg is None or float(lg) != float(lg):   # NaN
                    continue
                out[_norm_ticker(t)] = float(10 ** float(lg))
            except Exception:
                continue
        return out, asof
    except Exception:
        return {}, None


# Thresholds in the market's own currency. India in INR crore terms,
# USA in USD. Reported alongside the cap, never instead of it.
_SIZE_BANDS = {
    "india": ((2e11, "Large"), (5e10, "Mid"), (0, "Small")),
    "usa": ((1e10, "Large"), (2e9, "Mid"), (0, "Small")),
}


def _size_bucket(cap, market: str):
    if not isinstance(cap, (int, float)) or cap <= 0:
        return None
    for floor, label in _SIZE_BANDS.get(market.lower(), ()):
        if cap >= floor:
            return label
    return None


def _sector_cache(root: Path, market: str) -> dict:
    """The canonical sector map · read-only, never written by this module."""
    import json
    try:
        p = root / "reports" / "sector_cache.json"
        if not p.exists():
            return {}
        d = json.loads(p.read_text(encoding="utf-8"))
        return {_norm_ticker(k): v
                for k, v in (d.get(str(market).lower()) or {}).items() if v}
    except Exception:
        return {}


def artifact_path(root: Path, market: str) -> Path:
    """Where the canonical dataset lives · honours AEGIS_OUT_ROOT.

    CEO 2026-11-07 · test isolation.

    tests/delivery/conftest.py deliberately regenerates this artifact
    because the renderer computes nothing and re-reads it from disk - a
    committed fixture ageing independently of the code that reads it is
    what produced the 2026-09-10 USA CI failure. That rationale is
    sound, but it meant the suite wrote into the live reports/ tree.
    Measured over tests/delivery/: exactly two artifacts changed, both
    of them this one, per market.

    Resolving through the SAME helper the engine runners use means a
    redirected run reads and writes the same place, so the renderer
    still re-reads from disk exactly as production does - only the root
    moves. With AEGIS_OUT_ROOT unset the path is unchanged, so the
    production pipeline is untouched.

    One resolver, used by emit() and load() alike: a second opinion
    about where this file lives is how a reader and a writer end up in
    different directories.
    """
    from backend.shared.out_root import resolved_out_root
    return (resolved_out_root(root) / "reports" / "context"
            / f"canonical_lifecycle_{market.lower()}.json")


def emit(root: Path, rep: dict) -> Path:
    """Write the canonical dataset ATOMICALLY.

    CEO 2026-11-03 · this was `p.write_text(...)`, which truncates the
    live artifact and then fills it. For the duration of that write the
    file on disk is a partial JSON document, and `load()` swallows the
    parse error and returns None - so a concurrent reader does not see a
    loud failure, it sees "no lifecycle", which downstream reads as an
    empty portfolio.

    The sibling workbook write had the same shape and surfaced as
    `BadZipFile` in a full-suite run (see tests/delivery/conftest.py
    `_save_atomic`). A single sequential pipeline never hits either, which
    is why both survived this long; two readers of one checkout do.

    `os.replace` is atomic on the same filesystem, so a reader now gets
    either the complete previous dataset or the complete new one. The
    temp file is a sibling because a cross-filesystem replace is not
    atomic, and it is removed on failure so a failed emit leaves the
    previous artifact exactly as it was.
    """
    import os

    p = artifact_path(root, rep["market"])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp-%d" % os.getpid())
    try:
        tmp.write_text(json.dumps(rep, indent=2, default=str),
                       encoding="utf-8")
        # Windows MoveFileEx fails with ERROR_ACCESS_DENIED when a
        # reader holds the destination open - exactly the case this
        # atomic write exists for. Bounded retry, then raise.
        from backend.shared.atomic_io import replace_with_retry
        replace_with_retry(tmp, p)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return p


def load(root: Path, market: str) -> Optional[dict]:
    """Read the canonical dataset · the ONLY input a renderer may use."""
    from backend.shared.atomic_io import read_text_with_retry

    try:
        return json.loads(read_text_with_retry(artifact_path(root, market)))
    except FileNotFoundError:
        return None


def summary_line(rep: dict) -> str:
    c = rep["counts"]
    return (f"lifecycle:{rep['market']} · CURRENT {c['current_total']} "
            f"(R2 {c['r2_investable']} · MOM {c['momentum_investable']} · "
            f"R1 {c['r1_investable']}) · NEW {c['new']} · ACTIVE+ "
            f"{c['active_plus']} · ACTIVE {c['active']} · EXITS "
            f"{c['exit_history_total']} · filtered {c['filtered_non_investable']}")


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="AEGIS canonical daily lifecycle")
    ap.add_argument("--market", choices=["india", "usa", "both"], default="both")
    ap.add_argument("--asof", default=date.today().isoformat())
    ap.add_argument("--root", default=None)
    a = ap.parse_args()
    root = Path(a.root) if a.root else Path(__file__).resolve().parents[3]
    for m in (["india", "usa"] if a.market == "both" else [a.market]):
        rep = compute(root, m, a.asof)
        p = emit(root, rep)
        print(summary_line(rep))
        print(f"    -> {p.relative_to(root)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
