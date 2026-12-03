"""Run the independent AEGIS candidate in a private market workspace."""
import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True


def isolated_markets(root, markets, args, coordinator):
    selected = "frozen" if args.frozen else "research" if args.research_evaluate else "daily"
    flags = [flag for enabled, flag in ((args.frozen, "--frozen"), (args.research_evaluate, "--research-evaluate"),
                                       (args.force_rerun, "--force-rerun")) if enabled]
    exit_code = 0
    for market in markets:
        try:
            code = coordinator(root, (market,), ["--market", market, *flags], mode=selected)
        except (OSError, RuntimeError, ValueError) as error:
            print(f"{market} AEGIS NEW infrastructure failed | {error}", file=sys.stderr, flush=True)
            code = 2
        exit_code = max(exit_code, code)
    return exit_code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=("india", "usa", "both"), required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--frozen", action="store_true", help="inspect retained evidence without refresh")
    mode.add_argument("--research-evaluate", action="store_true", help="evaluate the reviewed local research panel holdout")
    parser.add_argument("--force-rerun", action="store_true", help="recompute instead of reusing a verified report")
    mode.add_argument("--preflight", action="store_true", help="inspect release prerequisites without running engines")
    args = parser.parse_args()
    if args.force_rerun and (args.preflight or args.research_evaluate or args.frozen):
        parser.error("--force-rerun is available only for daily execution")
    markets = ("india", "usa") if args.market == "both" else (args.market,)
    from scripts.aegis_shadow.platform import coordinator, coordinator_active

    try:
        if sys.platform == "win32":
            if not args.preflight:
                print("AEGIS NEW | Windows native | private workspaces and Python write guards", flush=True)
        elif not args.preflight and not coordinator_active(ROOT):
            return isolated_markets(ROOT, markets, args, coordinator)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"AEGIS NEW infrastructure failed | {error}", file=sys.stderr, flush=True)
        return 2
    if args.research_evaluate:
        from scripts.aegis_local_state import _hold_lock, contained
        from scripts.aegis_shadow.intelligence.integration import run_holdout

        failed = False
        for market in markets:
            folder = contained(ROOT, Path(".aegis-local/unified/research/intelligence") / market)
            try:
                with _hold_lock(contained(folder, Path("research.lock")), market):
                    failed |= bool(run_holdout(ROOT, (market,)))
            except (OSError, RuntimeError, ValueError) as error:
                print(f"{market} research isolation failed | {error}", flush=True)
                failed = True
        return int(failed)
    if args.preflight:
        from scripts.aegis_shadow.preflight import run_preflight

        return run_preflight(ROOT, markets)
    if args.frozen:
        from scripts.aegis_shadow.pipeline import run as run_frozen

        return run_frozen(ROOT, markets)
    from scripts.aegis_shadow.daily import run_daily

    return run_daily(ROOT, markets, force=args.force_rerun)


if __name__ == "__main__":
    raise SystemExit(main())
