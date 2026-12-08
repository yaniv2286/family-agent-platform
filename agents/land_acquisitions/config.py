"""Configuration for the Land Acquisitions agent.

Paths are resolved lazily via functions so tests can monkeypatch env vars.
"""
import os
from dataclasses import dataclass
from pathlib import Path

SEED_DIR = Path(__file__).resolve().parent / "seed"


def land_data_dir() -> Path:
    return Path(os.getenv("LAND_DATA_DIR", "data/land"))


def gis_cache_db_path() -> Path:
    return Path(os.getenv("LAND_GIS_CACHE_DB", "data/gis_cache.db"))


def output_dir() -> Path:
    return Path(os.getenv("LAND_OUTPUT_DIR", "outputs"))


@dataclass(frozen=True)
class BuyBox:
    offer_min: float = 3500.0
    offer_max: float = 6500.0
    max_asking: float = 12000.0
    fmv_min: float = 12000.0
    fmv_max: float = 20000.0
    offer_pct_min: float = 0.25
    offer_pct_max: float = 0.45
    offer_pct_target: float = 0.35
    acres_min: float = 0.17
    acres_max: float = 0.50
    max_hoa_annual: float = 150.0
    max_tap_septic: float = 3000.0
    min_median_home_value: float = 140000.0
    max_slope_pct: float = 15.0
    closing_cost: float = 1500.0


COUNTY_BUY_BOX: dict = {}


def get_buy_box(county: str) -> BuyBox:
    return COUNTY_BUY_BOX.get((county or "").strip().lower(), BuyBox())


FLOOD_VETO_ZONES = {"A", "AE", "AH", "AO", "V", "VE"}

SUN_N_LAKE_SID_NOTE = "Sun 'n Lake SID $421.38\u2013$505.88/yr"

# FDOR county numbering is alphabetical 11..77 ("Dade" = 23).
_FDOR_COUNTY_NAMES = [
    "alachua", "baker", "bay", "bradford", "brevard", "broward", "calhoun",
    "charlotte", "citrus", "clay", "collier", "columbia", "dade", "desoto",
    "dixie", "duval", "escambia", "flagler", "franklin", "gadsden",
    "gilchrist", "glades", "gulf", "hamilton", "hardee", "hendry",
    "hernando", "highlands", "hillsborough", "holmes", "indian river",
    "jackson", "jefferson", "lafayette", "lake", "lee", "leon", "levy",
    "liberty", "madison", "manatee", "marion", "martin", "monroe", "nassau",
    "okaloosa", "okeechobee", "orange", "osceola", "palm beach", "pasco",
    "pinellas", "polk", "putnam", "santa rosa", "sarasota", "seminole",
    "st. johns", "st. lucie", "sumter", "suwannee", "taylor", "union",
    "volusia", "wakulla", "walton", "washington",
]
COUNTY_CO_NO = {name: 11 + i for i, name in enumerate(_FDOR_COUNTY_NAMES)}

# --- Google Sheet constants (exact production strings) ---
DEFAULT_SPREADSHEET_ID = "1gAx4jEck8gEanigt4p4etvF6DGVI988wgaREAm12Lb4"

TAB1 = "מעקב הצעות ונדל״ן"
TAB2 = "יומן התכתבויות"
TAB3 = "סיכום ובקרה"
TAB4 = "פיילוט דיוור Highlands, FL"
TOTAL_PREFIX = "סה״כ"

STATUS_I_DEFAULT = "ממתין לתשובה"
STATUS_M_DEFAULT = "טרם בוצעה פנייה לעירייה"
NEXT_ACTION_N = "מועמד חדש מסריקת Python — להכין טיוטת פנייה ראשונית לסוכן"

TAB1_COLUMNS = [
    "A_address", "B_city_state_zip", "C_mls_parcel_id", "D_lot_size",
    "E_asking_price", "F_our_offer", "G_counter_offer", "H_offer_date",
    "I_response_status", "J_agent_details", "K_correspondence_summary",
    "L_dd_status", "M_city_utilities_status", "N_next_action",
    "O_email_link", "P_area_home_comps", "Q_tap_utilities_cost",
    "R_lot_fmv_cash", "S_target_buy_price", "T_target_sell_sf_price",
    "U_expected_gross_profit", "V_expected_roi_pct", "W_valuation_source",
]

TAB4_COLUMNS = [
    "#", "parcel_id", "owner", "mailing_address", "city_state_zip",
    "subdivision", "parcel_count", "all_parcels", "total_just_value",
    "acres", "fld_zone", "slope_pct", "status",
]

TAB4_STATUS_READY = "מוכן לדיוור"

# --- GIS endpoints ---
PARCELS_URL = (
    "https://services9.arcgis.com/Gh9awoU677aKree0/arcgis/rest/services/"
    "Florida_Statewide_Cadastral/FeatureServer/0/query"
)
FEMA_PRIMARY_URL = (
    "https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer/28/query"
)
FEMA_FALLBACK_DEFAULT = (
    "https://services.arcgis.com/P3ePLMYs2RVChkJx/arcgis/rest/services/"
    "USA_Flood_Hazard_Reduced_Set_gdb/FeatureServer/0/query"
)
NWI_URL = (
    "https://fwspublicservices.wim.usgs.gov/wetlandsmapservice/rest/"
    "services/Wetlands/MapServer/0/query"
)
EPQS_URL = "https://epqs.nationalmap.gov/v1/json"


def spreadsheet_id() -> str:
    return os.getenv("GOOGLE_SHEET_ID", DEFAULT_SPREADSHEET_ID)


def fema_fallback_url() -> str:
    return os.getenv("LAND_FEMA_FALLBACK_URL", FEMA_FALLBACK_DEFAULT)


def tab4_sync_enabled() -> bool:
    return os.getenv("LAND_TAB4_SYNC_ENABLED", "0") == "1"
