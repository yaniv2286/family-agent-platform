"""Florida 67-county liquidity scanner over official FDOR NAL/SDF files.

Reads <LAND_DATA_DIR>/fdor/*.csv (or .zip containing CSVs) in chunks with
vectorized filtering — only aggregates survive each chunk, so a ~1M-row
county file stays memory-light. Exports a ranked CSV + top-5 markdown
summary (excluding Highlands).
"""
import re
import statistics
import zipfile
from pathlib import Path

import pandas as pd

from . import config

NAL_COLS = {"CO_NO", "PARCEL_ID", "DOR_UC", "JV", "LND_SQFOOT", "S_LEGAL",
            "SALE_PRC1", "SALE_YR1", "SALE_MO1", "QUAL_CD1", "VI_CD1",
            "SALE_PRC2", "SALE_YR2", "SALE_MO2", "QUAL_CD2", "VI_CD2"}
SDF_COLS = {"CO_NO", "PARCEL_ID", "DOR_UC", "QUAL_CD", "VI_CD", "SALE_PRC",
            "SALE_YR", "SALE_MO"}

CHUNKSIZE = 50000

SUPPLY_JV_MIN = 3000.0
SUPPLY_JV_MAX = 35000.0
FLIP_BUY_MAX = 25000.0
FLIP_SELL_MULT = 1.4
FLIP_WINDOW_MONTHS = 30
FLIP_RESALE_MIN_YEAR = 2023
SID_RISK_FLAG_PCT = 10.0
# Below this many flips the median profit is noise (one outlier deed can
# top the ranking), so it does not count toward the score.
MIN_FLIPS_FOR_PROFIT_RANK = 5
SALES_WINDOW_MONTHS = 24
SID_CDD_KEYWORDS_DEFAULT = ["SUN N LAKE", "SUN 'N LAKE", "CDD",
                            "COMMUNITY DEVELOPMENT"]

HIGHLANDS_CO_NO = 38


def _iter_sources(fdor_dir: Path):
    """Yield (name, TextFileReader) for each CSV, plain or inside a zip."""
    wanted = NAL_COLS | SDF_COLS
    usecols = lambda c: c.upper() in wanted  # noqa: E731
    for path in sorted(fdor_dir.iterdir()):
        if path.suffix.lower() == ".csv":
            yield path.name, pd.read_csv(
                path, chunksize=CHUNKSIZE, dtype=str, usecols=usecols)
        elif path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as zf:
                for name in zf.namelist():
                    if name.lower().endswith(".csv"):
                        with zf.open(name) as fh:
                            yield f"{path.name}!{name}", pd.read_csv(
                                fh, chunksize=CHUNKSIZE, dtype=str,
                                usecols=usecols)


def _classify(df: pd.DataFrame) -> str:
    cols = {c.upper() for c in df.columns}
    if "QUAL_CD1" in cols or "S_LEGAL" in cols:
        return "nal"
    if "QUAL_CD" in cols:
        return "sdf"
    return "unknown"


def _ym_series(yr, mo):
    y = pd.to_numeric(yr, errors="coerce")
    m = pd.to_numeric(mo, errors="coerce")
    return y * 12 + m


def _dor_mask(df: pd.DataFrame) -> pd.Series:
    return df["DOR_UC"].astype(str).str.strip().str.zfill(3) == "000"


def _num(s):
    return pd.to_numeric(s.astype(str).str.replace(",", "", regex=False)
                       .str.replace("$", "", regex=False).str.strip(),
                       errors="coerce")


def run_county_scan(keywords=None) -> dict:
    fdor_dir = config.land_data_dir() / "fdor"
    if not fdor_dir.is_dir() or not any(fdor_dir.iterdir()):
        return {"status": "no_input", "counties": 0}

    keywords = keywords or SID_CDD_KEYWORDS_DEFAULT
    sid_re = "|".join(re.escape(k.upper()) for k in keywords)

    # Aggregates only: supply per (co_no, source file); sale events as
    # tuples for qualified vacant sales of DOR 000 parcels.
    supply = {}          # (co, src_key) -> {"count": n, "sid_hits": n}
    events = set()       # (co, parcel, ym, price)

    for name, chunks in _iter_sources(fdor_dir):
        m = re.search(r"(20\d{2}|19\d{2})", name)
        src_year = int(m.group(1)) if m else 0
        src_key = (src_year, name)
        for df in chunks:
            df.columns = [c.upper() for c in df.columns]
            if "CO_NO" not in df.columns or "DOR_UC" not in df.columns:
                continue
            kind = _classify(df)
            co = _num(df["CO_NO"])
            if kind == "nal":
                vac = df[_dor_mask(df)]
                if "JV" in vac.columns:
                    jv = _num(vac["JV"])
                    in_range = vac[(jv >= SUPPLY_JV_MIN)
                                   & (jv <= SUPPLY_JV_MAX)]
                    legal = in_range.get(
                        "S_LEGAL",
                        pd.Series("", index=in_range.index)) \
                        .astype(str).str.upper()
                    sid = legal.str.contains(sid_re, regex=True)
                    grp = pd.DataFrame({
                        "co": _num(in_range["CO_NO"]),
                        "sid": sid}).groupby("co")["sid"].agg(["count", "sum"])
                    for co_no, r in grp.iterrows():
                        key = (int(co_no), src_key)
                        agg = supply.setdefault(
                            key, {"count": 0, "sid_hits": 0})
                        agg["count"] += int(r["count"])
                        agg["sid_hits"] += int(r["sum"])
                # NAL sale slots 1/2 -> qualified vacant sale events
                for slot in ("1", "2"):
                    needed = {f"SALE_PRC{slot}", f"SALE_YR{slot}",
                              f"SALE_MO{slot}", f"QUAL_CD{slot}",
                              f"VI_CD{slot}", "PARCEL_ID"}
                    if not needed <= set(df.columns):
                        continue
                    sub = df[_dor_mask(df)]
                    qual = sub[f"QUAL_CD{slot}"].astype(str).str.strip() \
                        .str.zfill(2).isin({"01", "02"})
                    vacant = sub[f"VI_CD{slot}"].astype(str).str.strip() \
                        .str.upper() == "V"
                    ym = _ym_series(sub[f"SALE_YR{slot}"],
                                    sub[f"SALE_MO{slot}"])
                    price = _num(sub[f"SALE_PRC{slot}"])
                    ok = qual & vacant & ym.notna() & price.notna()
                    frame = pd.DataFrame({
                        "co": _num(sub["CO_NO"])[ok],
                        "parcel": sub["PARCEL_ID"][ok].astype(str),
                        "ym": ym[ok],
                        "price": price[ok]})
                    events.update(frame.itertuples(index=False,
                                                   name=None))
            elif kind == "sdf":
                needed = {"QUAL_CD", "VI_CD", "SALE_PRC", "SALE_YR",
                          "SALE_MO", "PARCEL_ID"}
                if not needed <= set(df.columns):
                    continue
                sub = df[_dor_mask(df)]
                qual = sub["QUAL_CD"].astype(str).str.strip() \
                    .str.zfill(2).isin({"01", "02"})
                vacant = sub["VI_CD"].astype(str).str.strip() \
                    .str.upper() == "V"
                ym = _ym_series(sub["SALE_YR"], sub["SALE_MO"])
                price = _num(sub["SALE_PRC"])
                ok = qual & vacant & ym.notna() & price.notna()
                frame = pd.DataFrame({
                    "co": _num(sub["CO_NO"])[ok],
                    "parcel": sub["PARCEL_ID"][ok].astype(str),
                    "ym": ym[ok], "price": price[ok]})
                events.update(frame.itertuples(index=False, name=None))

    # Latest NAL snapshot per county.
    counties = {}
    for (co, src_key), agg in supply.items():
        cur = counties.setdefault(
            co, {"src_key": None, "count": 0, "sid_hits": 0, "sales": []})
        if cur["src_key"] is None or src_key > cur["src_key"]:
            cur["src_key"] = src_key
            cur["count"] = agg["count"]
            cur["sid_hits"] = agg["sid_hits"]

    for ev in events:
        if ev[0] in counties:
            counties[ev[0]]["sales"].append(ev)
        else:
            counties[ev[0]] = {"src_key": None, "count": 0, "sid_hits": 0,
                               "sales": [ev]}

    results = []
    for co, c in counties.items():
        sales = [{"parcel": p, "ym": ym, "price": pr}
                 for _, p, ym, pr in c["sales"]]
        if sales:
            newest = max(int(ev["ym"]) for ev in sales)
            window_start = newest - SALES_WINDOW_MONTHS + 1
            recent = [ev for ev in sales if ev["ym"] >= window_start]
            months = max(1, newest - window_start + 1)
            monthly = len(recent) / months
        else:
            monthly = 0.0
        supply_n = c["count"]
        sell_through = (monthly / supply_n * 100.0) if supply_n else 0.0

        by_parcel = {}
        for ev in sales:
            by_parcel.setdefault(ev["parcel"], []).append(
                (int(ev["ym"]), float(ev["price"])))
        flips = []
        for evs in by_parcel.values():
            evs.sort()
            for i, (buy_ym, buy_prc) in enumerate(evs):
                if buy_prc > FLIP_BUY_MAX:
                    continue
                for sell_ym, sell_prc in evs[i + 1:]:
                    if sell_ym - buy_ym > FLIP_WINDOW_MONTHS:
                        break
                    if sell_ym < FLIP_RESALE_MIN_YEAR * 12:
                        continue
                    if sell_prc >= buy_prc * FLIP_SELL_MULT:
                        flips.append((buy_prc, sell_prc))
                        break
        med_buy = statistics.median(b for b, _ in flips) if flips else 0.0
        med_sell = statistics.median(s for _, s in flips) if flips else 0.0
        med_profit = med_sell - med_buy
        sid_pct = (c["sid_hits"] / supply_n * 100.0) if supply_n else 0.0
        results.append({
            "co_no": co,
            "county": _county_name(co),
            "active_vacant_supply": supply_n,
            "monthly_qualified_sales": round(monthly, 3),
            "sell_through_pct": round(sell_through, 3),
            "flips_since_2023": len(flips),
            "median_buy": round(med_buy, 2),
            "median_sell": round(med_sell, 2),
            "median_gross_profit": round(med_profit, 2),
            "sid_cdd_risk_pct": round(sid_pct, 2),
            "sid_cdd_risk_flag": sid_pct >= SID_RISK_FLAG_PCT,
        })

    def pct_ranks(vals):
        order = sorted(range(len(vals)), key=lambda i: vals[i])
        ranks = [0.0] * len(vals)
        n = max(1, len(vals) - 1)
        for rank, i in enumerate(order):
            ranks[i] = rank / n if n else 0.0
        return ranks

    r1 = pct_ranks([r["sell_through_pct"] for r in results])
    r2 = pct_ranks([r["flips_since_2023"] for r in results])
    r3 = pct_ranks([r["median_gross_profit"]
                    if r["flips_since_2023"] >= MIN_FLIPS_FOR_PROFIT_RANK
                    else 0.0 for r in results])
    for i, r in enumerate(results):
        r["score"] = round((r1[i] + r2[i] + r3[i]) / 3.0
                           - (0.15 if r["sid_cdd_risk_flag"] else 0.0), 4)
    results.sort(key=lambda r: r["score"], reverse=True)

    out_dir = config.output_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    ranked_path = out_dir / "fl_counties_ranked.csv"
    pd.DataFrame(results).to_csv(ranked_path, index=False)

    top5 = [r for r in results if r["co_no"] != HIGHLANDS_CO_NO][:5]
    md_path = out_dir / "FL_TOP5_COUNTIES_SUMMARY.md"
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("# FL Top-5 Counties — Vacant Land Liquidity Scan\n\n")
        f.write("| Rank | County | CO_NO | Sell-through % | Flips since 2023 |"
                " Median gross profit | SID/CDD risk % | Score |\n")
        f.write("|---|---|---|---|---|---|---|---|\n")
        for i, r in enumerate(top5, 1):
            f.write(f"| {i} | {r['county']} | {r['co_no']} | "
                    f"{r['sell_through_pct']} | {r['flips_since_2023']} | "
                    f"{r['median_gross_profit']} | {r['sid_cdd_risk_pct']} | "
                    f"{r['score']} |\n")
        f.write("\n")
        for r in top5:
            f.write(
                f"## {r['county'].title()} (CO_NO {r['co_no']})\n"
                f"- Active vacant supply (JV {int(SUPPLY_JV_MIN)}-"
                f"{int(SUPPLY_JV_MAX)}): {r['active_vacant_supply']}\n"
                f"- Qualified vacant sales/mo (last "
                f"{SALES_WINDOW_MONTHS}m): {r['monthly_qualified_sales']}\n"
                f"- Sell-through: {r['sell_through_pct']}%\n"
                f"- Flips since 2023: {r['flips_since_2023']} "
                f"(median buy {r['median_buy']}, median sell "
                f"{r['median_sell']})\n"
                f"- SID/CDD legal risk: {r['sid_cdd_risk_pct']}%"
                f"{' (FLAGGED)' if r['sid_cdd_risk_flag'] else ''}\n\n")
        f.write("_Data vintage: derived from the FDOR NAL/SDF files "
                "present in the fdor input dir at scan time._\n")

    return {"status": "ok", "counties": len(results),
            "ranked_csv": str(ranked_path), "summary_md": str(md_path),
            "top5": [r["county"] for r in top5]}


FDOR_API_BASE = (
    "https://floridarevenue.com/property/dataportal/_api/web/"
    "GetFolderByServerRelativeUrl('/property/dataportal/Documents/"
    "PTO Data Portal/Tax Roll Data Files/{kind}/{year}{suffix}')/Files")


def _fdor_list_files(kind: str, year: int, suffix: str = "F",
                     session=None) -> list:
    """List the official FDOR zip files for a kind/year via SharePoint."""
    import requests
    sess = session or requests.Session()
    url = FDOR_API_BASE.format(kind=kind, year=year, suffix=suffix)
    r = sess.get(url + "?$select=Name,ServerRelativeUrl&$top=200",
                 timeout=60,
                 headers={"Accept": "application/json;odata=verbose"})
    r.raise_for_status()
    return r.json()["d"]["results"]


def download_fdor_files(counties, year: int, suffix: str = "F",
                        kinds=("NAL", "SDF"), session=None) -> dict:
    """Download official FDOR NAL/SDF county zips into <LAND_DATA_DIR>/fdor.

    File names look like 'Highlands 38 Final NAL 2026.zip'; we match on the
    county number token rather than the display name. Streams to a .part
    file then renames so partial downloads are never mistaken for done.
    """
    import requests
    sess = session or requests.Session()
    fdor_dir = config.land_data_dir() / "fdor"
    fdor_dir.mkdir(parents=True, exist_ok=True)
    wanted = {config.COUNTY_CO_NO[c.strip().lower()] for c in counties}
    downloaded, missing = [], []
    for kind in kinds:
        files = _fdor_list_files(kind, year, suffix, session=sess)
        by_co = {}
        for f in files:
            m = re.search(r"\b(\d{2})\b", f["Name"])
            if m:
                by_co[int(m.group(1))] = f
        for co in wanted:
            f = by_co.get(co)
            if not f:
                missing.append(f"{kind}:{co}")
                continue
            dest = fdor_dir / f["Name"]
            if not dest.exists():
                r = sess.get("https://floridarevenue.com"
                             + f["ServerRelativeUrl"], timeout=600,
                             stream=True)
                r.raise_for_status()
                part = dest.with_suffix(dest.suffix + ".part")
                with open(part, "wb") as fh:
                    for chunk in r.iter_content(1 << 20):
                        fh.write(chunk)
                part.rename(dest)
            downloaded.append(str(dest))
    return {"status": "ok", "downloaded": downloaded, "missing": missing,
            "fdor_dir": str(fdor_dir)}


def _county_name(co_no: int) -> str:
    for name, no in config.COUNTY_CO_NO.items():
        if no == co_no:
            return name
    return f"co_{co_no}"
