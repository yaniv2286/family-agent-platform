"""QA organisation as real registered agents.

qa_manager leads per-domain QA agents; each domain QA agent owns the QA
workers for one product area. The whole tree wraps the existing
scripts/qa worker framework, so the deploy gate, the CLI and the API all
run the same workers.

Mesh intents (registered for every id in QA_AGENTS):
  run_qa     - payload {"mode": "mock|full|ui|live"} -> runs the domain's
               workers (live mode costs real LLM calls).
  qa_status  - last run summary for this QA agent.

HTTP (parent PIN required by middleware):
  POST /api/qa/run-now   {"domain": "tutoring|wellness|ops|trading|all", "mode": "mock"}
  GET  /api/qa/report    -> last stored report per QA agent
  GET  /api/qa/workers   -> registry tree
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from loguru import logger
from pydantic import BaseModel

from agent_mesh import agent_mesh

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORT_PATH = REPO_ROOT / "logs" / "qa_last_report.json"

# QA agent_id -> key in scripts/qa/registry.build_registry()
QA_AGENTS = {
    "qa_manager": "all",
    "qa_tutoring": "koko_tutors",
    "qa_wellness": "meal_coach",
    "qa_ops": "us_relocation_agent",
    "qa_trading": None,  # remote stacks; no local workers yet
}

# Domain name -> QA agent that owns it (manager delegation target).
DOMAIN_QA = {
    "tutoring": "qa_tutoring",
    "wellness": "qa_wellness",
    "operations": "qa_ops",
    "trading": "qa_trading",
    "platform": "qa_manager",
}

router = APIRouter(prefix="/api/qa", tags=["QA Organisation"])

_QA_LOCK = asyncio.Lock()
_last_reports: dict[str, dict] = {}


def _load_reports() -> dict:
    if _last_reports:
        return _last_reports
    if REPORT_PATH.exists():
        try:
            return json.loads(REPORT_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def _persist_report(agent_id: str, report: dict) -> None:
    _last_reports[agent_id] = report
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(_last_reports, ensure_ascii=False, indent=2),
                           encoding="utf-8")


async def _execute_qa(agent_id: str, mode: str, timeout: int) -> dict:
    """Run this QA agent's workers through the scripts/qa framework."""
    if _QA_LOCK.locked():
        return {"ok": False, "error": "another QA run is in progress"}
    key = QA_AGENTS.get(agent_id)
    if key is None:
        return {"ok": True, "skipped": True,
                "reason": "no local QA workers for this domain yet"}
    async with _QA_LOCK:
        from scripts.qa.core import QARunOptions
        from scripts.qa.registry import build_registry
        worker = build_registry()[key]
        started = time.monotonic()
        results = await worker.run(QARunOptions(mode=mode, timeout_seconds=timeout))
        report = {
            "qa_agent": agent_id,
            "registry_key": key,
            "mode": mode,
            "duration_seconds": round(time.monotonic() - started, 2),
            "total": len(results),
            "passed": sum(1 for r in results if r.ok and not r.skipped),
            "failed": sum(1 for r in results if not r.ok),
            "skipped": sum(1 for r in results if r.skipped),
            "results": [{
                "worker_id": r.worker_id, "ok": r.ok, "skipped": r.skipped,
                "skip_reason": r.skip_reason,
                "duration_seconds": round(r.duration_seconds, 2),
                "output_tail": r.output_tail[-2000:],
            } for r in results],
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        report["ok"] = report["failed"] == 0
        _persist_report(agent_id, report)
        return report


class QARunRequest(BaseModel):
    domain: str = "all"
    mode: str = "mock"
    timeout_seconds: int = 900


@router.post("/run-now")
async def run_qa_now(body: QARunRequest):
    if body.mode not in ("mock", "full", "ui", "live"):
        raise HTTPException(422, "mode must be mock/full/ui/live")
    qa_id = "qa_manager" if body.domain in ("all", "platform") else DOMAIN_QA.get(body.domain)
    if qa_id is None:
        raise HTTPException(422, f"unknown domain {body.domain!r}")
    return await _execute_qa(qa_id, body.mode, body.timeout_seconds)


@router.get("/report")
async def qa_report():
    return {"reports": _load_reports()}


@router.get("/workers")
async def qa_workers():
    from scripts.qa.registry import build_registry
    registry = build_registry()

    def _tree(w) -> dict:
        children = getattr(w, "children", [])
        return {"worker_id": w.worker_id, "title": w.title,
                "children": [_tree(c) for c in children]}

    return {"qa_agents": QA_AGENTS,
            "registry": {k: _tree(w) for k, w in registry.items()}}


def _qa_handlers(qa_id: str):
    async def handle_run_qa(event, payload: dict) -> dict:
        return await _execute_qa(
            qa_id, payload.get("mode", "mock"),
            int(payload.get("timeout_seconds") or 900))

    async def handle_qa_status(event, payload: dict) -> dict:
        return {"qa_agent": qa_id, "report": _load_reports().get(qa_id)}

    return {"run_qa": handle_run_qa, "qa_status": handle_qa_status}


for _qa_id in QA_AGENTS:
    for _intent, _handler in _qa_handlers(_qa_id).items():
        agent_mesh.on_ask(_qa_id, _intent, _handler)
logger.info("QA agents registered", qa_agents=list(QA_AGENTS))
