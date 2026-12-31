"""Pure-stdlib ETL, cleaning, deduplication, and offline geocoding for OPIS fuel CSV.

Handles all known quirks in `fuel-prices-for-be-assessment.csv`:
- 40-char fixed-width trailing whitespace padding in City (1,256 rows)
- Double-encoded UTF-8 mojibake (e.g. L6526 `Stuckeyâ€™s` -> `Stuckey's`)
- Duplicate OPIS Truckstop IDs with differing prices/names (678 IDs)
- Canadian province rows excluded from US contiguous routing (620 rows)
- Non-alphanumeric corrupt addresses (e.g. OPIS 70745 `","`)
- Rolling 3-quote / 3-day average prices (>=5 decimal places)
- Tiered offline geocoding: Interstate Exit (tier='exit') -> City centroid
  (tier='city_centroid') with spatial sanity check against the city centroid.
"""

from __future__ import annotations

import csv
import gzip
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

CANADIAN_PROVINCES: frozenset[str] = frozenset(
    {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"}
)

US_CONTIGUOUS_STATES: frozenset[str] = frozenset(
    {
        "AL", "AR", "AZ", "CA", "CO", "CT", "DC", "DE", "FL", "GA",
        "IA", "ID", "IL", "IN", "KS", "KY", "LA", "MA", "MD", "ME",
        "MI", "MN", "MO", "MS", "MT", "NC", "ND", "NE", "NH", "NJ",
        "NM", "NV", "NY", "OH", "OK", "OR", "PA", "RI", "SC", "SD",
        "TN", "TX", "UT", "VA", "VT", "WA", "WI", "WV", "WY",
    }
)

BRAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Love's", re.compile(r"\bLOVE'?S\b", re.I)),
    ("Flying J", re.compile(r"\bFLYING\s*J\b", re.I)),
    ("Pilot", re.compile(r"\bPILOT\b", re.I)),
    ("One9", re.compile(r"\bONE\s*9\b", re.I)),
    ("TA Express", re.compile(r"\bTA[\s-]*EXPRESS\b", re.I)),
    ("TA", re.compile(r"^(?:TA\b|TRAVEL\s*CENTERS?\s+OF\s+AMERICA\b)", re.I)),
    ("Petro", re.compile(r"^PETRO\b|\bPETRO\s+STOPPING\b", re.I)),
    ("Circle K", re.compile(r"\bCIRCLE\s*K\b", re.I)),
    ("Kwik Trip", re.compile(r"\bKWIK\s*(?:TRIP|STAR)\b", re.I)),
    ("Speedway", re.compile(r"\bSPEEDWAY\b", re.I)),
    ("Casey's", re.compile(r"\bCASEY'?S\b", re.I)),
    ("QuikTrip", re.compile(r"^(?:QUIKTRIP|QT)\b|\bQUIKTRIP\b", re.I)),
    ("7-Eleven", re.compile(r"\b7[\s-]*ELEVEN\b", re.I)),
    ("Allsup's", re.compile(r"\bALLSUP'?S\b", re.I)),
    ("Maverik", re.compile(r"\bMAVERIK\b", re.I)),
    ("Buc-ee's", re.compile(r"\bBUC-?EE'?S\b", re.I)),
    ("Sapp Bros", re.compile(r"\bSAPP\s*BROS\b", re.I)),
    ("Road Ranger", re.compile(r"\bROAD\s*RANGER\b", re.I)),
    ("Ambest", re.compile(r"\bAMBEST\b", re.I)),
    ("Sheetz", re.compile(r"\bSHEETZ\b", re.I)),
    ("Wawa", re.compile(r"\bWAWA\b", re.I)),
    ("RaceTrac", re.compile(r"\bRACE\s*TRAC\b", re.I)),
    ("Kum & Go", re.compile(r"\bKUM\s*&\s*GO\b", re.I)),
    ("Town Pump", re.compile(r"\bTOWN\s*PUMP\b", re.I)),
    ("Little America", re.compile(r"\bLITTLE\s*AMERICA\b", re.I)),
    ("Sinclair", re.compile(r"\bSINCLAIR\b", re.I)),
    ("Chevron", re.compile(r"\bCHEVRON\b", re.I)),
    ("Shell", re.compile(r"\bSHELL\b", re.I)),
    ("ExxonMobil", re.compile(r"\b(?:EXXON|MOBIL)\b", re.I)),
    ("BP", re.compile(r"^BP\b|\bBP\s+(?:SHOP|TRAVEL|FUEL|FOOD)\b", re.I)),
    ("Texaco", re.compile(r"\bTEXACO\b", re.I)),
    ("Valero", re.compile(r"\bVALERO\b", re.I)),
    ("Sunoco", re.compile(r"\bSUNOCO\b", re.I)),
    ("Marathon", re.compile(r"\bMARATHON\b", re.I)),
    ("Citgo", re.compile(r"\bCITGO\b", re.I)),
    ("Phillips 66", re.compile(r"\b(?:PHILLIPS\s*66|CONOCO)\b", re.I)),
    ("CEFCO", re.compile(r"\bCEFCO\b", re.I)),
    ("GetGo", re.compile(r"\bGET\s*GO\b", re.I)),
    ("Roady's", re.compile(r"\bROADY'?S\b", re.I)),
    ("Stuckey's", re.compile(r"\bSTUCKEY'?S\b", re.I)),
    ("Murphy", re.compile(r"\bMURPHY\s*(?:USA|EXPRESS)\b", re.I)),
)

_MOJIBAKE_MARKERS = ("â€", "Ã©", "Ã¨", "Ã±", "Ã³", "Ã¡", "Ã­", "Ãº", "Â")
_WS_RE = re.compile(r"\s+")
_INTERSTATE_RE = re.compile(r"\bI[\s-]*(\d+[A-Z]?)\b|\bINTERSTATE\s*(\d+[A-Z]?)\b", re.I)
_EXIT_RE = re.compile(r"\bEXIT\s*#?\s*(\d+[A-Z]?)(?:\s*-\s*([A-Z]))?\b", re.I)
_EXIT_ALPHA_RE = re.compile(r"\bEXIT\s+([A-Z]-?\d+)\b", re.I)
_PLACE_SUFFIX_RE = re.compile(
    r"\s+\b(?:CITY|TOWN|VILLAGE|CDP|BOROUGH|MUNICIPALITY|UNIFIED|CONSOLIDATED)\b$",
    re.I,
)
_QUANT = Decimal("0.000001")

# Known edge-case city spelling variants in the OPIS dataset vs Census/GeoNames
CITY_ALIASES: dict[tuple[str, str], str] = {
    ("MT VERNON", "IL"): "MOUNT VERNON",
    ("MT VERNON", "OH"): "MOUNT VERNON",
    ("MT VERNON", "TX"): "MOUNT VERNON",
    ("MT VERNON", "IN"): "MOUNT VERNON",
    ("MT VERNON", "MO"): "MOUNT VERNON",
    ("MT PLEASANT", "MI"): "MOUNT PLEASANT",
    ("MT PLEASANT", "TX"): "MOUNT PLEASANT",
    ("MT PLEASANT", "IA"): "MOUNT PLEASANT",
    ("MT STERLING", "KY"): "MOUNT STERLING",
    ("MT STERLING", "OH"): "MOUNT STERLING",
    ("MT AIRY", "NC"): "MOUNT AIRY",
    ("MT CRAWFORD", "VA"): "MOUNT CRAWFORD",
    ("FT WORTH", "TX"): "FORT WORTH",
    ("FT WAYNE", "IN"): "FORT WAYNE",
    ("FT SMITH", "AR"): "FORT SMITH",
    ("FT STOCKTON", "TX"): "FORT STOCKTON",
    ("FT MORGAN", "CO"): "FORT MORGAN",
    ("FT PIERCE", "FL"): "FORT PIERCE",
    ("FT MYERS", "FL"): "FORT MYERS",
    ("ST LOUIS", "MO"): "SAINT LOUIS",
    ("ST PAUL", "MN"): "SAINT PAUL",
    ("ST CLOUD", "MN"): "SAINT CLOUD",
    ("ST JOSEPH", "MO"): "SAINT JOSEPH",
    ("ST CHARLES", "MO"): "SAINT CHARLES",
    ("ST GEORGE", "UT"): "SAINT GEORGE",
    ("ST AUGUSTINE", "FL"): "SAINT AUGUSTINE",
    ("ST JOHNS", "MI"): "SAINT JOHNS",
    ("ST ALBANS", "VT"): "SAINT ALBANS",
    ("STE GENEVIEVE", "MO"): "SAINTE GENEVIEVE",
    ("DE KALB", "IL"): "DEKALB",
    ("DES MOINES", "IA"): "DES MOINES",
    ("EAST ST LOUIS", "IL"): "EAST SAINT LOUIS",
    ("N LITTLE ROCK", "AR"): "NORTH LITTLE ROCK",
    ("S BEND", "IN"): "SOUTH BEND",
    ("W MEMPHIS", "AR"): "WEST MEMPHIS",
}

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DEFAULT_CITIES_PATH = DEFAULT_DATA_DIR / "us_cities.csv.gz"
DEFAULT_EXITS_PATH = DEFAULT_DATA_DIR / "interstate_exits.json.gz"
DEFAULT_OUTPUT_CSV = DEFAULT_DATA_DIR / "stations_geocoded.csv"


@dataclass
class CleanedStation:
    opis_id: int
    name: str
    brand: str
    address: str
    city: str
    city_normalized: str
    state: str
    country: str
    rack_id: int
    price_median: Decimal
    price_mean: Decimal
    price_min: Decimal
    price_max: Decimal
    quote_count: int
    is_rolling_avg: bool
    interstate: str = ""
    exit_number: str = ""
    latitude: float | None = None
    longitude: float | None = None
    geocode_precision: str = "unresolved"

    def to_csv_row(self) -> dict[str, str]:
        d = asdict(self)
        d["price_median"] = f"{self.price_median:.6f}"
        d["price_mean"] = f"{self.price_mean:.6f}"
        d["price_min"] = f"{self.price_min:.6f}"
        d["price_max"] = f"{self.price_max:.6f}"
        d["is_rolling_avg"] = "true" if self.is_rolling_avg else "false"
        d["latitude"] = "" if self.latitude is None else f"{self.latitude:.6f}"
        d["longitude"] = "" if self.longitude is None else f"{self.longitude:.6f}"
        return {k: str(v) for k, v in d.items()}


def repair_mojibake(text: str) -> str:
    """Repair double-encoded UTF-8 mojibake (e.g. `â€™` -> `'`)."""
    if not text or all(ord(c) < 128 for c in text):
        return text
    if any(m in text for m in _MOJIBAKE_MARKERS):
        for enc in ("cp1252", "latin-1"):
            try:
                fixed = text.encode(enc).decode("utf-8")
                text = fixed
                break
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
    # Normalize smart punctuation to clean ASCII equivalents for search/display
    return (
        text.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u00a0", " ")
    )


def normalize_whitespace(text: str) -> str:
    return _WS_RE.sub(" ", repair_mojibake(text)).strip()


def normalize_city_key(city: str) -> str:
    """Return canonical uppercase city lookup key."""
    cleaned = normalize_whitespace(city).upper()
    cleaned = cleaned.replace("’", "'").replace(".", "")
    cleaned = _PLACE_SUFFIX_RE.sub("", cleaned).strip()
    return _WS_RE.sub(" ", cleaned)


def _city_key_variants(city_norm: str, state: str) -> list[str]:
    """Generate ordered candidate keys for matching city centroids."""
    variants: list[str] = [city_norm]
    if (city_norm, state) in CITY_ALIASES:
        variants.append(CITY_ALIASES[(city_norm, state)])

    # Expand/contract common abbreviations
    swaps = (
        (r"^ST\s+", "SAINT "),
        (r"^SAINT\s+", "ST "),
        (r"^MT\s+", "MOUNT "),
        (r"^MOUNT\s+", "MT "),
        (r"^FT\s+", "FORT "),
        (r"^FORT\s+", "FT "),
        (r"^N\s+", "NORTH "),
        (r"^S\s+", "SOUTH "),
        (r"^E\s+", "EAST "),
        (r"^W\s+", "WEST "),
        (r"^STE\s+", "SAINTE "),
        (r"^PT\s+", "PORT "),
    )
    for pat, repl in swaps:
        swapped = re.sub(pat, repl, city_norm)
        if swapped != city_norm:
            variants.append(swapped)

    # Space/hyphen/apostrophe insensitive fallback variants
    extra: list[str] = []
    for v in variants:
        if "-" in v:
            extra.append(v.replace("-", " "))
            extra.append(v.replace("-", ""))
        if "'" in v:
            extra.append(v.replace("'", ""))
        if " " in v:
            extra.append(v.replace(" ", ""))
        if "EAST ST " in v:
            extra.append(v.replace("EAST ST ", "EAST SAINT "))
        if "NORTH ST " in v:
            extra.append(v.replace("NORTH ST ", "NORTH SAINT "))
        if "SOUTH ST " in v:
            extra.append(v.replace("SOUTH ST ", "SOUTH SAINT "))
        if "WEST ST " in v:
            extra.append(v.replace("WEST ST ", "WEST SAINT "))
        if "MOUNT " in v:
            extra.append(v.replace("MOUNT ", "MT "))
        if "SAINT " in v:
            extra.append(v.replace("SAINT ", "ST "))
        if "FORT " in v:
            extra.append(v.replace("FORT ", "FT "))
        if "TOWNSHIP" in v:
            extra.append(v.replace(" TOWNSHIP", "").strip())
    variants.extend(extra)

    # Deduplicate preserving order
    seen: set[str] = set()
    out: list[str] = []
    for v in variants:
        v = _WS_RE.sub(" ", v).strip()
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def extract_brand(name: str) -> str:
    """Classify truckstop brand from station name."""
    cleaned = normalize_whitespace(name)
    for brand, pattern in BRAND_PATTERNS:
        if pattern.search(cleaned):
            return brand
    return "Independent"


def parse_interstate_exit(address: str) -> tuple[str, str]:
    """Parse primary `(interstate, exit_number)` from OPIS address string."""
    if not address:
        return "", ""
    addr = normalize_whitespace(address).upper()

    interstate = ""
    mi = _INTERSTATE_RE.search(addr)
    if mi:
        num = (mi.group(1) or mi.group(2) or "").upper()
        # Filter out bogus 3+ digit non-interstate artifacts > 999
        base_digits = re.match(r"(\d+)", num)
        if base_digits and int(base_digits.group(1)) <= 995:
            interstate = f"I-{num}"

    exit_num = ""
    me = _EXIT_RE.search(addr)
    if me:
        num = me.group(1).upper()
        suffix = (me.group(2) or "").upper()
        exit_num = f"{num}{suffix}"
    else:
        ma = _EXIT_ALPHA_RE.search(addr)
        if ma:
            exit_num = ma.group(1).replace("-", "").upper()

    return interstate, exit_num


def _prefer_city_display(variants: list[str]) -> str:
    """Choose the cleanest casing variant among duplicate city spellings."""
    # Prefer mixed-case over ALL CAPS (e.g. 'McComb' over 'Mccomb', 'Salina' over 'SALINA')
    mixed = [v for v in variants if v != v.upper() and v != v.lower()]
    if mixed:
        # Prefer one with uppercase after internal cap patterns like 'McC'
        return sorted(mixed, key=lambda s: (-sum(1 for c in s if c.isupper()), s))[0]
    return variants[0].title()


def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.7613
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def load_and_clean_csv(
    csv_path: Path,
    *,
    include_canada: bool = False,
) -> tuple[list[CleanedStation], dict[str, int]]:
    """Read raw OPIS CSV, repair anomalies, exclude Canada, and dedup by OPIS ID."""
    stats: dict[str, int] = {
        "raw_rows": 0,
        "canadian_rows_excluded": 0,
        "us_rows": 0,
        "mojibake_repaired": 0,
        "whitespace_trimmed": 0,
        "corrupt_addresses_cleared": 0,
        "unique_us_stations": 0,
        "duplicate_rows_collapsed": 0,
    }
    groups: dict[int, list[dict[str, str]]] = defaultdict(list)

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            stats["raw_rows"] += 1
            state = normalize_whitespace(row["State"]).upper()
            if state in CANADIAN_PROVINCES and not include_canada:
                stats["canadian_rows_excluded"] += 1
                continue
            if state not in US_CONTIGUOUS_STATES and not include_canada:
                stats["canadian_rows_excluded"] += 1
                continue

            raw_name = row["Truckstop Name"]
            raw_addr = row["Address"]
            raw_city = row["City"]
            if any(m in raw_name for m in _MOJIBAKE_MARKERS) or any(
                m in raw_addr for m in _MOJIBAKE_MARKERS
            ) or any(m in raw_city for m in _MOJIBAKE_MARKERS):
                stats["mojibake_repaired"] += 1

            name = normalize_whitespace(raw_name)
            addr = normalize_whitespace(raw_addr)
            city = normalize_whitespace(raw_city)
            if name != raw_name or addr != raw_addr or city != raw_city:
                stats["whitespace_trimmed"] += 1

            if addr and not any(ch.isalnum() for ch in addr):
                addr = ""
                stats["corrupt_addresses_cleared"] += 1

            opis_id = int(row["OPIS Truckstop ID"].strip())
            rack_id = int(row["Rack ID"].strip())
            price_str = row["Retail Price"].strip()

            groups[opis_id].append(
                {
                    "name": name,
                    "address": addr,
                    "city": city,
                    "state": state,
                    "rack_id": str(rack_id),
                    "price_str": price_str,
                }
            )
            stats["us_rows"] += 1

    stations: list[CleanedStation] = []
    for opis_id in sorted(groups.keys()):
        grp = groups[opis_id]
        # Canonical name: longest descriptive string (tie-break lexicographically)
        best_name = sorted({g["name"] for g in grp}, key=lambda s: (-len(s), s))[0]
        city_display = _prefer_city_display([g["city"] for g in grp])
        state = grp[0]["state"]
        address = max((g["address"] for g in grp), key=len, default="")
        rack_id = int(grp[0]["rack_id"])
        country = "CA" if state in CANADIAN_PROVINCES else "US"

        decimals = [Decimal(g["price_str"]) for g in grp]
        is_rolling = any(
            "." in g["price_str"] and len(g["price_str"].split(".")[1]) >= 5
            for g in grp
        )
        p_med = Decimal(str(statistics.median(decimals))).quantize(_QUANT, rounding=ROUND_HALF_UP)
        p_mean = (sum(decimals) / Decimal(len(decimals))).quantize(_QUANT, rounding=ROUND_HALF_UP)
        p_min = min(decimals).quantize(_QUANT, rounding=ROUND_HALF_UP)
        p_max = max(decimals).quantize(_QUANT, rounding=ROUND_HALF_UP)

        interstate, exit_number = parse_interstate_exit(address)
        stations.append(
            CleanedStation(
                opis_id=opis_id,
                name=best_name,
                brand=extract_brand(best_name),
                address=address,
                city=city_display,
                city_normalized=normalize_city_key(city_display),
                state=state,
                country=country,
                rack_id=rack_id,
                price_median=p_med,
                price_mean=p_mean,
                price_min=p_min,
                price_max=p_max,
                quote_count=len(grp),
                is_rolling_avg=is_rolling,
                interstate=interstate,
                exit_number=exit_number,
            )
        )

    stats["unique_us_stations"] = len(stations)
    stats["duplicate_rows_collapsed"] = stats["us_rows"] - len(stations)
    return stations, stats


def load_city_lookup(cities_path: Path = DEFAULT_CITIES_PATH) -> dict[tuple[str, str], tuple[float, float]]:
    """Load `(name_normalized, state) -> (lat, lon)` from `us_cities.csv.gz`."""
    lookup: dict[tuple[str, str], tuple[float, float]] = {}
    pop_seen: dict[tuple[str, str], int] = {}
    opener = gzip.open if cities_path.suffix == ".gz" else open
    with opener(cities_path, "rt", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            st = row["state"].strip().upper()
            name_norm = row["name_normalized"].strip().upper()
            lat = float(row["latitude"])
            lon = float(row["longitude"])
            pop = int(row.get("population") or 0)
            key = (name_norm, st)
            if key not in lookup or pop > pop_seen.get(key, -1):
                lookup[key] = (lat, lon)
                pop_seen[key] = pop
    return lookup


def load_exit_lookup(exits_path: Path | None = DEFAULT_EXITS_PATH) -> dict[str, tuple[float, float]]:
    """Load `'STATE|I-XX|EXIT' -> (lat, lon)` from optional `interstate_exits.json.gz`."""
    if not exits_path or not exits_path.exists():
        return {}
    opener = gzip.open if exits_path.suffix == ".gz" else open
    with opener(exits_path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    out: dict[str, tuple[float, float]] = {}
    for k, v in raw.items():
        if isinstance(v, (list, tuple)) and len(v) == 2:
            out[k.upper()] = (float(v[0]), float(v[1]))
    return out


def _lookup_city(
    city_norm: str,
    state: str,
    city_lookup: dict[tuple[str, str], tuple[float, float]],
    compact_index: dict[tuple[str, str], tuple[float, float]],
) -> tuple[float, float] | None:
    for cand in _city_key_variants(city_norm, state):
        if (cand, state) in city_lookup:
            return city_lookup[(cand, state)]
        compact = re.sub(r"[^A-Z0-9]", "", cand)
        if (compact, state) in compact_index:
            return compact_index[(compact, state)]
    return None


def _lookup_exit(
    state: str,
    interstate: str,
    exit_number: str,
    exit_lookup: dict[str, tuple[float, float]],
) -> tuple[float, float] | None:
    if not (state and interstate and exit_number):
        return None
    norm_i = interstate.upper().replace(" ", "")
    norm_e = exit_number.upper().replace("-", "").replace(" ", "")
    candidates = [f"{state}|{norm_i}|{norm_e}"]
    # Strip leading zeros (e.g. '05' -> '5')
    if norm_e.isdigit():
        candidates.append(f"{state}|{norm_i}|{int(norm_e)}")
    # Base numeric exit fallback (e.g. '144B' -> '144') — verified by city proximity
    m = re.match(r"^(\d+)[A-Z]$", norm_e)
    if m:
        candidates.append(f"{state}|{norm_i}|{int(m.group(1))}")
    for key in candidates:
        if key in exit_lookup:
            return exit_lookup[key]
    return None


def geocode_stations(
    stations: Iterable[CleanedStation],
    *,
    cities_path: Path = DEFAULT_CITIES_PATH,
    exits_path: Path | None = DEFAULT_EXITS_PATH,
    max_exit_deviation_miles: float = 25.0,
) -> dict[str, int]:
    """Attach offline `(latitude, longitude, geocode_precision)` in place."""
    city_lookup = load_city_lookup(cities_path)
    compact_index: dict[tuple[str, str], tuple[float, float]] = {}
    for (name_norm, st), coords in city_lookup.items():
        compact = re.sub(r"[^A-Z0-9]", "", name_norm)
        compact_index.setdefault((compact, st), coords)

    exit_lookup = load_exit_lookup(exits_path)

    counts: Counter[str] = Counter()
    exit_rejected_distance = 0

    for stn in stations:
        city_coords = _lookup_city(stn.city_normalized, stn.state, city_lookup, compact_index)
        exit_coords = _lookup_exit(stn.state, stn.interstate, stn.exit_number, exit_lookup) if exit_lookup else None

        if exit_coords is not None:
            if city_coords is None or _haversine_miles(
                exit_coords[0], exit_coords[1], city_coords[0], city_coords[1]
            ) <= max_exit_deviation_miles:
                stn.latitude, stn.longitude = exit_coords
                stn.geocode_precision = "exit"
                counts["exit"] += 1
                continue
            exit_rejected_distance += 1

        if city_coords is not None:
            stn.latitude, stn.longitude = city_coords
            stn.geocode_precision = "city_centroid"
            counts["city_centroid"] += 1
            continue

        stn.latitude = None
        stn.longitude = None
        stn.geocode_precision = "unresolved"
        counts["unresolved"] += 1

    result = dict(counts)
    result["exit_rejected_distance"] = exit_rejected_distance
    result["city_lookup_size"] = len(city_lookup)
    result["exit_lookup_size"] = len(exit_lookup)
    return result


CSV_OUTPUT_FIELDS = [
    "opis_id",
    "name",
    "brand",
    "address",
    "city",
    "city_normalized",
    "state",
    "country",
    "rack_id",
    "price_median",
    "price_mean",
    "price_min",
    "price_max",
    "quote_count",
    "is_rolling_avg",
    "interstate",
    "exit_number",
    "latitude",
    "longitude",
    "geocode_precision",
]


def write_geocoded_csv(stations: Iterable[CleanedStation], output_path: Path = DEFAULT_OUTPUT_CSV) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_OUTPUT_FIELDS)
        writer.writeheader()
        for stn in stations:
            writer.writerow(stn.to_csv_row())


def run_etl(
    csv_path: Path,
    *,
    cities_path: Path = DEFAULT_CITIES_PATH,
    exits_path: Path | None = DEFAULT_EXITS_PATH,
    output_path: Path = DEFAULT_OUTPUT_CSV,
) -> tuple[list[CleanedStation], dict[str, int]]:
    stations, stats = load_and_clean_csv(csv_path)
    geo_stats = geocode_stations(stations, cities_path=cities_path, exits_path=exits_path)
    stats.update({f"geo_{k}": v for k, v in geo_stats.items()})
    write_geocoded_csv(stations, output_path)
    return stations, stats
