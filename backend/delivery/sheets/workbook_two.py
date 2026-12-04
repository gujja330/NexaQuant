"""AEGIS · TWO-SHEET INVESTOR WORKBOOK · CEO 2026-09-08.

    CURRENT        everything AEGIS currently considers INVESTABLE
    EXIT HISTORY   the permanent record of everything that has exited

THIS MODULE RENDERS. IT DOES NOT COMPUTE.
-----------------------------------------
Per the CEO directive:

> "The pipeline must generate the canonical lifecycle dataset first and
>  the XLSX must render only that dataset."

Every value shown here comes from
`reports/context/canonical_lifecycle_{market}.json`, produced upstream by
`backend.delivery.lifecycle.canonical_daily_lifecycle`. This module owns
NO business logic: no stop is derived, no P&L computed, no action
classified, no row filtered.

That is the whole point. Every delivery defect this month came from a
renderer independently reconstructing state - two sheets each computing an
R2 stop and disagreeing about whether a position had hit it. A renderer
that cannot compute cannot disagree with the engine.

If a number looks wrong it is wrong in the lifecycle dataset, and that is
the only place to fix it.
"""
from __future__ import annotations

from copy import copy
import json
from pathlib import Path
from typing import Optional

# Vocabulary is DEFINED in the lifecycle layer and re-exported here so
# callers and tests have exactly one source for it.
from backend.delivery.lifecycle.canonical_daily_lifecycle import (  # noqa: E402
    ALLOWED_ENGINES, CURRENT_ACTIONS, ENGINE_MOM, ENGINE_R1, ENGINE_R2,
    NON_INVESTABLE_STATES, classify_action, is_investable,
)

TWO_SHEETS = ["CURRENT", "EXIT HISTORY"]


def _style_pnl_text(cell):
    value = cell.value
    if not isinstance(value, (int, float)) or not value:
        return
    font = copy(cell.font)
    font.color = "FF166534" if value > 0 else "FF991B1B"
    cell.font = font

# R2's own columns. Nothing in the R3 block below may ever be inserted
# among these - the separation is the point.
# CEO 2026-09-10 lock audit. Five columns added and two renamed:
#
#   Admission Status   · 33 India names admitted 09-09 rendered ACTIVE+
#                        with no cohort visible, so yesterday's NEW looked
#                        like it had vanished.
#   Market Data As-of  · the sheet showed 09-09 closes under a 09-10
#                        header and said nothing about the difference.
#   Sector             · carried at 100% in canonical and simply not
#                        rendered.
#   Current Market Cap · labelled CURRENT because no PIT cap history
#                        exists. Never liquidity.
#   Size               · reported beside the cap, never instead of it.
#
#   "Current Price"   -> "Last Price"        (it is the last close, not a live quote)
#   "Dist to Stop %"  -> "Stop Distance %"
# CEO 2026-12-04 ("override" approved in chat: "goahead and do it for both
# countries"): `Daily Swing %` and `Confidence %` sit right after Ticker so
# the NEW rows can be compared at a glance. Daily Swing % = typical daily
# move over 20 sessions; pick_selector_study found the two calmest NEW
# names beat the day's average in both markets.
CURRENT_COLUMNS_R2 = [
    "Market", "Ticker", "Buy Now", "Entry Grade", "Entry Swing %",
    "Daily Swing %", "Confidence %", "Engine", "Action", "Admission Status",
    "Entry Date", "Days Held", "Entry Price", "Last Price",
    "Market Data As-of",
    "P&L %", "Sector", "Current Market Cap",
    "Market Cap As-of", "Size",
    "Stop", "Stop State", "Stop Distance %", "Max Loss if Stop %",
    "Target", "Position ID", "Reason",
]

# R3 SHADOW INTELLIGENCE · research only.
#
# These columns describe an R2 candidate; they never alter one. R2 Action
# is decided before this block is read and is not a function of anything
# in it. Today every value is ABSTAIN / IMMATURE because no specialist has
# validated - and that is the honest reading, not a placeholder.
# CEO 2026-09-08 · ONE column. The first version exposed eleven -
# Decision, Evidence, Risk, Fundamental, Statistical, Temporal, Sector,
# Uncertainty, Reason, As-of, Model - to communicate a single fact: R3 is
# not yet validated. That is research plumbing sitting beside a trader's
# Stop column, and terms like INSUFFICIENT_SUBSTRATE and
# NOT_AVAILABLE_AT_ASOF are audit language, not decision language.
#
# The full specialist decomposition is NOT deleted. It lives in the shadow
# ledger and the research artifacts, where auditability belongs. What
# reaches the operational sheet is the governed disposition and a short
# human-readable reason.
CURRENT_COLUMNS_R3 = ["R3 SHADOW"]

# Where the R3 column sits · CEO 2026-09-10: "R3 must be near Action, not
# buried at the end."
#
# Position, not precedence. R3 is rendered beside Action so the reader
# sees the shadow opinion next to the decision it comments on. It is
# still computed from a separate dataset, still writes nothing, and R2
# Action is still decided before any R3 value is read. Moving a column
# left does not move authority left.
R3_INSERT_AFTER = "Action"


def _with_r3(base: list) -> list:
    i = base.index(R3_INSERT_AFTER) + 1
    return base[:i] + list(CURRENT_COLUMNS_R3) + base[i:]


CURRENT_COLUMNS = _with_r3(CURRENT_COLUMNS_R2)

HIDDEN_EXIT_COLUMNS = ("Market", "Engine", "Position ID", "Source")


def display_order(columns: list, visible=None) -> list:
    """Source indices in display order: visible columns first, in the
    VISIBLE_CURRENT_COLUMNS order, then every other column in its
    original order."""
    visible = VISIBLE_CURRENT_COLUMNS if visible is None else visible
    rank = {n: i for i, n in enumerate(visible)}
    first = sorted((i for i, c in enumerate(columns) if c in rank), key=lambda i: rank[columns[i]])
    return first + [i for i, c in enumerate(columns) if c not in rank]


def _permute(values: list, perm: list) -> list:
    if len(values) != len(perm):
        raise ValueError("row has %d cells for %d columns" % (len(values), len(perm)))
    return [values[i] for i in perm]

# The columns a reader sees on CURRENT (CEO 2026-12-04, "keep limited
# columns"); the rest stay in the file, hidden, for the delivery gates.
VISIBLE_CURRENT_COLUMNS = (
    "Ticker", "Buy Now", "Entry Grade", "Entry Swing %", "Daily Swing %",
    "Confidence %", "Action", "Sector", "Entry Date", "Admission Date",
    "Days Held", "Entry Price", "Last Price", "P&L %", "Stop",
    "Stop Distance %", "Target", "Exit Decision",
)
INDIA_CURRENT_COLUMNS = [
    {"Max Loss if Stop %": "Return at Stop %", "Entry Date": "Admission Date"}.get(column, column)
    for column in CURRENT_COLUMNS
] + ["Target Status", "Target Basis", "Remaining Upside %",
     "Profit Giveback (pp)", "Reward to Risk", "Actionability", "Price Freshness",
     "Entry Class", "Original Stop", "Stop Management", "Exit Decision", "Decision As-of",
     "Entry Price Basis"]

# R3 comments on R2 candidates only · it has nothing to say about an R1
# advisory row and must not pretend otherwise.
R3_ENGINES = ("R2", "MOMENTUM", "MOM")
R3_NOT_APPLICABLE = "NOT_APPLICABLE"

# `Record Type` is the population; `Source` is the provenance. They are
# different questions and the audit proved they disagree: 463 USA rows
# came from `registry:production` but were orphan auto-closes.
#
# `Realized P&L %` was renamed to `P&L %` because 529 of USA's 547 rows
# are NOT realized - 490 orphan reconstructions and 5 open breach marks.
# A column header is a claim, and that one was false for 97% of the sheet.
EXIT_COLUMNS = [
    "Exit Date", "Ticker", "Sector", "Market", "Engine", "Record Type",
    "Entry Date", "Entry Price", "Exit Price", "P&L %", "Holding Days",
    "Exit Reason", "Entry Confidence %", "Exit Trigger", "Position ID",
    "Source",
]


def _days_held(entry_date, asof):
    """Calendar days a position has been held · CEO 2026-11-07.

    Operator request: CURRENT showed Entry Date but not duration, so
    holding age had to be worked out by hand. EXIT HISTORY already
    carries Holding Days; this is the same measure for open positions.

    Derived from the LIFECYCLE as-of, not the wall clock. A wall-clock
    value would re-print differently every time the workbook is rebuilt,
    and rebuilding a historical workbook would show today's age against
    an old entry - the same class of defect as the freshness checks that
    certified `age 0` over day-old bars. Taking it from the artifact's
    own as-of keeps a rebuild deterministic.

    Returns the em-dash the delivery contract uses for an unavailable
    cell rather than 0, which would read as "entered today".
    """
    from datetime import date as _date
    try:
        e = _date.fromisoformat(str(entry_date)[:10])
        a = _date.fromisoformat(str(asof)[:10])
    except Exception:
        return "—"
    n = (a - e).days
    # A negative age means entry_date is after the as-of · that is a
    # lifecycle defect, not a duration, and must not be rendered as one.
    return n if n >= 0 else "—"


def _target_status(row):
    target, close = row.get("target"), row.get("current_price")
    if not isinstance(target, (int, float)) or target <= 0:
        return "TARGET NOT AVAILABLE" if row.get("engine") == ENGINE_R2 else "TARGET NOT APPLICABLE"
    if not isinstance(close, (int, float)) or close <= 0:
        return "MARKET DATA UNAVAILABLE"
    if close > target:
        return "TARGET EXCEEDED"
    if close == target:
        return "TARGET REACHED"
    return "TARGET NOT REACHED"


def _decision_cells(row, market):
    from backend.delivery.governance.advisory_state import is_advisory

    # Rendered, never derived. CEO 2026-11-27: these three were computed
    # here, which test_renderer_computes_nothing exists to forbid - a renderer
    # that derives a number can disagree with the engine that owns it. They
    # are produced by canonical_daily_lifecycle.decision_metrics().
    upside = row.get("remaining_upside_pct")
    ratio = row.get("reward_to_risk")
    giveback = row.get("profit_giveback_pp")
    engine = row.get("engine")
    # The market was hardcoded here, so USA's Actionability would have
    # been judged against India's advisory register. CEO 2026-11-26.
    advisory = engine == ENGINE_R1 or is_advisory(str(market).lower(), engine)
    return [
        _target_status(row), _fmt(row.get("target_basis"), "SOURCE UNAVAILABLE"),
        _fmt(upside), _fmt(giveback), _fmt(ratio),
        "NOT ACTIONABLE" if row.get("price_freshness") in {"STALE DATA", "MARKET DATA UNAVAILABLE"} else
        "ADVISORY" if advisory else "UNAVAILABLE",
        _fmt(row.get("price_freshness"), "UNAVAILABLE"),
        _fmt(row.get("entry_class"), "UNAVAILABLE"), _fmt(row.get("original_stop")),
        _fmt(row.get("stop_management"), "UNAVAILABLE"),
        # The dynamic exit advice IS the exit decision the reader needs. CEO
        # 2026-11-26: it was written only at the END of a one-line Reason
        # cell while this column showed the old engine's HOLD on 153 of 161
        # rows, so the feature looked absent. Show the advice here.
        _fmt(row.get("exit_advice") if row.get("exit_advice") not in (None, "", "HOLD")
             else row.get("exit_decision"), "UNAVAILABLE"),
        _fmt(row.get("decision_asof")),
        _fmt(row.get("entry_price_basis"), "UNAVAILABLE"),

    ]


def _style_india_table(ws, columns, header, end, currency="INR"):
    from datetime import date
    from math import ceil
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Alignment, PatternFill
    from openpyxl.utils import get_column_letter

    ws.freeze_panes = f"C{header + 1}"
    ws.auto_filter.ref = f"A{header}:{get_column_letter(len(columns))}{end}"
    ws.row_dimensions[header].height = 33
    if end <= header:
        return
    columns_by_name = {name: idx for idx, name in enumerate(columns, 1)}
    size_requirements = {
        "Ticker": 17, "Current Market Cap": 29, "Entry Price": 17,
        "Last Price": 17, "Exit Price": 17, "Stop": 17, "Target": 17,
        "Original Stop": 17,
    }
    for name, width in size_requirements.items():
        if name in columns_by_name:
            column = get_column_letter(columns_by_name[name])
            ws.column_dimensions[column].width = max(ws.column_dimensions[column].width, width)
    fills = {name: PatternFill("solid", fgColor="FF" + code, bgColor="FF" + code)
             for name, code in {
        "green": "DCFCE7", "red": "FEE2E2", "blue": "DBEAFE",
        "amber": "FEF3C7",
    }.items()}
    for name in ("P&L %", "Return at Stop %"):
        if name in columns_by_name:
            column = get_column_letter(columns_by_name[name])
            anchor = f"{column}{header + 1}"
            for operator, color in ((">", "green"), ("<", "red")):
                ws.conditional_formatting.add(
                    f"{anchor}:{column}{end}",
                    FormulaRule(formula=[f"AND(ISNUMBER({anchor}),{anchor}{operator}0)"],
                                fill=fills[color]),
                )
    status_colors = {
        "NEW": "blue", "ACTIVE+": "green", "TARGET REACHED": "green",
        "TARGET EXCEEDED": "green", "REVIEW": "amber", "STOP BREACH": "red",
        "STOP-BREACH MARK": "red", "BREACHED": "red", "EXIT": "red",
        "REALIZED EXIT": "red", "STALE DATA": "amber", "ADVISORY": "amber",
        "NOT ACTIONABLE": "amber",
        # dynamic exit advice
        "DYNAMIC STOP": "red", "SIGNAL EXIT": "red",
        "DYNAMIC TAKE PROFIT": "green", "TAKE PROFIT": "green",
        "TIME EXIT": "amber", "LOCK PROFIT": "amber", "ROTATE": "amber",
        "TRAILING": "green", "LEGACY R1": "amber",
    }
    for row in ws.iter_rows(min_row=header + 1, max_row=end):
        for name, cell in zip(columns, row):
            value = cell.value
            if name in ("Action", "Admission Status", "Stop State", "Target Status",
                        "Record Type", "Actionability", "Price Freshness", "Exit Decision", "Entry Class"):
                if value in status_colors:
                    cell.fill = fills[status_colors[value]]
            elif isinstance(value, (int, float)):
                cell.alignment = Alignment(horizontal="right", vertical="center", indent=1)
                if name.endswith(" %") or name == "Profit Giveback (pp)":
                    cell.number_format = "0.00"
                if name in ("P&L %", "Return at Stop %") and value != 0:
                    cell.fill = fills["green" if value > 0 else "red"]
                    _style_pnl_text(cell)
                # Currency follows the market. CEO 2026-11-26: this styling was
                # India-only, so extending the layout to USA would have shown
                # US prices as "INR".
                _px = '"$"#,##0.00' if currency == "USD" else '"INR "#,##0.00'
                _cap = '"$"#,##0' if currency == "USD" else '"INR "#,##0'
                if name in ("Entry Price", "Last Price", "Exit Price", "Stop", "Target", "Original Stop"):
                    cell.number_format = _px
                elif name == "Current Market Cap":
                    cell.number_format = _cap
            if name in ("Entry Date", "Admission Date", "Exit Date", "Market Data As-of",
                        "Market Cap As-of", "Decision As-of") and isinstance(value, str):
                try:
                    cell.value = date.fromisoformat(value)
                    cell.number_format = "dd-mmm-yyyy"
                except ValueError:
                    pass
            if name in ("Reason", "Exit Reason"):
                # ONE LINE PER ROW. CEO 2026-11-26: rows were stretched to fit
                # the whole wrapped Reason - 78pt in India, 42pt in USA, against
                # Excel's 15pt - which read as large gaps between rows. The
                # full text stays in the cell (visible on selection).
                cell.alignment = Alignment(vertical="center", wrap_text=False)
                ws.row_dimensions[cell.row].height = 18


def _fmt(x, dash="—"):
    return dash if x is None else x


def load_funnel(root: Path, market: str) -> Optional[dict]:
    """The reconciler's one-line verdict · rendered verbatim, never derived.

    CEO 2026-09-08 · "Every NEW = 0 must show the exact bottleneck /
    rejection reason." CURRENT stated a bare "NEW 0" for six days while
    the explanation sat in artifacts nothing ran. The renderer still
    computes nothing - it renders a second dataset alongside the first.
    """
    from backend.delivery.lifecycle import why_not_current as wnc
    return wnc.load(root, market)


def load_r3_shadow(root: Path, market: str, asof: str) -> dict:
    """R3 decisions for this as-of, keyed by ticker · {} when absent.

    Read as a FILE, exactly like `load_funnel` reads the reconciler's
    verdict. The renderer still computes nothing; it renders a second
    dataset alongside the first. Reading the ledger rather than importing
    backend.research keeps the dependency one-way and file-based, so the
    R3 isolation audit stays true in both directions.
    """
    p = (root / "reports" / "research" / "r3" / "shadow"
         / f"ledger_{market.lower()}.jsonl")
    if not p.exists():
        return {}
    out = {}
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        if str(r.get("as_of"))[:10] != str(asof)[:10]:
            continue
        out[str(r.get("ticker") or "").upper()] = r
    return out


# PLAIN ENGLISH · CEO 2026-09-10: "abstain word is confusing".
#
# ABSTAIN, NOT_EVALUATED and N/A are audit vocabulary. They are precise
# and they are unreadable, sitting next to a Stop column that someone
# acts on quickly. The internal state names are unchanged in the ledger
# and the research artifacts, where auditability belongs; only the words
# an investor reads change here.
#
# The hard part is saying "no opinion" WITHOUT it reading as a neutral
# opinion. "No view" or "Neutral" would both be heard as a mild HOLD,
# which is exactly the misreading ABSTAIN exists to prevent. So the cell
# says NOT RATED - the absence of a rating, not a rating of "middling".
R3_TEXT = {
    # no validated evidence yet · NOT hold, NOT buy, NOT avoid, NOT 50/50
    "ABSTAIN": "Not rated yet · R3 is still gathering evidence",
    # a specialist has earned evidence · still advisory, never an order
    "TAKE": "Supports · R3 evidence backs this position",
    # a research flag · it is NOT an exit instruction
    "AVOID": "Caution · R3 flags downside risk (not an exit)",
}
R3_NOT_APPLICABLE_TEXT = "Not reviewed · R3 covers R2 candidates only"
R3_NO_SNAPSHOT_TEXT = "Not rated yet · no R3 record for this date"


def r3_cells(rec: Optional[dict], engine: str) -> list:
    """The single R3 cell for one row · never invents a value.

    "Not rated yet" means INSUFFICIENT VALIDATED EVIDENCE. It is not
    HOLD, not BUY, not AVOID, and not a 50/50 probability. No probability
    is rendered at all: producing "52%" from an uncalibrated model would
    be false precision, and months later nobody could tell it apart from
    a number that meant something.
    """
    if str(engine or "").upper() not in R3_ENGINES:
        return [R3_NOT_APPLICABLE_TEXT]
    if not rec:
        return [R3_NO_SNAPSHOT_TEXT]
    action = str(rec.get("r3_action") or "ABSTAIN").upper()
    if action in R3_TEXT:
        return [R3_TEXT[action]]
    # An unknown state must not be dressed up as a decision.
    return ["Not rated yet · unrecognised R3 state (%s)" % action[:20]]


def load_lifecycle(root: Path, market: str, asof: str) -> Optional[dict]:
    """The ONLY input. None when the upstream stage has not run.

    A missing dataset is reported, never silently replaced by recomputing -
    that would recreate the divergence this design exists to remove.
    """
    from backend.delivery.lifecycle import canonical_daily_lifecycle as lc
    d = lc.load(root, market)
    if d is None:
        return None
    if str(d.get("asof")) != str(asof):
        d = dict(d)
        d["_stale"] = True          # render, but say so
    return d


def emit_current(wb, d: dict):
    from scripts.build_aegis_3sheet_workbook import (
        _banner, _sub, _header, _write_row, _legend, FONT_BODY)
    from openpyxl.utils import get_column_letter

    rows = d.get("current") or []
    c = d.get("counts") or {}
    _r3 = d.get("_r3") or {}
    ws = wb.create_sheet("CURRENT")
    # ONE CURRENT LAYOUT, BOTH MARKETS. CEO 2026-11-26.
    #
    # This flag used to test the market name, so USA rendered the
    # thinner 24-column layout while India got 37. The gap was never
    # presentational: the extra columns read decision fields the USA
    # lifecycle declined to populate. Measured on the certified USA run
    # of 2026-11-26, 0 of 163 rows carried target_basis,
    # price_freshness, entry_class, stop_management, exit_decision,
    # decision_asof or entry_price_basis, against 97.9-100% of the 48
    # India rows. canonical_daily_lifecycle now computes them for both
    # markets, so both can render them.
    #
    # The two legend notes below travel with the layout deliberately:
    # one defines Admission Date and Entry Price Basis, which is what a
    # reader needs the first time USA shows those columns.
    decision_layout = True
    columns = INDIA_CURRENT_COLUMNS if decision_layout else CURRENT_COLUMNS
    n = len(columns)
    # The header date is the WORKBOOK date. The prices are the last
    # completed close, which on a pre-close run is the previous session.
    # Both are stated, because showing only the first invites the reader
    # to assume the prices are today's.
    _mda = d.get("market_data_asof")
    _banner(ws, ("AEGIS %s · CURRENT · what is investable now · "
                 "workbook %s · prices = %s close"
                 % (str(d.get("market", "")).upper(), d.get("asof"),
                    _mda or "UNKNOWN")), n)
    # SAME-CLOSE ADMISSION · why a row can read exactly 0.00%.
    #
    # 33 India rows showed 0.00% on 2026-09-10. They were admitted at the
    # 2026-09-09 close and are still marked at that same close, so entry
    # and last price are the same number. Verified against the bars
    # (ABBOTINDIA entry 25455.0 = 09-09 close 25455.0). That is correct,
    # but a screen full of zeros looks like a broken price feed, so it is
    # named rather than left for the reader to work out.
    _same = [r for r in rows
             if r.get("pnl_pct") == 0
             and str(r.get("entry_date") or "")[:10] == str(_mda or "")[:10]]
    _same_note = ("   ·   %d row(s) read 0.00%%: admitted at the %s close "
                  "and still marked at it (same-close admission, not a "
                  "stale price)" % (len(_same), _mda)) if _same else ""
    _sub(ws, ("%d investable · NEW %d · ACTIVE+ %d · ACTIVE %d   ·   "
              "R2 %d · MOMENTUM %d · R1 %d (advisory)%s"
              % (c.get("current_total", 0), c.get("new", 0),
                 c.get("active_plus", 0), c.get("active", 0),
                 c.get("r2_investable", 0), c.get("momentum_investable", 0),
                 c.get("r1_investable", 0), _same_note)), n, 2)
    worsts = [r["max_loss_if_stop_pct"] for r in rows
              if isinstance(r.get("max_loss_if_stop_pct"), (int, float))]
    n_breach = c.get("stop_breached", 0)
    if worsts:
        _sub(ws, ("🛡 DOWNSIDE · %d position(s) with an INTACT stop · if all of "
                  "them fired today the average outcome is %.2f%% from entry, "
                  "worst single %.2f%%"
                  % (len(worsts), sum(worsts) / len(worsts), min(worsts))),
             n, 3)
    else:
        _sub(ws, "🛡 DOWNSIDE · no intact stop on any row", n, 3)
    # CEO 2026-09-08 · "Breached means EXIT transition, not CURRENT."
    # A breached position is no longer investable, so it is no longer on
    # this sheet. Say where it went - a row that just vanishes is exactly
    # the silent restatement this design exists to prevent.
    n_bx = c.get("breach_exits", 0)
    if n_bx:
        _sub(ws, ("🔴 %d position(s) left CURRENT on a STOP BREACH (R1 %d · "
                  "R2 %d) and are recorded in EXIT HISTORY with their loss "
                  "intact · %d newly breached today"
                  % (n_bx, c.get("breach_exits_r1", 0),
                     c.get("breach_exits_r2", 0),
                     c.get("breach_exits_new_today", 0))), n, 4)
    # Invariant guard · CURRENT is breach-free by construction upstream.
    # If this ever fires the routing broke and the sheet is wrong.
    if n_breach:
        _sub(ws, ("⛔ CONTRACT VIOLATION · %d BREACHED row(s) reached CURRENT "
                  "· the lifecycle routing failed · do not trade this sheet"
                  % n_breach), n, 4)
    if d.get("_stale"):
        _sub(ws, ("⚠ lifecycle dataset is dated %s, not this report's as-of "
                  "· rerun the pipeline" % d.get("asof")), n, 4)

    # WHY IS NEW ZERO? · rendered from the lifecycle reconciler.
    fn = d.get("_funnel") or {}
    if fn.get("headline"):
        _sub(ws, "🔎 " + str(fn["headline"]), n, 5)

    # STALE INPUTS · "Reject stale inputs from becoming CURRENT."
    # India's recommendation artifact sat five days old while CURRENT was
    # rebuilt every cycle and looked entirely normal. Staleness that is not
    # displayed is indistinguishable from freshness.
    # Row 6 carries BOTH the stale-input warning and the R3 notice. They
    # are joined rather than written twice: a second _sub on the same row
    # overwrites the first, and a stale-data warning silently replaced by
    # an R3 banner is exactly the kind of quiet loss this sheet exists to
    # prevent. If a third message ever needs row 6, add it to this list.
    # CEO 2026-12-04 · the pick rule is stated FIRST on row 6 so it is read
    # before anything else (pick_selector_study, both markets).
    _pick_rule = ("👉 WHAT TO BUY TODAY: the NEW rows marked \"1st choice\" and "
                  "\"2nd choice\" in Buy Now - always buy those two; nothing "
                  "marked = buy nothing today. "
                  "ENTRY GRADE (every row, fixed on its NEW day): A = small "
                  "swing + high confidence (best) · B = small swing + low "
                  "confidence (average) · C = big swing + high confidence "
                  "(below average) · D = big swing + low confidence (worst). "
                  "Small/big and high/low are compared with that day's NEW "
                  "list (— = it was the only NEW stock that day). Buy Now takes the two best by Entry Swing % (smaller "
                  "= better) and Confidence % (higher = better), equal "
                  "weight. Tested over 20 trading days: the two picks beat "
                  "buying all NEW by +2.5 pts in India and +2.4 pts in USA "
                  "(5 of 5 periods each); grade A did best and D worst in "
                  "both markets. "
                  + (
                  "INDIA LIMIT: a NEW row with Entry Swing % above 2.0% is "
                  "never a choice (shown as Avoid) - above 2.0% returned "
                  "+0.2% vs +1.6% within range, 5 of 5 periods. EXIT: Stop and Target only. Daily Swing % is for "
                  "watching - in India a rising swing came BEFORE gains, so "
                  "do not sell on it. "
                  if str(d.get("market", "")).lower() == "india" else
                  "USA: Entry Swing % above 2.0% averaged -0.9% vs +1.6%, "
                  "but not in every period, so it is not a hard limit. "
                  "EXIT WARNING: when Daily "
                  "Swing % reaches 1.5 x Entry Swing % (e.g. entry 1.2 -> "
                  "1.8), REVIEW the position - such stocks did about 0.5% "
                  "worse over the next 10 days in 4 of 5 periods. Stop and "
                  "Target still decide the exit. ")
                  + "Based on about 20 days per market; re-checked daily "
                  "(reports/research/pick_selector_study_<market>.json).")
    _row6 = [_pick_rule]
    _st = d.get("stale_inputs") or []
    if _st:
        _row6.append("⛔ STALE INPUT · %s · CURRENT is built on decisions "
                     "older than this report's as-of · treat NEW/ACTIVE with "
                     "caution"
                     % " · ".join("%s %s (%s day(s) old)"
                                  % (x["input"], x["verdict"], x["age_days"])
                                  for x in _st))
    _n_r3 = sum(1 for k in _r3)
    _row6.append(
        "🤖 R3 SHADOW — RESEARCH ONLY, sits beside Action so you can see "
        "it next to the decision it comments on. R3 does NOT change "
        "Action, Confidence, Stop or Position. \"Not rated yet\" means R3 "
        "has no validated evidence on this name — it is the ABSENCE of a "
        "rating, NOT a Hold, a Buy, a mild negative, or a 50/50. A future "
        "\"Caution\" is a research flag and never means EXIT; a future "
        "\"Supports\" never means BUY. R3 becomes actionable only after "
        "out-of-sample validation, calibration, incremental-value evidence "
        "and explicit authorisation. %d candidate(s) reviewed today."
        % _n_r3)
    _sub(ws, "   ||   ".join(_row6), n, 6)
    # CEO 2026-12-04 · the pick rule is BOLD and highlighted; the rest of
    # row 6 keeps its normal style. Same text, only the styling differs.
    try:
        from openpyxl.cell.rich_text import CellRichText, TextBlock
        from openpyxl.cell.text import InlineFont
        from openpyxl.styles import PatternFill
        _rest = "   ||   ".join(_row6[1:])
        ws.cell(6, 1).value = CellRichText(
            TextBlock(InlineFont(b=True, color="FF991B1B", sz=12), _pick_rule),
            *(["   ||   " + _rest] if _rest else []))
        ws.cell(6, 1).fill = PatternFill("solid", fgColor="FFFEF3C7")
        ws.row_dimensions[6].height = 30
    except Exception:
        pass                      # older openpyxl · plain text stays
    # DISPLAY ORDER (CEO 2026-12-04): phone and Telegram previews ignore
    # "hidden", so the 17 reader columns are written FIRST and the
    # gate-only columns after them (still hidden). Values are permuted
    # with the header, and widths/styling/hiding are applied by NAME, so
    # every consumer that reads by header keeps working.
    _src_columns = list(columns)
    _perm = display_order(_src_columns)
    columns = [_src_columns[i] for i in _perm]
    _widths = {}
    if decision_layout:
        for i, width in enumerate((27, 31, 19, 20, 17, 20, 25, 17, 17, 32, 19, 20, 43), len(CURRENT_COLUMNS)):
            _widths[_src_columns[i]] = width
    _header(ws, columns, 7)
    # A capitalisation is a 12-digit number. Left raw it reads as noise
    # (213353612143.8); grouped it reads as a size. The stored value is
    # unchanged - this is display only, so a reader can still compute on
    # the cell.
    _cap_col = columns.index("Current Market Cap") + 1
    for i, w in enumerate([9, 12,
                           14, 8,       # Buy Now · Entry Grade
                           11, 11, 12,  # Entry Swing % · Daily Swing % · Confidence %
                           10, 10,
                           40,          # R3 SHADOW · beside Action
                           20, 12,
                           10,          # Days Held · beside Entry Date
                           12, 13, 17, 10,
                           20, 18, 16, 8, 12, 13, 15, 17, 12, 30, 50]):
        if i < len(_src_columns):
            _widths.setdefault(_src_columns[i], w)
    for _i, _name in enumerate(columns, 1):
        if _name in _widths:
            ws.column_dimensions[get_column_letter(_i)].width = _widths[_name]
    r = 8
    for row in rows:
        _write_row(ws, _permute([
            row.get("market"), row.get("ticker"),
            row.get("buy_now") or "",
            _fmt(row.get("entry_grade"), "—"),
            _fmt(row.get("entry_swing_pct")),
            _fmt(row.get("daily_swing_pct")),
            # A bare em-dash on a confidence cell reads as a rendering
            # gap. Where the registry genuinely holds no entry score the
            # cell says so instead of leaving the reader to guess.
            _fmt(row.get("confidence_pct"), "Historical score unavailable"),
            row.get("engine"),
            row.get("action"),
            # ── R3 SHADOW · beside Action, never above it ──────────────
            *r3_cells(_r3.get(str(row.get("ticker") or "").upper()),
                      row.get("engine")),
            row.get("admission_status") or "—",
            row.get("entry_date"),
            _days_held(row.get("entry_date"), d.get("asof")),
            _fmt(row.get("entry_price")), _fmt(row.get("current_price")),
            _fmt(row.get("market_data_asof"), "UNAVAILABLE"),
            _fmt(row.get("pnl_pct")),
            _fmt(row.get("sector"), "NOT_AVAILABLE"),
            # Market cap is supplied by the canonical dated source.
            _fmt(row.get("market_cap"), "MARKET_CAP_UNAVAILABLE"),
            _fmt(row.get("market_cap_asof"), "—"),
            _fmt(row.get("size"), "—"),
            _fmt(row.get("stop"), "UNAVAILABLE"),
            row.get("stop_state") or "—",
            _fmt(row.get("dist_to_stop_pct")),
            _fmt(row.get("max_loss_if_stop_pct")),
            # A target at or below the current price is a target already
            # passed · it is not a target and is withheld rather than
            # shown. Four R1 advisory rows carried one on 2026-09-09
            # (CRM: 221.57 against a current 249.12).
            # TARGET WITHHOLDING IS A DISPLAY RULE, NOT A LAYOUT RULE.
            # CEO 2026-11-26. India shows the stored target raw because
            # its Target Status cell says whether it was reached; USA
            # withholds a target at or below the current price, and
            # test_market_target_display_contract[usa] holds it to that.
            # Widening the layout must not quietly change either, so this
            # one cell stays keyed on the market.
            _fmt(row.get("target")
                 if str(d.get("market", "")).lower() == "india" else (
                None if isinstance(row.get("target"), (int, float))
                and isinstance(row.get("current_price"), (int, float))
                and row["target"] <= row["current_price"] else row.get("target")
            )),
            row.get("position_id"), row.get("reason"),
            *(_decision_cells(row, d.get("market", "")) if decision_layout
              else []),
        ], _perm), r, pnl_col_idx=None if decision_layout else columns.index("P&L %") + 1)
        if not decision_layout:
            _style_pnl_text(ws.cell(r, columns.index("P&L %") + 1))
        _c = ws.cell(r, _cap_col)
        if isinstance(_c.value, (int, float)):
            _c.number_format = "#,##0"
        r += 1
    if decision_layout:
        _style_india_table(ws, columns, 7, r - 1,
                           currency="USD" if str(d.get("market", "")).lower() == "usa"
                           else "INR")
    # CEO 2026-12-04 · "keep limited columns". Only these are shown; every
    # other column is HIDDEN, not removed, because delivery gates read
    # them (Position ID lineage, Stop State, Market, ...). Unhide in Excel
    # to see them. Measured on 2026-12-04: the hidden ones were constant
    # on every row, empty, or repeated elsewhere.
    for _i, _name in enumerate(columns, 1):
        if _name not in VISIBLE_CURRENT_COLUMNS:
            ws.column_dimensions[get_column_letter(_i)].hidden = True
    if not rows:
        ws.cell(r, 1, "Nothing investable today.").font = FONT_BODY
        r += 1
    r += 2
    _legend(ws, [
        *(["Percent-based columns show decimal values in percentage points. A value of 2.50 means 2.50%."] if decision_layout else []),
        *(["Admission Date records when AEGIS registered the episode. Entry Price Basis describes "
           "the reference used for AEGIS P&L. Consult broker records for executed fills."] if decision_layout else []),
        "Entry Swing % · the stock's typical daily price move over the 20 "
        "sessions up to its Admission Date. FROZEN: the value a NEW row was "
        "chosen on never changes. Daily Swing % · the same measure over the "
        "latest 20 sessions, updated every day, so the change from entry to "
        "exit is visible (Stop and Target decide exits; see the note at the "
        "top for this market's ranges). Buy TWO of the day's NEW rows: rank "
        "them by Entry Swing % (smallest = 1) and by Confidence % (highest = "
        "1), add the ranks, take the two lowest totals - this beat the day's "
        "average in both "
        "markets historically "
        "(reports/research/pick_selector_study_<market>.json).",
        "Stop distance % · the DOWNSIDE from the current price to the "
        "stop. It is not a profit target and no target is implied by it.",
        "Target · withheld (—) when the stored target sits at or below the "
        "current price · a target already passed is not a target.",
        "R3 SHADOW is RESEARCH ONLY. It describes an R2 candidate and never "
        "changes one · R2 Action, Confidence and Stop in this row were "
        "decided without reading any R3 value.",
        "ABSTAIN = insufficient validated evidence. It is NOT Hold, Buy, "
        "Avoid, or a 50/50 probability. Every row reads ABSTAIN today "
        "because no R3 specialist has passed its evidence gate.",
        "A future AVOID is a research annotation · it never implies an R2 "
        "EXIT. Only explicit authorisation can make R3 actionable.",
        "No probability is shown. An uncalibrated model can always produce "
        "a number; months later nobody could tell it apart from one that "
        "meant something.",
        "The full specialist decomposition (fundamental · statistical · "
        "temporal · sector · risk · uncertainty · model version · evidence "
        "tier · OOS · calibration · provenance) is kept in the R3 shadow "
        "ledger and research artifacts · it belongs in the audit trail, not "
        "beside a Stop price.",

        "CURRENT is the daily recommendation · everything AEGIS considers "
        "investable right now. Non-investable states (WATCH, REVIEW, AVOID, "
        "research-only) are filtered from this VIEW · they remain in the "
        "backend research artifacts.",
        "Every value here is rendered from the canonical lifecycle dataset "
        "produced upstream in the same pipeline run. This sheet computes "
        "nothing, so it cannot disagree with the engines.",
        "Engine · R2 production · MOMENTUM upstream (never bypasses R2 "
        "governance) · R1 ADVISORY, which carries no dynamic-exit "
        "protection and is never auto-exited.",
        "Action · NEW (became investable today) · ACTIVE+ (already active, "
        "on a BUY-family signal) · ACTIVE. EXIT never appears here · an "
        "exit moves the row to EXIT HISTORY.",
        "Stop · R2 uses the canonical dynamic_risk_v2 value, ENFORCED. R1 "
        "shows an ATR-14 SUGGESTED level that is advisory and NOT enforced.",
        "Stop State · INTACT (price above the stop) · NO STOP (no stop "
        "could be derived). BREACHED never appears here: a position trading "
        "below its stop is not investable, so it transitions to EXIT "
        "HISTORY the day the breach is first observed.",
        "Dist to Stop % · how far price must fall before the stop fires. "
        "Max Loss if Stop % · worst case FROM ENTRY if the stop fires today.",
        "The breach transition is a DELIVERY rule, not a trading rule. No "
        "engine changed: R1 remains advisory and is still never "
        "auto-exited, R2 keeps its enforced dynamic_risk_v2 stop, and no "
        "position was closed in the registry. Only the investor view moved.",
        "A losing position that is still active stays visible with its "
        "negative P&L. Losses are never hidden or restated.",
        "The 🔎 line answers \"why is NEW zero today?\" from the lifecycle "
        "reconciler · every scored name gets exactly one verdict "
        "(reports/context/why_not_current_{market}.json). A zero here is "
        "never presented without its reason.",
    ], r, n)
    return len(rows)


def emit_exit_history(wb, d: dict):
    from scripts.build_aegis_3sheet_workbook import (
        _banner, _sub, _header, _write_row, _legend, FONT_BODY)
    from openpyxl.utils import get_column_letter

    rows = d.get("exits") or []
    ws = wb.create_sheet("EXIT HISTORY")
    n = len(EXIT_COLUMNS)
    # "every closed position" was an overclaim: canonical coverage starts
    # 2026-08-04 (India) / 2026-08-10 (USA). Nothing before that exists in
    # a provable source, so the claim is narrowed rather than the history
    # invented.
    _banner(ws, "AEGIS %s · EXIT HISTORY · %s"
            % (str(d.get("market", "")).upper(), d.get("asof")), n)
    _dates = sorted(str(e.get("exit_date"))[:10] for e in rows
                    if e.get("exit_date"))
    _cov = ("Canonical lifecycle historical coverage begins %s · earlier "
            "closures are not held in any provable AEGIS source"
            % _dates[0]) if _dates else "No closure history recorded."

    # The four populations, never summed. Realized production performance
    # is reported on its own line and on its own denominator.
    _by_rt = {}
    for e in rows:
        k = e.get("record_type") or "UNCLASSIFIED"
        _by_rt[k] = _by_rt.get(k, 0) + 1
    _real = [e for e in rows if e.get("record_type") == "REALIZED EXIT"]
    _rp = [e["realized_pnl_pct"] for e in _real
           if isinstance(e.get("realized_pnl_pct"), (int, float))]
    _sub(ws, ("%d records · %s   ·   %s"
              % (len(rows),
                 " · ".join("%s %d" % (k, v)
                            for k, v in sorted(_by_rt.items())),
                 _cov)), n, 2)
    # A breach mark is not a fill, and an orphan auto-close is not a
    # trade. Both are named here rather than on their own banner row,
    # because the header must stay on row 4 - three consumers still hold
    # a private copy of that offset, which is the A19/A23 bug class.
    _bx = [e for e in rows if e.get("record_type") == "STOP-BREACH MARK"]
    _sub(ws, ("📊 REALIZED PRODUCTION PERFORMANCE · %d closed trade(s)%s   "
              "·   EXCLUDED from this line: orphan auto-closes, "
              "administrative records, advisory rows, and %d STOP-BREACH "
              "MARK(s) whose stop was passed but which are NOT sold - "
              "their price and P&L are today's mark, not a realized result"
              % (len(_real),
                 (" · win %d/%d · avg %+.2f%%"
                  % (sum(1 for x in _rp if x > 0), len(_rp),
                     sum(_rp) / len(_rp))) if _rp else "",
                 len(_bx))), n, 3)
    # Same display rule as CURRENT: reader columns first, hidden ones last.
    _xperm = ([i for i, c in enumerate(EXIT_COLUMNS) if c not in HIDDEN_EXIT_COLUMNS]
              + [i for i, c in enumerate(EXIT_COLUMNS) if c in HIDDEN_EXIT_COLUMNS])
    xcols = [EXIT_COLUMNS[i] for i in _xperm]
    _header(ws, xcols, 4)
    for i, w in enumerate(_permute([12, 12, 20, 9, 10, 20, 12, 12, 12, 15, 13, 26,
                                    15, 30, 30, 24], _xperm), 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    r = 5
    for e in rows:
        _write_row(ws, _permute([
            e.get("exit_date"), e.get("ticker"),
            # Rendered, not resolved · the lifecycle layer attached this
            # from the canonical sector cache. Deriving it here would
            # create a second sector source, which is what the renderer
            # exists to avoid.
            _fmt(e.get("sector"), "NOT_AVAILABLE"),
            e.get("market"),
            e.get("engine"),
            e.get("record_type") or "UNCLASSIFIED",
            e.get("entry_date"),
            _fmt(e.get("entry_price"), "UNAVAILABLE"),
            _fmt(e.get("exit_price"), "UNAVAILABLE"),
            _fmt(e.get("realized_pnl_pct")), _fmt(e.get("holding_days")),
            e.get("exit_reason"),
            # A bare em-dash reads as "nothing here". The registry holds
            # NO entry score for any closed position (0/57 India, 0/562
            # USA), so the honest cell says why it is empty.
            _fmt(e.get("entry_confidence_pct"), "Historical score unavailable"),
            e.get("exit_trigger"), e.get("position_id"), e.get("source"),
        ], _xperm), r, pnl_col_idx=None if str(d.get("market", "")).lower() == "india"
           else xcols.index("P&L %") + 1)
        if str(d.get("market", "")).lower() != "india":
            _style_pnl_text(ws.cell(r, xcols.index("P&L %") + 1))
        r += 1
    if str(d.get("market", "")).lower() == "india":
        _style_india_table(ws, xcols, 4, r - 1)
    # CEO 2026-12-04 · "keep limited columns": constant or internal columns
    # are hidden (not removed - validators read them).
    for _i, _name in enumerate(xcols, 1):
        if _name in HIDDEN_EXIT_COLUMNS:
            ws.column_dimensions[get_column_letter(_i)].hidden = True
    if not rows:
        ws.cell(r, 1, "No exits recorded.").font = FONT_BODY
        r += 1
    r += 2
    _legend(ws, [
        *(["P&L is shown in percentage points. A value of 2.50 means 2.50%."]
          if str(d.get("market", "")).lower() == "india" else []),
        *(["India exit dates, prices and realized P&L refer to AEGIS lifecycle events. "
           "Consult broker records for executed fills."] if str(d.get("market", "")).lower() == "india" else []),
        # The banner's overclaim was removed and this line still carried
        # it. A legend is read as authoritative and must not restate a
        # coverage claim the data cannot support.
        "Closed positions held by the canonical lifecycle dataset. Coverage "
        "begins on the date named in the banner · AEGIS had no position "
        "registry before then, only a recommendation list with expiry "
        "semantics, so earlier closures cannot be proven and are not "
        "invented.",
        "P&L % · (Exit − Entry) / Entry. It is a REALIZED result only on a "
        "REALIZED EXIT row · on every other Record Type it is a mark.",
        "Record Type is the population; Source is the provenance. They are "
        "different questions and they disagree: 463 USA rows arrived from "
        "registry:production yet are ORPHAN AUTO-CLOSE. Build performance "
        "statistics on Record Type, never on Source.",
        "REALIZED EXIT · a trade that actually closed · the only population "
        "in the realized performance line. ORPHAN AUTO-CLOSE · a "
        "reconstructed record for a position that was never properly "
        "tracked · not a trade. ADMINISTRATIVE · same-day or zero-delta "
        "bookkeeping · not a trade. ADVISORY/HISTORICAL · retired R1 · "
        "never counted in production P&L. STOP-BREACH MARK · the price "
        "passed the stop and the row left CURRENT.",
        "STOP-BREACH MARK rows are MARKS, not fills. The position is still "
        "open in its engine, Exit Price is the latest close, and P&L % is "
        "the live unrealized figure. They carry their own Record Type "
        "precisely so they are never counted in the realized win-rate or "
        "average return alongside trades that actually closed.",
        "Exit Date on a breach row is the day the breach was FIRST "
        "observed, not today, and it never moves. A position that later "
        "recovers above its stop stays here · recovering does not undo "
        "having passed the stop.",
        "UNAVAILABLE means the canonical price source had no value · never "
        "fabricated and never backfilled from today's state.",
        "Sector · the company's CURRENT classification from the canonical "
        "sector cache, not its sector as of the exit date. No "
        "point-in-time sector history exists, so this column describes the "
        "company today and must not be read as evidence about what the "
        "sector was when the trade was live. NOT_AVAILABLE means the "
        "canonical source has no entry · it is never guessed.",
    ], r, n)
    return len(rows)


def build_two_sheet_workbook(root: Path, market: str, asof: str) -> dict:
    """Render the two sheets from the canonical lifecycle dataset."""
    from openpyxl import Workbook

    d = load_lifecycle(root, market, asof)
    if d is None:
        raise RuntimeError(
            "canonical lifecycle dataset missing for %s · run "
            "`python -m backend.delivery.lifecycle.canonical_daily_lifecycle "
            "--market %s --asof %s` first. This renderer consumes that "
            "dataset and deliberately cannot rebuild it." % (market, market, asof))
    f = load_funnel(root, market)
    if f is not None:
        d = dict(d)
        d["_funnel"] = f
    # R3 shadow intelligence · a THIRD dataset rendered alongside, never
    # merged into, the lifecycle. Absent shadow ledger renders as
    # NOT_EVALUATED rather than blanks.
    d = dict(d)
    d["_r3"] = load_r3_shadow(root, market, asof)
    wb = Workbook()
    wb.remove(wb.active)
    n_cur = emit_current(wb, d)
    n_exit = emit_exit_history(wb, d)
    assert wb.sheetnames == TWO_SHEETS, (
        "two-sheet contract violated: %s" % wb.sheetnames)
    return {"workbook": wb, "market": market.lower(), "asof": asof,
            "sheets": list(wb.sheetnames), "current_rows": n_cur,
            "exit_rows": n_exit, "lifecycle_stale": bool(d.get("_stale")),
            "stale_inputs": len(d.get("stale_inputs") or []),
            "funnel_headline": (d.get("_funnel") or {}).get("headline"),
            **(d.get("counts") or {})}
