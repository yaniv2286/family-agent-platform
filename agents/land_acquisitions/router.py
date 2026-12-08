"""FastAPI router for the Land Acquisitions agent (/api/land/*).

Parent/admin only. Jobs run in the background via asyncio.to_thread.
"""
import asyncio
import csv
import dataclasses
import os
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import config, finance, pipeline
from .geospatial_filter import format_highlands_parcel

router = APIRouter(prefix="/api/land", tags=["Land Acquisitions"])

_background_tasks = set()


def _require_parent_or_admin(request: Request):
    role = getattr(request.state, "role", None)
    if role not in ("admin", "parent"):
        raise HTTPException(403, detail="parent or admin role required")
    return role


class RunFilterBody(BaseModel):
    limit: Optional[int] = None


def _downloads() -> dict:
    out = config.output_dir()
    return {
        "highlands_clean": out / "highlands_pilot_nonsid_clean.csv",
        "highlands_audit": out / "highlands_pilot_nonsid_filter_audit.csv",
        "top5_summary": out / "FL_TOP5_COUNTIES_SUMMARY.md",
        "counties_ranked": out / "fl_counties_ranked.csv",
    }


@router.get("/status")
def status(_role=Depends(_require_parent_or_admin)):
    jobs = pipeline.load_state()
    active = pipeline._active_job["name"]
    for name, job in jobs.items():
        if isinstance(job, dict) and job.get("status") == "running" \
                and name != active:
            job["status"] = "interrupted"
    downloads = {name: path.exists()
                 for name, path in _downloads().items()}
    return {
        "jobs": jobs,
        "sheets_configured": bool(os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")),
        "tab4_enabled": config.tab4_sync_enabled(),
        "openai_configured": bool(os.getenv("OPENAI_API_KEY")),
        "downloads": downloads,
        "listings_inbox": (config.land_data_dir()
                           / "listings_inbox.csv").exists(),
        "fdor_dir": (config.land_data_dir() / "fdor").is_dir(),
    }


async def _launch(fn, wait: bool):
    if pipeline._active_job["name"] is not None:
        raise HTTPException(409, detail="a land job is already running")
    if wait:
        result = await asyncio.to_thread(fn)
        if isinstance(result, dict) and result.get("status") == "busy":
            raise HTTPException(409, detail="a land job is already running")
        return result
    task = asyncio.create_task(asyncio.to_thread(fn))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return {"status": "started"}


@router.post("/run-highlands-filter")
async def run_filter(body: Optional[RunFilterBody] = None, wait: bool = False,
                     _role=Depends(_require_parent_or_admin)):
    limit = body.limit if body else None
    return await _launch(
        lambda: pipeline.run_highlands_filter_job(limit=limit), wait)


@router.post("/scan-fl-counties")
async def scan_counties(wait: bool = False,
                        _role=Depends(_require_parent_or_admin)):
    return await _launch(pipeline.run_county_scan_job, wait)


@router.post("/sync-sheets")
async def sync_sheets(wait: bool = False,
                      _role=Depends(_require_parent_or_admin)):
    return await _launch(pipeline.run_sheets_sync_job, wait)


@router.post("/run-nightly")
async def run_nightly(wait: bool = False,
                      _role=Depends(_require_parent_or_admin)):
    return await _launch(pipeline.run_nightly, wait)


@router.get("/download/{name}")
def download(name: str, _role=Depends(_require_parent_or_admin)):
    path = _downloads().get(name)
    if path is None:
        raise HTTPException(404, detail="unknown download")
    if not path.exists():
        raise HTTPException(404, detail="file not generated yet")
    return FileResponse(str(path), filename=path.name)


# --- read-only data endpoints for the standalone /land page ---------------

def _num(v):
    try:
        return float(str(v).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


def _read_csv_rows(path: Path) -> list:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        return list(csv.DictReader(f))


def _parcel_row(row: dict, clean: bool) -> dict:
    unverified_raw = row.get("unverified", "") or ""
    first_seg, _, detail = unverified_raw.partition(" | ")
    unverified = [s for s in first_seg.split(";") if s.strip()] \
        if first_seg.strip() else []
    reasons = [s for s in (row.get("reasons", "") or "").split(";")
               if s.strip()]
    out = {
        "par": row.get("par", ""),
        "par_display": format_highlands_parcel(row.get("par", "")),
        "owner": row.get("owner", ""),
        "nbr": row.get("nbr", ""),
        "city": row.get("city", ""),
        "state": row.get("state", ""),
        "zip": row.get("zip", ""),
        "just": _num(row.get("just")) or 0.0,
        "acres": _num(row.get("acres")),
        "fld_zone": row.get("fld_zone", "") or "",
        "wetland_type": row.get("wetland_type", "") or "",
        "slope_pct": _num(row.get("slope_pct")),
        "situs_address": row.get("situs_address", "") or "",
        "status": row.get("status", "") or "PASS",
        "reasons": reasons,
        "unverified": unverified,
        "unverified_detail": detail.strip(),
        "lat": _num(row.get("lat")),
        "lng": _num(row.get("lng")),
        "addr1": row.get("addr1", "") or "",
        "addr2": row.get("addr2", "") or "",
    }
    if clean:
        out["parcel_count"] = int(_num(row.get("parcel_count")) or 1)
        out["all_parcels"] = row.get("all_parcels", "") or ""
        out["total_just_value"] = _num(row.get("total_just_value")) or 0.0
    return out


@router.get("/parcels")
def parcels(source: str = "audit", _role=Depends(_require_parent_or_admin)):
    out_dir = config.output_dir()
    if source == "clean":
        path = out_dir / "highlands_pilot_nonsid_clean.csv"
    else:
        source = "audit"
        path = out_dir / "highlands_pilot_nonsid_filter_audit.csv"
    if not path.exists():
        return {"file": None, "rows": [],
                "counts": {"total": 0, "pass": 0, "rejected": 0,
                           "unverified": 0}}
    clean = source == "clean"
    rows = [_parcel_row(r, clean) for r in _read_csv_rows(path)]
    counts = {"total": len(rows), "pass": 0, "rejected": 0, "unverified": 0}
    for r in rows:
        if r["status"] == "PASS":
            counts["pass"] += 1
        elif r["status"] == "UNVERIFIED":
            counts["unverified"] += 1
        else:
            counts["rejected"] += 1
    return {"file": path.name, "rows": rows, "counts": counts}


@router.get("/counties")
def counties(_role=Depends(_require_parent_or_admin)):
    path = config.output_dir() / "fl_counties_ranked.csv"
    if not path.exists():
        return {"file": None, "rows": []}
    rows = []
    for r in _read_csv_rows(path):
        rows.append({
            "co_no": int(_num(r.get("co_no")) or 0),
            "county": r.get("county", ""),
            "active_vacant_supply": int(
                _num(r.get("active_vacant_supply")) or 0),
            "monthly_qualified_sales": _num(
                r.get("monthly_qualified_sales")) or 0.0,
            "sell_through_pct": _num(r.get("sell_through_pct")) or 0.0,
            "flips_since_2023": int(_num(r.get("flips_since_2023")) or 0),
            "median_buy": _num(r.get("median_buy")) or 0.0,
            "median_sell": _num(r.get("median_sell")) or 0.0,
            "median_gross_profit": _num(r.get("median_gross_profit")) or 0.0,
            "sid_cdd_risk_pct": _num(r.get("sid_cdd_risk_pct")) or 0.0,
            "sid_cdd_risk_flag": str(
                r.get("sid_cdd_risk_flag", "")).strip().lower()
                in ("true", "1", "yes"),
            "score": _num(r.get("score")) or 0.0,
        })
    return {"file": path.name, "rows": rows}


@router.get("/config")
def land_config(_role=Depends(_require_parent_or_admin)):
    seed_dir = config.SEED_DIR
    seed_files = sorted(p.name for p in seed_dir.glob("*.csv")) \
        if seed_dir.is_dir() else []
    seed_rows = 0
    pilot = seed_dir / "highlands_mail_pilot_nonsid_400.csv"
    if pilot.exists():
        with open(pilot, newline="", encoding="utf-8",
                  errors="replace") as f:
            seed_rows = max(0, sum(1 for _ in f) - 1)
    return {
        "buy_box": dataclasses.asdict(config.BuyBox()),
        "finance": {
            "min_down_pct": finance.MIN_DOWN_PCT,
            "default_down_pct": 0.30,
            "annual_rate": 0.105,
            "term_months_range": [36, 60],
            "firpta_rate": finance.FIRPTA_RATE,
            "sf_price_premium": finance.sf_price_premium(),
        },
        "flood_veto_zones": sorted(config.FLOOD_VETO_ZONES),
        "buy_box_overrides": sorted(config.COUNTY_BUY_BOX.keys()),
        "flags": {
            "sheets_configured": bool(os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")),
            "tab4_enabled": config.tab4_sync_enabled(),
            "openai_configured": bool(os.getenv("OPENAI_API_KEY")),
            "nightly_enabled": os.getenv("LAND_NIGHTLY_ENABLED", "1") != "0",
            "nightly_hour_utc": int(os.getenv("LAND_NIGHTLY_HOUR_UTC", "5")),
            "filter_budget_min": float(
                os.getenv("LAND_NIGHTLY_FILTER_BUDGET_MIN", "15")),
        },
        "inputs": {
            "listings_inbox": (config.land_data_dir()
                               / "listings_inbox.csv").exists(),
            "fdor_dir": (config.land_data_dir() / "fdor").is_dir(),
            "seed_rows_pilot400": seed_rows,
            "seed_files": seed_files,
        },
    }


@router.get("/listings")
def listings(_role=Depends(_require_parent_or_admin)):
    path = config.output_dir() / "listings_audit.csv"
    if not path.exists():
        return {"file": None, "rows": []}
    rows = []
    for r in _read_csv_rows(path):
        rows.append({
            "address": r.get("address", "") or "",
            "city_state_zip": r.get("city_state_zip", "") or "",
            "county": r.get("county", "") or "",
            "acres": _num(r.get("acres")),
            "asking_price": _num(r.get("asking_price")),
            "lot_fmv": _num(r.get("lot_fmv")),
            "offer": _num(r.get("offer")),
            "final_status": r.get("final_status", "") or "",
            "reasons": [s for s in (r.get("reasons", "") or "").split(";")
                        if s.strip()],
            "llm_flags": [s for s in (r.get("llm_flags", "") or "").split(";")
                          if s.strip()],
        })
    return {"file": path.name, "rows": rows}
