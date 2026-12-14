"""QA manager entry point.

Runs registered QA workers without changing their own contracts. A product
agent can have a composite QA manager, and the platform manager can delegate to
it through the same worker interface.

Examples:
  python scripts/qa_manager.py --list
  python scripts/qa_manager.py --agent us_relocation_agent --mode mock
  python scripts/qa_manager.py --agent all --mode mock
  python scripts/qa_manager.py --agent meal_coach --mode live   # costs LLM calls
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from scripts.qa.core import QARunOptions  # noqa: E402
from scripts.qa.registry import build_registry  # noqa: E402


def _result_dict(result) -> dict:
    return {
        "worker_id": result.worker_id,
        "title": result.title,
        "command": result.command,
        "returncode": result.returncode,
        "duration_seconds": round(result.duration_seconds, 2),
        "skipped": result.skipped,
        "skip_reason": result.skip_reason,
        "ok": result.ok,
        "output_tail": result.output_tail,
    }


async def _run(args) -> int:
    registry = build_registry()
    if args.list:
        for agent_id, worker in registry.items():
            children = getattr(worker, "children", [])
            child_ids = ", ".join(child.worker_id for child in children) or "none"
            print(f"{agent_id}: {worker.title} [{child_ids}]")
        return 0

    worker = registry[args.agent]
    options = QARunOptions(
        mode=args.mode,
        timeout_seconds=args.timeout,
        verbose=args.verbose,
    )
    print(f"[qa-manager] {worker.title} mode={args.mode}")
    results = await worker.run(options)
    for result in results:
        state = "SKIP" if result.skipped else ("PASS" if result.ok else "FAIL")
        print(f"[{state}] {result.worker_id} — {result.title} ({result.duration_seconds:.1f}s)")
        if result.skipped:
            print(f"      {result.skip_reason}")
    failed = [r for r in results if not r.ok]
    report = {
        "agent": args.agent,
        "mode": args.mode,
        "total": len(results),
        "passed": sum(1 for r in results if not r.skipped and r.ok),
        "failed": len(failed),
        "skipped": sum(1 for r in results if r.skipped),
        "results": [_result_dict(r) for r in results],
    }
    if args.json_report:
        Path(args.json_report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[qa-manager] total={report['total']} passed={report['passed']} "
          f"failed={report['failed']} skipped={report['skipped']}")
    return 1 if failed else 0


def main() -> int:
    registry = build_registry()
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", choices=list(registry), default="all")
    parser.add_argument("--mode", choices=["mock", "full", "ui", "live"], default="mock")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--json-report", default=None)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
