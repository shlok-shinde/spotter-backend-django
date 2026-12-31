"""Single-call routing engine: Valhalla truck primary + OSRM fallback + circuit breaker."""

from __future__ import annotations

import hashlib
import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .exceptions import RoutingProviderError

logger = logging.getLogger(__name__)

VALHALLA_URL = "https://valhalla1.openstreetmap.de/route"
OSRM_BASE_URL = "https://router.project-osrm.org/route/v1/driving"
USER_AGENT = "SpotterFuelSeekAssessment/1.0 (+https://spotter.ai)"
METERS_PER_MILE = 1609.344
PUBLIC_VALHALLA_MAX_HAVERSINE_MILES = 850.0  # public FOSSGIS demo cap for truck costing
ROUTE_CACHE_TTL_SECONDS = 60 * 60 * 24  # 24 hours
DEFAULT_VEHICLE_PROFILE = "truck_default"


def _great_circle_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.7613
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp * 0.5) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl * 0.5) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))

# Standard Class-8 tractor-trailer costing parameters for Valhalla
DEFAULT_TRUCK_COSTING: dict[str, Any] = {
    "height": 4.11,  # 13'6" in meters
    "width": 2.59,  # 8'6" in meters
    "length": 21.34,  # ~70 ft in meters
    "weight": 36.29,  # 80,000 lbs in metric tonnes
    "axle_load": 9.07,  # 20,000 lbs in metric tonnes
    "hazmat": False,
    "use_highways": 0.9,
}


@dataclass(slots=True)
class RouteResult:
    """Normalized routing output shared by all routing providers."""

    distance_miles: float
    duration_minutes: float
    provider: str  # 'valhalla' | 'osrm'
    encoded_polyline: str
    coordinates: list[tuple[float, float]]  # (lat, lon) pairs
    bbox: list[float]  # [min_lon, min_lat, max_lon, max_lat]
    cache_hit: bool = False
    external_calls: int = 0


def decode_polyline(encoded: str, precision: int = 6) -> list[tuple[float, float]]:
    """Decode Google/Valhalla encoded polyline into (lat, lon) tuples."""
    try:
        import polyline as _polyline

        return [(float(lat), float(lon)) for lat, lon in _polyline.decode(encoded, precision)]
    except ImportError:
        pass

    coords: list[tuple[float, float]] = []
    index = 0
    lat = 0
    lon = 0
    factor = 10**precision
    length = len(encoded)
    while index < length:
        result = 0
        shift = 0
        while True:
            b = ord(encoded[index]) - 63
            index += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        dlat = ~(result >> 1) if (result & 1) else (result >> 1)
        lat += dlat

        result = 0
        shift = 0
        while True:
            b = ord(encoded[index]) - 63
            index += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        dlon = ~(result >> 1) if (result & 1) else (result >> 1)
        lon += dlon

        coords.append((lat / factor, lon / factor))
    return coords


def encode_polyline(coords: list[tuple[float, float]], precision: int = 5) -> str:
    """Encode (lat, lon) tuples into a compact polyline string."""
    try:
        import polyline as _polyline

        return _polyline.encode(coords, precision)
    except ImportError:
        pass

    factor = 10**precision
    out: list[str] = []
    prev_lat = 0
    prev_lon = 0
    for lat, lon in coords:
        lat_i = round(lat * factor)
        lon_i = round(lon * factor)
        for delta in (lat_i - prev_lat, lon_i - prev_lon):
            val = ~(delta << 1) if delta < 0 else (delta << 1)
            while val >= 0x20:
                out.append(chr((0x20 | (val & 0x1F)) + 63))
                val >>= 5
            out.append(chr(val + 63))
        prev_lat = lat_i
        prev_lon = lon_i
    return "".join(out)


def compute_bbox(coords: list[tuple[float, float]]) -> list[float]:
    """Compute GeoJSON bbox [min_lon, min_lat, max_lon, max_lat] from (lat, lon) list."""
    if not coords:
        return [0.0, 0.0, 0.0, 0.0]
    lats = [c[0] for c in coords]
    lons = [c[1] for c in coords]
    return [round(min(lons), 6), round(min(lats), 6), round(max(lons), 6), round(max(lats), 6)]


def make_route_cache_key(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    vehicle_profile: str = DEFAULT_VEHICLE_PROFILE,
) -> str:
    raw = (
        f"{start_lat:.4f},{start_lon:.4f}:"
        f"{end_lat:.4f},{end_lon:.4f}:{vehicle_profile}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class _CircuitBreaker:
    """Thread-safe consecutive-failure circuit breaker for upstream providers."""

    def __init__(self, failure_threshold: int = 2, cooldown_seconds: float = 60.0) -> None:
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0

    def allow(self) -> bool:
        with self._lock:
            if self._failures < self.failure_threshold:
                return True
            if time.monotonic() >= self._open_until:
                return True  # half-open probe
            return False

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._open_until = time.monotonic() + self.cooldown_seconds

    def reset(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0


_valhalla_breaker = _CircuitBreaker(failure_threshold=2, cooldown_seconds=60.0)
_osrm_breaker = _CircuitBreaker(failure_threshold=3, cooldown_seconds=30.0)


def reset_circuit_breakers() -> None:
    """Reset provider circuit breakers (useful for tests/ops)."""
    _valhalla_breaker.reset()
    _osrm_breaker.reset()


def _django_cache_get(cache_key: str) -> RouteResult | None:
    try:
        from django.core.cache import cache

        payload = cache.get(f"spotter:route:v1:{cache_key}")
        if not isinstance(payload, dict):
            return None
        coords = [(float(lat), float(lon)) for lat, lon in payload["coordinates"]]
        return RouteResult(
            distance_miles=float(payload["distance_miles"]),
            duration_minutes=float(payload["duration_minutes"]),
            provider=str(payload["provider"]),
            encoded_polyline=str(payload["encoded_polyline"]),
            coordinates=coords,
            bbox=[float(v) for v in payload["bbox"]],
            cache_hit=True,
            external_calls=0,
        )
    except Exception:
        return None


def _django_cache_set(cache_key: str, result: RouteResult) -> None:
    try:
        from django.core.cache import cache

        cache.set(
            f"spotter:route:v1:{cache_key}",
            {
                "distance_miles": result.distance_miles,
                "duration_minutes": result.duration_minutes,
                "provider": result.provider,
                "encoded_polyline": result.encoded_polyline,
                "coordinates": result.coordinates,
                "bbox": result.bbox,
            },
            timeout=ROUTE_CACHE_TTL_SECONDS,
        )
    except Exception:
        pass


def _db_cache_get(cache_key: str) -> RouteResult | None:
    try:
        from apps.routing.models import RouteCache

        row = RouteCache.objects.filter(cache_key=cache_key).first()
        if row is None:
            return None
        coords = [(float(lat), float(lon)) for lat, lon in row.coordinates_json]
        return RouteResult(
            distance_miles=float(row.distance_miles),
            duration_minutes=float(row.duration_minutes),
            provider=str(row.provider),
            encoded_polyline=str(row.encoded_polyline),
            coordinates=coords,
            bbox=[float(v) for v in row.bbox_json],
            cache_hit=True,
            external_calls=0,
        )
    except Exception as exc:
        logger.debug("RouteCache DB read skipped: %s", exc)
        return None


def _db_cache_set(
    cache_key: str,
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    result: RouteResult,
) -> None:
    try:
        from apps.routing.models import RouteCache

        RouteCache.objects.update_or_create(
            cache_key=cache_key,
            defaults={
                "start_lat": start_lat,
                "start_lon": start_lon,
                "end_lat": end_lat,
                "end_lon": end_lon,
                "provider": result.provider,
                "distance_miles": result.distance_miles,
                "duration_minutes": result.duration_minutes,
                "encoded_polyline": result.encoded_polyline,
                "coordinates_json": [[lat, lon] for lat, lon in result.coordinates],
                "bbox_json": result.bbox,
            },
        )
    except Exception as exc:
        logger.debug("RouteCache DB write skipped: %s", exc)


def _fetch_valhalla(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    client: httpx.Client,
    vehicle_profile: str = DEFAULT_VEHICLE_PROFILE,
) -> RouteResult:
    costing = "auto" if vehicle_profile == "auto" else "truck"
    payload: dict[str, Any] = {
        "locations": [
            {"lat": start_lat, "lon": start_lon, "type": "break"},
            {"lat": end_lat, "lon": end_lon, "type": "break"},
        ],
        "costing": costing,
        "units": "miles",
        "shape_format": "polyline6",
        "directions_options": {"units": "miles"},
    }
    if costing == "truck":
        payload["costing_options"] = {"truck": DEFAULT_TRUCK_COSTING}

    resp = client.post(VALHALLA_URL, json=payload)
    resp.raise_for_status()
    data = resp.json()
    trip = data.get("trip")
    if not trip or not trip.get("legs"):
        raise RoutingProviderError("Valhalla returned an empty route payload.")

    summary = trip.get("summary", {})
    distance_miles = float(summary.get("length", summary.get("distance", 0.0)))
    duration_minutes = float(summary.get("time", 0.0)) / 60.0

    coords: list[tuple[float, float]] = []
    for leg in trip["legs"]:
        shape = leg.get("shape", "")
        if shape:
            leg_coords = decode_polyline(shape, precision=6)
            if coords and leg_coords and leg_coords[0] == coords[-1]:
                coords.extend(leg_coords[1:])
            else:
                coords.extend(leg_coords)

    if len(coords) < 2 or distance_miles <= 0:
        raise RoutingProviderError("Valhalla returned insufficient route geometry.")

    bbox = compute_bbox(coords)
    encoded_poly5 = encode_polyline(coords, precision=5)
    return RouteResult(
        distance_miles=round(distance_miles, 2),
        duration_minutes=round(duration_minutes, 1),
        provider="valhalla",
        encoded_polyline=encoded_poly5,
        coordinates=coords,
        bbox=bbox,
        cache_hit=False,
        external_calls=1,
    )


def _fetch_osrm(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    client: httpx.Client,
) -> RouteResult:
    url = f"{OSRM_BASE_URL}/{start_lon:.6f},{start_lat:.6f};{end_lon:.6f},{end_lat:.6f}"
    resp = client.get(
        url,
        params={
            "overview": "full",
            "geometries": "geojson",
            "steps": "false",
        },
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        raise RoutingProviderError(
            f"OSRM routing failed: {data.get('message') or data.get('code')}"
        )

    route = data["routes"][0]
    distance_miles = float(route["distance"]) / METERS_PER_MILE
    duration_minutes = float(route["duration"]) / 60.0
    geojson_coords = route.get("geometry", {}).get("coordinates", [])
    coords = [(float(lat), float(lon)) for lon, lat in geojson_coords]

    if len(coords) < 2 or distance_miles <= 0:
        raise RoutingProviderError("OSRM returned insufficient route geometry.")

    bbox = compute_bbox(coords)
    encoded_poly5 = encode_polyline(coords, precision=5)
    return RouteResult(
        distance_miles=round(distance_miles, 2),
        duration_minutes=round(duration_minutes, 1),
        provider="osrm",
        encoded_polyline=encoded_poly5,
        coordinates=coords,
        bbox=bbox,
        cache_hit=False,
        external_calls=1,
    )


def get_route(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    *,
    vehicle_profile: str = DEFAULT_VEHICLE_PROFILE,
    http_client: httpx.Client | None = None,
    use_cache: bool = True,
    provider_order: tuple[str, ...] = ("valhalla", "osrm"),
) -> RouteResult:
    """Fetch a single-call route using Valhalla (truck) with OSRM fallback.

    Checks in-memory Django cache first, then persistent RouteCache DB table.
    """
    cache_key = make_route_cache_key(
        start_lat, start_lon, end_lat, end_lon, vehicle_profile=vehicle_profile
    )

    if use_cache:
        mem_hit = _django_cache_get(cache_key)
        if mem_hit is not None:
            return mem_hit
        db_hit = _db_cache_get(cache_key)
        if db_hit is not None:
            _django_cache_set(cache_key, db_hit)
            return db_hit

    # Zero-length identical-point guard
    if abs(start_lat - end_lat) < 1e-5 and abs(start_lon - end_lon) < 1e-5:
        coords = [(start_lat, start_lon), (end_lat, end_lon)]
        return RouteResult(
            distance_miles=0.0,
            duration_minutes=0.0,
            provider="local",
            encoded_polyline=encode_polyline(coords, precision=5),
            coordinates=coords,
            bbox=compute_bbox(coords),
            cache_hit=False,
            external_calls=0,
        )

    # Avoid wasting a guaranteed-400 call on public Valhalla demo server for long hauls
    effective_order = provider_order
    if (
        effective_order[0] == "valhalla"
        and "osrm" in effective_order
        and "valhalla1.openstreetmap.de" in VALHALLA_URL
    ):
        crow_miles = _great_circle_miles(start_lat, start_lon, end_lat, end_lon)
        if crow_miles > PUBLIC_VALHALLA_MAX_HAVERSINE_MILES:
            effective_order = ("osrm",) + tuple(p for p in effective_order if p != "osrm")
            logger.info(
                "Skipping public Valhalla demo for %.0f mi great-circle route (cap %.0f mi); routing via OSRM first.",
                crow_miles,
                PUBLIC_VALHALLA_MAX_HAVERSINE_MILES,
            )

    errors: list[str] = []
    external_calls = 0

    def _attempt(client: httpx.Client) -> RouteResult:
        nonlocal external_calls
        breakers = {"valhalla": _valhalla_breaker, "osrm": _osrm_breaker}

        # First pass skips open breakers; second pass probes if every breaker is open
        ordered = [p for p in effective_order if breakers[p].allow()]
        if not ordered:
            ordered = list(effective_order)

        for name in ordered:
            breaker = breakers[name]
            external_calls += 1
            try:
                if name == "valhalla":
                    result = _fetch_valhalla(
                        start_lat,
                        start_lon,
                        end_lat,
                        end_lon,
                        client,
                        vehicle_profile=vehicle_profile,
                    )
                elif name == "osrm":
                    result = _fetch_osrm(start_lat, start_lon, end_lat, end_lon, client)
                else:
                    continue
                breaker.record_success()
                result.external_calls = external_calls
                return result
            except (httpx.HTTPError, ValueError, KeyError, RoutingProviderError) as exc:
                breaker.record_failure()
                errors.append(f"{name}: {exc}")
                logger.warning("Routing provider '%s' failed: %s", name, exc)

        raise RoutingProviderError(
            "Unable to compute driving route: all routing providers failed.",
            details={"provider_errors": errors},
        )

    if http_client is not None:
        result = _attempt(http_client)
    else:
        timeout = httpx.Timeout(6.0, connect=3.0)
        with httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT}) as client:
            result = _attempt(client)

    if use_cache:
        _django_cache_set(cache_key, result)
        _db_cache_set(cache_key, start_lat, start_lon, end_lat, end_lon, result)

    return result
