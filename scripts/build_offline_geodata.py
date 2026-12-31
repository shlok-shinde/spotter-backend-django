"""One-time offline geodata builder for Spotter AI Fuel Optimization API.

Produces committed, zero-runtime-API lookup datasets in `apps/routing/data/`:
1. `us_cities.csv.gz` — combined US Census 2024 Gazetteer Places (public domain)
   + GeoNames `US.zip` populated places (CC-BY 4.0) + one-time batch fallback
   for any tiny remainder of unincorporated hamlets in the OPIS CSV.
2. `interstate_exits.json.gz` — best-effort highway exit coordinates queried
   once from OSM Overpass (`highway=motorway_junction`) for exact Interstate
   exit matching (upgrades ~53% of US stations from city centroid to exit level).
3. `stations_geocoded.csv` — cleaned, deduplicated, pre-geocoded US truckstops.

Pure Python stdlib only. Run from repository root:
    python3 scripts/build_offline_geodata.py
    python3 scripts/build_offline_geodata.py --skip-exits
"""

from __future__ import annotations

import argparse
import csv
import gzip
import importlib.util
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_csv_etl():
    etl_path = ROOT / "apps" / "routing" / "services" / "csv_etl.py"
    spec = importlib.util.spec_from_file_location("csv_etl_standalone", etl_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {etl_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["csv_etl_standalone"] = mod
    spec.loader.exec_module(mod)
    return mod


_etl = _load_csv_etl()
DEFAULT_CITIES_PATH = _etl.DEFAULT_CITIES_PATH
DEFAULT_EXITS_PATH = _etl.DEFAULT_EXITS_PATH
DEFAULT_OUTPUT_CSV = _etl.DEFAULT_OUTPUT_CSV
US_CONTIGUOUS_STATES = _etl.US_CONTIGUOUS_STATES
_lookup_city = _etl._lookup_city
load_and_clean_csv = _etl.load_and_clean_csv
normalize_city_key = _etl.normalize_city_key
run_etl = _etl.run_etl

RAW_CSV = ROOT / "fuel-prices-for-be-assessment.csv"
USER_AGENT = "SpotterFuelSeekDataBuilder/1.0 (https://spotter.ai)"

CENSUS_GAZ_URL = (
    "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/"
    "2024_Gazetteer/2024_Gaz_place_national.zip"
)
CENSUS_COUSUBS_URL = (
    "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/"
    "2024_Gazetteer/2024_Gaz_cousubs_national.zip"
)
GEONAMES_US_URL = "https://download.geonames.org/export/dump/US.zip"
OVERPASS_URLS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)


def _http_get(url: str, timeout: int = 45) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_post_form(url: str, form: dict[str, str], timeout: int = 45) -> bytes:
    data = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_census_places() -> dict[tuple[str, str], dict[str, object]]:
    """Download US Census 2024 Gazetteer Places (public domain)."""
    print(f"[1/4] Downloading Census Gazetteer: {CENSUS_GAZ_URL}")
    blob = _http_get(CENSUS_GAZ_URL, timeout=60)
    places: dict[tuple[str, str], dict[str, object]] = {}
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        txt_names = [n for n in zf.namelist() if n.endswith(".txt")]
        if not txt_names:
            raise RuntimeError("No .txt file inside Census Gazetteer zip")
        with zf.open(txt_names[0]) as fh:
            text = io.TextIOWrapper(fh, encoding="latin-1")
            reader = csv.DictReader(text, delimiter="\t")
            for row in reader:
                row = {k.strip(): (v.strip() if v else "") for k, v in row.items()}
                st = row.get("USPS", "").upper()
                if st not in US_CONTIGUOUS_STATES:
                    continue
                raw_name = row.get("NAME", "")
                clean_name = re.sub(
                    r"\s+(?:city|town|village|CDP|borough|municipality|"
                    r"unified government.*|consolidated government.*)$",
                    "",
                    raw_name,
                    flags=re.I,
                ).strip()
                norm = normalize_city_key(clean_name)
                if not norm:
                    continue
                try:
                    lat = float(row["INTPTLAT"])
                    lon = float(row["INTPTLONG"])
                except (KeyError, ValueError):
                    continue
                key = (norm, st)
                # Prefer incorporated places over CDPs when duplicate names exist
                is_cdp = "CDP" in raw_name
                if key not in places or (places[key]["_is_cdp"] and not is_cdp):
                    places[key] = {
                        "name": clean_name,
                        "name_normalized": norm,
                        "state": st,
                        "latitude": lat,
                        "longitude": lon,
                        "population": 0,
                        "source": "census",
                        "_is_cdp": is_cdp,
                    }
    print(f"      Loaded {len(places)} contiguous US Census places.")
    return places


def merge_census_cousubs(places: dict[tuple[str, str], dict[str, object]]) -> int:
    """Download US Census 2024 Gazetteer County Subdivisions (townships/towns)."""
    print(f"[2/4] Downloading Census County Subdivisions: {CENSUS_COUSUBS_URL}")
    blob = _http_get(CENSUS_COUSUBS_URL, timeout=60)
    added = 0
    suffix_re = re.compile(
        r"\s+(?:CCD|township|town|city|borough|village|charter township|"
        r"plantation|precinct|district|election precinct|magisterial district|"
        r"civil district|county subdivision|barrio|UT|unorganized territory|"
        r"gore|grant|location|purchase)$",
        re.I,
    )
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        txt_names = [n for n in zf.namelist() if n.endswith(".txt")]
        if not txt_names:
            raise RuntimeError("No .txt file inside Census cousubs zip")
        with zf.open(txt_names[0]) as fh:
            text = io.TextIOWrapper(fh, encoding="latin-1")
            reader = csv.DictReader(text, delimiter="\t")
            for row in reader:
                row = {k.strip(): (v.strip() if v else "") for k, v in row.items()}
                st = row.get("USPS", "").upper()
                if st not in US_CONTIGUOUS_STATES:
                    continue
                raw_name = row.get("NAME", "")
                if not raw_name:
                    continue
                # Strip county subdivision type suffixes (e.g. 'Bensalem township' -> 'Bensalem')
                clean_name = suffix_re.sub("", raw_name).strip()
                norm = normalize_city_key(clean_name)
                if not norm:
                    continue
                key = (norm, st)
                if key in places:
                    continue
                try:
                    lat = float(row["INTPTLAT"])
                    lon = float(row["INTPTLONG"])
                except (KeyError, ValueError):
                    continue
                places[key] = {
                    "name": clean_name,
                    "name_normalized": norm,
                    "state": st,
                    "latitude": lat,
                    "longitude": lon,
                    "population": 0,
                    "source": "census_cousub",
                    "_is_cdp": False,
                }
                added += 1
    print(f"      Added {added} contiguous US Census county subdivisions (total: {len(places)}).")
    return added


def merge_geonames_places(places: dict[tuple[str, str], dict[str, object]]) -> int:
    """Download GeoNames US.zip and add populated places + population counts."""
    print(f"[2/4] Downloading GeoNames US.zip: {GEONAMES_US_URL}")
    blob = _http_get(GEONAMES_US_URL, timeout=90)
    added = 0
    pop_updated = 0
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        with zf.open("US.txt") as fh:
            for raw_line in io.TextIOWrapper(fh, encoding="utf-8", errors="replace"):
                parts = raw_line.rstrip("\n").split("\t")
                if len(parts) < 15:
                    continue
                feat_class = parts[6]
                feat_code = parts[7]
                if feat_class != "P" or feat_code == "PPLQ":  # skip abandoned places
                    continue
                st = parts[10].strip().upper()
                if st not in US_CONTIGUOUS_STATES:
                    continue
                name = parts[1].strip()
                ascii_name = parts[2].strip() or name
                try:
                    lat = float(parts[4])
                    lon = float(parts[5])
                    pop = int(parts[14]) if parts[14].isdigit() else 0
                except ValueError:
                    continue

                for candidate_name in {ascii_name, name}:
                    norm = normalize_city_key(candidate_name)
                    if not norm:
                        continue
                    key = (norm, st)
                    if key not in places:
                        places[key] = {
                            "name": ascii_name,
                            "name_normalized": norm,
                            "state": st,
                            "latitude": lat,
                            "longitude": lon,
                            "population": pop,
                            "source": "geonames",
                            "_is_cdp": False,
                        }
                        added += 1
                    else:
                        existing = places[key]
                        if pop > int(existing["population"]):
                            existing["population"] = pop
                            # If GeoNames adds pop to a GeoNames entry with higher pop, update coords
                            if existing["source"] == "geonames":
                                existing["latitude"] = lat
                                existing["longitude"] = lon
                            pop_updated += 1
    print(f"      Added {added} GeoNames populated places; updated {pop_updated} populations.")
    return added


def resolve_remaining_cities_via_nominatim(
    places: dict[tuple[str, str], dict[str, object]],
    csv_path: Path,
    max_cities: int = 60,
) -> int:
    """Resolve any OPIS (City, State) still missing from Census + GeoNames."""
    stations, _ = load_and_clean_csv(csv_path)
    city_lookup = {
        (str(v["name_normalized"]), str(v["state"])): (float(v["latitude"]), float(v["longitude"]))
        for v in places.values()
    }
    compact_index: dict[tuple[str, str], tuple[float, float]] = {}
    for (n, s), c in city_lookup.items():
        compact_index.setdefault((re.sub(r"[^A-Z0-9]", "", n), s), c)

    missing: dict[tuple[str, str], str] = {}
    for stn in stations:
        if _lookup_city(stn.city_normalized, stn.state, city_lookup, compact_index) is None:
            missing[(stn.city_normalized, stn.state)] = stn.city

    if not missing:
        print("      0 missing OPIS (City, State) pairs!")
        return 0

    print(f"      Missing {len(missing)} OPIS cities. Sample: {list(sorted(missing.values()))[:15]}")
    if max_cities <= 0:
        return 0
    print(f"      Resolving up to {max_cities} missing OPIS cities via Nominatim (1 req/sec)...")
    resolved = 0
    for (norm, st), display in list(sorted(missing.items()))[:max_cities]:
        q = urllib.parse.urlencode(
            {
                "city": display,
                "state": st,
                "country": "USA",
                "format": "json",
                "limit": 3,
                "addressdetails": 1,
            }
        )
        url = f"https://nominatim.openstreetmap.org/search?{q}"
        try:
            body = _http_get(url, timeout=12)
            data = json.loads(body.decode("utf-8"))
            picked = None
            for cand in data:
                addr = cand.get("address") or {}
                iso = (addr.get("ISO3166-2-lvl4") or "").upper()
                if iso == f"US-{st}":
                    picked = cand
                    break
            if picked is None and data:
                # Fallback to broader free-text query within US state if city param missed hamlet
                picked = None
            if picked is None:
                q2 = urllib.parse.urlencode(
                    {
                        "q": f"{display}, {st}, USA",
                        "format": "json",
                        "limit": 3,
                        "addressdetails": 1,
                    }
                )
                body2 = _http_get(f"https://nominatim.openstreetmap.org/search?{q2}", timeout=12)
                data2 = json.loads(body2.decode("utf-8"))
                for cand in data2:
                    addr = cand.get("address") or {}
                    iso = (addr.get("ISO3166-2-lvl4") or "").upper()
                    if iso == f"US-{st}":
                        picked = cand
                        break
                time.sleep(1.05)
            if picked:
                lat = float(picked["lat"])
                lon = float(picked["lon"])
                if 24.0 <= lat <= 50.0 and -125.5 <= lon <= -66.5:
                    places[(norm, st)] = {
                        "name": display,
                        "name_normalized": norm,
                        "state": st,
                        "latitude": lat,
                        "longitude": lon,
                        "population": 0,
                        "source": "nominatim",
                        "_is_cdp": False,
                    }
                    resolved += 1
        except Exception as exc:
            print(f"        warn: {display}, {st}: {exc}")
        time.sleep(1.05)
    print(f"      Resolved {resolved}/{len(missing)} missing cities via Nominatim.")
    return resolved


def write_cities_gz(
    places: dict[tuple[str, str], dict[str, object]],
    out_path: Path = DEFAULT_CITIES_PATH,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["name", "name_normalized", "state", "latitude", "longitude", "population", "source"]
    with gzip.open(out_path, "wt", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for key in sorted(places.keys()):
            row = places[key]
            writer.writerow(
                {
                    "name": row["name"],
                    "name_normalized": row["name_normalized"],
                    "state": row["state"],
                    "latitude": f"{float(row['latitude']):.6f}",
                    "longitude": f"{float(row['longitude']):.6f}",
                    "population": int(row["population"]),
                    "source": row["source"],
                }
            )
    size_kb = out_path.stat().st_size / 1024
    print(f"      Wrote {out_path.relative_to(ROOT)} ({len(places)} rows, {size_kb:.1f} KB)")


def _query_overpass(ql: str, timeout: int = 35) -> dict | None:
    for url in OVERPASS_URLS:
        try:
            body = _http_post_form(url, {"data": ql}, timeout=timeout)
            return json.loads(body.decode("utf-8"))
        except Exception as exc:
            print(f"        overpass warn ({url}): {exc}")
    return None


def build_interstate_exits(
    csv_path: Path,
    out_path: Path = DEFAULT_EXITS_PATH,
    max_seconds: int = 150,
) -> dict[str, list[float]]:
    """Best-effort OSM Overpass extraction for Interstate exit nodes per state."""
    print("[3/4] Fetching OSM Interstate exits (time-boxed best effort)...")
    stations, _ = load_and_clean_csv(csv_path)
    needed_by_state: dict[str, set[tuple[str, str]]] = {}
    for stn in stations:
        if stn.interstate and stn.exit_number:
            needed_by_state.setdefault(stn.state, set()).add(
                (stn.interstate.upper(), stn.exit_number.upper())
            )

    # Order states by number of unique exits needed (highest ROI first)
    ordered_states = sorted(
        needed_by_state.items(), key=lambda kv: len(kv[1]), reverse=True
    )
    total_needed = sum(len(v) for v in needed_by_state.values())
    print(f"      Targeting {total_needed} unique (State, I-XX, Exit) triples across {len(ordered_states)} states.")

    exits_map: dict[str, list[float]] = {}
    start_ts = time.monotonic()

    # Query states in clean small batches using ISO3166-2 areas for accuracy
    for idx, (st, pairs) in enumerate(ordered_states, start=1):
        if time.monotonic() - start_ts > max_seconds:
            print(f"      Time budget ({max_seconds}s) reached after {idx - 1}/{len(ordered_states)} states.")
            break
        interstates = sorted({p[0].replace("I-", "") for p in pairs})
        if not interstates:
            continue
        # Match OSM motorway refs like "I 80", "I-80", "I 80;I 90"
        ref_alt = "|".join(re.escape(i) for i in interstates)
        # Fetch motorway ways (for Interstate ref -> node id mapping) + junction nodes (lat/lon + exit ref)
        ql = (
            f'[out:json][timeout:25];'
            f'area["ISO3166-2"="US-{st}"]->.st;'
            f'way(area.st)["highway"="motorway"]["ref"~"(^|[;[:space:]])I[[:space:]-]*({ref_alt})([;[:space:]]|$)"]->.mw;'
            f'(.mw; node(w.mw)["highway"="motorway_junction"]["ref"];);'
            f'out body qt;'
        )
        data = _query_overpass(ql, timeout=35)
        if not data:
            time.sleep(1.5)
            continue

        # Map node_id -> set of interstate refs from containing motorway ways
        node_to_interstates: dict[int, set[str]] = {}
        junction_nodes: dict[int, tuple[float, float, str]] = {}
        for el in data.get("elements", []):
            etype = el.get("type")
            if etype == "way":
                ref_raw = el.get("tags", {}).get("ref", "")
                found = re.findall(r"\bI[\s-]*(\d+[A-Z]?)\b", ref_raw.upper())
                if not found:
                    continue
                i_refs = {f"I-{num}" for num in found}
                for nid in el.get("nodes", []):
                    node_to_interstates.setdefault(nid, set()).update(i_refs)
            elif etype == "node":
                ref = el.get("tags", {}).get("ref", "").strip().upper()
                if ref and "lat" in el and "lon" in el:
                    junction_nodes[el["id"]] = (float(el["lat"]), float(el["lon"]), ref)

        state_matched = 0
        for nid, (lat, lon, raw_ref) in junction_nodes.items():
            i_refs = node_to_interstates.get(nid, set())
            if not i_refs:
                continue
            for part in re.split(r"[;/,]+", raw_ref):
                exit_tok = re.sub(r"[^A-Z0-9]", "", part.strip().upper())
                if not exit_tok:
                    continue
                for i_ref in i_refs:
                    key = f"{st}|{i_ref}|{exit_tok}"
                    if key not in exits_map:
                        exits_map[key] = [round(lat, 6), round(lon, 6)]
                        if (i_ref, exit_tok) in pairs:
                            state_matched += 1
        print(f"      [{idx:2d}/{len(ordered_states)}] {st}: +{state_matched}/{len(pairs)} needed exits (total stored: {len(exits_map)})")
        time.sleep(0.35)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out_path, "wt", encoding="utf-8") as f:
        json.dump(exits_map, f, separators=(",", ":"))
    size_kb = out_path.stat().st_size / 1024
    print(f"      Wrote {out_path.relative_to(ROOT)} ({len(exits_map)} exit keys, {size_kb:.1f} KB)")
    return exits_map


def main() -> int:
    parser = argparse.ArgumentParser(description="Build offline US geodata & pre-geocoded stations CSV.")
    parser.add_argument("--skip-cities", action="store_true", help="Reuse existing us_cities.csv.gz")
    parser.add_argument("--with-geonames", action="store_true", help="Also merge 71MB GeoNames US.zip")
    parser.add_argument("--skip-exits", action="store_true", help="Skip OSM Overpass interstate exit fetch")
    parser.add_argument("--max-nominatim", type=int, default=200, help="Max missing cities to resolve via Nominatim")
    parser.add_argument("--exits-timeout", type=int, default=180, help="Total seconds budget for Overpass exit fetch")
    args = parser.parse_args()

    if not args.skip_cities or not DEFAULT_CITIES_PATH.exists():
        places = fetch_census_places()
        merge_census_cousubs(places)
        if args.with_geonames:
            try:
                merge_geonames_places(places)
            except Exception as exc:
                print(f"      warn: skipping GeoNames ({exc})")
        resolve_remaining_cities_via_nominatim(places, RAW_CSV, max_cities=args.max_nominatim)
        write_cities_gz(places, DEFAULT_CITIES_PATH)
    else:
        print(f"[1-2/4] Reusing existing {DEFAULT_CITIES_PATH.relative_to(ROOT)}")

    if not args.skip_exits:
        build_interstate_exits(RAW_CSV, DEFAULT_EXITS_PATH, max_seconds=args.exits_timeout)
    else:
        print("[3/4] Skipping OSM interstate exits fetch.")

    print("[4/4] Running offline ETL & geocoding -> stations_geocoded.csv")
    _, stats = run_etl(
        RAW_CSV,
        cities_path=DEFAULT_CITIES_PATH,
        exits_path=DEFAULT_EXITS_PATH if DEFAULT_EXITS_PATH.exists() else None,
        output_path=DEFAULT_OUTPUT_CSV,
    )
    print("\n=== ETL SUMMARY ===")
    for k, v in sorted(stats.items()):
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
