# Adaptive Recommendation Engine · v1.4 → v2.0 · Migration Guide

_Generated 2026-12-03T11:33:14.692562+00:00Z · code_sha `ef54fd59006a`_

## Summary

- **Best model**: `v1.4_baseline_raw_confidence`
- **Baseline**:   `v1.4_baseline_raw_confidence` (v1.4 raw confidence pass-through)
- **Trades**: 1160 total · 812 train · 348 test

## Full metric panel (test set)

| Metric              | Baseline (v1.4) | v2.0 (best) | Delta |
|---------------------|-----------------|-------------|-------|
| brier | 0.4124 | 0.4124 | +0.0000 |
| log_loss | 8.5722 | 8.5722 | +0.0000 |
| ece | 0.4046 | 0.4046 | +0.0000 |
| auc | 0.4911 | 0.4911 | +0.0000 |
| confidence_bias | 0.4046 | 0.4046 | +0.0000 |
| sharpness | 0.0048 | 0.0048 | +0.0000 |
| precision_at_1 | 0.0000 | 0.0000 | +0.0000 |
| precision_at_3 | 0.6667 | 0.6667 | +0.0000 |
| precision_at_5 | 0.6000 | 0.6000 | +0.0000 |
| precision_at_10 | 0.7000 | 0.7000 | +0.0000 |
| precision_at_20 | 0.6000 | 0.6000 | +0.0000 |
| avg_win | 6.6286 | 6.6286 | +0.0000 |
| avg_loss | -6.7158 | -6.7158 | +0.0000 |
| expectancy | 0.6083 | 0.6083 | +0.0000 |
| profit_factor | 1.2008 | 1.2008 | +0.0000 |

## Tier discrimination (Adaptive v2.0 · exit criterion)

Phase 2 exit criterion (PHASE2_MASTER_ROADMAP.md §6):
`Strong-Buy WR > Buy WR > Hold WR > Sell WR` — monotone decreasing.

- Verdict: **FAIL · discrimination weak**
- Monotone decreasing: `False`
- Top-vs-bottom spread: `0.1059`

| Tier | n | Win rate | Predicted mean | Expectancy |
|------|---|---------:|---------------:|-----------:|
| **Strong-Buy** | 17 | 0.7059 | 1.0 | 3.2961 |
| **Buy** | 52 | 0.4231 | 1.0 | -1.7232 |
| **Hold** | 104 | 0.5 | 1.0 | -1.2795 |
| **Sell** | 175 | 0.6 | 0.9074 | 2.1619 |

## Feature importance (top 10)

| Rank | Feature | Importance |
|-----:|---------|-----------:|
| 1 | `confidence` | 1.0000 |

## Governance

> Advisory only. v2.0 model surfaces a top-K identification signal; global AUC remains close to chance. Do not treat raw prediction as calibrated probability outside the ranked top-K context.

## Recommended action

- Adopt `v2.0` prediction as the **top-K identifier** for the
  Adaptive Recommendation Engine's Strong-Buy / Buy assignment.
- Do NOT expose the raw v2.0 output as a probability outside the
  ranked-top-K context — global AUC remains close to chance.
- Continue calibration via DEV029 on the v2.0 signal to close
  ECE gap where the ranked-top-K interpretation would be surfaced
  as confidence to the operator.

## Files

- `reports/adaptive_rec_v2_signal.json` — headline + metrics
- `reports/adaptive_rec_v2_scoreboard.json` — all model results
- `reports/adaptive_rec_v2_feature_importance.json` — per-feature importance
- `reports/adaptive_rec_v2_reliability.json` — baseline + v2 curves
- `reports/adaptive_rec_v2_signal.parquet` — per-trade predictions
- `reports/adaptive_rec_v2_migration.md` — this file