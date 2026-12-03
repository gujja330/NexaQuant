# AEGIS book study · India exits, portfolio level · 2026-12-03

Code: `backend/research/book_study.py` · runner `scripts/book_study.py` · pipeline stage
`book-study:<market>` (every 5 days) · results `reports/research/book_study_<market>.json`.

## Question
India holds some positions 50–120 days. Would exiting sooner, and putting the freed money into
the next pick, make the **portfolio** more money? The per-trade replay could not answer that: it
was mixed (faster exits earned more per day, less per trade).

## Method (pre-registered before results)
- Book: capital split into K equal slots; K = AEGIS's own median number of open R2 positions
  (India 48, USA 179). Every admitted R2 pick is a candidate on its entry date, best score first.
- Exit rules: BASELINE (what AEGIS did) · ATR trailing stop 2× / 3× / 4× · 3× + flat-after-20d /
  30d · 3× + 45-day cap · USA volatility rule (TB10) · winners-run variant. Costs: India 20 bps,
  USA 10 bps.
- Overlays: skip negative 6-month momentum · max 30% of slots per sector.
- Verdict: 5 date blocks; best rule chosen on 4, scored on the held-out one. SUPPORTED needs ≥3/5
  held-out wins, higher total, drawdown no worse by >2pp.

## Results · India (227 picks, 54 entry dates, Aug–Nov 2026)
| Rule | Book total | Trades | Avg days | Max DD |
|---|---|---|---|---|
| BASELINE (AEGIS) | +2.18% | 194 | 13.1 | −7.31% |
| ATR 2× (≈ today's stop) | +0.52% | 227 | 9.7 | −5.54% |
| ATR 3× | +2.60% | 177 | 15.8 | −7.59% |
| ATR 3× + flat 20d | +2.84% | 183 | 15.1 | −7.32% |
| USA rule TB10 | +1.31% | 227 | 6.4 | −3.66% |

- **Exit verdict: NOT SUPPORTED.** The rule chosen on four blocks lost on 0/5 held-out blocks
  (−2.96% vs +1.83%). Long holding is not what costs India money; the long holders are its winners.
- **Momentum filter: NOT SUPPORTED** (+2.18% → −1.70%, removed 108 picks). **Sector cap 30%: NOT
  SUPPORTED** (+2.05%, 1/5 blocks).
- Exploratory (after the main result, so a hypothesis): in smaller books ATR 3× + flat 20d beat
  AEGIS in 4/5 blocks at 24 slots (+7.0% vs +4.4%), 4/5 at 12, 3/5 at 4.

## Results · USA (405 picks, 38 entry dates)
- Same verdict rule: NOT SUPPORTED for "pick the best rule" (it kept choosing ATR 4×, 2/5).
- The USA rule fixed in advance (TB10): +2.49% vs +1.15%, severe losses 4.7% vs 14.0%,
  drawdown −0.86% vs −1.62%, 3/5 blocks. With 17 slots: +13.0% vs +3.2%, 4/5 blocks, chosen
  by the nested step in 4/5 → consistent with the per-trade replay (SUPPORTED 4/5).

## Decision
- India exits: **no change.** Trailing stops stay.
- Forward test registered 2026-12-03, judged ONLY on picks entered after that date:
  India `ATR3_FLAT20`, USA `USA_TB10`; verdict after ≥10 new entry dates.
- Momentum filter and sector cap: not adopted.
- USA dynamic closing: evidence supports it; switching on needs the CEO's lock phrase.

## Limits
Aug–Nov 2026 only (one market regime); 54 / 38 entry-date units; book totals are small and
block differences are often under 1pp; entry at the close of the admission day.
