# Adaptive Recommendation Engine · v1.4 → v2.0 · Migration Guide

_Generated 2026-11-30T10:18:33.364549+00:00Z · code_sha `86ea18f889a1`_

## Summary

- **Best model**: `hgb_v2.0`
- **Baseline**:   `v1.4_baseline_raw_confidence` (v1.4 raw confidence pass-through)
- **Trades**: 1160 total · 812 train · 348 test

## Full metric panel (test set)

| Metric              | Baseline (v1.4) | v2.0 (best) | Delta |
|---------------------|-----------------|-------------|-------|
| brier | 0.4124 | 0.3681 | -0.0443 |
| log_loss | 8.5722 | 1.2077 | -7.3644 |
| ece | 0.4046 | 0.3155 | -0.0891 |
| auc | 0.4911 | 0.4645 | -0.0265 |
| confidence_bias | 0.4046 | 0.0643 | -0.3403 |
| sharpness | 0.0048 | 0.1018 | +0.0969 |
| precision_at_1 | 0.0000 | 1.0000 | +1.0000 |
| precision_at_3 | 0.0000 | 0.6667 | +0.6667 |
| precision_at_5 | 0.2000 | 0.8000 | +0.6000 |
| precision_at_10 | 0.4000 | 0.5000 | +0.1000 |
| precision_at_20 | 0.2500 | 0.4500 | +0.2000 |
| avg_win | 6.6286 | 6.6286 | +0.0000 |
| avg_loss | -6.7158 | -6.7158 | +0.0000 |
| expectancy | 0.6083 | 0.6083 | +0.0000 |
| profit_factor | 1.2008 | 1.2008 | +0.0000 |

## Tier discrimination (Adaptive v2.0 · exit criterion)

Phase 2 exit criterion (PHASE2_MASTER_ROADMAP.md §6):
`Strong-Buy WR > Buy WR > Hold WR > Sell WR` — monotone decreasing.

- Verdict: **FAIL · discrimination weak**
- Monotone decreasing: `False`
- Top-vs-bottom spread: `-0.1596`

| Tier | n | Win rate | Predicted mean | Expectancy |
|------|---|---------:|---------------:|-----------:|
| **Strong-Buy** | 17 | 0.4118 | 0.9932 | 0.1208 |
| **Buy** | 52 | 0.4615 | 0.9627 | -0.7663 |
| **Hold** | 104 | 0.5769 | 0.8321 | 0.7935 |
| **Sell** | 175 | 0.5714 | 0.3423 | 0.954 |

## Feature importance (top 10)

| Rank | Feature | Importance |
|-----:|---------|-----------:|
| 1 | `score_at_entry` | 0.2377 |
| 2 | `dim_volatility` | 0.2005 |
| 3 | `dim_drawdown` | 0.1972 |
| 4 | `dim_momentum` | 0.1743 |
| 5 | `dim_position_52w` | 0.1432 |
| 6 | `industry_Private Banks` | 0.0095 |
| 7 | `sector_Consumption` | 0.0078 |
| 8 | `industry_Food & Beverage` | 0.0051 |
| 9 | `sector_Auto` | 0.0049 |
| 10 | `sector_Financial Services` | 0.0033 |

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