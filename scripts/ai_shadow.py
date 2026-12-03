"""AI shadow - daily paper-tracking of the AI pick model. Runs inside
aegis_run_all.py (stage ai-shadow:<market>); never blocks delivery.

    python scripts/ai_shadow.py --market usa --asof 2026-11-27
"""
from __future__ import annotations

import argparse
import json
import sys
import traceback
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))


def main() -> int:
    from backend.research.ai import shadow as S

    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["india", "usa", "both"], default="both")
    ap.add_argument("--asof", default=date.today().isoformat())
    a = ap.parse_args()
    for m in (["india", "usa"] if a.market == "both" else [a.market]):
        out = S.run(_ROOT, m, a.asof)
        t = out.get("trained")
        print("[ai_shadow:%s] %s · scored %d · AI top: %s"
              % (m, ("retrained on %s rows / %s dates" % (t["rows"], t["dates"]))
                 if t and t.get("trained") else "model fresh", out["scored"],
                 ", ".join(out["top_decile"][:8])))
        print("   scoreboard: %s" % json.dumps(out["scoreboard"]))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        print("[ai_shadow] FAILED · delivery continues without the AI shadow", file=sys.stderr)
        raise SystemExit(0)
