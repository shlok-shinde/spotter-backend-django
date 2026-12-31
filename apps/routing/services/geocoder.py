"""Zero-call local US geocoder with cached Census/Nominatim fallback."""

from __future__ import annotations

import csv
import gzip
import hashlib
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .exceptions import InvalidLocationError, OutOfCoverageError

logger = logging.getLogger(__name__)

# Contiguous US bounding box (48 states + DC)
US_LAT_MIN = 24.0
US_LAT_MAX = 50.0
US_LON_MIN = -125.5
US_LON_MAX = -66.5

USER_AGENT = "SpotterFuelSeekAssessment/1.0 (+https://spotter.ai)"
CENSUS_GEOCODER_URL = (
    "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
)
NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
DEFAULT_CITIES_PATH = Path(__file__).resolve().parent.parent / "data" / "us_cities.csv.gz"
CACHE_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days

STATE_NAME_TO_CODE: dict[str, str] = {
    "ALABAMA": "AL",
    "ALASKA": "AK",
    "ARIZONA": "AZ",
    "ARKANSAS": "AR",
    "CALIFORNIA": "CA",
    "COLORADO": "CO",
    "CONNECTICUT": "CT",
    "DELAWARE": "DE",
    "DISTRICT OF COLUMBIA": "DC",
    "WASHINGTON DC": "DC",
    "FLORIDA": "FL",
    "GEORGIA": "GA",
    "HAWAII": "HI",
    "IDAHO": "ID",
    "ILLINOIS": "IL",
    "INDIANA": "IN",
    "IOWA": "IA",
    "KANSAS": "KS",
    "KENTUCKY": "KY",
    "LOUISIANA": "LA",
    "MAINE": "ME",
    "MARYLAND": "MD",
    "MASSACHUSETTS": "MA",
    "MICHIGAN": "MI",
    "MINNESOTA": "MN",
    "MISSISSIPPI": "MS",
    "MISSOURI": "MO",
    "MONTANA": "MT",
    "NEBRASKA": "NE",
    "NEVADA": "NV",
    "NEW HAMPSHIRE": "NH",
    "NEW JERSEY": "NJ",
    "NEW MEXICO": "NM",
    "NEW YORK": "NY",
    "NORTH CAROLINA": "NC",
    "NORTH DAKOTA": "ND",
    "OHIO": "OH",
    "OKLAHOMA": "OK",
    "OREGON": "OR",
    "PENNSYLVANIA": "PA",
    "RHODE ISLAND": "RI",
    "SOUTH CAROLINA": "SC",
    "SOUTH DAKOTA": "SD",
    "TENNESSEE": "TN",
    "TEXAS": "TX",
    "UTAH": "UT",
    "VERMONT": "VT",
    "VIRGINIA": "VA",
    "WASHINGTON": "WA",
    "WEST VIRGINIA": "WV",
    "WISCONSIN": "WI",
    "WYOMING": "WY",
}
VALID_STATE_CODES: frozenset[str] = frozenset(STATE_NAME_TO_CODE.values())
NON_CONTIGUOUS_STATES: frozenset[str] = frozenset({"AK", "HI"})

CANADIAN_PROVINCES: frozenset[str] = frozenset(
    {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"}
)

COMMON_ALIASES: dict[str, tuple[str, str]] = {
    "NYC": ("NEW YORK", "NY"),
    "NEW YORK CITY": ("NEW YORK", "NY"),
    "LA": ("LOS ANGELES", "CA"),
    "SF": ("SAN FRANCISCO", "CA"),
    "SAN FRAN": ("SAN FRANCISCO", "CA"),
    "CHI": ("CHICAGO", "IL"),
    "PHX": ("PHOENIX", "AZ"),
    "PHL": ("PHILADELPHIA", "PA"),
    "PHILLY": ("PHILADELPHIA", "PA"),
    "DFW": ("DALLAS", "TX"),
    "ATL": ("ATLANTA", "GA"),
    "SEA": ("SEATTLE", "WA"),
    "MIA": ("MIAMI", "FL"),
    "DEN": ("DENVER", "CO"),
    "LV": ("LAS VEGAS", "NV"),
    "VEGAS": ("LAS VEGAS", "NV"),
    "SLC": ("SALT LAKE CITY", "UT"),
    "KC": ("KANSAS CITY", "MO"),
    "STL": ("ST. LOUIS", "MO"),
    "ST LOUIS": ("ST. LOUIS", "MO"),
    "SAINT LOUIS": ("ST. LOUIS", "MO"),
    "SAINT PAUL": ("ST. PAUL", "MN"),
    "ST PAUL": ("ST. PAUL", "MN"),
    "DC": ("WASHINGTON", "DC"),
    "WASHINGTON DC": ("WASHINGTON", "DC"),
    "WASHINGTON, DC": ("WASHINGTON", "DC"),
    "WASHINGTON, D.C.": ("WASHINGTON", "DC"),
    "NOLA": ("NEW ORLEANS", "LA"),
    "INDY": ("INDIANAPOLIS", "IN"),
    "OKC": ("OKLAHOMA CITY", "OK"),
    "ABQ": ("ALBUQUERQUE", "NM"),
    "CLT": ("CHARLOTTE", "NC"),
    "BNA": ("NASHVILLE", "TN"),
    "DTW": ("DETROIT", "MI"),
    "MSP": ("MINNEAPOLIS", "MN"),
    "PDX": ("PORTLAND", "OR"),
    "BOS": ("BOSTON", "MA"),
    "HOU": ("HOUSTON", "TX"),
    "SAT": ("SAN ANTONIO", "TX"),
    "ATX": ("AUSTIN", "TX"),
    "ELP": ("EL PASO", "TX"),
}

_CITY_NAME_PREFIX_RE = re.compile(r"^(SAINT|ST\.?)\s+")
_USA_SUFFIX_RE = re.compile(
    r",?\s*(?:UNITED STATES(?: OF AMERICA)?|U\.?S\.?A\.?|US)$", re.IGNORECASE
)
_ZIP_SUFFIX_RE = re.compile(r"\s+\d{5}(?:-\d{4})?$")
_STREET_HINT_RE = re.compile(
    r"^\d+\s+\S+|"
    r"\b(?:st|street|ave|avenue|blvd|boulevard|rd|road|dr|drive|ln|lane|pkwy|"
    r"parkway|hwy|highway|way|ct|court|pl|place|cir|circle|i-\d+)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class GeocodedLocation:
    """Resolved geographic location inside the contiguous United States."""

    label: str
    lat: float
    lon: float
    source: str  # 'coordinates' | 'local_city' | 'cache' | 'census_api' | 'nominatim_api'
    city: str = ""
    state: str = ""
    external_calls: int = 0
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "lat": round(self.lat, 6),
            "lon": round(self.lon, 6),
            "city": self.city,
            "state": self.state,
            "source": self.source,
        }


def validate_contiguous_us(lat: float, lon: float, label: str = "") -> None:
    """Validate that coordinates fall inside the contiguous 48 US states + DC."""
    if not (US_LAT_MIN <= lat <= US_LAT_MAX and US_LON_MIN <= lon <= US_LON_MAX):
        subject = f"'{label}' " if label else ""
        raise OutOfCoverageError(
            f"Location {subject}({lat:.4f}, {lon:.4f}) is outside the contiguous "
            "United States coverage area (lat 24.0..50.0, lon -125.5..-66.5).",
            details={"lat": lat, "lon": lon, "label": label},
        )


def _normalize_city(value: str) -> str:
    cleaned = re.sub(r"\s+", " ", value.strip().upper())
    cleaned = cleaned.replace(".", "")
    return cleaned


def _normalize_state(value: str) -> str:
    cleaned = re.sub(r"\s+", " ", value.strip().upper()).replace(".", "")
    if cleaned in VALID_STATE_CODES or cleaned in CANADIAN_PROVINCES:
        return cleaned
    return STATE_NAME_TO_CODE.get(cleaned, "")


def _city_lookup_variants(city_norm: str) -> list[str]:
    variants = [city_norm]
    if city_norm.startswith("SAINT "):
        variants.append("ST " + city_norm[6:])
    elif city_norm.startswith("ST "):
        variants.append("SAINT " + city_norm[3:])
    if city_norm.startswith("FORT "):
        variants.append("FT " + city_norm[5:])
    elif city_norm.startswith("FT "):
        variants.append("FORT " + city_norm[3:])
    if city_norm.startswith("MOUNT "):
        variants.append("MT " + city_norm[6:])
    elif city_norm.startswith("MT "):
        variants.append("MOUNT " + city_norm[3:])
    if " " in city_norm and "-" not in city_norm:
        variants.append(city_norm.replace(" ", "-"))
    if "-" in city_norm:
        variants.append(city_norm.replace("-", " "))
    return variants


def _cache_get(key: str) -> Any:
    try:
        from django.core.cache import cache

        return cache.get(key)
    except Exception:
        return None


def _cache_set(key: str, value: Any, timeout: int = CACHE_TTL_SECONDS) -> None:
    try:
        from django.core.cache import cache

        cache.set(key, value, timeout=timeout)
    except Exception:
        pass


class _LocalCityIndex:
    """Thread-safe lazy in-memory US cities index (DB first, CSV.GZ fallback)."""

    def __init__(self, csv_path: Path = DEFAULT_CITIES_PATH) -> None:
        self._csv_path = csv_path
        self._lock = threading.Lock()
        self._loaded = False
        self._by_city_state: dict[tuple[str, str], tuple[str, str, float, float, int]] = {}
        self._by_city: dict[str, tuple[str, str, float, float, int]] = {}

    def reload(self) -> None:
        with self._lock:
            self._loaded = False
            self._by_city_state.clear()
            self._by_city.clear()
            self._ensure_loaded_locked()

    def _insert(
        self,
        name: str,
        name_norm: str,
        state: str,
        lat: float,
        lon: float,
        population: int,
    ) -> None:
        norm = _normalize_city(name_norm or name)
        st = state.strip().upper()
        if not norm or not st:
            return
        entry = (name.strip(), st, float(lat), float(lon), int(population or 0))
        key = (norm, st)
        existing = self._by_city_state.get(key)
        if existing is None or entry[4] > existing[4]:
            self._by_city_state[key] = entry
        # Track highest-population match for state-less lookups (e.g. "Chicago")
        city_existing = self._by_city.get(norm)
        if city_existing is None or entry[4] > city_existing[4]:
            self._by_city[norm] = entry

    def _load_from_db(self) -> int:
        try:
            from apps.routing.models import CityLocation

            qs = CityLocation.objects.values_list(
                "name",
                "name_normalized",
                "state",
                "latitude",
                "longitude",
                "population",
            )
            count = 0
            for name, name_norm, state, lat, lon, pop in qs.iterator(chunk_size=5000):
                self._insert(name, name_norm, state, lat, lon, pop)
                count += 1
            return count
        except Exception as exc:
            logger.debug("CityLocation DB lookup unavailable, falling back to CSV: %s", exc)
            return 0

    def _load_from_csv(self) -> int:
        if not self._csv_path.exists():
            return 0
        count = 0
        with gzip.open(self._csv_path, mode="rt", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                try:
                    lat = float(row["latitude"])
                    lon = float(row["longitude"])
                except (KeyError, TypeError, ValueError):
                    continue
                pop_raw = row.get("population") or 0
                try:
                    pop = int(float(pop_raw))
                except (TypeError, ValueError):
                    pop = 0
                self._insert(
                    row.get("name", ""),
                    row.get("name_normalized", ""),
                    row.get("state", ""),
                    lat,
                    lon,
                    pop,
                )
                count += 1
        return count

    def _ensure_loaded_locked(self) -> None:
        if self._loaded:
            return
        db_count = self._load_from_db()
        if db_count == 0:
            csv_count = self._load_from_csv()
            logger.debug("Loaded %d US cities from %s", csv_count, self._csv_path)
        else:
            logger.debug("Loaded %d US cities from DB", db_count)
        self._loaded = True

    def lookup_city_state(
        self, city: str, state: str
    ) -> tuple[str, str, float, float, int] | None:
        with self._lock:
            self._ensure_loaded_locked()
        city_norm = _normalize_city(city)
        st = _normalize_state(state)
        if not city_norm or not st:
            return None
        for variant in _city_lookup_variants(city_norm):
            match = self._by_city_state.get((variant, st))
            if match is not None:
                return match
        return None

    def lookup_city_only(self, city: str) -> tuple[str, str, float, float, int] | None:
        with self._lock:
            self._ensure_loaded_locked()
        city_norm = _normalize_city(city)
        if not city_norm:
            return None
        for variant in _city_lookup_variants(city_norm):
            match = self._by_city.get(variant)
            if match is not None:
                return match
        return None


_DEFAULT_CITY_INDEX = _LocalCityIndex()


def reset_city_index_cache() -> None:
    """Force reload of the in-memory US cities index on next lookup."""
    _DEFAULT_CITY_INDEX.reload()


def _parse_city_state_query(raw: str) -> tuple[str, str] | None:
    """Parse 'City, ST', 'City, StateName', or 'City ST' (excluding street addresses)."""
    text = _USA_SUFFIX_RE.sub("", raw.strip()).strip()
    text = _ZIP_SUFFIX_RE.sub("", text).strip()
    if not text:
        return None

    # Comma-separated city & state (e.g., "Dallas, TX" or "Salt Lake City, Utah")
    if "," in text:
        parts = [p.strip() for p in text.split(",") if p.strip()]
        if len(parts) == 2 and not re.search(r"\d", parts[0]):
            st = _normalize_state(parts[1])
            if st:
                return (parts[0], st)
        return None

    # No comma: avoid treating street addresses as city/state
    if _STREET_HINT_RE.search(text):
        return None

    # Try matching trailing 1..3 tokens as a state name or 2-letter code
    tokens = text.split()
    if len(tokens) >= 2:
        for tail_len in (3, 2, 1):
            if len(tokens) <= tail_len:
                continue
            candidate_state = " ".join(tokens[-tail_len:])
            st = _normalize_state(candidate_state)
            if st:
                city_part = " ".join(tokens[:-tail_len]).strip()
                # Guard against ambiguous single-token city names ending in common words
                if tail_len == 1 and len(candidate_state) == 2 and candidate_state.isupper():
                    return (city_part, st)
                if candidate_state.upper() in STATE_NAME_TO_CODE:
                    return (city_part, st)
    return None


def _parse_coord_pair_string(raw: str) -> tuple[float, float] | None:
    match = re.match(
        r"^\s*(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*$", raw
    )
    if not match:
        return None
    lat, lon = float(match.group(1)), float(match.group(2))
    if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
        return (lat, lon)
    return None


def _make_cache_key(query: str) -> str:
    digest = hashlib.sha256(query.strip().lower().encode("utf-8")).hexdigest()[:32]
    return f"spotter:geocode:v1:{digest}"


def _geocode_via_census(
    query: str, client: httpx.Client
) -> tuple[float, float, str] | None:
    resp = client.get(
        CENSUS_GEOCODER_URL,
        params={
            "address": query,
            "benchmark": "Public_AR_Current",
            "format": "json",
        },
    )
    resp.raise_for_status()
    data = resp.json()
    matches = data.get("result", {}).get("addressMatches", [])
    if not matches:
        return None
    best = matches[0]
    coords = best.get("coordinates", {})
    lat = float(coords["y"])
    lon = float(coords["x"])
    matched_addr = str(best.get("matchedAddress", query))
    return (lat, lon, matched_addr)


def _geocode_via_nominatim(
    query: str, client: httpx.Client
) -> tuple[float, float, str] | None:
    resp = client.get(
        NOMINATIM_SEARCH_URL,
        params={
            "q": query,
            "format": "json",
            "limit": 1,
            "countrycodes": "us",
            "addressdetails": 0,
        },
    )
    resp.raise_for_status()
    items = resp.json()
    if not items:
        return None
    best = items[0]
    lat = float(best["lat"])
    lon = float(best["lon"])
    label = str(best.get("display_name", query))
    return (lat, lon, label)


def geocode_location(
    raw_input: str | dict[str, Any],
    *,
    field_name: str = "location",
    http_client: httpx.Client | None = None,
    allow_external: bool = True,
    city_index: _LocalCityIndex | None = None,
) -> GeocodedLocation:
    """Resolve a US location string or {lat, lon} mapping into coordinates.

    Fast path uses an in-memory US city index (0 external calls).
    Only full street addresses or unknown place strings hit Census Geocoder /
    Nominatim (cached for 30 days).
    """
    idx = city_index or _DEFAULT_CITY_INDEX

    # 1. Explicit coordinate dict
    if isinstance(raw_input, dict):
        lat_raw = raw_input.get("lat")
        if lat_raw is None:
            lat_raw = raw_input.get("latitude")
        lon_raw = raw_input.get("lon")
        if lon_raw is None:
            lon_raw = raw_input.get("lng")
        if lon_raw is None:
            lon_raw = raw_input.get("longitude")
        if lat_raw is None or lon_raw is None:
            raise InvalidLocationError(
                f"Invalid {field_name}: coordinate objects must include 'lat' and 'lon'.",
                details={"field": field_name},
            )
        try:
            lat = float(lat_raw)
            lon = float(lon_raw)
        except (TypeError, ValueError) as exc:
            raise InvalidLocationError(
                f"Invalid {field_name}: 'lat' and 'lon' must be valid numbers.",
                details={"field": field_name},
            ) from exc
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise InvalidLocationError(
                f"Invalid {field_name}: coordinates out of earth bounds ({lat}, {lon}).",
                details={"field": field_name, "lat": lat, "lon": lon},
            )
        label = str(raw_input.get("label") or f"{lat:.4f}, {lon:.4f}").strip()
        validate_contiguous_us(lat, lon, label=label)
        return GeocodedLocation(
            label=label,
            lat=lat,
            lon=lon,
            source="coordinates",
            city=str(raw_input.get("city", "")),
            state=str(raw_input.get("state", "")),
            external_calls=0,
        )

    if not isinstance(raw_input, str) or not raw_input.strip():
        raise InvalidLocationError(
            f"Invalid {field_name}: provide a US city/state, address, or {{lat, lon}} object.",
            details={"field": field_name},
        )

    query = raw_input.strip()

    # 2. "lat, lon" string shorthand
    pair = _parse_coord_pair_string(query)
    if pair is not None:
        lat, lon = pair
        validate_contiguous_us(lat, lon, label=query)
        return GeocodedLocation(
            label=f"{lat:.4f}, {lon:.4f}",
            lat=lat,
            lon=lon,
            source="coordinates",
            external_calls=0,
        )

    # 3. Common metro aliases (0 external calls)
    alias_key = _USA_SUFFIX_RE.sub("", query).strip().upper().replace(".", "")
    if alias_key in COMMON_ALIASES:
        a_city, a_state = COMMON_ALIASES[alias_key]
        hit = idx.lookup_city_state(a_city, a_state)
        if hit is not None:
            name, st, lat, lon, _pop = hit
            validate_contiguous_us(lat, lon, label=f"{name}, {st}")
            return GeocodedLocation(
                label=f"{name}, {st}",
                lat=lat,
                lon=lon,
                city=name,
                state=st,
                source="local_city",
                external_calls=0,
            )

    # 4. Local City, ST lookup (0 external calls)
    parsed = _parse_city_state_query(query)
    if parsed is not None:
        city_part, state_code = parsed
        if state_code in NON_CONTIGUOUS_STATES:
            raise OutOfCoverageError(
                f"Location '{query}' is in {state_code}, which is outside the "
                "contiguous 48 US states coverage area.",
                details={"field": field_name, "state": state_code},
            )
        if state_code in CANADIAN_PROVINCES:
            raise OutOfCoverageError(
                f"Location '{query}' appears to be in Canada ({state_code}); "
                "this API supports contiguous US routes only.",
                details={"field": field_name, "province": state_code},
            )
        hit = idx.lookup_city_state(city_part, state_code)
        if hit is not None:
            name, st, lat, lon, _pop = hit
            validate_contiguous_us(lat, lon, label=f"{name}, {st}")
            return GeocodedLocation(
                label=f"{name}, {st}",
                lat=lat,
                lon=lon,
                city=name,
                state=st,
                source="local_city",
                external_calls=0,
            )
    elif not _STREET_HINT_RE.search(query) and not re.search(r"\d", query):
        # State-less major city lookup (e.g. "Chicago", "Denver", "Atlanta")
        city_only = _USA_SUFFIX_RE.sub("", query).strip()
        hit = idx.lookup_city_only(city_only)
        if hit is not None:
            name, st, lat, lon, _pop = hit
            validate_contiguous_us(lat, lon, label=f"{name}, {st}")
            return GeocodedLocation(
                label=f"{name}, {st}",
                lat=lat,
                lon=lon,
                city=name,
                state=st,
                source="local_city",
                external_calls=0,
            )

    # 5. Cached external geocode result
    cache_key = _make_cache_key(query)
    cached = _cache_get(cache_key)
    if isinstance(cached, dict) and "lat" in cached and "lon" in cached:
        lat = float(cached["lat"])
        lon = float(cached["lon"])
        label = str(cached.get("label", query))
        validate_contiguous_us(lat, lon, label=label)
        return GeocodedLocation(
            label=label,
            lat=lat,
            lon=lon,
            city=str(cached.get("city", "")),
            state=str(cached.get("state", "")),
            source="cache",
            external_calls=0,
            cache_hit=True,
        )

    if not allow_external:
        raise InvalidLocationError(
            f"Could not resolve {field_name} '{query}' locally. "
            "Use 'City, ST' format or explicit {lat, lon} coordinates.",
            details={"field": field_name, "query": query},
        )

    # 6. Fallback external geocoding: US Census Geocoder -> Nominatim
    external_calls = 0
    resolved: tuple[float, float, str] | None = None
    source_name = ""

    def _run_lookups(client: httpx.Client) -> None:
        nonlocal external_calls, resolved, source_name
        # Primary external: US Census Geocoder (official US gov, no key)
        external_calls += 1
        try:
            res = _geocode_via_census(query, client)
            if res is not None:
                resolved = res
                source_name = "census_api"
                return
        except httpx.HTTPError as exc:
            logger.warning("US Census geocoder failed for '%s': %s", query, exc)

        # Secondary external: Nominatim (US scoped, polite User-Agent)
        external_calls += 1
        try:
            res = _geocode_via_nominatim(query, client)
            if res is not None:
                resolved = res
                source_name = "nominatim_api"
        except httpx.HTTPError as exc:
            logger.warning("Nominatim geocoder failed for '%s': %s", query, exc)

    if http_client is not None:
        _run_lookups(http_client)
    else:
        timeout = httpx.Timeout(5.0, connect=3.0)
        with httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT}) as client:
            _run_lookups(client)

    if resolved is None:
        raise InvalidLocationError(
            f"Could not resolve {field_name} '{query}'. "
            "Try a US 'City, ST' (e.g., 'Dallas, TX'), full US address, or {lat, lon}.",
            details={"field": field_name, "query": query},
        )

    lat, lon, matched_label = resolved
    validate_contiguous_us(lat, lon, label=matched_label)
    _cache_set(
        cache_key,
        {"lat": lat, "lon": lon, "label": matched_label, "city": "", "state": ""},
    )
    return GeocodedLocation(
        label=matched_label,
        lat=lat,
        lon=lon,
        source=source_name,
        external_calls=external_calls,
    )
