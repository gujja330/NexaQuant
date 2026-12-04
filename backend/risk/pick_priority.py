"""AEGIS · new-pick priority · which one or two NEW stocks to buy first.

CEO 2026-11-27: "I might not invest in all new stocks - how can you let me
pick one or two?"

R2 admits a handful of NEW names a day (15 in USA on 2026-11-26). This ranks
them and marks the top picks, without changing which names R2 admitted.

HOW A NEW NAME IS RANKED (all evidence read at run time, nothing fixed)
-----------------------------------------------------------------------
  confidence   R2's own score, as a percentile within today's NEW names
  swing        Entry Swing % (20-day volatility at admission), SMALLER is
               better, as a percentile within the day's NEW names.
               CEO 2026-12-04: replaced 6-month momentum, which failed the
               pre-registered pick_selector_study in both markets, while
               swing rank + confidence rank beat the day's NEW average
               (India +2.5pp 5/5 blocks, USA +2.4pp 5/5 at 20 days).
  entry cap    India only: NEW names with Entry Swing % above 2.0 are
               SKIP (in-range +1.6% vs +0.2%, 5/5 blocks); USA has no
               hard cap (3/5 blocks - shown as a preference in the note)
  entry class  the market's OWN measured record for first-time names vs
               re-entries, from reports/research/new_opportunity_outcomes_
               <market>.json. Measured 2026-11-27 it points OPPOSITE ways:
                 USA   new 56.5% / +1.36%   re-entry 28.3% / -3.09% (20d)
                 India new 39.3% / +0.04%   re-entry 57.9% / +1.19%
               so a fixed "avoid re-entries" rule would be wrong for India.
               Applied only when both cohorts have >= min_dates entry dates.
  diversity    top picks taken from distinct sectors - OFF by default
               since 2026-12-04 (it made the BUYs worse when tested), as is
               the entry-class score adjustment (shown, not scored)

The weights and thresholds live in configs/opportunity_registry.yaml under
risk_engine.pick_priority. The output is presentation: rank, reason text and
the `pick_decision` cell on the row. It never admits, rejects or sizes
anything.

FROZEN ON THE NEW DAY (CEO 2026-12-04, "track on history too"): each NEW
row's decision is appended to reports/context/pick_decisions_<market>.jsonl
keyed by position id, and every later day reads it back instead of
re-ranking. Positions admitted before the ledger existed are rebuilt ONCE
from that day's registry cohort and marked "rebuilt".
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

DEFAULTS = {"enabled": {"india": True, "usa": True},
            "w_confidence": 0.5, "w_swing": 0.5,
            "swing_cap": {"india": 2.0, "usa": None},
            # 2026-12-04 · tested with swing + confidence: the re-entry
            # adjustment (India +2.32 -> +1.68pp) and sector spreading
            # (India +2.32 -> +1.76pp, USA +2.67 -> +2.19pp) both made the
            # two BUYs WORSE, so neither steers the choice by default. The
            # re-entry record is still shown in the Reason text.
            "use_class_adjustment": False, "spread_sectors": False,
            "class_scale_pp": 5.0, "class_cap": 0.5,
            "min_dates": 10, "top_n": 2}


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def load_config(root: Path) -> dict:
    cfg = dict(DEFAULTS)
    try:
        import yaml
        d = yaml.safe_load((Path(root) / "configs" / "opportunity_registry.yaml")
                           .read_text(encoding="utf-8")) or {}
        cfg.update(((d.get("risk_engine") or {}).get("pick_priority") or {}))
    except Exception:
        pass
    return cfg


def cohort_evidence(root: Path, market: str, min_dates: int) -> dict:
    """{cohort: (avg_20d, win_rate_20d, n, date_units)} or {} if too thin."""
    p = Path(root) / "reports" / "research" / ("new_opportunity_outcomes_%s.json" % market)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    dates = defaultdict(set)
    for o in d.get("outcomes") or []:
        c, dt = o.get("cohort"), o.get("entry_date")
        if c and dt:
            dates[c].add(str(dt)[:10])
    out = {}
    for c in d.get("cohort_metrics") or []:
        name = c.get("cohort")
        if name in ("NEW", "RE-ENTRY") and _num(c.get("avg_20d_pct")) is not None:
            out[name] = (c["avg_20d_pct"], c.get("win_rate_20d"), c.get("n_observations"),
                         len(dates.get(name, ())))
    if len(out) < 2 or any(v[3] < min_dates for v in out.values()):
        return {}
    return out


def _momentum_6m(root: Path, market: str, ticker: str):
    try:
        from backend.research.exit_policy_replay import load_bars
        df = load_bars(root, market, ticker)
        if df is None or len(df) < 127:
            return None
        return float(df["close"].iloc[-1] / df["close"].iloc[-127] - 1) * 100
    except Exception:
        return None


def _pct_rank(values: dict) -> dict:
    keys = [k for k, v in values.items() if v is not None]
    order = sorted(keys, key=lambda k: values[k])
    n = len(order)
    if n <= 1:
        return {k: 0.5 for k in order}
    # TIES SHARE ONE PERCENTILE (2026-12-04): four USA NEW names sat at
    # exactly 66.6% confidence and received different percentiles by list
    # order, so an arbitrary tie-break decided BUY vs SKIP.
    pos = {}
    for i, k in enumerate(order):
        pos.setdefault(values[k], []).append(i)
    return {k: (sum(pos[values[k]]) / len(pos[values[k]])) / (n - 1) for k in order}


def ai_view(root: Path, market: str):
    """The AI shadow's percentile per ticker, but ONLY where research found a
    consistent lead (>= 60% of held-out blocks beat the best simple rule).
    Returns ({ticker: percentile}, label) or ({}, None)."""
    rs = Path(root) / "reports" / "research"
    try:
        rep = json.loads((rs / ("ai_pick_model_%s.json" % market)).read_text(encoding="utf-8"))
        v = (rep.get("variants") or {}).get("ranks_only") or {}
        if not v.get("n_blocks") or v["blocks_ai_beats_baseline"] / v["n_blocks"] < 0.6:
            return {}, None
        led = json.loads((rs / "ai_shadow" / market / "latest.json").read_text(encoding="utf-8"))
    except Exception:
        return {}, None
    label = "unproven"
    try:
        b = json.loads((rs / "ai_shadow" / market / "scoreboard.json").read_text(encoding="utf-8"))
        if (b.get("resolved_days") or 0) >= 20:
            label = "forward %s%% of days beat market" % b.get("days_ai_beats_universe_pct")
    except Exception:
        pass
    return led.get("percentile") or {}, label


def _group(r, cohort) -> str:
    """Which of the four tested combinations, split at the cohort median."""
    sw = sorted(x["entry_swing_pct"] for x in cohort if _num(x.get("entry_swing_pct")) is not None)
    cf = sorted(x["confidence_pct"] for x in cohort if _num(x.get("confidence_pct")) is not None)
    if len(cohort) < 2 or not sw or not cf:
        return "only NEW that day"
    med = lambda v: (v[(len(v) - 1) // 2] + v[len(v) // 2]) / 2
    s, c = _num(r.get("entry_swing_pct")), _num(r.get("confidence_pct"))
    if s is None or c is None:
        return "swing or confidence unavailable"
    return "%s swing + %s conf" % ("low" if s <= med(sw) else "high",
                                   "high" if c >= med(cf) else "low")


# ENTRY GRADE (CEO 2026-12-04, chosen layout "Buy Now + Entry Grade").
# The four combinations tested in pick_selector_study, vs the day's NEW
# average over 20 trading days: A best (India +2.7 / USA +1.6pp), B only
# average (-0.5 / -0.1), C below average (-0.7 / +0.5), D worst (-2.3 /
# -2.5). Same meaning on every row and every day; fixed on the NEW day.
GRADES = {"low swing + high conf": "A", "low swing + low conf": "B",
          "high swing + high conf": "C", "high swing + low conf": "D"}


def grade_of(decision_text) -> str:
    t = str(decision_text or "")
    return next((g for k, g in GRADES.items() if k in t), "—")


def _decision(i, n, top, over, cap, group) -> str:
    if over:
        return "SKIP · #%d of %d · swing above %.1f%% · %s" % (i, n, cap, group)
    return "%s · #%d of %d · %s" % ("BUY" if top else "SKIP", i, n, group)


def _ledger(root: Path, market: str) -> Path:
    return Path(root) / "reports" / "context" / ("pick_decisions_%s.jsonl" % market)


def _remember(root: Path, market: str, order: list) -> None:
    """Append today's NEW decisions once per position id (frozen)."""
    try:
        seen = set(load_decisions(root, market))
        p = _ledger(root, market)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            for r in order:
                pid = r.get("position_id")
                if pid and pid not in seen and r.get("pick_decision"):
                    fh.write(json.dumps({"position_id": pid, "ticker": r.get("ticker"),
                                         "entry_date": str(r.get("entry_date") or "")[:10],
                                         "pick_decision": r["pick_decision"],
                                         "entry_grade": r.get("entry_grade"),
                                         "entry_swing_pct": r.get("entry_swing_pct"),
                                         "confidence_pct": r.get("confidence_pct")}) + "\n")
                    seen.add(pid)
    except Exception:
        pass


def load_decisions(root: Path, market: str) -> dict:
    out = {}
    try:
        for line in _ledger(root, market).read_text(encoding="utf-8").splitlines():
            if line.strip():
                d = json.loads(line)
                out.setdefault(d["position_id"], d)       # first write wins
    except Exception:
        pass
    return out


def carry_forward(root: Path, market: str, rows: list) -> int:
    """Give every non-NEW row the decision frozen on its NEW day.

    Rows that pre-date the ledger are rebuilt ONCE from their admission
    day's registry cohort (same scoring, no AI/class detail) and stored,
    marked "rebuilt", so they never change again. Returns rows filled.
    """
    m = market.lower()
    known = load_decisions(root, m)
    todo = [r for r in rows if isinstance(r, dict)
            and str(r.get("action") or "").upper() != "NEW" and r.get("position_id")]
    filled, rebuilt = 0, []
    cohorts = None
    for r in todo:
        d = known.get(r["position_id"])
        if d is None:
            if cohorts is None:
                cohorts = _registry_cohorts(root, m)
            day = str(r.get("entry_date") or "")[:10]
            members = cohorts.get(day) or []
            if not members:
                continue
            ranked = [dict(x) for x in members]
            rank(root, m, ranked, remember=False)
            me = next((x for x in ranked if x["position_id"] == r["position_id"]), None)
            if not me or not me.get("pick_decision"):
                continue
            d = {"position_id": r["position_id"], "ticker": r.get("ticker"), "entry_date": day,
                 "pick_decision": me["pick_decision"] + " · rebuilt",
                 "entry_swing_pct": me.get("entry_swing_pct"),
                 "confidence_pct": me.get("confidence_pct"), "rebuilt": True}
            known[r["position_id"]] = d
            rebuilt.append(d)
        r["pick_decision"] = d["pick_decision"]
        r["entry_grade"] = grade_of(d["pick_decision"])
        r["buy_now"] = ""                       # only NEW rows are buyable today
        filled += 1
    if rebuilt:
        try:
            p = _ledger(root, m)
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as fh:
                for d in rebuilt:
                    fh.write(json.dumps(d) + "\n")
        except Exception:
            pass
    return filled


def _registry_cohorts(root: Path, market: str) -> dict:
    """{admission date: [row-like dicts of that day's R2 BUY admissions]}."""
    out = {}
    try:
        from backend.research import opportunity_registry as oreg
        from backend.delivery.lifecycle.canonical_daily_lifecycle import _daily_swing_pct
        from backend.shared.official_sectors import display_sector
        cache = {}
        buy = {"BUY", "STRONG BUY", "STRONG_BUY", "ACCUMULATE", "ADD"}
        for (mk, runner, tk), opps in oreg.load_all(root).items():
            if mk != market or runner != "R2":
                continue
            for o in opps:
                if str(o.initial_signal or "").upper().strip() not in buy:
                    continue
                c = o.initial_score
                c = (round(float(c) * 100, 1) if isinstance(c, (int, float)) and 0 <= c <= 1
                     else _num(c))
                day = str(o.created_date or "")[:10]
                out.setdefault(day, []).append({
                    "ticker": tk, "action": "NEW", "position_id": o.opportunity_id,
                    "entry_date": day, "confidence_pct": c,
                    "entry_swing_pct": _daily_swing_pct(root, market, tk, day),
                    "sector": display_sector(root, market, tk, cache), "reason": ""})
    except Exception:
        pass
    return out


def rank(root: Path, market: str, rows: list, remember: bool = True) -> dict:
    """Annotate NEW rows in place. Returns a summary. Never raises."""
    m = market.lower()
    cfg = load_config(root)
    if not (cfg.get("enabled") or {}).get(m, False):
        return {"market": m, "enabled": False}
    try:
        new = [r for r in rows if isinstance(r, dict)
               and str(r.get("action") or "").upper() == "NEW"]
        if not new:
            return {"market": m, "n_new": 0}
        ids = [id(r) for r in new]
        conf = _pct_rank({id(r): _num(r.get("confidence_pct")) for r in new})
        # smaller swing is better -> rank the NEGATED swing
        swing = _pct_rank({id(r): (-r["entry_swing_pct"] if _num(r.get("entry_swing_pct")) is not None
                                   else None) for r in new})
        ev = cohort_evidence(root, m, int(cfg["min_dates"]))
        pooled = None
        if ev:
            tot = sum(v[2] or 0 for v in ev.values())
            pooled = sum((v[0] or 0) * (v[2] or 0) for v in ev.values()) / max(tot, 1)
        score = {}
        for r in new:
            k = id(r)
            s = (float(cfg["w_confidence"]) * conf.get(k, 0.5)
                 + float(cfg.get("w_swing", 0.5)) * swing.get(k, 0.5))
            cls = "RE-ENTRY" if str(r.get("entry_class") or "").upper() == "RE-ENTRY" else "NEW"
            adj = 0.0
            if ev and cls in ev and cfg.get("use_class_adjustment"):
                adj = (ev[cls][0] - pooled) / float(cfg["class_scale_pp"])
                adj = max(-float(cfg["class_cap"]), min(float(cfg["class_cap"]), adj))
            score[k] = s + adj
            r["_cls"], r["_adj"] = cls, adj
        # tie -> the smaller swing first (matches the note's rule)
        order = sorted(new, key=lambda r: (-score[id(r)],
                                           _num(r.get("entry_swing_pct")) or 99.0))
        cap = (cfg.get("swing_cap") or {}).get(m)
        over = {id(r) for r in new if cap is not None
                and _num(r.get("entry_swing_pct")) is not None and r["entry_swing_pct"] > cap}
        top, seen = set(), set()
        for r in order:
            sec = str(r.get("sector") or "?")
            if id(r) in over:
                continue
            if len(top) < int(cfg["top_n"]) and (
                    not cfg.get("spread_sectors") or sec not in seen):
                top.add(id(r))
                seen.add(sec)
        ai_pct, ai_label = ai_view(root, m)
        n = len(order)
        for i, r in enumerate(order, 1):
            k = id(r)
            bits = ["conf %s" % r.get("confidence_pct")]
            if _num(r.get("entry_swing_pct")) is not None:
                bits.append("swing %.2f%%" % r["entry_swing_pct"])
            pct = ai_pct.get(str(r.get("ticker") or "").upper())
            if pct is not None:
                # A score out of 100 (100 = the AI's single best-ranked stock).
                # "top 96%" read as praise for a name near the bottom.
                bits.append("AI %d/100 (%s)" % (round(pct * 100), ai_label))
            if ev and r["_cls"] in ev:
                a, w = ev[r["_cls"]][0], ev[r["_cls"]][1]
                bits.append("%s names win %s%% (avg %+.2f%%, 20d)"
                            % ("re-entry" if r["_cls"] == "RE-ENTRY" else "first-time", w, a))
            r["pick_rank"], r["pick_of"], r["pick_top"] = i, n, k in top
            r["pick_detail"] = " · ".join(bits)
            r["pick_decision"] = _decision(i, n, k in top, k in over, cap,
                                           _group(r, new))
            # what the sheet shows (CEO 2026-12-04): Buy Now + Entry Grade.
            # Rank numbers and group text stay in the ledger.
            r["entry_grade"] = grade_of(r["pick_decision"])
            if k in top:
                r["buy_now"] = "1st choice" if not any(
                    x.get("buy_now") in ("1st choice",) for x in order[:i - 1]) else "2nd choice"
            elif k in over:
                r["buy_now"] = "Avoid · swing above %.1f%%" % cap
            else:
                r["buy_now"] = ""
            head = ("BUY NOW %s · grade %s" % (r["buy_now"], r["entry_grade"])
                    if k in top else "Grade %s" % r["entry_grade"])
            r["reason"] = "%s · %s | %s" % (head, r["pick_detail"], r.get("reason") or "")
            r.pop("_cls", None)
            r.pop("_adj", None)
        if remember:
            _remember(root, m, order)
        return {"market": m, "n_new": n,
                "top_picks": [r.get("ticker") for r in order if id(r) in top],
                "class_evidence": ev or "too thin - not applied"}
    except Exception as e:
        return {"market": m, "error": "%s: %s" % (type(e).__name__, e)}
