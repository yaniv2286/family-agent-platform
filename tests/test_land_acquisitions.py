"""Land Acquisitions agent tests — fully mocked (no network, no real sleep)."""
import csv
import json
from unittest.mock import MagicMock

import pytest
import requests

from agents.land_acquisitions import config, finance, geospatial_filter as gf
from agents.land_acquisitions import fl_county_scanner as scan
from agents.land_acquisitions import llm_notes, pipeline, sheets_sync

PAR = "C21362914021500250"


@pytest.fixture(autouse=True)
def _land_env(monkeypatch, tmp_path):
    monkeypatch.setenv("LAND_DATA_DIR", str(tmp_path / "land"))
    monkeypatch.setenv("LAND_GIS_CACHE_DB", str(tmp_path / "gis_cache.db"))
    monkeypatch.setenv("LAND_OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_JSON", raising=False)
    monkeypatch.delenv("LAND_TAB4_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(llm_notes, "_client", None)
    return tmp_path


class FakeResp:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


class FakeSession:
    """requests-like session routing by URL substring."""

    def __init__(self):
        self.calls = []
        self.handlers = {}

    def on(self, url_part, fn):
        self.handlers[url_part] = fn

    def _handle(self, method, url, params):
        self.calls.append((method, url, dict(params)))
        for key, fn in self.handlers.items():
            if key in url:
                payload = fn(params)
                if isinstance(payload, Exception):
                    raise payload
                return FakeResp(payload)
        return FakeResp({"features": []})

    def get(self, url, params=None, timeout=None, headers=None):
        return self._handle("GET", url, params or {})

    def post(self, url, data=None, timeout=None, headers=None):
        return self._handle("POST", url, data or {})

    def count(self, url_part):
        return sum(1 for _, u, _ in self.calls if url_part in u)


def parcel_handler(lat=27.0, lng=-81.0, sqft=10890.0):
    def fn(params):
        where = params.get("where", "")
        feats = []
        for pid in __import__("re").findall(r"'([^']+)'", where):
            feats.append({
                "attributes": {"PARCEL_ID": pid, "LND_SQFOOT": sqft,
                               "PHY_ADDR1": "1 MAIN ST", "PHY_CITY": "SEBRING",
                               "PHY_ZIPCD": "33870", "DOR_UC": "000",
                               "JV": 15000},
                "centroid": {"x": lng, "y": lat}})
        return {"features": feats}
    return fn


def fema_handler(zone="X", sfha="F"):
    def fn(params):
        return {"features": [{"attributes": {
            "FLD_ZONE": zone, "ZONE_SUBTY": "", "SFHA_TF": sfha}}]}
    return fn


def wetland_handler(hit=False):
    def fn(params):
        if not hit:
            return {"features": []}
        return {"features": [{"attributes": {
            "WETLAND_TYPE": "Freshwater Forested/Shrub Wetland",
            "ATTRIBUTE": "PFO1A"}}]}
    return fn


def epqs_flat(params):
    return {"value": "10.0"}


def epqs_steep(params):
    x = float(params.get("x", 0))
    return {"value": str(10.0 + (x + 81.0) * 100000.0)}


def make_client(session, sleeps=None):
    sleeps = sleeps if sleeps is not None else []
    return gf.GisClient(session=session, sleep=sleeps.append,
                        min_interval=0, retries=3, backoff=1.0), sleeps


def base_session(**kw):
    s = FakeSession()
    s.on("Florida_Statewide_Cadastral", kw.get("parcel", parcel_handler()))
    s.on("hazards.fema.gov", kw.get("fema", fema_handler("X")))
    s.on("USA_Flood_Hazard", kw.get("mirror", fema_handler("X")))
    s.on("wetlandsmapservice", kw.get("wetland", wetland_handler(False)))
    s.on("epqs.nationalmap.gov", kw.get("epqs", epqs_flat))
    return s


def tmp_cache(tmp_path, name="c.db"):
    return gf.GisCache(tmp_path / name)


# --- 1. flood / wetland vetoes ------------------------------------------

def test_flood_veto_skips_epqs(tmp_path):
    s = base_session(fema=fema_handler("AE"))
    client, _ = make_client(s)
    cache = tmp_cache(tmp_path)
    v = gf.evaluate_parcel("highlands", PAR, client, cache, config.BuyBox())
    assert v.status == "REJECTED" and "flood" in v.reasons
    assert s.count("epqs.nationalmap.gov") == 0
    cache.close()


def test_wetland_veto_skips_epqs(tmp_path):
    s = base_session(fema=fema_handler("X"), wetland=wetland_handler(True))
    client, _ = make_client(s)
    cache = tmp_cache(tmp_path)
    v = gf.evaluate_parcel("highlands", PAR, client, cache, config.BuyBox())
    assert v.status == "REJECTED" and "wetland" in v.reasons
    assert s.count("epqs.nationalmap.gov") == 0
    cache.close()


def test_sfha_veto(tmp_path):
    s = base_session(fema=fema_handler("X", sfha="T"))
    client, _ = make_client(s)
    v = gf.evaluate_parcel("highlands", PAR, client, tmp_cache(tmp_path),
                           config.BuyBox())
    assert v.status == "REJECTED" and "flood" in v.reasons


# --- 2. slope ------------------------------------------------------------

def test_slope_reject_and_pass(tmp_path):
    s = base_session(epqs=epqs_steep)
    client, _ = make_client(s)
    v = gf.evaluate_parcel("highlands", PAR, client, tmp_cache(tmp_path),
                           config.BuyBox())
    assert v.status == "REJECTED" and "slope" in v.reasons
    assert v.slope_pct > 15

    s2 = base_session(epqs=epqs_flat)
    client2, _ = make_client(s2)
    v2 = gf.evaluate_parcel("highlands", PAR, client2,
                            tmp_cache(tmp_path, "c2.db"),
                            config.BuyBox())
    assert v2.status == "PASS"
    assert v2.slope_pct == pytest.approx(0.0)


# --- 3. FEMA fallback / breaker / failures --------------------------------

def test_fema_fallback_and_breaker(tmp_path):
    def dead(params):
        return requests.ConnectionError("tls reset")
    s = base_session(fema=dead, mirror=fema_handler("X"))
    client, sleeps = make_client(s)
    cache = tmp_cache(tmp_path)
    v = gf.evaluate_parcel("highlands", PAR, client, cache, config.BuyBox())
    assert v.flood_source == "esri_nfhl_mirror"
    assert s.count("hazards.fema.gov") == 3
    assert s.count("USA_Flood_Hazard") == 1
    # backoff sleeps 1,2,4 through the injected sleep (epqs spacing off)
    assert sleeps[:3] == [1.0, 2.0, 4.0]
    # circuit breaker: next parcel never touches the primary
    v2 = gf.evaluate_parcel("highlands", "C14372920026200110", client,
                            cache, config.BuyBox())
    assert v2.flood_source == "esri_nfhl_mirror"
    assert s.count("hazards.fema.gov") == 3
    cache.close()


def test_fema_all_fail_unverified(tmp_path):
    def dead(params):
        return requests.ConnectionError("down")
    s = base_session(fema=dead, mirror=dead)
    client, _ = make_client(s)
    v = gf.evaluate_parcel("highlands", PAR, client, tmp_cache(tmp_path),
                           config.BuyBox())
    assert v.status == "UNVERIFIED" and "flood" in v.unverified


# --- 4. cache -------------------------------------------------------------

def test_cache_hits_and_no_caching_failures(tmp_path):
    s = base_session()
    client, _ = make_client(s)
    cache = tmp_cache(tmp_path)
    v1 = gf.evaluate_parcel("highlands", PAR, client, cache, config.BuyBox())
    assert v1.status == "PASS"
    calls_after_first = len(s.calls)
    v2 = gf.evaluate_parcel("highlands", PAR, client, cache, config.BuyBox())
    assert v2.status == "PASS"
    assert len(s.calls) == calls_after_first  # zero new HTTP calls

    # failures are not cached: kill FEMA, get UNVERIFIED, then fix and retry
    def dead(params):
        return requests.ConnectionError("x")
    s2 = base_session(fema=dead, mirror=dead)
    client2, _ = make_client(s2)
    cache2 = tmp_cache(tmp_path, "c2.db")
    v3 = gf.evaluate_parcel("highlands", PAR, client2, cache2,
                            config.BuyBox())
    assert v3.status == "UNVERIFIED"
    s2.on("hazards.fema.gov", fema_handler("X"))
    s2.on("USA_Flood_Hazard", fema_handler("X"))
    v4 = gf.evaluate_parcel("highlands", PAR, client2, cache2,
                            config.BuyBox())
    assert v4.status == "PASS"
    cache.close(); cache2.close()


# --- 5. parcel id helpers --------------------------------------------------

def test_normalize_and_format_parcel():
    assert gf.normalize_parcel_id("c-21-36-29-140-2150-0250") == \
        "C21362914021500250"
    assert gf.format_highlands_parcel("C21362914021500250") == \
        "C-21-36-29-140-2150-0250"
    assert gf.format_highlands_parcel("SHORT") == "SHORT"


# --- 6. owner dedup ---------------------------------------------------------

def _row(par, owner, addr1, addr2, city, state, zipc, just):
    return {"par": par, "owner": owner, "addr1": addr1, "addr2": addr2,
            "city": city, "state": state, "zip": zipc, "just": just}


def test_dedupe_owners():
    rows = [
        _row("P1", "SANTIAGO ANGEL LAHOZ +", "C/O LEONOR",
             "2107 CALLE DRAMA", "PONCE", "PR", "00718-1700", "12000"),
        _row("P2", "SANTIAGO ANGEL LAHOZ", "C/O LEONOR",
             "2107 CALLE DRAMA", "PONCE", "PR", "00718", "24000"),
        _row("P3", "ABC LLC", "1 AGENT RD", "", "MIAMI", "FL", "33101",
             "5000"),
        _row("P4", "XYZ HOLDINGS LLC", "1 AGENT RD", "", "MIAMI", "FL",
             "33101", "7000"),
        _row("P5", "SANTIAGO ANGEL LAHOZ", "9 OTHER ST", "", "ORLANDO",
             "FL", "32801", "8000"),
    ]
    out = gf.dedupe_owners(rows)
    assert len(out) == 4
    first = out[0]
    assert first["parcel_count"] == 2
    assert first["all_parcels"] == "P1;P2"
    assert first["total_just_value"] == 36000
    # distinct LLCs at the same registered-agent address stay separate
    llc_rows = [r for r in out if r["addr1"] == "1 AGENT RD"]
    assert len(llc_rows) == 2
    # same name, different address stays separate
    other = [r for r in out if r["par"] == "P5"]
    assert len(other) == 1 and other[0]["parcel_count"] == 1


# --- 7. finance -------------------------------------------------------------

def test_compute_offer():
    box = config.BuyBox()
    r = finance.compute_offer(16000, 10000, box)
    assert r.ok and r.offer == 5600
    # asking above max
    assert not finance.compute_offer(16000, 12001, box).ok
    # fmv out of range
    assert not finance.compute_offer(11000, 9000, box).ok
    assert not finance.compute_offer(21000, 9000, box).ok
    # clamp to offer_max: fmv 20000 * .35 = 7000 -> 6500, still >=25% of fmv?
    r2 = finance.compute_offer(20000, 9000, box)
    assert r2.ok and r2.offer == 6500
    # clamp to offer_min when target below it but pct range blocks
    r3 = finance.compute_offer(12000, 9000, box)
    assert r3.ok and r3.offer == 4200


def test_seller_finance_exit():
    with pytest.raises(ValueError):
        finance.seller_finance_exit(20000, down_pct=0.20)
    with pytest.raises(ValueError):
        finance.seller_finance_exit(20000, down_pct=0.30, term_months=12)
    ok = finance.seller_finance_exit(20000, down_pct=0.25)
    assert ok["down_payment"] == 5000
    d = finance.seller_finance_exit(20000)
    assert d["down_payment"] == 6000 and d["financed"] == 14000
    r = 0.105 / 12
    expected_pmt = 14000 * r / (1 - (1 + r) ** -48)
    assert d["monthly_payment"] == pytest.approx(expected_pmt, rel=1e-9)
    assert d["firpta_withholding"] == 3000 and d["firpta_covered"]
    assert finance.enforce_down_payment_floor(0.10) == 0.25
    assert finance.enforce_down_payment_floor(0.40) == 0.40


# --- 8. listing buy box -------------------------------------------------------

def good_listing():
    return {"acres": "0.25", "hoa_annual": "100",
            "sid_cdd_mandatory": "N", "sid_cdd_annual": "",
            "tap_septic_cost": "2000", "paved_road": "Y",
            "power_at_street": "Y",
            "median_home_value_half_mile": "150000",
            "land_bank_on_block": "N", "asking_price": "10000",
            "lot_fmv": "16000", "address": "1 MAIN",
            "listing_notes": "quiet lot"}


def test_listing_buy_box_vetoes():
    box = config.BuyBox()
    assert gf.check_listing_buy_box(good_listing(), box)[0] == "PASS"

    cases = [
        ({"acres": "0.60"}, "lot_size"),
        ({"hoa_annual": "200"}, "hoa"),
        ({"sid_cdd_mandatory": "Y"}, "sid_unpriced"),
        ({"tap_septic_cost": "3500"}, "tap_septic"),
        ({"paved_road": "N"}, "paved_road"),
        ({"power_at_street": "N"}, "power"),
        ({"median_home_value_half_mile": "120000"}, "median_home_value"),
        ({"land_bank_on_block": "Y"}, "land_bank"),
        ({"asking_price": "13000"}, "asking_above_max"),
    ]
    for patch, code in cases:
        l = good_listing()
        l.update(patch)
        status, reasons, _ = gf.check_listing_buy_box(l, box)
        assert status == "REJECTED" and code in reasons, (patch, reasons)

    # unknown input -> UNVERIFIED
    l = good_listing()
    l["paved_road"] = ""
    status, reasons, unver = gf.check_listing_buy_box(l, box)
    assert status == "UNVERIFIED" and "paved_road" in unver

    # Sun 'n Lake unpriced SID
    l = good_listing()
    l["listing_notes"] = "Located in Sun n Lake of Sebring"
    status, reasons, _ = gf.check_listing_buy_box(l, box)
    assert status == "REJECTED" and "sid_unpriced" in reasons
    assert any("Sun 'n Lake SID" in r for r in reasons)


# --- 9. sheets tab 1 -----------------------------------------------------------

def _mock_sheet(existing_rows):
    ws = MagicMock()
    ws.id = 42
    ws.get_all_values.return_value = existing_rows
    ws.updates = []

    def _update(range_name=None, values=None, value_input_option=None, **kw):
        ws.updates.append((range_name, values, value_input_option))
        return {}
    ws.update.side_effect = _update
    ws.get.return_value = [["=SUM(S2:S18)", "=SUM(T2:T18)", "=SUM(U2:U18)"]]
    ss = MagicMock()
    ss.worksheet.return_value = ws
    return ss, ws


def _candidate(addr="10 OAK AVE", pid="C21362914021500250", i=0):
    return {"A_address": addr, "B_city_state_zip": "SEBRING, FL 33870",
            "C_mls_parcel_id": pid, "D_lot_size": "0.25 ac",
            "E_asking_price": 10000, "F_our_offer": 5600,
            "J_agent_details": "agent", "L_dd_status": "summary",
            "P_area_home_comps": "ok", "Q_tap_utilities_cost": 2000,
            "R_lot_fmv_cash": 16000, "S_target_buy_price": 5600,
            "T_target_sell_sf_price": 18500, "W_valuation_source": "comps"}


def _base_values():
    rows = [["Address", "CSZ", "ParcelID", "Lot", "Ask", "Offer", "G", "H",
             "Status", "Agent", "K", "L", "M", "N", "O", "P", "Q", "R",
             "S", "T", "U", "V", "W"]]
    for i in range(2, 19):
        rows.append([f"ADDR {i}", "", f"PAR{i}", "", "", "", "", "", "", "",
                     "", "", "", "", "", "", "", "", "", "", "", "", ""])
    rows.append([config.TOTAL_PREFIX, "", "", "", "", "", "", "", "", "",
                 "", "", "", "", "", "", "", "", "", "", "", "", ""])
    return rows


def test_tab1_insert_and_formulas():
    ss, ws = _mock_sheet(_base_values())
    out = sheets_sync.sync_tab1([_candidate()], spreadsheet=ss)
    assert out["inserted"] == 1 and out["skipped_duplicates"] == 0
    assert out["total_row_before"] == 19

    req = ss.batch_update.call_args[0][0]["requests"][0]["insertDimension"]
    assert req["range"]["sheetId"] == 42
    assert req["range"]["startIndex"] == 18
    assert req["range"]["endIndex"] == 19
    assert req["inheritFromBefore"] is True

    rng, values, vio = ws.updates[0]
    assert rng == "A19:W19" and vio == "USER_ENTERED"
    assert len(values[0]) == 23
    row = values[0]
    assert row[8] == config.STATUS_I_DEFAULT
    assert row[12] == config.STATUS_M_DEFAULT
    assert row[13] == config.NEXT_ACTION_N
    assert row[20] == "=T19-S19-1500"
    assert row[21] == "=IF(S19=0,0,U19/S19)"
    assert row[6] == "" and row[7] == "" and row[10] == "" and row[14] == ""
    for m in ws.mock_calls:
        assert "append" not in m[0]


def test_tab1_two_rows_insert():
    ss, ws = _mock_sheet(_base_values())
    out = sheets_sync.sync_tab1(
        [_candidate(pid="PAA1"), _candidate(addr="2 OAK", pid="PAA2")],
        spreadsheet=ss)
    assert out["inserted"] == 2
    req = ss.batch_update.call_args[0][0]["requests"][0]["insertDimension"]
    assert req["range"]["startIndex"] == 18 and req["range"]["endIndex"] == 20
    rng, values, _ = ws.updates[0]
    assert rng == "A19:W20" and len(values) == 2


def test_tab1_dedup():
    values = _base_values()
    values[1][0] = "10 Oak Ave!"          # same address, messy
    values[1][2] = "C-21-36-29-140-2150-0250"  # same parcel, hyphenated
    values[5][2] = "PAA9"                  # a "rejected" existing row
    values[5][8] = "נדחה"
    ss, ws = _mock_sheet(values)
    out = sheets_sync.sync_tab1(
        [_candidate(),                      # dup by parcel + address
         _candidate(addr="3 NEW ST", pid="PAA9"),  # dup of rejected row
         _candidate(addr="4 NEW ST", pid="NEWID")],
        spreadsheet=ss)
    assert out["inserted"] == 1 and out["skipped_duplicates"] == 2


def test_tab1_no_total_row_raises():
    values = _base_values()
    values[18][0] = "NOT A TOTAL"
    ss, ws = _mock_sheet(values)
    with pytest.raises(ValueError):
        sheets_sync.sync_tab1([_candidate()], spreadsheet=ss)
    ss.batch_update.assert_not_called()
    assert not ws.updates


def test_tab1_sum_repair():
    ss, ws = _mock_sheet(_base_values())
    sheets_sync.sync_tab1([_candidate()], spreadsheet=ss)
    repair_calls = [u for u in ws.updates if u[0] and u[0].startswith("S20")]
    # total row moved to 20; SUM(S2:S18) must be extended to S19
    assert any(u[1] == [["=SUM(S2:S19)"]] for u in ws.updates[1:])
    assert any("S20" == u[0] for u in ws.updates[1:])


def test_tab2_tab3_never_written():
    with pytest.raises(ValueError):
        sheets_sync._assert_writable(config.TAB2)
    with pytest.raises(ValueError):
        sheets_sync._assert_writable(config.TAB3)


# --- 10. sheets tab 4 ----------------------------------------------------------

def _lead(par="C21362914021500250", **kw):
    d = {"par": par, "owner": "OWNER", "addr1": "A1", "addr2": "A2",
         "city": "PONCE", "state": "PR", "zip": "00718",
         "nbr": "LEISURE LAKES", "parcel_count": 1,
         "all_parcels": par, "total_just_value": 12000,
         "acres": 0.25, "fld_zone": "X", "slope_pct": 1.0}
    d.update(kw)
    return d


def test_tab4_disabled_by_default():
    ss = MagicMock()
    out = sheets_sync.sync_tab4([_lead()], spreadsheet=ss)
    assert out["status"] == "disabled"
    ss.worksheet.assert_not_called()


def test_tab4_enabled_overwrites_placeholder_and_appends(monkeypatch):
    monkeypatch.setenv("LAND_TAB4_SYNC_ENABLED", "1")
    ws = MagicMock()
    ws.id = 7
    ws.updates = []
    ws.update.side_effect = lambda range_name=None, values=None, **kw: \
        ws.updates.append((range_name, values))
    ws.get.return_value = [["C-25-36-29-XXXX-XXXX-XXXX"]]
    ss = MagicMock()
    ss.worksheet.return_value = ws

    leads = [_lead(), _lead(par="C14372920026200110")]
    out = sheets_sync.sync_tab4(leads, spreadsheet=ss)
    assert out["status"] == "ok" and out["inserted"] == 2
    assert ws.updates[0][0] == "A9:M9"
    assert ws.updates[0][1][0][1] == "C-21-36-29-140-2150-0250"
    assert ws.updates[0][1][0][12] == "מוכן לדיוור"
    assert ws.updates[1][0] == "A10:M10"
    for rng, _ in ws.updates:
        row = int(rng.split(":")[0][1:])
        assert row >= 9


def test_tab4_dedup(monkeypatch):
    monkeypatch.setenv("LAND_TAB4_SYNC_ENABLED", "1")
    ws = MagicMock()
    ws.updates = []
    ws.update.side_effect = lambda range_name=None, values=None, **kw: \
        ws.updates.append((range_name, values))
    ws.get.return_value = [["C-21-36-29-140-2150-0250"], ["OTHER"]]
    ss = MagicMock()
    ss.worksheet.return_value = ws
    out = sheets_sync.sync_tab4(
        [_lead(), _lead(par="C14372920026200110")], spreadsheet=ss)
    assert out["skipped_duplicates"] == 1 and out["inserted"] == 1


# --- 11. county scanner ---------------------------------------------------------

def _write_fdor(tmp_path):
    fdor = tmp_path / "land" / "fdor"
    fdor.mkdir(parents=True)
    nal = fdor / "NAL_2025_test.csv"
    nal.write_text(
        "CO_NO,PARCEL_ID,DOR_UC,JV,LND_SQFOOT,S_LEGAL,SALE_PRC1,SALE_YR1,"
        "SALE_MO1,QUAL_CD1,VI_CD1,SALE_PRC2,SALE_YR2,SALE_MO2,QUAL_CD2,"
        "VI_CD2\n"
        # county 11: vacant supply JV in range; DOR_UC both "0" and "000"
        "11,AAA,0,10000,9000,SUN N LAKE LOT,15000,2024,6,01,V,,,,\n"
        "11,AAB,000,20000,9000,LOT 2,30000,2024,7,01,V,,,,\n"
        "11,AAC,000,90000,9000,LOT 3,,,,,,,,\n"  # JV out of range
        "11,AAD,001,10000,9000,HOUSE,,,,,,,,\n"  # not vacant code
        # highlands: must be excluded from the md top-5
        "38,HHA,000,10000,9000,LOT,,,,,,,,\n",
        encoding="utf-8")
    sdf = fdor / "SDF_2025_test.csv"
    sdf.write_text(
        "CO_NO,PARCEL_ID,DOR_UC,QUAL_CD,VI_CD,SALE_PRC,SALE_YR,SALE_MO\n"
        # flip: buy 10000 -> 15000 (1.5x) within 30 months, resale >= 2023
        "11,F1,000,01,V,10000,2023,1\n"
        "11,F1,000,01,V,15000,2024,1\n"
        # 1.4x boundary: exactly 1.4x counts
        "11,F2,000,01,V,10000,2023,1\n"
        "11,F2,000,01,V,14000,2023,6\n"
        # below 1.4x -> not a flip
        "11,F3,000,01,V,10000,2023,1\n"
        "11,F3,000,01,V,13999,2023,6\n"
        # >30 months apart -> not a flip
        "11,F4,000,01,V,10000,2022,1\n"
        "11,F4,000,01,V,20000,2024,8\n"
        # resale before 2023 -> excluded
        "11,F5,000,01,V,10000,2021,1\n"
        "11,F5,000,01,V,20000,2022,6\n"
        # unqualified sale -> excluded
        "11,F6,000,33,V,10000,2023,1\n"
        "11,F6,000,33,V,20000,2023,6\n"
        # a qualified sale for sell-through (dup of F1 resale -> deduped)
        "11,F7,000,01,V,12000,2024,6\n",
        encoding="utf-8")
    return fdor


def test_county_scanner(tmp_path):
    _write_fdor(tmp_path)
    result = scan.run_county_scan()
    assert result["status"] == "ok"
    ranked = (config.output_dir() / "fl_counties_ranked.csv")
    assert ranked.exists()
    rows = list(csv.DictReader(open(ranked, encoding="utf-8")))
    c11 = next(r for r in rows if r["co_no"] == "11")
    assert c11["active_vacant_supply"] == "2"
    assert int(c11["flips_since_2023"]) == 2  # F1 and F2 only
    assert float(c11["sid_cdd_risk_pct"]) == 50.0
    md = (config.output_dir() / "FL_TOP5_COUNTIES_SUMMARY.md") \
        .read_text(encoding="utf-8")
    assert "alachua" in md.lower()
    assert "highlands" not in md.lower()


def test_county_scanner_no_input(tmp_path):
    result = scan.run_county_scan()
    assert result["status"] == "no_input"
    assert not (config.output_dir() / "fl_counties_ranked.csv").exists()


# --- 12. LLM notes --------------------------------------------------------------

def _write_inbox(rows):
    d = config.land_data_dir()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "listings_inbox.csv", "w", newline="",
              encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=pipeline.LISTINGS_HEADER.split(","))
        w.writeheader()
        w.writerows(rows)


def _inbox_listing(**kw):
    d = {"address": "10 OAK AVE", "city_state_zip": "SEBRING, FL 33870",
         "parcel_id": PAR, "mls_id": "MLS1", "county": "highlands",
         "acres": "0.25", "asking_price": "10000",
         "agent_details": "Bob 555", "listing_notes": "nice lot",
         "hoa_annual": "100", "sid_cdd_mandatory": "N",
         "sid_cdd_annual": "", "tap_septic_cost": "2000",
         "paved_road": "Y", "power_at_street": "Y",
         "median_home_value_half_mile": "150000",
         "land_bank_on_block": "N", "lot_fmv": "16000",
         "area_home_comps": "comps ok", "valuation_source": "county comps"}
    d.update(kw)
    return d


def _fake_openai(flags=None, summary="סיכום"):
    client = MagicMock()
    resp = MagicMock()
    resp.choices[0].message.content = json.dumps(
        {"red_flags": flags or [], "dd_summary_he": summary})
    client.chat.completions.create.return_value = resp
    return client


def test_llm_only_for_passing_and_red_flags(monkeypatch, tmp_path):
    passing = _inbox_listing()
    rejected = _inbox_listing(mls_id="MLS2", parcel_id="P2",
                              hoa_annual="999")
    _write_inbox([passing, rejected])

    fake_client = _fake_openai()
    monkeypatch.setattr(llm_notes, "_client", fake_client)
    s = base_session()
    client, _ = make_client(s)
    counts = pipeline._process_listings(client=client,
                                        cache=tmp_cache(tmp_path))
    assert counts["listings"] == 2
    # LLM called only for the fully-passing listing
    assert fake_client.chat.completions.create.call_count == 1
    cands = json.loads(
        (config.land_data_dir() / "tab1_candidates.json").read_text("utf-8"))
    assert len(cands) == 1
    assert cands[0]["C_mls_parcel_id"] == "MLS1"
    assert cands[0]["S_target_buy_price"] == 5600
    assert cands[0]["F_our_offer"] == 5600
    assert cands[0]["T_target_sell_sf_price"] == 18400
    assert cands[0]["L_dd_status"] == "סיכום"


def test_llm_red_flag_held(monkeypatch, tmp_path):
    _write_inbox([_inbox_listing()])
    fake_client = _fake_openai(flags=["failed_perc_test"])
    monkeypatch.setattr(llm_notes, "_client", fake_client)
    s = base_session()
    client, _ = make_client(s)
    counts = pipeline._process_listings(client=client,
                                        cache=tmp_cache(tmp_path))
    assert counts["held_red_flag"] == 1 and counts["candidates"] == 0


def test_llm_failure_unavailable(monkeypatch):
    bad = MagicMock()
    bad.chat.completions.create.side_effect = RuntimeError("boom")
    monkeypatch.setattr(llm_notes, "_client", bad)
    out = llm_notes.analyze_listing_notes({"listing_notes": "x"})
    assert out["available"] is False and out["red_flags"] == []
    assert "ידני" in out["dd_summary_he"]


def test_missing_inbox_is_zero(tmp_path):
    counts = pipeline._process_listings(client=make_client(base_session())[0],
                                        cache=tmp_cache(tmp_path))
    assert counts["listings"] == 0


# --- highlands filter structure ------------------------------------------------

def _write_mail_csv(path, rows):
    cols = "par,nbr,sid,owner,addr1,addr2,city,state,zip,just,bought,paid," \
           "yrs,score".split(",")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def test_filter_batches_and_lot_size_first(tmp_path):
    inp = tmp_path / "in.csv"
    _write_mail_csv(inp, [
        {"par": PAR, "sid": "N", "owner": "O", "addr1": "a", "addr2": "",
         "city": "c", "state": "FL", "zip": "1", "just": "1"},
        {"par": "C14372920026200110", "sid": "N", "owner": "O2", "addr1": "b",
         "addr2": "", "city": "c", "state": "FL", "zip": "1", "just": "1"},
        {"par": "C22373004001700180", "sid": "Y", "owner": "O3", "addr1": "c",
         "addr2": "", "city": "c", "state": "FL", "zip": "1", "just": "1"},
    ])
    s = base_session(parcel=parcel_handler(sqft=435600.0))  # 10 acres: reject
    client, _ = make_client(s)
    counts = gf.run_highlands_filter(input_csv=inp, client=client,
                                     cache=tmp_cache(tmp_path))
    assert counts["scanned"] == 3
    assert counts["rejected_other"] == 3  # 2x lot_size + 1x sid
    # exactly ONE parcels request for the 2 non-SID pars
    assert s.count("Florida_Statewide_Cadastral") == 1
    # lot-size veto happens before FEMA/NWI/EPQS: zero further calls
    assert s.count("hazards.fema.gov") == 0
    assert s.count("USA_Flood_Hazard") == 0
    assert s.count("wetlandsmapservice") == 0
    assert s.count("epqs.nationalmap.gov") == 0


def test_filter_missing_sqft_unverified(tmp_path):
    inp = tmp_path / "in.csv"
    _write_mail_csv(inp, [
        {"par": PAR, "sid": "N", "owner": "O", "addr1": "a", "addr2": "",
         "city": "c", "state": "FL", "zip": "1", "just": "1"},
    ])
    s = base_session(parcel=parcel_handler(sqft=None))
    # override the parcel handler to drop sqft
    def no_sqft(params):
        import re as _re
        feats = [{"attributes": {"PARCEL_ID": p, "LND_SQFOOT": None,
                                 "PHY_ADDR1": "x", "PHY_CITY": "c",
                                 "PHY_ZIPCD": "z", "DOR_UC": "000",
                                 "JV": 1},
                  "centroid": {"x": -81.0, "y": 27.0}}
                 for p in _re.findall(r"'([^']+)'", params.get("where", ""))]
        return {"features": feats}
    s.on("Florida_Statewide_Cadastral", no_sqft)
    client, _ = make_client(s)
    counts = gf.run_highlands_filter(input_csv=inp, client=client,
                                     cache=tmp_cache(tmp_path))
    assert counts["unverified"] == 1 and counts["passed"] == 0
    assert s.count("hazards.fema.gov") == 0
    clean_lines = (config.output_dir()
                   / "highlands_pilot_nonsid_clean.csv") \
        .read_text("utf-8").strip().splitlines()
    assert len(clean_lines) == 1  # header only, no PASS rows
    audit = list(csv.DictReader(open(
        config.output_dir() / "highlands_pilot_nonsid_filter_audit.csv",
        encoding="utf-8")))
    assert audit[0]["status"] == "UNVERIFIED"
    assert "lot_size" in audit[0]["unverified"]


def test_filter_empty_input(tmp_path):
    inp = tmp_path / "in.csv"
    _write_mail_csv(inp, [])
    s = base_session()
    client, _ = make_client(s)
    counts = gf.run_highlands_filter(input_csv=inp, client=client,
                                     cache=tmp_cache(tmp_path))
    assert counts["scanned"] == 0
    for name in ("highlands_pilot_nonsid_clean.csv",
                 "highlands_pilot_nonsid_filter_audit.csv"):
        p = config.output_dir() / name
        assert p.exists() and p.read_text("utf-8").strip() != ""


# --- nightly stages ------------------------------------------------------------

def test_nightly_stage_failure_isolated(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        pipeline, "run_highlands_filter",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("gis down")))
    monkeypatch.setattr(pipeline, "_process_listings",
                        lambda: calls.append("listings") or {"listings": 0})
    monkeypatch.setattr(
        pipeline, "_county_scan_work",
        lambda: calls.append("scan") or {"status": "no_input"})
    monkeypatch.setattr(
        pipeline, "_sheets_sync_work",
        lambda: calls.append("sync") or {"status": "skipped",
                                         "reason": "no creds"})
    result = pipeline.run_nightly()
    assert calls == ["listings", "scan", "sync"]  # later stages still ran
    assert result["status"] == "error"
    assert "highlands_filter" in result["error"]

    state = pipeline.load_state()
    assert state["nightly"]["status"] == "error"
    assert "highlands_filter" in state["nightly"]["error"]
    assert state["highlands_filter"]["status"] == "error"
    assert "gis down" in state["highlands_filter"]["error"]
    assert state["listings"]["status"] == "ok"
    assert state["sheets_sync"]["status"] == "skipped"
    assert state["county_scan"]["status"] == "ok"


# --- time budget ----------------------------------------------------------------

def test_filter_time_budget(tmp_path):
    inp = tmp_path / "in.csv"
    _write_mail_csv(inp, [
        {"par": PAR, "sid": "N", "owner": "O", "addr1": "a", "addr2": "",
         "city": "c", "state": "FL", "zip": "1", "just": "1"},
        {"par": "C14372920026200110", "sid": "N", "owner": "O2", "addr1": "b",
         "addr2": "", "city": "c", "state": "FL", "zip": "1", "just": "1"},
        {"par": "C22373004001700180", "sid": "Y", "owner": "O3", "addr1": "c",
         "addr2": "", "city": "c", "state": "FL", "zip": "1", "just": "1"},
    ])
    # PAR is fully resolvable from cache: parcel + flood X + no wetland +
    # cached slope -> PASS with zero HTTP.
    cache = tmp_cache(tmp_path)
    cache.put("highlands", PAR, "parcel",
              {"lat": 27.0, "lng": -81.0, "lnd_sqft": 10890.0,
               "phy_addr": "1 MAIN"})
    cache.put("highlands", PAR, "flood",
              {"zones": ["X"], "sfha": False, "source": "fema_nfhl"})
    cache.put("highlands", PAR, "wetland",
              {"intersects": False, "types": []})
    cache.put("highlands", PAR, "slope", {"slope_pct": 2.0})

    s = base_session()
    client, _ = make_client(s)
    ticks = iter([0.0] + [9999.0] * 50)  # deadline=1s, everything after is late
    counts = gf.run_highlands_filter(
        input_csv=inp, client=client, cache=cache,
        time_budget_s=1.0, now=lambda: next(ticks, 9999.0))
    assert counts["time_budget_hit"] is True
    assert counts["passed"] == 1          # fully-cached parcel still PASSes
    assert counts["unverified"] == 1      # uncached parcel -> time_budget
    assert counts["rejected_other"] == 1  # sid row still processed
    assert s.count("epqs.nationalmap.gov") == 0
    audit = list(csv.DictReader(open(
        config.output_dir() / "highlands_pilot_nonsid_filter_audit.csv",
        encoding="utf-8")))
    tb = [r for r in audit if "time_budget" in r["unverified"]]
    assert len(tb) == 1 and tb[0]["status"] == "UNVERIFIED"
    # nothing cached for the time-budgeted parcel
    assert cache.get("highlands", "C14372920026200110", "parcel") is None
    cache.close()


def test_nightly_passes_budget(monkeypatch, tmp_path):
    captured = {}
    def fake_filter(**kw):
        captured.update(kw)
        return {"status": "ok"}
    monkeypatch.setattr(pipeline, "run_highlands_filter", fake_filter)
    monkeypatch.setattr(pipeline, "_process_listings",
                        lambda: {"listings": 0})
    monkeypatch.setattr(pipeline, "_county_scan_work",
                        lambda: {"status": "no_input"})
    monkeypatch.setattr(pipeline, "_sheets_sync_work",
                        lambda: {"status": "skipped"})
    pipeline.run_nightly()
    assert captured["time_budget_s"] == 15 * 60


# --- chunk-size + zip scanner tests ---------------------------------------------

def test_scanner_chunk_boundaries_and_zip(tmp_path, monkeypatch):
    fdor = _write_fdor(tmp_path)
    r1 = scan.run_county_scan()
    import pandas as pd
    d1 = pd.read_csv(config.output_dir() / "fl_counties_ranked.csv")

    # identical results with a tiny chunksize
    monkeypatch.setattr(scan, "CHUNKSIZE", 2)
    r2 = scan.run_county_scan()
    d2 = pd.read_csv(config.output_dir() / "fl_counties_ranked.csv")
    pd.testing.assert_frame_equal(d1, d2)
    monkeypatch.undo()

    # zip input produces identical results
    import zipfile, shutil
    fdor_zip = tmp_path / "land2" / "fdor"
    fdor_zip.mkdir(parents=True)
    with zipfile.ZipFile(fdor_zip / "bundle_2025.zip", "w") as z:
        z.write(fdor / "NAL_2025_test.csv", "NAL_2025_test.csv")
        z.write(fdor / "SDF_2025_test.csv", "SDF_2025_test.csv")
    monkeypatch.setenv("LAND_DATA_DIR", str(tmp_path / "land2"))
    r3 = scan.run_county_scan()
    d3 = pd.read_csv(config.output_dir() / "fl_counties_ranked.csv")
    pd.testing.assert_frame_equal(d1, d3)
    assert r3["status"] == "ok"


# --- 13. endpoints + scheduler -------------------------------------------------

PIN = "test-pin-1234"


@pytest.mark.asyncio
async def test_endpoints_auth_and_jobs(client, monkeypatch, tmp_path):
    # no PIN -> child -> 403
    r = await client.get("/api/land/status")
    assert r.status_code == 403

    r = await client.get("/api/land/status", headers={"x-app-pin": PIN})
    assert r.status_code == 200
    body = r.json()
    assert body["sheets_configured"] is False

    # run filter with a fake GIS client and a small input
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "highlands_mail_pilot_nonsid_400.csv").write_text(
        "par,nbr,sid,owner,addr1,addr2,city,state,zip,just,bought,paid,"
        "yrs,score\n"
        f"{PAR},SUB,N,OWNER A,A1,,PONCE,PR,00718,12000,old,1,30,8\n"
        "C14372920026200110,SUB,N,OWNER B,B1,,MIAMI,FL,33101,13500,old,"
        "1,30,8\n"
        "C22373004001700180,SUN N LAKE,Y,OWNER C,C1,,GUAYNABO,PR,00966,"
        "10000,old,1,30,8\n",
        encoding="utf-8")
    monkeypatch.setattr(config, "SEED_DIR", seed_dir)
    fake_session = base_session()
    RealGisClient = gf.GisClient
    monkeypatch.setattr(
        gf, "GisClient",
        lambda: RealGisClient(session=fake_session, sleep=lambda s: None,
                              min_interval=0))

    r = await client.post("/api/land/run-highlands-filter?wait=true",
                          headers={"x-app-pin": PIN})
    assert r.status_code == 200
    counts = r.json()
    assert counts["scanned"] == 3 and counts["passed"] == 2
    assert counts["rejected_other"] == 1  # sid=Y row
    clean = config.output_dir() / "highlands_pilot_nonsid_clean.csv"
    assert clean.exists()

    r = await client.get("/api/land/download/highlands_clean",
                         headers={"x-app-pin": PIN})
    assert r.status_code == 200 and b"OWNER" in r.content

    r = await client.get("/api/land/download/nope",
                         headers={"x-app-pin": PIN})
    assert r.status_code == 404

    r = await client.post("/api/land/sync-sheets?wait=true",
                          headers={"x-app-pin": PIN})
    assert r.status_code == 200 and r.json()["status"] == "skipped"


@pytest.mark.asyncio
async def test_background_launch_and_interrupted(client, monkeypatch,
                                                 tmp_path):
    import asyncio as aio

    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "highlands_mail_pilot_nonsid_400.csv").write_text(
        "par,nbr,sid,owner,addr1,addr2,city,state,zip,just,bought,paid,"
        "yrs,score\n"
        f"{PAR},SUB,N,OWNER A,A1,,PONCE,PR,00718,12000,old,1,30,8\n"
        "C14372920026200110,SUB,N,OWNER B,B1,,MIAMI,FL,33101,13500,old,"
        "1,30,8\n"
        "C22373004001700180,SUN N LAKE,Y,OWNER C,C1,,GUAYNABO,PR,00966,"
        "10000,old,1,30,8\n",
        encoding="utf-8")
    monkeypatch.setattr(config, "SEED_DIR", seed_dir)
    fake_session = base_session()
    RealGisClient = gf.GisClient
    monkeypatch.setattr(
        gf, "GisClient",
        lambda: RealGisClient(session=fake_session, sleep=lambda s: None,
                              min_interval=0))

    # background launch: returns started, job finishes asynchronously
    r = await client.post("/api/land/run-highlands-filter",
                          headers={"x-app-pin": PIN})
    assert r.status_code == 200 and r.json()["status"] == "started"
    final = None
    for _ in range(200):
        await aio.sleep(0.05)
        resp = await client.get("/api/land/status",
                                headers={"x-app-pin": PIN})
        final = resp.json()["jobs"].get("highlands_filter", {})
        if final.get("status") == "ok":
            break
    assert final["status"] == "ok"
    assert final["counts"]["scanned"] == 3

    # stale "running" state is reported as interrupted
    pipeline._set_job("county_scan", status="running",
                      started_at="2020-01-01T00:00:00+00:00")
    resp = await client.get("/api/land/status",
                            headers={"x-app-pin": PIN})
    assert resp.json()["jobs"]["county_scan"]["status"] == "interrupted"

    # busy while a job is active -> 409 on the wait path too
    pipeline._active_job["name"] = "nightly"
    try:
        r = await client.post("/api/land/run-highlands-filter?wait=true",
                              headers={"x-app-pin": PIN})
        assert r.status_code == 409
        r = await client.post("/api/land/run-highlands-filter",
                              headers={"x-app-pin": PIN})
        assert r.status_code == 409
    finally:
        pipeline._active_job["name"] = None


def test_scheduler_registers_land_job(monkeypatch):
    import scheduler as sched
    monkeypatch.setattr(sched.scheduler, "start", lambda: None)
    sched.start_scheduler()
    job = sched.scheduler.get_job("land_acquisitions_nightly")
    assert job is not None
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert fields["hour"] == "5" and fields["minute"] == "0"
    assert "UTC" in str(job.trigger.timezone)


# --- 14. /land read-only endpoints + page -------------------------------------

AUDIT_COLS = ("par,nbr,sid,owner,addr1,addr2,city,state,zip,just,bought,"
              "paid,yrs,score,status,reasons,unverified,lat,lng,acres,"
              "fld_zone,wetland_type,slope_pct,flood_source,situs_address")

RANKED_COLS = ("co_no,county,active_vacant_supply,monthly_qualified_sales,"
               "sell_through_pct,flips_since_2023,median_buy,median_sell,"
               "median_gross_profit,sid_cdd_risk_pct,sid_cdd_risk_flag,score")


def _write_audit_csv(rows):
    out = config.output_dir()
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "highlands_pilot_nonsid_filter_audit.csv", "w",
              newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=AUDIT_COLS.split(","))
        w.writeheader()
        w.writerows(rows)


def _write_clean_csv(rows):
    out = config.output_dir()
    out.mkdir(parents=True, exist_ok=True)
    cols = ("par,nbr,sid,owner,addr1,addr2,city,state,zip,just,bought,paid,"
            "yrs,score,parcel_count,all_parcels,total_just_value,lat,lng,"
            "acres,fld_zone,slope_pct,situs_address").split(",")
    with open(out / "highlands_pilot_nonsid_clean.csv", "w",
              newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def _audit_row(par, status, **kw):
    row = {"par": par, "nbr": "LEISURE LAKES", "sid": "N",
           "owner": "OWNER " + par[-2:], "addr1": "1 MAIL ST", "addr2": "",
           "city": "PONCE", "state": "PR", "zip": "00718", "just": "12000",
           "bought": "2001", "paid": "1", "yrs": "20", "score": "8",
           "status": status, "reasons": "", "unverified": "",
           "lat": "27.1", "lng": "-81.3", "acres": "0.25", "fld_zone": "X",
           "wetland_type": "", "slope_pct": "2.5",
           "flood_source": "fema_nfhl", "situs_address": "5 SITUS RD"}
    row.update(kw)
    return row


@pytest.fixture
def audit_fixture():
    _write_audit_csv([
        _audit_row("C21362914021500250", "PASS"),
        _audit_row("C14372920026200110", "PASS", owner="SECOND OWNER"),
        _audit_row("C22373004001700180", "REJECTED", reasons="flood",
                   fld_zone="AE"),
        _audit_row("C08362601001100040", "UNVERIFIED",
                   unverified="flood;wetland | flood: boom"),
    ])
    _write_clean_csv([
        {"par": "C21362914021500250", "nbr": "LEISURE LAKES", "sid": "N",
         "owner": "OWNER 50", "addr1": "1 MAIL ST", "addr2": "",
         "city": "PONCE", "state": "PR", "zip": "00718", "just": "12000",
         "bought": "2001", "paid": "1", "yrs": "20", "score": "8",
         "parcel_count": "2", "all_parcels": "C21362914021500250;P2",
         "total_just_value": "24000", "lat": "27.1", "lng": "-81.3",
         "acres": "0.25", "fld_zone": "X", "slope_pct": "2.5",
         "situs_address": "5 SITUS RD"},
    ])


@pytest.mark.asyncio
async def test_parcels_endpoint_auth(client):
    r = await client.get("/api/land/parcels")
    assert r.status_code == 403
    r = await client.get("/api/land/parcels", headers={"x-app-pin": PIN})
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_parcels_missing_file_empty(client):
    r = await client.get("/api/land/parcels", headers={"x-app-pin": PIN})
    assert r.status_code == 200
    body = r.json()
    assert body["file"] is None and body["rows"] == []
    assert body["counts"] == {"total": 0, "pass": 0, "rejected": 0,
                              "unverified": 0}
    r = await client.get("/api/land/parcels?source=clean",
                         headers={"x-app-pin": PIN})
    assert r.status_code == 200 and r.json()["rows"] == []


@pytest.mark.asyncio
async def test_parcels_parsed_rows(client, audit_fixture):
    r = await client.get("/api/land/parcels?source=audit",
                         headers={"x-app-pin": PIN})
    assert r.status_code == 200
    body = r.json()
    assert body["file"] == "highlands_pilot_nonsid_filter_audit.csv"
    assert body["counts"] == {"total": 4, "pass": 2, "rejected": 1,
                              "unverified": 1}
    row = next(x for x in body["rows"] if x["par"] == "C21362914021500250")
    assert row["par_display"] == "C-21-36-29-140-2150-0250"
    assert row["just"] == 12000.0
    assert row["acres"] == pytest.approx(0.25)
    assert row["slope_pct"] == pytest.approx(2.5)
    assert row["situs_address"] == "5 SITUS RD"
    assert row["status"] == "PASS"

    rej = next(x for x in body["rows"] if x["status"] == "REJECTED")
    assert rej["reasons"] == ["flood"] and rej["fld_zone"] == "AE"

    unv = next(x for x in body["rows"] if x["status"] == "UNVERIFIED")
    assert unv["unverified"] == ["flood", "wetland"]
    assert unv["unverified_detail"] == "flood: boom"


@pytest.mark.asyncio
async def test_parcels_clean_source(client, audit_fixture):
    r = await client.get("/api/land/parcels?source=clean",
                         headers={"x-app-pin": PIN})
    assert r.status_code == 200
    body = r.json()
    assert body["file"] == "highlands_pilot_nonsid_clean.csv"
    assert len(body["rows"]) == 1
    row = body["rows"][0]
    assert row["status"] == "PASS"
    assert row["parcel_count"] == 2
    assert row["all_parcels"] == "C21362914021500250;P2"
    assert row["total_just_value"] == 24000.0
    assert body["counts"]["pass"] == 1


@pytest.mark.asyncio
async def test_counties_endpoint(client):
    r = await client.get("/api/land/counties")
    assert r.status_code == 403
    r = await client.get("/api/land/counties", headers={"x-app-pin": PIN})
    assert r.status_code == 200
    assert r.json() == {"file": None, "rows": []}

    out = config.output_dir()
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "fl_counties_ranked.csv", "w", newline="",
              encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=RANKED_COLS.split(","))
        w.writeheader()
        w.writerow({"co_no": "38", "county": "highlands",
                    "active_vacant_supply": "100",
                    "monthly_qualified_sales": "3.5",
                    "sell_through_pct": "3.5", "flips_since_2023": "7",
                    "median_buy": "9000", "median_sell": "15000",
                    "median_gross_profit": "6000", "sid_cdd_risk_pct": "12.5",
                    "sid_cdd_risk_flag": "True", "score": "0.5"})
        w.writerow({"co_no": "11", "county": "alachua",
                    "active_vacant_supply": "50",
                    "monthly_qualified_sales": "1.5",
                    "sell_through_pct": "3.0", "flips_since_2023": "2",
                    "median_buy": "8000", "median_sell": "12000",
                    "median_gross_profit": "4000", "sid_cdd_risk_pct": "0.0",
                    "sid_cdd_risk_flag": "False", "score": "0.4"})
    r = await client.get("/api/land/counties", headers={"x-app-pin": PIN})
    body = r.json()
    assert body["file"] == "fl_counties_ranked.csv"
    assert len(body["rows"]) == 2
    hl = next(x for x in body["rows"] if x["county"] == "highlands")
    assert hl["co_no"] == 38 and isinstance(hl["co_no"], int)
    assert hl["sid_cdd_risk_flag"] is True
    assert hl["monthly_qualified_sales"] == pytest.approx(3.5)
    al = next(x for x in body["rows"] if x["county"] == "alachua")
    assert al["sid_cdd_risk_flag"] is False
    assert al["flips_since_2023"] == 2


@pytest.mark.asyncio
async def test_config_endpoint(client):
    r = await client.get("/api/land/config")
    assert r.status_code == 403
    r = await client.get("/api/land/config", headers={"x-app-pin": PIN})
    assert r.status_code == 200
    body = r.json()
    bb = body["buy_box"]
    assert bb["offer_min"] == 3500.0 and bb["offer_max"] == 6500.0
    assert bb["max_asking"] == 12000.0
    assert bb["fmv_min"] == 12000.0 and bb["fmv_max"] == 20000.0
    assert bb["offer_pct_min"] == 0.25 and bb["offer_pct_max"] == 0.45
    assert bb["offer_pct_target"] == 0.35
    assert bb["acres_min"] == 0.17 and bb["acres_max"] == 0.50
    assert bb["max_hoa_annual"] == 150.0
    assert bb["max_tap_septic"] == 3000.0
    assert bb["min_median_home_value"] == 140000.0
    assert bb["max_slope_pct"] == 15.0
    fin = body["finance"]
    assert fin["min_down_pct"] == 0.25
    assert fin["default_down_pct"] == 0.30
    assert fin["annual_rate"] == 0.105
    assert fin["term_months_range"] == [36, 60]
    assert fin["firpta_rate"] == 0.15
    assert fin["sf_price_premium"] == 1.15
    assert body["flood_veto_zones"] == ["A", "AE", "AH", "AO", "V", "VE"]
    assert set(body["flags"]) >= {"sheets_configured", "tab4_enabled",
                                  "openai_configured", "nightly_enabled",
                                  "nightly_hour_utc", "filter_budget_min"}
    assert body["flags"]["filter_budget_min"] == 15.0
    inputs = body["inputs"]
    assert isinstance(inputs["listings_inbox"], bool)
    assert isinstance(inputs["fdor_dir"], bool)
    assert inputs["seed_rows_pilot400"] >= 0
    assert isinstance(inputs["seed_files"], list)


@pytest.mark.asyncio
async def test_listings_endpoint(client):
    r = await client.get("/api/land/listings")
    assert r.status_code == 403
    r = await client.get("/api/land/listings", headers={"x-app-pin": PIN})
    assert r.status_code == 200
    assert r.json() == {"file": None, "rows": []}

    out = config.output_dir()
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "listings_audit.csv", "w", newline="",
              encoding="utf-8") as f:
        f.write("address,city_state_zip,county,acres,asking_price,lot_fmv,"
                "offer,final_status,reasons,llm_flags\n")
        f.write("10 OAK AVE,SEBRING FL,highlands,0.25,10000,16000,5600,"
                "PASS,,\n")
        f.write("9 PINE,SEBRING FL,highlands,0.9,9000,15000,,REJECTED,"
                "lot_size,\n")
    r = await client.get("/api/land/listings", headers={"x-app-pin": PIN})
    body = r.json()
    assert len(body["rows"]) == 2
    row = body["rows"][0]
    assert row["final_status"] == "PASS"
    assert row["offer"] == 5600.0
    assert body["rows"][1]["reasons"] == ["lot_size"]


@pytest.mark.asyncio
async def test_download_highlands_audit_whitelisted(client, audit_fixture):
    r = await client.get("/api/land/download/highlands_audit",
                         headers={"x-app-pin": PIN})
    assert r.status_code == 200
    assert b"OWNER" in r.content


@pytest.mark.asyncio
async def test_land_page_served(client):
    r = await client.get("/land")
    assert r.status_code == 200
    text = r.content.decode("utf-8")
    assert "סוכן רכישת קרקעות" in text
    assert 'dir="rtl"' in text
