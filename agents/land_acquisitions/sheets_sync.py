"""Google Sheets handoff for the Land Acquisitions agent (gspread).

Tab 1 (offers tracking) gets new candidate rows inserted ABOVE the total
row so its SUM formulas keep covering the range. Tab 4 (Highlands mailing
pilot) is gated behind LAND_TAB4_SYNC_ENABLED=1 until the owner confirms
the layout. Tabs 2 and 3 are never written.
"""
import json
import os
import re
from pathlib import Path

from . import config
from .config import (NEXT_ACTION_N, STATUS_I_DEFAULT, STATUS_M_DEFAULT,
                     TAB1, TAB2, TAB3, TAB4, TAB4_COLUMNS, TAB4_STATUS_READY,
                     TOTAL_PREFIX)
from .geospatial_filter import format_highlands_parcel, normalize_parcel_id


class SheetsNotConfigured(Exception):
    pass


def _assert_writable(title: str) -> None:
    if title in (TAB2, TAB3):
        raise ValueError(f"tab {title!r} is read-only for this agent")


def open_spreadsheet():
    cred = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not cred:
        raise SheetsNotConfigured(
            "GOOGLE_SERVICE_ACCOUNT_JSON is not set")
    import gspread
    from google.oauth2.service_account import Credentials
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    if os.path.exists(cred):
        creds = Credentials.from_service_account_file(cred, scopes=scopes)
    else:
        creds = Credentials.from_service_account_info(
            json.loads(cred), scopes=scopes)
    gc = gspread.authorize(creds)
    return gc.open_by_key(config.spreadsheet_id())


def _norm_text(s: str) -> str:
    s = re.sub(r"[^\w\s]", " ", (s or "").upper())
    return re.sub(r"\s+", " ", s).strip()


def _norm_key(s: str) -> str:
    return normalize_parcel_id(s or "")


def _find_total_row(values) -> int:
    """1-based row index whose column A starts with the total prefix."""
    for i, row in enumerate(values, start=1):
        a = (row[0] if row else "").strip()
        if a.startswith(TOTAL_PREFIX) or a.startswith('סה"כ'):
            return i
    return -1


def sync_tab1(candidates, spreadsheet=None) -> dict:
    spreadsheet = spreadsheet or open_spreadsheet()
    _assert_writable(TAB1)
    ws = spreadsheet.worksheet(TAB1)
    values = ws.get_all_values()
    total_row = _find_total_row(values)
    if total_row < 0:
        raise ValueError(f"total row ({TOTAL_PREFIX}) not found in {TAB1}")

    existing_ids, existing_addrs = set(), set()
    for i, row in enumerate(values, start=1):
        if i == total_row:
            continue
        pid = _norm_key(row[2] if len(row) > 2 else "")
        addr = _norm_text(row[0] if row else "")
        if pid:
            existing_ids.add(pid)
        if addr:
            existing_addrs.add(addr)

    new_rows = []
    skipped = 0
    for cand in candidates:
        pid = _norm_key(str(cand.get("C_mls_parcel_id", "")))
        addr = _norm_text(str(cand.get("A_address", "")))
        if (pid and pid in existing_ids) or (addr and addr in existing_addrs):
            skipped += 1
            continue
        if pid:
            existing_ids.add(pid)
        if addr:
            existing_addrs.add(addr)
        new_rows.append(cand)

    warnings = []
    inserted = 0
    if new_rows:
        n = len(new_rows)
        r = total_row
        spreadsheet.batch_update({"requests": [{
            "insertDimension": {
                "range": {
                    "sheetId": ws.id,
                    "dimension": "ROWS",
                    "startIndex": r - 1,
                    "endIndex": r - 1 + n,
                },
                "inheritFromBefore": True,
            }}]})
        rows = []
        for j, cand in enumerate(new_rows):
            sheet_row = r + j
            rows.append(_tab1_row(cand, sheet_row))
        ws.update(range_name=f"A{r}:W{r + n - 1}", values=rows,
                  value_input_option="USER_ENTERED")
        inserted = n
        warnings.extend(_repair_total_formulas(ws, r + n - 1, r + n))

    return {"inserted": inserted, "skipped_duplicates": skipped,
            "total_row_before": total_row, "warnings": warnings}


def _tab1_row(cand: dict, sheet_row: int) -> list:
    def get(k, default=""):
        return cand.get(k, default)
    return [
        get("A_address"),
        get("B_city_state_zip"),
        get("C_mls_parcel_id"),
        get("D_lot_size"),
        get("E_asking_price"),
        get("F_our_offer"),
        get("G_counter_offer", ""),
        get("H_offer_date", ""),
        get("I_response_status", STATUS_I_DEFAULT),
        get("J_agent_details"),
        get("K_correspondence_summary", ""),
        get("L_dd_status"),
        get("M_city_utilities_status", STATUS_M_DEFAULT),
        get("N_next_action", NEXT_ACTION_N),
        get("O_email_link", ""),
        get("P_area_home_comps"),
        get("Q_tap_utilities_cost"),
        get("R_lot_fmv_cash"),
        get("S_target_buy_price"),
        get("T_target_sell_sf_price"),
        f"=T{sheet_row}-S{sheet_row}-1500",
        f"=IF(S{sheet_row}=0,0,U{sheet_row}/S{sheet_row})",
        get("W_valuation_source"),
    ]


_SUM_RE = re.compile(r"^=SUM\(([A-Z]+)(\d+):([A-Z]+)(\d+)\)$")


def _repair_total_formulas(ws, last_inserted_row: int,
                           new_total_row: int) -> list:
    """Extend =SUM(col a:col b) total formulas that stopped covering the
    freshly inserted rows. Returns warning strings."""
    warnings = []
    cells = ws.get(f"S{new_total_row}:U{new_total_row}",
                   value_render_option="FORMULA")
    row = cells[0] if cells else []
    for offset, col in enumerate(("S", "T", "U")):
        val = row[offset] if offset < len(row) else ""
        m = _SUM_RE.match(str(val).strip())
        if m and m.group(1) == col:
            end = int(m.group(4))
            if end < last_inserted_row:
                ws.update(
                    range_name=f"{col}{new_total_row}",
                    values=[[f"=SUM({col}{m.group(2)}:"
                             f"{col}{last_inserted_row})"]],
                    value_input_option="USER_ENTERED")
                warnings.append(
                    f"repaired {col} total: range ended at {end}, "
                    f"extended to {last_inserted_row}")
        elif not m:
            warnings.append(
                f"unexpected total formula in {col}{new_total_row}: "
                f"{val!r}; not repaired")
    return warnings


def sync_tab4(leads, spreadsheet=None) -> dict:
    if not config.tab4_sync_enabled():
        return {"status": "disabled",
                "reason": "LAND_TAB4_SYNC_ENABLED != 1", "inserted": 0}
    spreadsheet = spreadsheet or open_spreadsheet()
    _assert_writable(TAB4)
    ws = spreadsheet.worksheet(TAB4)

    col_b = ws.get("B9:B100000") or []
    existing_ids = set()
    last_filled = 8
    for i, row in enumerate(col_b, start=9):
        val = row[0] if row else ""
        pid = _norm_key(val)
        if pid:
            existing_ids.add(pid)
            last_filled = i
        elif str(val).strip():
            last_filled = i

    placeholder_b9 = bool(col_b) and str(col_b[0][0] if col_b[0] else "") \
        .startswith("C-25-36-29-")

    new_leads = []
    skipped = 0
    for lead in leads:
        ids = {_norm_key(p) for p in
               str(lead.get("all_parcels") or lead.get("par") or "")
               .split(";") if _norm_key(p)}
        if ids & existing_ids:
            skipped += 1
            continue
        existing_ids |= ids
        new_leads.append(lead)

    inserted = 0
    next_row = max(9, last_filled + 1)
    if placeholder_b9 and new_leads:
        first = new_leads.pop(0)
        ws.update(range_name=f"A9:M9",
                  values=[_tab4_row(first, 9)],
                  value_input_option="USER_ENTERED")
        inserted += 1
        next_row = 10
    if new_leads:
        rows = [_tab4_row(lead, next_row + j)
                for j, lead in enumerate(new_leads)]
        ws.update(range_name=f"A{next_row}:M{next_row + len(rows) - 1}",
                  values=rows, value_input_option="USER_ENTERED")
        inserted += len(rows)
    return {"status": "ok", "inserted": inserted,
            "skipped_duplicates": skipped}


def _tab4_row(lead: dict, row_num: int) -> list:
    par = lead.get("par") or str(
        lead.get("all_parcels", "")).split(";")[0]
    mailing = " ".join(str(lead.get(k, "")) for k in ("addr1", "addr2")).strip()
    csz = f"{lead.get('city', '')}, {lead.get('state', '')} " \
          f"{lead.get('zip', '')}".strip()
    return [
        row_num - 8,
        format_highlands_parcel(par),
        lead.get("owner", ""),
        mailing,
        csz,
        lead.get("nbr", ""),
        lead.get("parcel_count", 1),
        lead.get("all_parcels", par),
        lead.get("total_just_value", ""),
        lead.get("acres", ""),
        lead.get("fld_zone", ""),
        lead.get("slope_pct", ""),
        TAB4_STATUS_READY,
    ]
