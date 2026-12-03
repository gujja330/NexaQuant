"""Run the AEGIS book study (backend/research/book_study.py). Research only.

  python scripts/book_study.py --market india|usa|both [--if-older-than DAYS]

Writes reports/research/book_study_<market>.json. Never fails the pipeline:
any error is printed and the script exits 0.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["india", "usa", "both"], required=True)
    ap.add_argument("--asof", default=date.today().isoformat())
    ap.add_argument("--if-older-than", type=int, default=0, metavar="DAYS")
    a = ap.parse_args()
    for m in (["india", "usa"] if a.market == "both" else [a.market]):
        out = ROOT / "reports" / "research" / f"book_study_{m}.json"
        try:
            if a.if_older_than and out.is_file():
                prev = json.loads(out.read_text(encoding="utf-8")).get("asof", "")[:10]
                if prev and (date.fromisoformat(a.asof) - date.fromisoformat(prev)).days < a.if_older_than:
                    print(f"[book_study:{m}] fresh ({prev}) · skipped")
                    continue
            from backend.research.book_study import run
            r = run(ROOT, m, a.asof)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(r, indent=2, default=str), encoding="utf-8")
            v, f = r.get("exit_verdict", {}), r.get("forward_test", {})
            print(f"[book_study:{m}] {r.get('candidates')} picks · {r.get('entry_dates')} dates · "
                  f"K={r.get('slots_k')} · exit rules: {v.get('verdict', r.get('verdict'))} "
                  f"({v.get('held_out_blocks_improved')}/{v.get('n_blocks')} held-out blocks)")
            print(f"   forward test {f.get('rule')}: {f.get('status')} "
                  f"({f.get('entry_dates')}/{f.get('min_dates')} new entry dates)")
        except Exception as e:                      # research must never break delivery
            print(f"[book_study:{m}] skipped · {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
