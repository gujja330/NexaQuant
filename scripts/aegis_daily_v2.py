"""AEGIS Daily · Phase 2 v2 engines orchestrator.

Runs every Phase 2 v2 module in the correct dependency order, once
per day. The old daily pipeline (india/recommendation_generator.py +
DEV017-DEV031) is unchanged — this script runs AFTER it to produce
the new v2 artifacts on top of the fresh base recommendations.

Dependency order:
  1. adaptive_rec_v2/run.py           (needs learning.parquet)
  2. validation_v2/run.py             (needs recommendations.json + raw prices)
  3. risk_capital_v2/run.py           (needs recommendations.json + global_context.json)
  4. recommendation_dna/run_feedback.py  (needs DNA + learning + recommendations)
  5. knowledge_graph/run.py           (needs recommendations + portfolio + backtest)
  6. adaptive_rec_v2/run_fusion.py    (needs ALL of the above)

Usage:
  python scripts/aegis_daily_v2.py                # run all, fail-fast
  python scripts/aegis_daily_v2.py --continue     # keep going on failure
  python scripts/aegis_daily_v2.py --only fusion  # run only fusion
  python scripts/aegis_daily_v2.py --list         # print the plan and exit
  python scripts/aegis_daily_v2.py --dry-run      # print each command without running

Every step prints a banner + captures stdout/stderr, and the final
summary reports per-step verdict + elapsed time + a full run ledger
appended to reports/aegis_daily_v2_history.jsonl for auditability.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")


_ROOT = Path(__file__).resolve().parents[1]
LEDGER = _ROOT / "reports" / "aegis_daily_v2_history.jsonl"


# ─── Pipeline definition ────────────────────────────────────────
# Ordered list of steps. Each step declares its script + a short name
# + the artifacts it produces (for post-run verification).
STEPS = [
    # ── Sprint 1B · Data Ingestion (runs BEFORE backend_validation) ─────
    {
        # ── GLOBAL CONTEXT · CEO 2026-09-09 ────────────────────────────
        #
        # india/global_risk.py fetches SPX / VIX / DXY / OIL / GOLD /
        # US10Y / USDINR and was never a pipeline step. The series froze
        # on 2026-06-19 and India scored for three months without current
        # knowledge of the world its stocks trade inside, while every
        # downstream artifact reported itself fresh.
        #
        # Collected here ONLY · none of it is fed to R2. Cross-market
        # transmission stays D17 evidence-BLOCKED until it earns OOS and
        # incremental value.
        "name": "global_context_bars",
        "desc": ("Global context series for India · S&P / VIX / DXY / oil / "
                  "gold / US10Y / USDINR (collection + freshness only)"),
        "script": "india/global_risk.py",
        # --fetch is REQUIRED. Without it the script short-circuits when
        # SPX.parquet already exists and only PRINTS the exposure, so the
        # step would run green every day and refresh nothing - recreating
        # the exact three-month staleness it was added to end.
        "script_args": ["--fetch"],
        "produces": ["data/raw/india/global/SPX.parquet",
                      "data/raw/india/global/USVIX.parquet",
                      "data/raw/india/global/DXY.parquet",
                      "data/raw/india/global/USDINR.parquet",
                      "data/raw/india/global/US10Y.parquet",
                      "data/raw/india/global/OIL.parquet",
                      "data/raw/india/global/GOLD.parquet"],
        "requires": [],
        "optional": False,
    },
    {
        "name": "ingest_fii_dii",
        "desc": "Sprint 1B · FII/DII cash flow ingest (NSE endpoint · appends latest)",
        "script": "india/fii_dii.py",
        "produces": ["data/raw/india/fii_dii.parquet"],
        "requires": [],
        "optional": True,   # network flake shouldn't halt the pipeline
    },
    {
        "name": "ingest_news_sentiment",
        "desc": "Sprint 1B · News sentiment ingest (Google News RSS + FinBERT · EW-30 basket)",
        "script": "india/news_sentiment.py",
        "produces": ["data/raw/india/news_sentiment.parquet"],
        "requires": [],
        "optional": True,   # FinBERT/RSS latency shouldn't halt the pipeline
        "staleness_skip_hours": 6,   # Part 29 Lever A · 6h intraday freshness
    },
    {
        "name": "ingest_fundamentals",
        "desc": "Sprint 1B · Fundamentals + earnings calendar ingest (yfinance snapshot)",
        "script": "india/fundamentals_nse.py",
        "produces": ["data/raw/india/fundamentals.parquet"],
        "requires": [],
        "optional": True,
        "staleness_skip_hours": 20,  # Part 29 Lever A · quarterly cadence
    },
    # Enterprise Finalization · Phase 1 · Macro substrate ingest.
    # Populates reports/macro_summary.json (+ data/raw/india/) which the
    # macro_intel engine reads. Without this the entire macro chain is empty.
    {
        "name": "ingest_macro_summary",
        "desc": "Macro summary ingest · yfinance-live with seed fallback (fixes Phase 9 substrate)",
        "script": "backend/ingest/macro_summary_ingest.py",
        "script_args": ["--market", "india"],
        "produces": ["reports/macro_summary.json", "data/raw/india/macro_summary.json"],
        "requires": [],
        "optional": True,
    },
    {
        "name": "ingest_corporate_actions",
        "desc": "Sprint 1B · Corporate actions ingest (dividends + splits, trailing 365d)",
        "script": "india/corporate_actions.py",
        "produces": ["data/raw/india/corporate_actions.parquet"],
        "requires": [],
        "optional": True,
        "staleness_skip_hours": 20,  # Part 29 Lever A · daily cadence enough
    },
    {
        "name": "global_context",
        "desc": "Refresh India global intelligence context",
        "script": "research/global_intelligence/run.py",
        "produces": ["reports/global_context.json"],
        "requires": [],
        "optional": False,
    },
    {
        "name": "sector_context",
        "desc": "Refresh India sector intelligence context",
        "script": "research/sector_intelligence/run.py",
        "produces": ["reports/sector_context.json"],
        "requires": ['reports/global_context.json'],
        "optional": False,
    },
    {
        "name": "industry_context",
        "desc": "Refresh India industry intelligence context",
        "script": "research/industry_intelligence/run.py",
        "produces": ["reports/industry_context.json"],
        "requires": ['reports/global_context.json', 'reports/sector_context.json'],
        "optional": False,
    },
    {
        "name": "company_context",
        "desc": "Refresh India company intelligence context",
        "script": "research/company_intelligence/run.py",
        "produces": ["reports/company_context.json"],
        "requires": ['reports/global_context.json', 'reports/sector_context.json', 'reports/industry_context.json'],
        "optional": False,
    },
    {
        "name": "learning_corpus",
        "desc": "Extend the simulated learning corpus through completed monthly windows",
        "script": "research/adaptive_learning/run.py",
        "script_args": ["--append-completed"],
        "produces": ["reports/learning.parquet", "reports/learning_summary.json"],
        "requires": ["data/raw/india/NSEI_D1.parquet", "reports/learning.parquet"],
        "optional": False,
    },
    {
        "name": "backend_validation",
        "desc": "Backend Data Foundation validator (Sprint 1 · freshness+schema+quality+lineage)",
        "script": "india/backend_validation/run.py",
        "produces": ["reports/backend_validation.json",
                       "reports/backend_validation_summary.json"],
        "requires": [],
        "optional": True,   # WARNING/FAIL doesn't halt the pipeline — it's reported to ops_check
    },
    {
        "name": "macro_intel",
        "desc": "Sprint 6.5 · Macro & Intermarket Intelligence (commodities + currencies + bonds + central bank + vol + sector rotation + regime + impact matrix + knowledge graph)",
        "script": "india/macro_intel/run.py",
        "produces": ["reports/macro_regime.json",
                       "reports/commodity_intelligence.json",
                       "reports/currency_intelligence.json",
                       "reports/bond_intelligence.json",
                       "reports/central_bank_state.json",
                       "reports/volatility_intelligence.json",
                       "reports/sector_rotation.json",
                       "reports/commodity_sector_matrix.json",
                       "reports/macro_knowledge_graph.json",
                       "reports/ai_macro_narrative.json",
                       "reports/macro_history.parquet"],
        "requires": [],
        "optional": True,
    },
    {
        "name": "factor_library",
        "desc": "Sprint 7.5 · Factor Library (per-factor per-day rows; substrate for AI pattern search + Research Factory)",
        "script": "india/factor_library/run.py",
        "produces": ["reports/factor_library.json",
                       "reports/factor_library.parquet",
                       "reports/factor_library_history.parquet"],
        "requires": ["reports/commodity_intelligence.json"],
        "optional": True,
    },
    {
        "name": "market_intelligence",
        "desc": "Sprint 2 · Market Intelligence engine + AI narratives (regime, breadth, macro, sector rotation, news/flow pulse)",
        "script": "india/market_intelligence/run.py",
        "produces": ["reports/market_intelligence.json",
                       "reports/market_intelligence_summary.json",
                       "reports/ai_market_narrative.json"],
        "requires": [],
        "optional": True,   # non-blocking for legacy engines
    },
    {
        "name": "feature_store",
        "desc": "Sprint 2.5 · Feature Store snapshot + AI (anomaly + quality + importance + conflict)",
        "script": "india/feature_store/run.py",
        # CEO 2026-09-09 · declare the artifact this step ACTUALLY writes.
        # It declared only the summary JSON, and data_freshness derives its
        # 95-artifact inventory from these declarations - so nothing ever
        # looked at the snapshot. The summary was written every day while
        # the substrate underneath went 50 days stale, and every downstream
        # guard truthfully reported its own artifact fresh.
        "produces": ["features/india/{asof}.parquet",
                       "reports/feature_store_summary.json",
                       "reports/ai_feature_narrative.json"],
        "requires": ["reports/market_intelligence.json"],   # market_intel joined into features
        # CRITICAL SUBSTRATE · not optional. A silent failure here makes the
        # next stage score yesterday's data and look healthy doing it.
        "optional": False,
    },
    {
        "name": "feature_intelligence",
        "desc": "Sprint 2.6 · Feature Intelligence (governance + quality + drift + importance + selection + research)",
        "script": "india/feature_intelligence/run.py",
        "produces": ["reports/feature_intelligence.json",
                       "reports/feature_intelligence_summary.json",
                       "reports/selected_features.json",
                       "reports/ai_feature_research.json"],
        "requires": ["reports/feature_store_summary.json"],
        "optional": True,
    },
    {
        "name": "model_factory",
        "desc": "Sprint 2.7 · Model Factory (11 models + intelligence + ensemble + AI analyst)",
        "script": "india/model_factory/run.py",
        "produces": ["reports/model_factory.json",
                       "reports/model_metrics.json",
                       "reports/ensemble.json",
                       "reports/ai_model_narrative.json"],
        "requires": ["reports/selected_features.json"],
        # CRITICAL SUBSTRATE · ensemble.json is what eligibility consumes.
        # If this step fails quietly the next stage reads yesterday's
        # scores and produces a workbook that looks entirely correct.
        "optional": False,
    },
    {
        # CEO 2026-12-03 · Nifty 500 shadow, phase 2. Runs straight after the
        # model factory so it scores from the very inputs production just
        # used: the current universe is re-scored first and must reproduce
        # reports/ensemble.json's top 10 exactly, then the gated extra names
        # are ranked with the same 11 models. Shadow only; writes one report.
        "name": "wide_universe_score",
        "desc": "SHADOW · Nifty 500 extra names scored by the unchanged R2 models",
        "module": "backend.research.wide_universe_score",
        "produces": ["reports/research/wide_universe_score_india.json"],
        "requires": ["reports/ensemble.json"],
        "optional": True,
    },
    {
        "name": "recommendation_intelligence",
        "desc": "Sprint 3 · Recommendation Intelligence v3 (conflict + calibration + regime + explainer + AI analyst)",
        "script": "india/recommendation_intelligence/run.py",
        "produces": ["reports/recommendations_v3.json",
                       "reports/recommendations_v3_summary.json",
                       "reports/recommendations_v3_conflicts.json",
                       "reports/ai_recommendation_narrative.json"],
        "requires": ["reports/ensemble.json"],
        "optional": True,
    },
    # ── FINAL PLATFORM COMPLETION · Phase 1 · SSoT Bridge (GUARDED) ──
    # 2026-08-14 · wrapped in SSoTGuard (backend.recommendation.ssot.guard)
    # after operator directive "build a strong guard for recommendation_ssot
    # · this is happening frequently". Guard adds:
    #   · 3 attempts + exponential backoff
    #   · pre-flight: verify inputs exist + are fresh
    #   · post-flight: verify recommendations.json coherent
    #   · defensive-post-flight-before-fallback: never overwrite fresh data
    #   · fallback: reuse previous-day snapshot with STALE marker
    #   · health emission: reports/context/ssot_health.json (GREEN/YELLOW/RED)
    # Publishes fresh recommendations.json (legacy schema) from Runner 2 v3.
    # Closes the v2.2-audit keystone gap · unblocks 8+ downstream steps.
    {
        "name": "recommendation_ssot",
        "desc": "SSoT bridge · GUARDED (3 attempts + fallback + health) · publishes recommendations.json",
        "script": "backend/recommendation/ssot/guard.py",
        "script_args": ["--market", "india"],
        "produces": ["reports/recommendations.json",
                        "reports/context/ssot_health.json"],
        "requires": ["reports/recommendations_v3.json"],
        "optional": False,   # keystone · MUST succeed (guard now handles transient failure)
    },
    # ── Institutional Completion Program · L1→L2 wire-in for Phase 2/3/4 engines ──
    {
        "name": "recommendation_lifecycle",
        "desc": "Recommendation Lifecycle state machine (Phase 2 · L2 WIRED)",
        "script": "backend/recommendation/lifecycle/run.py",
        "script_args": ["--market", "india"],
        "produces": ["reports/recommendation_lifecycle.json",
                       "reports/recommendation_lifecycle_ledger.jsonl"],
        "requires": ["reports/recommendations.json"],
        "optional": True,
    },
    # ── v3.0 lock · v2.4 trust-surface layer ──
    # Runs percentile_classifier + adaptive_weights + permutation importance,
    # THEN re-enriches recommendations.json with post-percentile action +
    # rebuilds CEO summary + refreshes AI scorecard + attribution + backtrack.
    # Without this step, recommendations.json ships with pre-percentile
    # HOLD-only distribution — Command Center would render nothing actionable.
    {
        "name": "institutional_optimization",
        "desc": "v2.4 trust surfaces · percentile classifier + adaptive weights + scorecard + attribution",
        "script": "backend/certification/institutional_optimization_run.py",
        "script_args": ["--market", "india"],
        "produces": ["reports/percentile_classification.json",
                       "reports/adaptive_ensemble_weights.json",
                       "reports/permutation_importance.json"],
        "requires": ["reports/recommendations.json",
                       "reports/learning.parquet"],
        "optional": False,   # v3.0 lock · MUST succeed
    },
    {
        "name": "recommendation_deltas",
        "desc": "Recommendation Delta engine · 11 delta fields per rec (Phase 3 · L2 WIRED)",
        "script": "backend/recommendation/delta/run.py",
        "script_args": ["--market", "india"],
        "produces": ["reports/recommendation_deltas.json"],
        "requires": ["reports/recommendations.json"],
        "optional": True,
    },
    {
        "name": "dynamic_holding",
        "desc": "Dynamic Holding Engine · adaptive holding periods (Phase 4 · L2 WIRED · replaces static 60d)",
        "script": "backend/recommendation/dynamic_holding/run.py",
        "script_args": ["--market", "india"],
        "produces": ["reports/dynamic_holding.json"],
        "requires": ["reports/recommendations.json"],
        "optional": True,
    },
    # ── Enterprise Completion Program · Phase D/L/B integration ──
    {
        "name": "macro_decision_impact",
        "desc": "Macro → Decision Impact (Phase 4 · commodity/currency/bond → sector impact chains)",
        "script": "backend/decision_intelligence/run.py",
        "script_args": ["--market", "india", "--only", "macro"],
        "produces": ["reports/macro_decision_impact.json"],
        "requires": ["reports/commodity_intelligence.json"],
        "optional": True,
    },
    {
        "name": "portfolio_decision_impact",
        "desc": "Portfolio Decision Impact (Phase 7 · per-rec allocation + sector-exposure + HHI delta)",
        "script": "backend/decision_intelligence/run.py",
        "script_args": ["--market", "india", "--only", "portfolio"],
        "produces": ["reports/portfolio_decision_impact.json"],
        "requires": ["reports/recommendations.json", "reports/portfolio_v3.json"],
        "optional": True,
    },
    {
        "name": "consumer_audit",
        "desc": "End-to-End Consumer Audit (Phase 1 · producer→consumer graph · orphan/broken detection)",
        "script": "backend/decision_intelligence/run.py",
        "script_args": ["--market", "india", "--only", "audit"],
        "produces": ["reports/consumer_audit.json"],
        "requires": [],
        "optional": True,
    },
    {
        "name": "recommendation_quality",
        "desc": "Recommendation Quality Engine · expected alpha + downside + win prob + CI (Phase D · L2 WIRED)",
        "script": "backend/recommendation/quality/run.py",
        "script_args": ["--market", "india"],
        "produces": ["reports/recommendation_quality.json"],
        "requires": ["reports/recommendations.json"],
        "optional": True,
    },
    {
        "name": "repository_intelligence",
        "desc": "Repository Intelligence · dead code + orphan reports + stale artifacts (Phase L · L2 WIRED)",
        "script": "backend/repository_intelligence/run.py",
        "produces": ["reports/repository_intelligence.json"],
        "requires": [],
        "optional": True,
    },
    {
        "name": "risk_engine",
        "desc": "Sprint 4 · Risk Engine (Kelly sizing + caps + vol adj + VaR/CVaR + AI risk analyst)",
        "script": "india/risk_engine/run.py",
        "produces": ["reports/sized_positions.json",
                       "reports/risk_report.json",
                       "reports/ai_risk_narrative.json"],
        "requires": ["reports/recommendations_v3.json", "configs/risk_budget.yaml"],
        "optional": True,
    },
    {
        "name": "portfolio_engine",
        "desc": "Sprint 5 · Portfolio Engine (N-name construction + cash policy + rebalance diff + AI analyst)",
        "script": "india/portfolio_engine/run.py",
        # CEO 2026-10-27 · R1 · DECLARE THE HISTORY FILE.
        # portfolio_history.parquet is written by this step
        # (india/portfolio_engine/run.py:166 -> append_snapshot_row) but was
        # never declared, so _check_produced could not see it. It is the ONLY
        # source of dated portfolio weights in the system - the thing
        # capital-weighted return, drawdown and exposure all depend on - and
        # it silently stopped accumulating on 2026-09-03 while this step kept
        # reporting SUCCESS.
        #
        # Declaring it means a non-write now surfaces as SUCCESS_NO_REFRESH,
        # which the 2026-10-26 gate treats as critical for a non-optional
        # step. This step is optional=True, so it is reported, not fatal.
        "produces": ["reports/portfolio_v3.json",
                       "reports/portfolio_diff.json",
                       "reports/portfolio_state.json",
                       "reports/portfolio_history.parquet",
                       "reports/ai_portfolio_narrative.json"],
        "requires": ["reports/sized_positions.json", "configs/portfolio_config.yaml"],
        "optional": True,
    },
    {
        "name": "learning_engine",
        "desc": "Sprint 6 · Learning Engine (outcome ledger + feature/model attribution + failure clusters + calibration)",
        "script": "india/learning_engine/run.py",
        "produces": ["reports/feature_attribution.json",
                       "reports/model_attribution.json",
                       "reports/failure_clusters.json",
                       "reports/confidence_calibration.json",
                       "reports/ai_learning_narrative.json"],
        "requires": ["configs/learning_config.yaml"],
        "optional": True,
    },
    {
        "name": "execution_simulator",
        "desc": "Sprint 7 · Execution Simulator (fills + slippage + commissions + equity curve + AI analyst)",
        "script": "india/execution_simulator/run.py",
        "produces": ["reports/execution_ledger.parquet",
                       "reports/execution_summary.json",
                       "reports/equity_curve.parquet",
                       "reports/ai_execution_narrative.json"],
        "requires": ["reports/portfolio_diff.json", "configs/execution_config.yaml"],
        "optional": True,
    },
    {
        "name": "adaptive_rec_v2",
        "desc": "Adaptive Rec Engine v2.0 (confidence rebuild + Precision@K)",
        "script": "research/adaptive_rec_v2/run.py",
        "produces": ["reports/adaptive_rec_v2_signal.json"],
        "requires": ["reports/learning.parquet"],
    },
    {
        "name": "validation_v2",
        "desc": "Validation Engine v2.0 (paper harness + drift + opportunity cost)",
        "script": "research/validation_v2/run.py",
        "produces": ["reports/validation_v2_latest.json"],
        "requires": ["reports/recommendations.json"],
    },
    {
        "name": "risk_capital_v2",
        "desc": "Risk & Capital Engine v2.0 (position sizing + budget)",
        "script": "research/risk_capital_v2/run.py",
        "produces": ["reports/risk_capital_v2_latest.json"],
        "requires": ["reports/recommendations.json", "reports/global_context.json"],
    },
    {
        "name": "dna_feedback",
        "desc": "DNA feedback loop v1.5 (pattern priors from DEV028)",
        "script": "research/recommendation_dna/run_feedback.py",
        "produces": ["reports/recommendation_dna_feedback.json"],
        "requires": ["reports/recommendation_dna.parquet"],
    },
    {
        "name": "knowledge_graph",
        "desc": "Knowledge Graph v1.6 (communities + propagation + stress)",
        "script": "research/knowledge_graph/run.py",
        "produces": ["reports/knowledge_graph.json",
                       "reports/stress_scenarios.json",
                       "reports/community_clusters.json"],
        "requires": ["reports/recommendations.json"],
    },
    {
        "name": "fusion",
        "desc": "Adaptive Rec Engine v2.1 (Intelligence Fusion — final decision)",
        "script": "research/adaptive_rec_v2/run_fusion.py",
        "produces": ["reports/investment_intelligence.json",
                       "reports/intelligence_summary.json",
                       "reports/intelligence_conflicts.json"],
        "requires": [],   # will use whatever is available
    },
    {
        "name": "stock_validation",
        "desc": "Per-ticker historical validation rollup",
        "script": "research/validation_v2/run_stock_history.py",
        "produces": ["reports/stock_validation.json"],
        "requires": ["reports/learning.parquet"],
    },
    {
        "name": "price_context",
        "desc": "Per-ticker CMP + 52W high/low from raw data",
        "script": "research/validation_v2/run_price_context.py",
        "produces": ["reports/price_context.json"],
        "requires": ["reports/recommendations.json"],
    },
    {
        "name": "decision_center",
        "desc": "Decision Center v1.0 (overnight diff + exit center + watchlist)",
        "script": "research/decision_center/run.py",
        "produces": ["reports/decision_center_today.json",
                       "reports/decision_center_notifications.json"],
        "requires": [],   # runs even without prior snapshot (baseline mode)
    },
    # ── Wave 5 Phase 9/10 · Capital Intelligence + Portfolio Attribution ──
    # Wave Y wire-in: elevate L1 BUILT → L2 WIRED. Producers only run when
    # upstream artifacts exist (recommendations_v3.json · portfolio_v3.json).
    {
        "name": "capital_rotation",
        "desc": "Capital Rotation Engine v1.0 (Wave 5 P9 · rotation_plan.json)",
        "script": "backend/recommendation/capital_rotation/run.py",
        "script_args": ["--market", "india"],
        "produces": ["reports/rotation_plan.json"],
        "requires": ["reports/recommendations_v3.json", "reports/portfolio_v3.json"],
        "optional": True,
    },
    {
        "name": "opportunity_cost",
        "desc": "Opportunity Cost Engine v1.0 (Wave 5 P9 · every HOLD justifies)",
        "script": "backend/recommendation/opportunity_cost/run.py",
        "script_args": ["--market", "india"],
        "produces": ["reports/opportunity_cost.json"],
        "requires": ["reports/recommendations_v3.json"],
        "optional": True,
    },
    {
        "name": "portfolio_attribution",
        "desc": "Portfolio Attribution Engine v1.0 (Wave 5 P10 · 13-factor)",
        "script": "backend/portfolio/monitoring/run_attribution.py",
        "script_args": ["--market", "india"],
        "produces": ["reports/portfolio_attribution.json"],
        "requires": ["reports/portfolio_v3.json"],
        "optional": True,
    },
    {
        "name": "institutional_memory",
        "desc": "Institutional Memory v1.0 (archive + lifecycle + missed-opps + per-ticker history)",
        "script": "research/institutional_memory/run.py",
        "produces": ["reports/recommendation_lifecycle.json",
                       "reports/missed_opportunities.json",
                       "reports/recommendation_history.json"],
        "requires": ["reports/recommendations.json"],
    },
    {
        "name": "winner_genome",
        "desc": "Recommendation DNA v2.0 · Winner Genome (Alpha Signatures + per-rec match)",
        "script": "research/recommendation_dna/run_winner_genome.py",
        "produces": ["reports/winner_genome.json"],
        "requires": ["reports/learning.parquet", "reports/recommendations.json"],
    },
    {
        "name": "decision_attribution",
        "desc": "Decision Attribution v1.0 (per-rec contributions + subsystem alpha creators/destroyers)",
        "script": "research/decision_attribution/run.py",
        "produces": ["reports/decision_attribution.json"],
        "requires": ["reports/recommendations.json"],
    },
    {
        "name": "benchmark",
        "desc": "Continuous Benchmark v1.0 (AEGIS vs NIFTY + synthetic sector per-trade alpha)",
        "script": "research/benchmark/run.py",
        "produces": ["reports/benchmark.json"],
        "requires": ["reports/learning.parquet", "data/raw/india/NSEI_D1.parquet"],
    },
    {
        "name": "morning_report",
        "desc": "Morning Research Report v1.0 (daily HTML + Markdown digest)",
        "script": "research/morning_report/run.py",
        "produces": ["reports/morning_latest.md", "reports/morning_latest.html"],
        "requires": ["reports/recommendations.json", "reports/benchmark.json"],
    },
    {
        # CEO 2026-10-26 · REPORTER, not a producer.
        #
        # ops_check exits non-zero when it FINDS problems, not when it
        # fails. On 2026-10-26 it ran perfectly - 23/23 artifacts present,
        # 14/14 schemas pass - and still exited 1, because backend health
        # rolled up CRITICAL. Treating that as a step failure conflates
        # "the reporter found something" with "the reporter broke".
        #
        # It has carried optional=False for months while the workflow
        # masked its exit code with `|| echo`, so it has NEVER actually
        # blocked a delivery. The orchestrator gate added on 2026-10-24
        # made it block for the first time, which is how India lost its
        # XLSX on 2026-10-26.
        #
        # `reporter: True` keeps that prior behaviour while removing the
        # silence: the gate surfaces the finding loudly and does not block
        # on it. Delivery authority belongs to the run contract's eight
        # gates, which is the one place designed to hold it - a second,
        # broader, research-inclusive health signal must not quietly
        # outrank it.
        #
        # The 44 failing datasets behind that CRITICAL are real debt and
        # are reported, not dismissed.
        "name": "ops_check",
        "desc": "Operational Hardening (artifact + schema + fingerprint + health rollup)",
        "script": "scripts/aegis_ops_check.py",
        "produces": ["reports/ops_check.json"],
        "requires": [],
        "reporter": True,
    },
    # ── CEO 2026-09-01 · WIRE-IN of previously-manual research + certification
    # ── all optional=True · failure does not halt telegram delivery
    # ── audit-only default for the dynamic-exit bridge (no forced closes)
    # ── produces the five-sheet workbook alongside the legacy XLSX
    {
        # ── CEO 2026-09-08 · THE MOMENTUM QUALITY GATE WAS STARVED ──────
        #
        # backend/investability/shadow_runner.py had run() but NO __main__,
        # so nothing could invoke it and
        # reports/investability_shadow_{market}.json was never produced -
        # not stale, never created.
        #
        # short_term_momentum._quality_band reads that file first, falling
        # back to investability_{market}.json, which covers 42 India / 30
        # USA names and was last written 2026-08-08. Every momentum
        # candidate outside those names resolved to quality_band=UNKNOWN,
        # and the ledger correctly recorded NO_EVIDENCE /
        # R_QUALITY_UNAVAILABLE - 17 of USA's 18 in-universe candidates
        # discarded as unknowable because the evidence was never generated.
        #
        # With the file present the SAME unchanged rules return
        # 5 WATCH / 4 pump-risk / 9 low-quality. No threshold moved.
        # MUST precede short_term_momentum_producer.
        "name": "investability_shadow",
        "desc": ("Full-universe investability scoring · feeds the momentum "
                  "quality band (must precede short_term_momentum)"),
        "module": "backend.investability.shadow_runner",
        "script_args": ["--market", "both"],
        "produces": ["reports/investability_shadow_india.json",
                       "reports/investability_shadow_usa.json"],
        "requires": [],
        "optional": True,
    },
    # CEO 2026-09-07 · P0 FIX · short_term_momentum was an ORPHANED PRODUCER.
    # momentum_ledger.py CONSUMES short_term_momentum_{market}.json daily but
    # nothing PRODUCED it · the file sat frozen at asof=2026-08-27 (India) /
    # 2026-08-26 (USA) for 11 days while the ledger faithfully re-derived the
    # same stale answer every run and 02_Today_Momentum rendered it as "today".
    # MUST run in module mode · see _run_step() docstring.
    {
        "name": "short_term_momentum_producer",
        "desc": "Short-term momentum scan · PRODUCES short_term_momentum_{market}.json (must precede momentum ledger)",
        "module": "backend.research.short_term_momentum",
        "script_args": ["--market", "both"],
        "produces": [
            "reports/research/short_term_momentum_india.json",
            "reports/research/short_term_momentum_usa.json",
        ],
        "requires": [],
        "optional": True,
    },
    {
        "name": "multi_layer_momentum_ledger",
        "desc": "Multi-layer research · momentum ledger (4 terminal states · production-universe filter · both markets)",
        "script": "backend/research/multi_layer/momentum_ledger.py",
        "script_args": ["--market", "both"],
        "produces": [],
        "requires": [
            "reports/research/short_term_momentum_india.json",
            "reports/research/short_term_momentum_usa.json",
        ],
        "optional": True,
    },
    {
        "name": "multi_layer_stress_regime",
        "desc": "Multi-layer research · stress-regime (reuses mr_market_regime · per-regime R2 P&L)",
        "script": "backend/research/multi_layer/stress_regime.py",
        "script_args": ["--market", "both"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        "name": "multi_layer_crash_resilience",
        "desc": "Multi-layer research · 5-state crash-resilience classifier",
        "script": "backend/research/multi_layer/crash_resilience.py",
        "script_args": ["--market", "both"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        "name": "multi_layer_runner_india",
        "desc": "Multi-layer research · India evidence (8 candidate layers · UNAVAILABLE contract)",
        "script": "backend/research/multi_layer/runner.py",
        "script_args": ["--market", "india"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        "name": "multi_layer_runner_usa",
        "desc": "Multi-layer research · USA evidence",
        "script": "backend/research/multi_layer/runner.py",
        "script_args": ["--market", "usa"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        "name": "multi_layer_forward_outcomes",
        "desc": "Update momentum snapshots at t+1/3/5/10/20d forward outcomes",
        "script": "backend/research/multi_layer/momentum_forward_outcomes.py",
        "script_args": ["--market", "both"],
        "produces": ["reports/research/momentum_snapshots/receipt_india_{asof}.json",
                     "reports/research/momentum_snapshots/receipt_usa_{asof}.json"],
        "requires": [],
        "optional": True,
    },
    {
        # ── CEO 2026-09-08 · CANDIDATE -> REGISTRY, PROMOTED UPSTREAM ───
        #
        # > "registry write -> step 74 · dynamic risk -> step 53 ·
        # >  lifecycle/CURRENT -> step 58. So a genuinely new candidate can
        # >  be created AFTER the system has already calculated risk and
        # >  CURRENT."
        #
        # The admission transition lived inside detail_xlsx, which runs in
        # the telegram step. A position admitted today therefore did not
        # exist when dynamic_risk computed stops and did not exist when
        # CURRENT was rendered - so it could never appear on its own day,
        # and when forced through by hand it arrived with `stop none`
        # (JIOFIN, 2026-09-08).
        #
        # This runs the SAME transition via the SAME code path before both.
        # get_or_create returns an existing ACTIVE opportunity unchanged,
        # so the telegram step later finds them already admitted and
        # changes nothing. No decision logic moves with it: no threshold,
        # no gate, no ranking, no exit rule - only the MOMENT at which an
        # already-decided admission is recorded.
        #
        # MUST precede dynamic_risk_v2_both_markets.
        "name": "registry_materializer",
        "desc": ("Materialize candidate -> registry BEFORE risk and "
                  "lifecycle (idempotent · no decision logic)"),
        "module": "backend.delivery.lifecycle.registry_materializer",
        "script_args": ["--market", "both"],
        "produces": ["reports/context/registry_materialization_india.json",
                       "reports/context/registry_materialization_usa.json"],
        "requires": [],
        "optional": True,
    },
    {
        # CEO 2026-09-01 final closure · wrap dynamic_risk_v2.compute for BOTH
        # markets so USA has authoritative per-position stops (without which
        # the bridge below falls to non-authoritative fallback and can't
        # enforce). Does NOT modify the engine · just invokes existing
        # compute+emit for the market that was missing.
        "name": "dynamic_risk_v2_both_markets",
        "desc": "Invoke existing dynamic_risk_v2.compute for India + USA (produces per-position ATR/vol-scaled/trailing stops)",
        "script": "scripts/run_dynamic_risk_v2.py",
        "script_args": ["--market", "both"],
        "produces": ["reports/context/dynamic_risk_india.json",
                       "reports/context/dynamic_risk_usa.json"],
        "requires": [],
        "optional": True,
    },
    {
        "name": "dynamic_exit_bridge",
        "desc": ("Wires dynamic_risk_v2 + evaluate_position into Registry · "
                    "ENFORCE mode with authoritative-only rule (fires oreg.close ONLY "
                    "when stop_source is dynamic_risk_v2:*  ·  never enforces on static "
                    "or 6% fallback · preserves CEO 'no hardcoded stop' invariant)"),
        "script": "scripts/apply_dynamic_exits.py",
        "script_args": ["--market", "both", "--enforce"],
        "produces": [],
        "requires": ["reports/context/dynamic_risk_india.json"],
        "optional": True,
    },
    {
        "name": "aegis_r1_producer_audit",
        "desc": "R1 producer-wide retirement audit · 6 producers × 2 markets",
        "script": "scripts/r1_producer_audit.py",
        "script_args": ["--market", "both"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        # CEO 2026-09-08 · the forward-validation chain was ORPHANED - no
        # pipeline step ran it, so its outcomes froze on 2026-08-27. USA
        # fwd_5d sat at 192/1088 (18%) and fwd_10d at 8/1088 while the
        # outcomes had long since matured. Re-running it moved USA to
        # 1086/1156 (94%) and 1082/1156. This is the dataset the Entry
        # Quality work depends on, so it now refreshes daily.
        "name":       "mr_forward_outcomes_refresh",
        "desc":       ("MR forward-validation refresh · recompute matured "
                        "5/10/20d outcomes + re-enrich entry features "
                        "(research-only · no production write)"),
        "module":     "backend.research.mr_prediction_autopsy",
        "script_args": ["--market", "both"],
        "produces":   ["reports/research/mr_prediction_autopsy_india.jsonl",
                        "reports/research/mr_prediction_autopsy_usa.jsonl"],
        "requires":   [],
        "optional":   True,
    },
    {
        "name":       "mr_feature_enrich",
        "desc":       ("MR entry-feature enrichment · PIT features joined to "
                        "matured forward outcomes (research-only)"),
        "module":     "backend.research.mr_feature_enricher",
        "script_args": ["--market", "both"],
        "produces":   ["reports/research/mr_prediction_autopsy_india_enriched.jsonl",
                        "reports/research/mr_prediction_autopsy_usa_enriched.jsonl"],
        "requires":   ["reports/research/mr_prediction_autopsy_india.jsonl"],
        "optional":   True,
    },
    {
        # CEO 2026-09-08 · CANONICAL DAILY LIFECYCLE · first-class stage.
        # Runs AFTER dynamic_exit_bridge (which fires exits) and BEFORE the
        # workbook, so the XLSX renders a dataset the pipeline produced in
        # the same run rather than reconstructing state itself. Every
        # delivery defect this month came from a renderer recomputing what
        # an engine had already decided.
        # DOWNSTREAM-ONLY · reads R1/R2/Momentum/Registry, writes back to
        # none of them.
        "name":       "canonical_daily_lifecycle",
        "desc":       ("Canonical lifecycle aggregation · R1+R2+Momentum -> "
                        "CURRENT + EXIT events (downstream-only · no engine "
                        "writes)"),
        # CEO 2026-10-26 · MODULE MODE. This ran as a plain path, so
        # sys.path[0] was backend/delivery/lifecycle/ and the repo root was
        # absent - `from scripts.build_aegis_3sheet_workbook import ...` at
        # compute() line 370 raised ModuleNotFoundError on EVERY run. The
        # step has never once succeeded in CI; `|| echo` hid it until the
        # orchestrator gate landed on 2026-10-24.
        #
        # `module` is the existing fix for this (added 2026-09-07: "module
        # mode (-m) keeps repo root as the import anchor"). The script also
        # got its own sys.path bootstrap so a path invocation works too.
        "module":     "backend.delivery.lifecycle.canonical_daily_lifecycle",
        "script":     "backend/delivery/lifecycle/canonical_daily_lifecycle.py",
        "script_args": ["--market", "both"],
        "produces":   ["reports/context/canonical_lifecycle_india.json",
                        "reports/context/canonical_lifecycle_usa.json"],
        "requires":   [],
        "optional":   False,
    },
    {
        # ── R3 SHADOW INTELLIGENCE · CEO 2026-09-08 ─────────────────────
        #
        # Runs AFTER the canonical lifecycle (whose artifact it reads) and
        # BEFORE the workbook (which renders its ledger). Without this step
        # the ledger is never regenerated, so the R3 columns render
        # NOT_EVALUATED every day and no forward evidence ever accrues.
        #
        # OPTIONAL BY DESIGN. R3 is shadow-only research; it must never be
        # able to block a production delivery. If this step fails the
        # workbook still renders - the R3 columns simply say NOT_EVALUATED,
        # which is the honest reading of "no snapshot was taken".
        #
        # It writes ONLY to reports/research/r3/shadow/ and touches no
        # engine, registry or production artifact.
        "name":       "r3_shadow",
        "desc":       ("R3 shadow decision snapshot per R2 candidate · "
                        "append-only · TAKE/AVOID/ABSTAIN · research only"),
        "script":     "backend/research/r3_program/shadow.py",
        "script_args": ["--market", "both", "--score"],
        # CEO 2026-10-27 · the --score pass now genuinely writes outcomes
        # (it previously resolved against a frozen cohort and wrote none),
        # so the files are declared and staleness detection can see them.
        "produces":   ["reports/research/r3/shadow/outcomes_india.jsonl",
                        "reports/research/r3/shadow/outcomes_usa.jsonl",
                        "reports/research/r3/shadow/ledger_india.jsonl",
                        "reports/research/r3/shadow/ledger_usa.jsonl"],
        "requires":   ["reports/context/canonical_lifecycle_india.json"],
        "optional":   True,
    },
    {
        # ── OPPORTUNITY-FUNNEL OBSERVABILITY · CEO 2026-09-08 ───────────
        #
        # > "Wire the diagnostics. Then every day we can mechanically see
        # >  Universe -> evaluated -> scored -> candidate -> eligible ->
        # >  NEW -> CURRENT. No more guessing why NEW = 0."
        #
        # Both diagnostics already existed and BOTH WERE ORPHANED: no
        # pipeline step, no workflow. The momentum funnel last ran
        # 2026-09-02 and the India R2 funnel 2026-07-30, so when CURRENT
        # showed "NEW 0 · MOMENTUM 0" there was nothing to explain it and
        # the numbers had to be reconstructed by hand.
        #
        # A count with no reason next to it is what made a dry funnel look
        # like a delivery bug for six days.
        "name":       "momentum_funnel_diagnostic",
        "desc":       ("Momentum funnel · universe -> evaluated -> "
                        "candidates -> in-universe -> classified -> accepted"),
        "script":     "scripts/momentum_funnel_diagnostic.py",
        "script_args": ["--market", "india"],
        "produces":   ["reports/research/momentum_funnel/india/latest.json"],
        "requires":   [],
        "optional":   True,
    },
    {
        "name":       "momentum_funnel_diagnostic_usa",
        "desc":       "Momentum funnel · USA",
        "script":     "scripts/momentum_funnel_diagnostic.py",
        "script_args": ["--market", "usa"],
        "produces":   ["reports/research/momentum_funnel/usa/latest.json"],
        "requires":   [],
        "optional":   True,
    },
    {
        "name":       "r2_signal_funnel",
        "desc":       ("R2 signal funnel · declared -> actual -> data -> "
                        "scored -> non-HOLD -> confidence -> regime -> NEW"),
        "script":     "scripts/r2_signal_funnel.py",
        "script_args": ["--market", "india"],
        "produces":   ["reports/research/r2_signal_funnel/india/latest.json"],
        "requires":   [],
        "optional":   True,
    },
    {
        "name":       "r2_signal_funnel_usa",
        "desc":       "R2 signal funnel · USA",
        "script":     "scripts/r2_signal_funnel.py",
        "script_args": ["--market", "usa"],
        "produces":   ["reports/research/r2_signal_funnel/usa/latest.json"],
        "requires":   [],
        "optional":   True,
    },
    {
        # ── FULL-UNIVERSE SHADOW · MEASUREMENT ONLY ─────────────────────
        #
        # > "Do not change confidence floors or trading rules. Instead
        # >  create a shadow full-universe recommendation path ... This
        # >  gives us the evidence before touching R2 production."
        #
        # model_factory scores the whole universe (n_scored 228 / 516) and
        # then persists head(10)+tail(5). recommendation_intelligence reads
        # exactly those 15, so R2 chooses from 15 of 228. This re-runs the
        # SAME engine over ALL scored names with the SAME 0.55 floors and
        # records what would have cleared them.
        #
        # It writes one research artifact and touches no production path:
        # no ensemble.json, no recommendations_v3.json, no registry, no
        # model registration. Nothing here can open a position.
        "name":       "full_universe_shadow",
        "desc":       ("SHADOW · full-universe recommendation evidence · "
                        "unchanged thresholds · zero production impact"),
        "module":     "backend.research.shadow.full_universe_shadow",
        "script_args": ["--market", "both"],
        "produces":   ["reports/research/shadow/full_universe_shadow_india.json",
                        "reports/research/shadow/full_universe_shadow_usa.json"],
        "requires":   [],
        "optional":   True,
    },
    {
        # ── LIFECYCLE RECONCILIATION · CEO 2026-09-08 ───────────────────
        #
        # > "Candidate -> R2 eligibility -> Registry NEW -> CURRENT. We
        # >  need a single auditable answer to: 'Why isn't this stock in
        # >  CURRENT?'"
        #
        # Runs AFTER the lifecycle and the shadow because it joins both,
        # and BEFORE the workbook because CURRENT renders its verdict.
        # Emits exactly one verdict per scored name, and flags the only
        # verdict that is a defect rather than a decision:
        # L7_eligible_no_registry - cleared every published gate, was
        # inside the 15 production sees, and the registry has no entry.
        "name":       "why_not_current",
        "desc":       ("Lifecycle reconciliation · one auditable verdict per "
                        "scored ticker · flags eligible-but-unregistered"),
        "module":     "backend.delivery.lifecycle.why_not_current",
        "script_args": ["--market", "both"],
        "produces":   ["reports/context/why_not_current_india.json",
                        "reports/context/why_not_current_usa.json"],
        "requires":   [],
        "optional":   True,
    },
    {
        # CEO 2026-09-07 · "i need a 100% solution". Six silent producer
        # outages were found in one day; each pipeline step went green
        # while its artifact stayed old. This measures EVERY artifact the
        # pipelines declare, in trading days, against the artifact's own
        # as-of. Runs immediately before the workbook so the operator sheet
        # can surface the result the same cycle.
        "name":       "data_freshness_monitor",
        "desc":       ("Universal data-freshness scan · every declared "
                        "artifact · trading-day age · flags STALE/MISSING "
                        "and steps that declare nothing"),
        "script":     "backend/observability/data_freshness.py",
        "script_args": [],
        "produces":   ["reports/context/data_freshness.json"],
        "requires":   [],
        "optional":   True,
    },
    {
        "name": "aegis_3sheet_workbook",
        "desc": ("Build canonical FIVE-sheet workbook (R1 · R2 · MOMENTUM · "
                    "DAILY RECOMMENDATION · EXIT) · CEO 2026-09-07. Reads the "
                    "canonical dynamic_risk_v2 stop produced above; if that "
                    "artifact is missing the workbook still builds and states "
                    "the blocker on DAILY RECOMMENDATION rather than "
                    "suppressing the whole delivery."),
        "script": "scripts/build_aegis_3sheet_workbook.py",
        "script_args": ["--market", "both"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        # CEO 2026-09-07 · the five-sheet contract is asserted against the
        # DELIVERED file every day, not just on the day it was built.
        # C3 is the BATAINDIA/CHAMBLFERT/ITC check: R2 and DAILY
        # RECOMMENDATION must never disagree about a stop or an action.
        "name": "five_sheet_workbook_audit",
        "desc": ("Audit the delivered five-sheet workbook · sheet set · "
                    "canonical stop equality across sheets · R1 advisory-only · "
                    "momentum freshness · unified exit history"),
        "script": "scripts/audit_five_sheet_workbook.py",
        "script_args": ["--market", "both"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        "name": "aegis_provenance_companion",
        "desc": "Emit provenance JSONL companion for the five-sheet workbook",
        "script": "scripts/emit_provenance_companion.py",
        "script_args": ["--market", "both"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        "name": "aegis_overlap_classifier",
        "desc": "Portfolio↔Exit overlap 5-way classification",
        "script": "scripts/portfolio_exit_overlap_classifier.py",
        "script_args": ["--market", "both"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        "name": "aegis_visual_signoff",
        "desc": "10-check visual sign-off audit against the five-sheet workbook",
        "script": "scripts/produce_visual_signoff.py",
        "script_args": ["--market", "both"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        "name": "aegis_determinism_hash",
        "desc": "Data-only deterministic hash of the five-sheet workbook",
        "script": "scripts/determinism_hash.py",
        "script_args": ["--market", "both"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        "name": "aegis_final_reconciler",
        "desc": "21-check final reconciler for both markets (C1..C19)",
        "script": "scripts/aegis_final_reconciler.py",
        "script_args": ["--market", "both"],
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        "name": "aegis_local_certification",
        "desc": "50-gate local certification runner · LOCK_CANDIDATE verdict",
        "script": "scripts/aegis_local_certification.py",
        "produces": [],
        "requires": [],
        "optional": True,
    },
    {
        "name": "telegram",
        "desc": "UX030 Telegram delivery (5 messages, opt-in)",
        "script": "scripts/telegram_send_ux030.py",
        "produces": [],   # no reports/*.json artifact; writes delivery ledger
        "requires": [],
        "requires_env": ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"],
        "optional": True,   # gracefully skip if env is missing
    },
    {
        # 2026-08-05 · Monthly rollups (Phase 9 · ChatGPT Module C partial).
        # Runs daily · idempotent per (report, market, month) · always refreshes
        # the CURRENT month's rollup (last-day-of-month = final version) ·
        # emits insufficient_data: true gracefully when sample too small.
        # Optional so a failure here never blocks Telegram delivery.
        "name":     "monthly_rollups",
        "desc":     "Confidence Calibration · Rotation Accuracy · Feature Attribution rollups",
        "script":   "scripts/monthly_rollups.py",
        "produces": ["reports/research/monthly/summary_{month}.json"],
        "requires": [],
        "optional": True,
    },
    {
        # 2026-08-05 · Runner 3 shadow daily (RL-Runner3 · Tier 1).
        # Runs AFTER R1+R2 have written their canonical outputs. Reads
        # R2's recs as universe (read-only) and appends to shadow_ledger.
        # NEVER writes to R1/R2 paths (guarded by test_runner3_isolation).
        # Optional so a Runner 3 failure never blocks R1/R2 Telegram delivery.
        # Not visible in Telegram XLSX until Day-90 gate cleared by CEO.
        # NON-CANONICAL as of CEO 2026-09-07 · retained ONLY for its risk
        # fields and the 3-runner comparator, pending port into canonical
        # R3. It trains no model ("logging feature snapshots only") and is
        # no longer the R3 evidence accumulator · that is
        # r3_canonical_daily_shadow below. Do not add features here.
        "name":       "runner3_shadow",
        "desc":       "Runner 3 legacy shadow · NON-CANONICAL · comparator/risk fields only (isolated)",
        "script":     "backend/recommendation/runner3/run.py",
        "script_args": ["--market", "india"],
        "produces":   ["reports/research/runner3/picks_india_{asof}.json"],
        "requires":   ["reports/recommendations.json"],
        "optional":   True,
    },
    {
        # CEO 2026-09-07 · R3 Sprint 1 · Lane A (daily PIT accumulation)
        # + Lane C (forward validation). THE canonical R3 daily driver.
        #
        # Runs BOTH markets · the legacy step above was India-only, so USA
        # had no R3 daily accumulation at all.
        #
        # Writes a PIT feature snapshot every day whether or not a model
        # has trained. That is deliberate: walk-forward currently cannot
        # run because the dataset is a single cross-section, and only
        # daily snapshots create the time dispersion that fixes it. The
        # previous feed gated writes on training success, so the fix for
        # the blocker was gated on the blocker.
        #
        # Forward predictions are written only when a serialized artifact
        # exists · otherwise action=NO_MODEL, never a fabricated number.
        # Also fills any outcome horizon that has closed.
        "name":       "r3_canonical_daily_shadow",
        "desc":       ("R3 CANONICAL daily shadow · PIT snapshot + forward "
                        "prediction + outcome accumulation (both markets · "
                        "shadow-only · isolated)"),
        "script":     "scripts/r3_daily_shadow_feed.py",
        "script_args": ["--market", "both"],
        "produces":   ["reports/research/r3/shadow_ledger.jsonl"],
        "requires":   ["reports/recommendations.json"],
        "optional":   True,
    },
]


# ─── Utilities ──────────────────────────────────────────────────
def _iso_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _now_ist() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%H:%M:%S IST")


def _banner(msg: str) -> None:
    print(); print("=" * 78); print(f"  {msg}"); print("=" * 78)


def _mtime_iso(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return None


def _check_requires(step: dict) -> list[str]:
    missing = []
    for req in step.get("requires", []):
        if not (_ROOT / req).exists():
            missing.append(req)
    return missing


def _artifact_asof(p) -> str | None:
    """The artifact's OWN as-of stamp, when it declares one.

    CEO 2026-09-07 · mtime is not freshness. A step that rewrites an
    identical or stale payload every day changes mtime and therefore
    looked "refreshed" · which is why SUCCESS_NO_REFRESH never once fired
    in 50 recorded runs while artifacts sat 33 trading days stale. The
    content stamp cannot be faked by a rewrite.
    """
    try:
        if p.suffix.lower() == ".json":
            import json as _j
            d = _j.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                for k in ("asof", "as_of", "date", "reporting_date"):
                    v = d.get(k)
                    if isinstance(v, str) and len(v) >= 10:
                        return v[:10]
        elif p.suffix.lower() == ".jsonl":
            import json as _j
            last = None
            for line in p.read_text(encoding="utf-8",
                                        errors="replace").splitlines():
                if line.strip():
                    last = line
            if last:
                d = _j.loads(last)
                for k in ("asof", "as_of", "date"):
                    v = d.get(k)
                    if isinstance(v, str) and len(v) >= 10:
                        return v[:10]
    except Exception:
        return None
    return None


def _expand_asof(rel: str) -> str:
    """Substitute {asof} in a declared artifact path with today's date.

    Declared paths are matched against the filesystem, so a template left
    unexpanded can never match anything.
    """
    from datetime import date as _d
    today = _d.today().isoformat()
    return str(rel).replace("{asof}", today).replace("{month}", today[:7])


def _check_produced(step: dict, before_mtimes: dict[str, str | None]) -> dict:
    """Verify each declared artifact was refreshed since `before_mtimes`.

    TWO independent checks, because they catch different failures:
      · mtime changed          · the step wrote something at all
      · content as-of is today · what it wrote is actually current
    A step passes only when BOTH hold for every artifact that carries an
    as-of. Artifacts with no internal stamp fall back to mtime alone and
    are marked so, rather than being silently credited as fresh.
    """
    from datetime import date as _date
    _today = _date.today().isoformat()
    results = {}
    for art in step.get("produces", []):
        p = _ROOT / art
        after = _mtime_iso(p)
        before = before_mtimes.get(art)
        exists = p.exists()
        mtime_changed = exists and (before != after)
        asof = _artifact_asof(p) if exists else None
        # CEO 2026-10-26 · DATE-NAMED IMMUTABLE SNAPSHOTS.
        # feature_history.write_snapshot DELIBERATELY never overwrites: if
        # features/<m>/<asof>.parquet already exists it writes a
        # `.rebuilt_HHMMSS.parquet` sibling, because a snapshot for a given
        # as-of must be stable. So on a second run the same day the
        # canonical file's mtime does not move - and judging it by mtime
        # would report SUCCESS_NO_REFRESH on a step that did exactly the
        # right thing.
        #
        # For a path whose FILENAME is today's date, existence is the proof
        # that today's substrate was built - by this run or an earlier one
        # today. If the step genuinely failed on the day's first run the
        # file is absent, so a real failure is still caught.
        if _today in Path(art).name and str(art).endswith(".parquet"):
            content_fresh = exists
            refreshed = exists
        elif asof is None:
            content_fresh = None          # unverifiable · no internal stamp
            refreshed = mtime_changed
        else:
            content_fresh = (asof >= _today)
            refreshed = mtime_changed and content_fresh
        results[art] = {"exists": exists, "before": before, "after": after,
                          "mtime_changed": mtime_changed, "asof": asof,
                          "content_fresh": content_fresh,
                          "refreshed": refreshed}
    return results


def step_contract(step):
    command = ["-m", step["module"]] if step.get("module") else [step["script"]]
    return {
        "command": [sys.executable, *command, *step.get("script_args", [])],
        "required": not step.get("optional", False),
        "inputs": [_expand_asof(path) for path in step.get("requires", [])],
        "expected_outputs": [_expand_asof(path) for path in step.get("produces", [])],
    }


def _run_step(step: dict, dry_run: bool = False) -> dict:
    """Run one step, capture verdict + timing.

    CEO 2026-09-07 · a step may declare EITHER:
      "script": "path/to/file.py"   · run as  python path/to/file.py
      "module": "pkg.sub.module"    · run as  python -m pkg.sub.module

    Module mode exists because running some backend modules as bare scripts
    puts their own directory on sys.path[0], which can shadow third-party
    imports (observed: short_term_momentum.py silently failed every
    pd.read_parquet with a numpy ImportError, emitting 0 candidates). Module
    mode keeps the repo root as the import anchor.
    """
    module = step.get("module")
    if module:
        script = None
        # Verify the module's file exists so a typo fails loudly, not silently.
        _mod_rel = Path(module.replace(".", "/") + ".py")
        if not (_ROOT / _mod_rel).exists():
            return {
                "name": step["name"], "verdict": "MISSING_SCRIPT",
                "elapsed_s": 0.0, "returncode": None,
                "note": f"module not found: {module} (expected {_mod_rel})",
            }
    else:
        script = _ROOT / step["script"]
        if not script.exists():
            return {
                "name": step["name"], "verdict": "MISSING_SCRIPT",
                "elapsed_s": 0.0, "returncode": None,
                "note": f"script not found: {step['script']}",
            }

    # 2026-08-21 · Part 29 Lever A · staleness-aware skip.
    # If every `produces` artifact is fresher than the configured window
    # AND the step opts in via step.get("staleness_skip_hours"), skip the
    # subprocess launch entirely. Cuts ~40% of wall-clock on typical days.
    _stale_h = step.get("staleness_skip_hours")
    if _stale_h and step.get("produces") and not dry_run:
        try:
            from backend.ingest.pipeline_helpers import orchestrator_step_fresh
            _abs = [str(_ROOT / rel) for rel in step["produces"]]
            if orchestrator_step_fresh(_abs, max_age_hours=float(_stale_h)):
                return {"name": step["name"],
                              "verdict": "SUCCESS_CACHED",
                              "elapsed_s": 0.0, "returncode": 0,
                              "note": f"artifacts fresh (< {_stale_h}h) · skipped"}
        except Exception:
            pass    # helper unavailable · fall through to normal run

    # Optional steps skip gracefully if their env is not configured
    missing_env = [k for k in step.get("requires_env", []) if not os.environ.get(k)]
    if missing_env:
        return {
            "name": step["name"],
            "verdict": "SKIPPED_OPTIONAL" if step.get("optional") else "MISSING_ENV",
            "elapsed_s": 0.0, "returncode": None,
            "missing_env": missing_env,
            "note": f"env vars not set: {', '.join(missing_env)}",
        }

    # CEO 2026-10-26 · EXPAND {asof}. The feature_store step declares
    # "features/india/{asof}.parquet" - a template that nothing ever
    # substituted. The verifier therefore looked for a file literally named
    # `{asof}.parquet`, never found it, and returned SUCCESS_NO_REFRESH on
    # every single run even when the snapshot was written correctly. A
    # non-optional step whose verification can never pass is a blind spot,
    # not a check: a genuine failure to write would look identical.
    step = dict(step)
    step["produces"] = [_expand_asof(a) for a in step.get("produces", [])]
    before_mtimes = {art: _mtime_iso(_ROOT / art) for art in step.get("produces", [])}
    missing_reqs = _check_requires(step)
    if missing_reqs:
        return {
            "name": step["name"], "verdict": "MISSING_INPUTS",
            "elapsed_s": 0.0, "returncode": None,
            "missing_inputs": missing_reqs,
        }

    # Wave Y: optional script_args passed through to the child process.
    # CEO 2026-09-07 · module mode (-m) keeps repo root as the import anchor.
    if module:
        _cmd = [sys.executable, "-m", module] + list(step.get("script_args", []))
    else:
        _cmd = [sys.executable, str(script)] + list(step.get("script_args", []))

    if dry_run:
        return {
            "name": step["name"], "verdict": "DRY_RUN",
            "elapsed_s": 0.0, "returncode": None,
            "command": _cmd,
        }

    ts_start = _iso_utc()
    t0 = time.perf_counter()
    # 2026-08-05 · same bug as usa_daily.py · subprocess.TimeoutExpired was
    # unhandled and killed the parent even for optional steps. Now caught +
    # per-step timeout via step["timeout_s"] (default 600s).
    step_timeout = int(step.get("timeout_s") or 600)
    try:
        # 2026-08-11 CEO P0 pipeline hygiene · pin subprocess text encoding
        # to UTF-8 · without this Windows subprocess.run defaults to
        # locale.getpreferredencoding() (cp1252) and mangles Unicode from
        # child scripts (regime emojis, ₹, ·, →, national flags) into
        # mojibake like â‚¹, Â·, â†’, ðŸ‡®ðŸ‡³.
        # CEO 2026-12-03 · same-day reruns: a step whose every input is
        # byte-identical to an earlier attempt today is restored, not rerun
        # (backend/shared/step_memo.py; network steps never qualify).
        from backend.shared.step_memo import run as _memo_run
        r = _memo_run(
            _cmd,
            cwd=_ROOT,
            capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=step_timeout,
        )
        elapsed = time.perf_counter() - t0
        if getattr(r, "memo", None):
            print(f"    reused unchanged result from {r.memo} (every input identical)")
        # Echo the child's stdout so operators see everything in the CI log
        for line in (r.stdout or "").splitlines():
            print(f"    | {line}")
        if r.stderr:
            for line in r.stderr.splitlines():
                print(f"  ERR: {line}")
        produced = _check_produced(step, before_mtimes)
        if not produced:
            # A step declaring no artifacts cannot be verified at all. It
            # previously auto-passed as SUCCESS · 20 such steps exist, and
            # each is a blind spot. Say so instead of pretending.
            all_refreshed = True
            _unverifiable = True
        else:
            all_refreshed = all(v["refreshed"] for v in produced.values())
            _unverifiable = False
        _stale_content = any(v.get("content_fresh") is False
                                for v in produced.values())
        if r.returncode != 0:
            verdict = "FAILURE"
        elif _unverifiable:
            verdict = "SUCCESS_UNVERIFIABLE"
        elif all_refreshed:
            verdict = "SUCCESS"
        elif _stale_content:
            # Wrote a file, but the content is not today's · the exact
            # failure that let six producers go silently stale.
            verdict = "SUCCESS_STALE_CONTENT"
        else:
            verdict = "SUCCESS_NO_REFRESH"
        if step["name"] == "recommendation_ssot" and verdict == "SUCCESS_NO_REFRESH":
            from backend.recommendation.ssot.guard import verify_published

            verified, _ = verify_published(_ROOT, "india", date.today().isoformat())
            if verified:
                verdict = "SUCCESS_VERIFIED_REUSE"
        rc = r.returncode
    except subprocess.TimeoutExpired as e:
        elapsed = time.perf_counter() - t0
        stdout_lines: list[str] = []
        if e.stdout:
            partial = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else str(e.stdout)
            stdout_lines = partial.splitlines()
            for line in stdout_lines[:80]:
                print(f"    | {line}")
        print(f"  [{step['name']}] TIMEOUT after {step_timeout}s · "
                 f"verdict=TIMEOUT (optional={step.get('optional', False)})")
        verdict = "TIMEOUT"
        rc = 124
        produced = {}
        # Manufacture a minimal `r`-shape so the return-dict below stays valid
        class _R: pass
        r = _R(); r.returncode = 124
        r.stdout = "\n".join(stdout_lines); r.stderr = f"TIMEOUT after {step_timeout}s"

    return {
        "name":            step["name"],
        "desc":            step["desc"],
        "verdict":         verdict,
        "ts_start":        ts_start,
        "elapsed_s":       round(elapsed, 2),
        "returncode":      rc,
        "produced":        produced,
        "stdout_tail":     (r.stdout or "").splitlines()[-8:],
        "stderr_tail":     (r.stderr or "").splitlines()[-4:],
    }


def _append_ledger(entry: dict) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, default=str) + "\n")


# ─── Main ───────────────────────────────────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--continue", dest="cont", action="store_true",
                     help="continue on step failure (default: fail-fast)")
    ap.add_argument("--required-only-exit", action="store_true",
                    help="Fail on critical steps and verdict write errors; report optional failures separately")
    ap.add_argument("--strict-local-exit", action="store_true",
                    help="Fail closed on required outputs and critical operational findings")
    ap.add_argument("--india-only-registry", action="store_true",
                    help="Scope cross-market stages to India and exclude legacy sending")
    ap.add_argument("--two-sheet-local", action="store_true",
                    help="Use the local contract rather than legacy five-sheet-only audits")
    ap.add_argument("--only", metavar="NAME",
                     help="run only the named step (repeatable, comma-separated)")
    ap.add_argument("--plan-json", action="store_true", help="emit the selected stage contracts")
    ap.add_argument("--list", action="store_true",
                     help="print the plan and exit")
    ap.add_argument("--dry-run", action="store_true",
                     help="print each step's command without running")
    # 2026-08-21 · Part 29 · bypass Lever A staleness skip when operator
    # explicitly wants a fresh fetch (e.g., news broke mid-day).
    ap.add_argument("--force-fresh", action="store_true",
                     help="ignore staleness_skip_hours · refetch every ingest (Part 29)")
    args = ap.parse_args()
    if args.force_fresh:
        for s in STEPS:
            s.pop("staleness_skip_hours", None)
        print("[part29] --force-fresh · staleness skip disabled for this run")

    only = set()
    if args.only:
        only = set(x.strip() for x in args.only.split(","))

    plan = [s for s in STEPS if not only or s["name"] in only]
    excluded = {}
    if args.two_sheet_local and not only:
        legacy = {
            "five_sheet_workbook_audit", "aegis_provenance_companion",
            "aegis_overlap_classifier", "aegis_visual_signoff",
            "aegis_final_reconciler", "aegis_local_certification",
        }
        excluded.update({s["name"]: "Legacy five-sheet audit replaced by the two-sheet contract"
                         for s in plan if s["name"] in legacy})
        plan = [s for s in plan if s["name"] not in legacy]
    if args.india_only_registry:
        india_outputs = {
            "multi_layer_momentum_ledger": "reports/research/multi_layer/momentum_ledger_india_{asof}.json",
            "multi_layer_stress_regime": "reports/research/multi_layer/stress_regime_india_{asof}.json",
            "multi_layer_crash_resilience": "reports/research/multi_layer/crash_resilience_india_{asof}.json",
            "multi_layer_runner_india": "reports/research/multi_layer/evidence_india_{asof}.json",
            "dynamic_exit_bridge": "reports/audit/dynamic_exit_decisions_india_{asof}.json",
            "aegis_r1_producer_audit": "reports/audit/r1_producer_audit_india_{asof}.json",
            "aegis_3sheet_workbook": "reports/telegram/aegis_india_{asof}.xlsx",
            "aegis_determinism_hash": "reports/reconcile/determinism_hash_india.json",
            "r3_shadow": "reports/research/r3/shadow/summary_india.json",
        }
        scoped = []
        for step in plan:
            script_args = step.get("script_args", [])
            if "usa" in script_args or step["name"] == "telegram":
                excluded[step["name"]] = (
                    "The standard local runner handles Telegram after certification" if step["name"] == "telegram"
                    else "USA-only stage is deferred until India certification"
                )
                continue
            if step["name"] == "monthly_rollups":
                script_args = ["--market", "india"]
            if "both" in script_args:
                step = dict(
                    step,
                    script_args=["india" if arg == "both" else arg for arg in script_args],
                    produces=[path for path in step["produces"] if "_usa" not in path],
                    requires=[path for path in step["requires"] if "_usa" not in path],
                )
            elif step["name"] == "monthly_rollups":
                step = dict(step, script_args=script_args)
            if step["name"] in india_outputs:
                step = dict(step, produces=[india_outputs[step["name"]]])
            if step["name"] == "backend_validation":
                step = dict(step, optional=False)
            scoped.append(step)
        plan = scoped
    if not plan:
        print(f"no steps match --only={args.only!r}")
        return 2
    # CEO 2026-12-03 · backend_validation is a PRE-flight: it grades source
    # data before scoring. Outputs of steps that run after it in THIS plan
    # cannot be fresh yet, so they are deferred to the post-production
    # validator (backend-final). Derived from the plan, never a fixed list.
    _names = [s["name"] for s in plan]
    if "backend_validation" in _names:
        _i = _names.index("backend_validation")
        _later = sorted({s["script"] for s in plan[_i + 1:] if s.get("script")})
        plan[_i] = dict(plan[_i], script_args=list(plan[_i].get("script_args") or [])
                        + ["--defer-producers", ",".join(_later)])

    if args.plan_json:
        print(json.dumps({
            "stages": [dict(name=step["name"], **step_contract(step)) for step in plan],
            "excluded": excluded,
        }, indent=2))
        return 0
    for name, reason in excluded.items():
        print(f"Out of scope: {name} - {reason}")

    _banner("AEGIS DAILY · PHASE 2 v2 · orchestrator")
    print(f"  wall clock (IST): {_now_ist()}")
    print(f"  plan: {' -> '.join(s['name'] for s in plan)}")
    print(f"  mode: {'DRY-RUN' if args.dry_run else 'LIVE'}")
    print(f"  continue-on-failure: {args.cont}")

    if args.list:
        for i, s in enumerate(plan, 1):
            print(f"  {i}. {s['name']:<24} {s['desc']}")
        return 0

    results = []
    t_all = time.perf_counter()
    for i, step in enumerate(plan, 1):
        _banner(f"STEP {i}/{len(plan)} · {step['name']} · {step['desc']}")
        if step["name"] == "ops_check" and not args.dry_run and not args.only:
            from backend.shared.atomic_io import write_text_atomic

            health = Path("reports/context/v2_ops_input_india.json")
            (_ROOT / health).parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(_ROOT / health, json.dumps({"run_utc": _iso_utc(), "results": [
                {"name": part["name"], "verdict": part["verdict"], "required": part["required"]}
                for part in results
            ]}) + "\n")
            step = {**step, "script_args": [*step.get("script_args", []), "--current-health", str(health)]}
        contract = step_contract(step)
        if not args.dry_run:
            contract["input_mtimes"] = {
                path: _mtime_iso(_ROOT / path) for path in contract["inputs"]
            }
        result = {**contract, **_run_step(step, dry_run=args.dry_run)}
        results.append(result)

        verdict = result["verdict"]
        print(f"    verdict={verdict}  elapsed={result.get('elapsed_s', 0)}s")

        if verdict in ("FAILURE", "TIMEOUT") and not args.cont:
            print(f"    fail-fast: aborting remaining steps. Use --continue to override.")
            break
        if verdict == "MISSING_INPUTS":
            print(f"    missing: {result.get('missing_inputs')}")
            if not args.cont:
                print(f"    fail-fast: aborting.")
                break

    total_elapsed = time.perf_counter() - t_all

    _banner("SUMMARY")
    print(f"  {'step':<20} {'verdict':<20} {'elapsed_s':>10}")
    print(f"  {'-' * 55}")
    n_success = 0; n_fail = 0
    for r in results:
        v = r["verdict"]
        if v in {"SUCCESS", "SUCCESS_CACHED", "SUCCESS_VERIFIED_REUSE"}:
            n_success += 1
        elif v in ("FAILURE", "MISSING_SCRIPT", "MISSING_INPUTS"):
            n_fail += 1
        print(f"  {r['name']:<20} {v:<20} {r.get('elapsed_s', 0):>10.2f}")
    print(f"  {'-' * 55}")
    print(f"  {'total':<20} {'':<20} {total_elapsed:>10.2f}")
    print()
    print(f"  {n_success} step(s) succeeded, {n_fail} failed/missing")
    print(f"  ledger: reports/aegis_daily_v2_history.jsonl")

    # 2026-08-11 CEO P0 pipeline hygiene · subsystem rollup so an SSoT or
    # research failure cannot silently ride under a green pipeline. Each
    # subsystem gets GREEN / YELLOW / RED so operators can tell at a glance
    # which layer is degraded even when the wrapper exit code is 0.
    def _subsystem_of(step_name: str) -> str:
        n = step_name.lower()
        if "recommendation_ssot" in n or n == "ssot":                    return "SSoT"
        if "outcome_dataset" in n or "build_outcome" in n:               return "P0"
        if "attribution" in n:                                            return "P1"
        if "telegram" in n or "command_center" in n:                     return "DELIVERY"
        if any(k in n for k in ("research_platform", "learning",
                                    "benchmark", "runner1_validation",
                                    "runner3", "hourly", "intraday")):    return "RESEARCH"
        return "PRODUCTION"

    subsystems: dict = {}
    for r in results:
        sub = _subsystem_of(r["name"])
        d = subsystems.setdefault(sub, {"n_ok": 0, "n_fail": 0, "failures": []})
        if r["verdict"] in {"SUCCESS", "SUCCESS_CACHED", "SUCCESS_VERIFIED_REUSE"}:
            d["n_ok"] += 1
        else:
            d["n_fail"] += 1
            d["failures"].append(f"{r['name']}({r['verdict']})")

    print()
    print("  SUBSYSTEM HEALTH ROLLUP:")
    for sub_name in ("PRODUCTION", "SSoT", "DELIVERY", "RESEARCH", "P0", "P1"):
        subd = subsystems.get(sub_name)
        if not subd:
            print(f"    {sub_name:11}  (no steps)")
            continue
        n_total = subd["n_ok"] + subd["n_fail"]
        v = "GREEN" if subd["n_fail"] == 0 else ("YELLOW" if subd["n_ok"] > 0 else "RED")
        line = f"    {sub_name:11}  {v:6}  ok={subd['n_ok']}/{n_total}"
        if subd["failures"]:
            line += f"  failed=[{', '.join(subd['failures'][:5])}]"
        print(line)

    _append_ledger({
        "run_utc":       _iso_utc(),
        "n_steps":       len(results),
        "n_success":     n_success,
        "n_failure":     n_fail,
        "total_elapsed_s": round(total_elapsed, 2),
        "results":       results,
    })

    # CEO 2026-10-24 · THE MASK. The workflow invoked this as
    #     `aegis_daily_v2.py --continue || echo "...(non-fatal)"`
    # which discarded the exit code entirely. A failed CRITICAL step -
    # global_context_bars, feature_store - therefore left stale COMMITTED
    # data in place and looked exactly like success. The block surfaced
    # several steps later, in the run contract, naming a source nobody
    # would connect back to this orchestrator.
    #
    # Removing the mask outright is too blunt: `n_fail` counts OPTIONAL
    # steps too, so one flaky news-sentiment fetch would kill the day's
    # delivery. The distinction the step table already encodes is the
    # right one - `optional: False` means "a silent failure here makes
    # the next stage score yesterday's data and look healthy doing it".
    #
    # So the verdict is written where CI can read it and act on the
    # critical subset, and where it is COMMITTED so the next failure
    # explains itself instead of vanishing into a 403'd log.
    _by_name = {s["name"]: s for s in plan}
    _FAILED = ("FAILURE", "TIMEOUT", "MISSING_SCRIPT", "MISSING_INPUTS")
    # CEO 2026-10-26 · A NON-OPTIONAL PRODUCER THAT WROTE NOTHING IS A
    # FAILURE. It exits 0, so it was never counted - but a feature store
    # that does not refresh means every recommendation that day is scored
    # from stale features while each downstream artifact reports itself
    # fresh. SUCCESS_NO_REFRESH and SUCCESS_STALE_CONTENT are therefore
    # promoted to critical for non-optional, non-reporter steps.
    _NOT_REFRESHED = ("SUCCESS_NO_REFRESH", "SUCCESS_STALE_CONTENT")
    critical_failures = [
        {"step": r["name"], "verdict": r["verdict"],
         "note": str(r.get("note") or "")[:300],
         "not_refreshed": sorted(k for k, v in (r.get("produced") or {}).items()
                                 if not v.get("refreshed")),
         "stderr_tail": (r.get("stderr_tail") or [])[-3:]}
        for r in results
        if r["verdict"] in (_FAILED + _NOT_REFRESHED)
        and not _by_name.get(r["name"], {}).get("optional", False)
        and not _by_name.get(r["name"], {}).get("reporter", False)
    ]
    # A reporter exits non-zero when it FINDS problems. That is a finding to
    # surface, not a step that broke - see the ops_check note above.
    reporter_findings = [
        {"step": r["name"], "verdict": r["verdict"],
         "note": str(r.get("note") or "")[:300]}
        for r in results
        if r["verdict"] in _FAILED
        and _by_name.get(r["name"], {}).get("reporter", False)
    ]
    optional_failures = [
        r["name"] for r in results
        if r["verdict"] in ("FAILURE", "TIMEOUT", "MISSING_SCRIPT",
                            "MISSING_INPUTS")
        and _by_name.get(r["name"], {}).get("optional", False)
    ]
    try:
        vp = _ROOT / "reports" / "context" / "orchestrator_verdict_india.json"
        vp.parent.mkdir(parents=True, exist_ok=True)
        vp.write_text(json.dumps({
            "schema_version": "aegis.orchestrator_verdict.v1",
            "run_utc": _iso_utc(),
            "n_steps": len(results),
            "n_success": n_success,
            "n_failure": n_fail,
            "critical_failures": critical_failures,
            "reporter_findings": reporter_findings,
            "optional_failures": optional_failures,
            # A reporter's finding must not be rendered as "OK". The ladder
            # is: a broken critical step > a reporter raising the alarm >
            # a degraded optional step > clean.
            "verdict": ("CRITICAL_FAILURE" if critical_failures else
                        "REPORTER_FINDINGS" if reporter_findings else
                        "DEGRADED" if optional_failures else "OK"),
            "steps": [{"name": r["name"], "verdict": r["verdict"],
                       "optional": bool(_by_name.get(r["name"], {})
                                        .get("optional", False)),
                       "elapsed_s": r.get("elapsed_s"),
                       # which declared artifacts did NOT move · answers
                       # "was it refreshed?" without guesswork
                       "not_refreshed": sorted(
                           k for k, v in (r.get("produced") or {}).items()
                           if not v.get("refreshed")),
                       } for r in results],
            "interpretation": (
                "critical_failures is the list CI must fail on. A step with "
                "optional=False that did not succeed means the substrate "
                "underneath the run is stale, and every downstream artifact "
                "will still report itself fresh."),
        }, indent=1, default=str), encoding="utf-8")
        print("  wrote %s · verdict=%s · critical=%d reporter=%d optional=%d"
              % (vp.relative_to(_ROOT),
                 ("CRITICAL_FAILURE" if critical_failures else
                  "REPORTER_FINDINGS" if reporter_findings else
                  "DEGRADED" if optional_failures else "OK"),
                 len(critical_failures), len(reporter_findings),
                 len(optional_failures)))
    except Exception as e:
        print("  (orchestrator verdict write failed: %s)" % e)
        if args.required_only_exit or args.strict_local_exit:
            return 1

    if args.strict_local_exit:
        if optional_failures:
            print(f"  Optional stages failed: {', '.join(optional_failures)}. Required validation continues.")
        return int(bool(critical_failures or reporter_findings))
    if args.required_only_exit:
        return int(bool(critical_failures))
    if n_fail > 0:
        return 1
    _banner("DONE — dashboards will pick up new data within 60s (auto-refresh) "
              "or on manual refresh")
    return 0


if __name__ == "__main__":
    sys.exit(main())
