"""Job orchestration for the Land Acquisitions agent.

All work is synchronous; router/scheduler wrap these in asyncio.to_thread.
State lives in <LAND_DATA_DIR>/state.json, written atomically.
"""
import csv
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import config, fl_county_scanner, geospatial_filter, sheets_sync
from .finance import compute_offer, target_sf_price
from .geospatial_filter import (GisCache, GisClient, check_listing_buy_box,
                                evaluate_parcel, run_highlands_filter)
from .llm_notes import analyze_listing_notes
from .sheets_sync import SheetsNotConfigured, sync_tab1, sync_tab4

_lock = threading.Lock()
_active_job = {"name": None}

LISTINGS_HEADER = (
    "address,city_state_zip,parcel_id,mls_id,county,acres,asking_price,"
    "agent_details,listing_notes,hoa_annual,sid_cdd_mandatory,"
    "sid_cdd_annual,tap_septic_cost,paved_road,power_at_street,"
    "median_home_value_half_mile,land_bank_on_block,lot_fmv,"
    "area_home_comps,valuation_source"
)


def _state_path() -> Path:
    return config.land_data_dir() / "state.json"


def _candidates_path() -> Path:
    return config.land_data_dir() / "tab1_candidates.json"


def load_state() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


def _set_job(name: str, **fields) -> None:
    state = load_state()
    job = state.get(name, {})
    job.update(fields)
    state[name] = job
    _save_state(state)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class _JobGuard:
    def __init__(self, name):
        self.name = name
        self.acquired = False

    def __enter__(self):
        self.acquired = _lock.acquire(blocking=False)
        if self.acquired:
            _active_job["name"] = self.name
            _set_job(self.name, status="running", started_at=_now(),
                     finished_at=None, error=None)
        return self

    def __exit__(self, *exc):
        if self.acquired:
            _active_job["name"] = None
            _lock.release()
        return False


def _run_job(name: str, fn):
    with _JobGuard(name) as guard:
        if not guard.acquired:
            return {"status": "busy"}
        try:
            result = fn()
            result_status = (result.get("status") if isinstance(result, dict)
                             else None)
            job_status = {"skipped": "skipped", "error": "error"}.get(
                result_status, "ok")
            _set_job(name, status=job_status, finished_at=_now(),
                     counts=result,
                     error=result.get("error") if result_status == "error"
                     else None)
            return result
        except Exception as e:  # noqa: BLE001
            _set_job(name, status="error", finished_at=_now(),
                     error=str(e))
            raise


def run_highlands_filter_job(limit=None, time_budget_s=None) -> dict:
    def work():
        return run_highlands_filter(limit=limit,
                                    time_budget_s=time_budget_s)
    return _run_job("highlands_filter", work)


def _fdor_fingerprint() -> str:
    fdor = config.land_data_dir() / "fdor"
    if not fdor.is_dir():
        return ""
    parts = []
    for p in sorted(fdor.iterdir()):
        st = p.stat()
        parts.append(f"{p.name}:{st.st_mtime}:{st.st_size}")
    return "|".join(parts)


def _county_scan_work(force: bool = False) -> dict:
    fp = _fdor_fingerprint()
    if not force:
        prev = load_state().get("county_scan", {})
        if (prev.get("status") == "ok"
                and prev.get("fdor_fingerprint") == fp):
            return {"status": "skipped", "reason": "fdor inputs unchanged"}
    result = fl_county_scanner.run_county_scan()
    result["fdor_fingerprint"] = fp
    return result


def run_county_scan_job(force: bool = False) -> dict:
    return _run_job("county_scan", lambda: _county_scan_work(force))


def _process_listings(client: GisClient = None,
                      cache: GisCache = None) -> dict:
    inbox = config.land_data_dir() / "listings_inbox.csv"
    out_dir = config.output_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    audit_path = out_dir / "listings_audit.csv"

    candidates = []
    audit_rows = []
    counts = {"listings": 0, "passed": 0, "rejected": 0, "unverified": 0,
              "held_red_flag": 0}

    if not inbox.exists():
        _candidates_path().parent.mkdir(parents=True, exist_ok=True)
        _candidates_path().write_text("[]", encoding="utf-8")
        with open(audit_path, "w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=["address", "status"]).writeheader()
        counts["audit_csv"] = str(audit_path)
        return counts

    client = client or GisClient()
    if cache is None:
        cache = GisCache(config.gis_cache_db_path())

    with open(inbox, newline="", encoding="utf-8") as f:
        listings = list(csv.DictReader(f))

    for listing in listings:
        counts["listings"] += 1
        county = (listing.get("county") or "highlands").strip().lower()
        box = config.get_buy_box(county)
        status, reasons, unverified = check_listing_buy_box(listing, box)
        llm_flags, dd_summary = [], ""
        verdict = None
        offer = None

        if status == "PASS":
            pid = (listing.get("parcel_id") or "").strip()
            if not pid:
                status = "UNVERIFIED"
                unverified.append("parcel_id")
            else:
                verdict = evaluate_parcel(county, pid, client, cache, box)
                status = verdict.status
                reasons.extend(verdict.reasons)
                unverified.extend(verdict.unverified)

        if status == "PASS":
            notes = analyze_listing_notes(listing)
            dd_summary = notes["dd_summary_he"]
            if notes["red_flags"]:
                status = "HELD_RED_FLAG"
                llm_flags = notes["red_flags"]

        if status == "PASS":
            fmv = float(str(listing["lot_fmv"]).replace(",", ""))
            asking = float(str(listing["asking_price"]).replace(",", ""))
            off = compute_offer(fmv, asking, box)
            offer = off.offer
            acres = float(str(listing["acres"]).replace(",", ""))
            candidates.append({
                "A_address": listing.get("address", ""),
                "B_city_state_zip": listing.get("city_state_zip", ""),
                "C_mls_parcel_id": listing.get("mls_id")
                or listing.get("parcel_id", ""),
                "D_lot_size": f"{acres:.2f} ac",
                "E_asking_price": asking,
                "F_our_offer": offer,
                "J_agent_details": listing.get("agent_details", ""),
                "L_dd_status": dd_summary,
                "P_area_home_comps": listing.get("area_home_comps", ""),
                "Q_tap_utilities_cost": listing.get("tap_septic_cost", ""),
                "R_lot_fmv_cash": fmv,
                "S_target_buy_price": offer,
                "T_target_sell_sf_price": target_sf_price(fmv),
                "W_valuation_source": listing.get("valuation_source", ""),
            })
            counts["passed"] += 1
        elif status == "REJECTED":
            counts["rejected"] += 1
        elif status == "HELD_RED_FLAG":
            counts["held_red_flag"] += 1
        else:
            status = "UNVERIFIED" if status == "PASS" else status
            counts["unverified"] += 1

        audit = dict(listing)
        audit.update({
            "final_status": status,
            "reasons": ";".join(reasons),
            "unverified": ";".join(unverified),
            "llm_flags": ";".join(llm_flags),
            "offer": offer if offer is not None else "",
        })
        audit_rows.append(audit)

    with open(audit_path, "w", newline="", encoding="utf-8") as f:
        fields = list(audit_rows[0].keys()) if audit_rows else LISTINGS_HEADER.split(",")
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(audit_rows)

    _candidates_path().write_text(
        json.dumps(candidates, ensure_ascii=False, indent=2),
        encoding="utf-8")
    counts["candidates"] = len(candidates)
    counts["audit_csv"] = str(audit_path)
    return counts


def _load_candidates() -> list:
    try:
        return json.loads(_candidates_path().read_text(encoding="utf-8"))
    except Exception:
        return []


def _load_tab4_leads() -> list:
    clean = config.output_dir() / "highlands_pilot_nonsid_clean.csv"
    if not clean.exists():
        return []
    with open(clean, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _sheets_sync_work() -> dict:
    candidates = _load_candidates()
    leads = _load_tab4_leads()
    try:
        spreadsheet = sheets_sync.open_spreadsheet()
    except SheetsNotConfigured as e:
        return {"status": "skipped", "reason": str(e),
                "tab1": None, "tab4": None}
    tab1 = sync_tab1(candidates, spreadsheet=spreadsheet)
    tab4 = sync_tab4(leads, spreadsheet=spreadsheet)
    return {"status": "ok", "tab1": tab1, "tab4": tab4}


def run_sheets_sync_job() -> dict:
    return _run_job("sheets_sync", _sheets_sync_work)


def run_nightly() -> dict:
    def work():
        filter_budget = (
            float(os.getenv("LAND_NIGHTLY_FILTER_BUDGET_MIN", "15")) * 60)
        stages = [
            ("highlands_filter",
             lambda: run_highlands_filter(time_budget_s=filter_budget)),
            ("listings", _process_listings),
            ("county_scan", _county_scan_work),
            ("sheets_sync", _sheets_sync_work),
        ]
        result = {}
        failed = []
        for stage_name, fn in stages:
            _set_job(stage_name, status="running", started_at=_now(),
                     finished_at=None, error=None)
            try:
                stage_result = fn()
                stage_status = (stage_result.get("status")
                                if isinstance(stage_result, dict) else None)
                _set_job(
                    stage_name,
                    status="skipped" if stage_status == "skipped" else "ok",
                    finished_at=_now(), counts=stage_result)
                result[stage_name] = stage_result
            except Exception as e:  # noqa: BLE001 - later stages still run
                _set_job(stage_name, status="error", finished_at=_now(),
                         error=str(e))
                result[stage_name] = {"status": "error", "error": str(e)}
                failed.append(stage_name)
        if failed:
            result["status"] = "error"
            result["error"] = "failed stages: " + ",".join(failed)
        else:
            result["status"] = "ok"
        return result
    return _run_job("nightly", work)
