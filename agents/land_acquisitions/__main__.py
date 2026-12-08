"""CLI: python -m agents.land_acquisitions <command>."""
import argparse
import json
import sys


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="agents.land_acquisitions")
    sub = parser.add_subparsers(dest="command", required=True)
    p_filter = sub.add_parser("run-highlands-filter")
    p_filter.add_argument("--limit", type=int, default=None)
    p_filter.add_argument("--budget-min", type=float, default=None)
    sub.add_parser("scan-fl-counties")
    sub.add_parser("sync-sheets")
    sub.add_parser("nightly")
    args = parser.parse_args(argv)

    from . import pipeline
    try:
        if args.command == "run-highlands-filter":
            budget = (args.budget_min * 60
                      if args.budget_min is not None else None)
            result = pipeline.run_highlands_filter_job(
                limit=args.limit, time_budget_s=budget)
        elif args.command == "scan-fl-counties":
            result = pipeline.run_county_scan_job()
        elif args.command == "sync-sheets":
            result = pipeline.run_sheets_sync_job()
        else:
            result = pipeline.run_nightly()
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"status": "error", "error": str(e)},
                         ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("status") not in ("error",) else 1


if __name__ == "__main__":
    sys.exit(main())
