# R1 archive (removed 2026-12-03)

R1 (the legacy India runner, `india/recommendation_generator.py`) was retired on
2026-09-01 and removed from the local pipeline on 2026-12-03. Its last outputs are
kept here as its track record. Nothing in the daily pipeline reads or writes them.

- `aegis_today.csv` - last R1 daily picks
- `aegis_candidates.csv` - last R1 candidate list
- `aegis_registry.csv` - R1's own recommendation registry (its full history)
- `AEGIS_LATEST.xlsx` - last R1 investor workbook
- `runner1_validation.json` - last R1-vs-R2 agreement report

Open R1 positions were closed in the canonical registry on 2026-12-03 with reason
`EXIT_RUNNER_RETIRED` (16 India, 17 USA). `scripts/r1_producer_audit.py` still runs
daily and reports a violation if R1 output ever reappears.
