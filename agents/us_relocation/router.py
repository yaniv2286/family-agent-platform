"""FastAPI router and mesh registration for Relocate USA."""
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request

from agent_mesh import agent_mesh

from . import service
from .config import AGENT_ID

router = APIRouter(prefix="/api/relocation", tags=["us-relocation"])


def _require_parent_or_admin(request: Request) -> None:
    role = getattr(request.state, "role", None)
    if role not in {"admin", "parent"}:
        raise HTTPException(status_code=403, detail="Admin or parent role required")


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (ValueError, RuntimeError)):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


@router.get("/status")
async def relocation_status(request: Request):
    _require_parent_or_admin(request)
    return await service.status()


@router.get("/jobs")
async def relocation_jobs(request: Request, status: Optional[str] = Query(None), limit: int = Query(300, ge=1, le=1000)):
    _require_parent_or_admin(request)
    return {"jobs": await service.list_jobs(status=status, limit=limit)}


@router.get("/jobs/{job_id}")
async def relocation_job(request: Request, job_id: int):
    _require_parent_or_admin(request)
    job = await service.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    return job


@router.get("/applications")
async def relocation_applications(request: Request, limit: int = Query(300, ge=1, le=1000)):
    _require_parent_or_admin(request)
    return {"applications": await service.list_applications(limit=limit)}


@router.get("/emails")
async def relocation_emails(request: Request, limit: int = Query(200, ge=1, le=500)):
    _require_parent_or_admin(request)
    return {"emails": await service.list_emails(limit=limit)}


@router.post("/run-scan")
async def run_scan(request: Request):
    _require_parent_or_admin(request)
    return await service.run_job_scan()


@router.post("/run-gmail")
async def run_gmail(request: Request):
    _require_parent_or_admin(request)
    return await service.run_gmail_poll()


@router.post("/jobs/{job_id}/eligible")
async def mark_eligible(request: Request, job_id: int):
    _require_parent_or_admin(request)
    try:
        return await service.mark_job_eligible(job_id)
    except Exception as exc:
        raise _error(exc) from exc


@router.post("/jobs/{job_id}/reject")
async def reject_job(request: Request, job_id: int):
    _require_parent_or_admin(request)
    try:
        return await service.reject_job(job_id, "rejected from dashboard")
    except Exception as exc:
        raise _error(exc) from exc


@router.post("/jobs/{job_id}/approve")
async def approve_job(request: Request, job_id: int):
    _require_parent_or_admin(request)
    try:
        return await service.approve_job(job_id, approval_mode="single")
    except Exception as exc:
        raise _error(exc) from exc


@router.post("/submit-all")
async def submit_all(request: Request, channel: str = Query("api")):
    _require_parent_or_admin(request)
    return await service.create_submit_all_batch(channel=channel)


@router.post("/batches/{batch_id}/execute")
async def execute_batch(request: Request, batch_id: int):
    _require_parent_or_admin(request)
    try:
        return await service.execute_batch(batch_id)
    except Exception as exc:
        raise _error(exc) from exc


@router.post("/emails/{email_event_id}/draft")
async def create_email_draft(request: Request, email_event_id: int):
    _require_parent_or_admin(request)
    try:
        return await service.create_draft_for_email(email_event_id)
    except Exception as exc:
        raise _error(exc) from exc


async def _mesh_status(**kwargs):
    return await service.status()


async def _mesh_run_scan(**kwargs):
    return await service.run_job_scan()


async def _mesh_run_gmail(**kwargs):
    return await service.run_gmail_poll()


async def _mesh_telegram(payload=None, **kwargs):
    payload = payload or {}
    result = await service.handle_telegram_command(payload.get("text") or "")
    return {"handled": result.get("status") != "unknown_command", "result": result}


agent_mesh.on_ask(AGENT_ID, "relocation.status", _mesh_status)
agent_mesh.on_ask(AGENT_ID, "relocation.run_scan", _mesh_run_scan)
agent_mesh.on_ask(AGENT_ID, "relocation.run_gmail", _mesh_run_gmail)
agent_mesh.on_ask(AGENT_ID, "relocation.telegram", _mesh_telegram)
