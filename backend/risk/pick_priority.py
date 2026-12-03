"""AEGIS · new-pick priority · which one or two NEW stocks to buy first.

CEO 2026-11-27: "I might not invest in all new stocks - how can you let me
pick one or two?"

R2 admits a handful of NEW names a day (15 in USA on 2026-11-26). This ranks
them and marks the top picks, without changing which names R2 admitted.

HOW A NEW NAME IS RANKED (all evidence read at run time, nothing fixed)
-----------------------------------------------------------------------
  confidence   R2's own score, as a percentile within today's NEW names
  momentum     6-month return percentile within today's NEW names; the
               5-year exit study found top-momentum entries beat the
               universe in both markets
  entry class  the market's OWN measured record for first-time names vs
               re-entries, from reports/research/new_opportunity_outcomes_
               <market>.json. Measured 2026-11-27 it points OPPOSITE ways:
                 USA   new 56.5% / +1.36%   re-entry 28.3% / -3.09% (20d)
                 India new 39.3% / +0.04%   re-entry 57.9% / +1.19%
               so a fixed "avoid re-entries" rule would be wrong for India.
               Applied only when both cohorts have >= min_dates entry dates.
  diversity    top picks are taken greedily from distinct sectors

The weights and thresholds live in configs/opportunity_registry.yaml under
risk_engine.pick_priority. The output is presentation: rank and reason text
on the row. It never admits, rejects or sizes anything.
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

DEFAULTS = {"enabled": {"india": True, "usa": True},
            "w_confidence": 0.5, "w_momentum": 0.5,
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
    return {k: (i / (n - 1) if n > 1 else 0.5) for i, k in enumerate(order)}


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


def rank(root: Path, market: str, rows: list) -> dict:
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
        moms = {id(r): _momentum_6m(root, m, r.get("ticker")) for r in new}
        mom = _pct_rank(moms)
        ev = cohort_evidence(root, m, int(cfg["min_dates"]))
        pooled = None
        if ev:
            tot = sum(v[2] or 0 for v in ev.values())
            pooled = sum((v[0] or 0) * (v[2] or 0) for v in ev.values()) / max(tot, 1)
        score = {}
        for r in new:
            k = id(r)
            s = (float(cfg["w_confidence"]) * conf.get(k, 0.5)
                 + float(cfg["w_momentum"]) * mom.get(k, 0.5))
            cls = "RE-ENTRY" if str(r.get("entry_class") or "").upper() == "RE-ENTRY" else "NEW"
            adj = 0.0
            if ev and cls in ev:
                adj = (ev[cls][0] - pooled) / float(cfg["class_scale_pp"])
                adj = max(-float(cfg["class_cap"]), min(float(cfg["class_cap"]), adj))
            score[k] = s + adj
            r["_cls"], r["_adj"] = cls, adj
        order = sorted(new, key=lambda r: -score[id(r)])
        top, seen = set(), set()
        for r in order:
            sec = str(r.get("sector") or "?")
            if len(top) < int(cfg["top_n"]) and sec not in seen:
                top.add(id(r))
                seen.add(sec)
        ai_pct, ai_label = ai_view(root, m)
        n = len(order)
        for i, r in enumerate(order, 1):
            k = id(r)
            bits = ["conf %s" % r.get("confidence_pct")]
            if moms.get(k) is not None:
                bits.append("6m %+.0f%%" % moms[k])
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
            head = "PICK #%d of %d%s" % (i, n, " · TOP PICK" if k in top else "")
            r["reason"] = "%s · %s | %s" % (head, r["pick_detail"], r.get("reason") or "")
            r.pop("_cls", None)
            r.pop("_adj", None)
        return {"market": m, "n_new": n,
                "top_picks": [r.get("ticker") for r in order if id(r) in top],
                "class_evidence": ev or "too thin - not applied"}
    except Exception as e:
        return {"market": m, "error": "%s: %s" % (type(e).__name__, e)}
