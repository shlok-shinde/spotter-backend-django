"""Fast ECEF cKDTree spatial index for route-corridor fuel station matching."""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy.spatial import cKDTree

logger = logging.getLogger(__name__)

EARTH_RADIUS_MILES = 3958.7613
_DEG_TO_RAD = math.pi / 180.0


@dataclass(frozen=True, slots=True)
class StationRecord:
    """Lightweight immutable station representation held in memory."""

    opis_id: int
    name: str
    brand: str
    address: str
    city: str
    state: str
    rack_id: int
    price_per_gallon: float  # price_median
    price_mean: float
    price_min: float
    price_max: float
    quote_count: int
    is_rolling_avg: bool
    lat: float
    lon: float
    interstate: str = ""
    exit_number: str = ""
    geocode_precision: str = "city_centroid"


@dataclass(frozen=True, slots=True)
class CorridorCandidate:
    """A station projected onto a specific route polyline."""

    station: StationRecord
    milepost_miles: float
    perpendicular_miles: float
    detour_miles: float  # round-trip off-corridor miles (2 * perpendicular_miles)


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/lon points in statute miles."""
    dlat = (lat2 - lat1) * _DEG_TO_RAD
    dlon = (lon2 - lon1) * _DEG_TO_RAD
    rlat1 = lat1 * _DEG_TO_RAD
    rlat2 = lat2 * _DEG_TO_RAD
    a = (
        math.sin(dlat * 0.5) ** 2
        + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon * 0.5) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return EARTH_RADIUS_MILES * c


def _to_ecef_array(lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    """Convert degree arrays into unit-sphere 3D Cartesian coordinates."""
    rlat = np.radians(lats)
    rlon = np.radians(lons)
    cos_lat = np.cos(rlat)
    x = cos_lat * np.cos(rlon)
    y = cos_lat * np.sin(rlon)
    z = np.sin(rlat)
    return np.column_stack((x, y, z))


def _chord_distance(miles: float) -> float:
    """Convert great-circle miles to unit-sphere chord length."""
    angle = min(math.pi, max(0.0, miles / EARTH_RADIUS_MILES))
    return 2.0 * math.sin(angle * 0.5)


def compute_cumulative_miles(route_coords: list[tuple[float, float]]) -> np.ndarray:
    """Vectorized cumulative route miles along (lat, lon) polyline vertices."""
    n = len(route_coords)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    if n == 1:
        return np.zeros(1, dtype=np.float64)

    arr = np.asarray(route_coords, dtype=np.float64)
    rlat = np.radians(arr[:, 0])
    rlon = np.radians(arr[:, 1])
    dlat = np.diff(rlat)
    dlon = np.diff(rlon)
    a = (
        np.sin(dlat * 0.5) ** 2
        + np.cos(rlat[:-1]) * np.cos(rlat[1:]) * np.sin(dlon * 0.5) ** 2
    )
    seg_miles = 2.0 * EARTH_RADIUS_MILES * np.arctan2(
        np.sqrt(a), np.sqrt(np.maximum(0.0, 1.0 - a))
    )
    cum = np.empty(n, dtype=np.float64)
    cum[0] = 0.0
    cum[1:] = np.cumsum(seg_miles)
    return cum


def _project_point_onto_polyline(
    lat: float,
    lon: float,
    route_arr: np.ndarray,
    cum_miles: np.ndarray,
) -> tuple[float, float]:
    """Project (lat, lon) onto the nearest segment of route_arr.

    Returns (milepost_miles, perpendicular_miles).
    """
    n = route_arr.shape[0]
    if n == 0:
        return (0.0, float("inf"))
    if n == 1:
        return (0.0, haversine_miles(lat, lon, float(route_arr[0, 0]), float(route_arr[0, 1])))

    # Local equirectangular tangent-plane projection centered at the station
    cos_lat = math.cos(lat * _DEG_TO_RAD)
    miles_per_deg_lat = EARTH_RADIUS_MILES * _DEG_TO_RAD
    miles_per_deg_lon = miles_per_deg_lat * cos_lat

    px = (route_arr[:, 1] - lon) * miles_per_deg_lon
    py = (route_arr[:, 0] - lat) * miles_per_deg_lat

    ax = px[:-1]
    ay = py[:-1]
    bx = px[1:]
    by = py[1:]

    dx = bx - ax
    dy = by - ay
    seg_len_sq = dx * dx + dy * dy

    # Projection parameter t in [0, 1] along each segment from point (0, 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        t = np.where(seg_len_sq > 1e-12, -(ax * dx + ay * dy) / seg_len_sq, 0.0)
    np.clip(t, 0.0, 1.0, out=t)

    proj_x = ax + t * dx
    proj_y = ay + t * dy
    dist_sq = proj_x * proj_x + proj_y * proj_y

    best_idx = int(np.argmin(dist_sq))
    best_t = float(t[best_idx])

    proj_lat = float(route_arr[best_idx, 0] + best_t * (route_arr[best_idx + 1, 0] - route_arr[best_idx, 0]))
    proj_lon = float(route_arr[best_idx, 1] + best_t * (route_arr[best_idx + 1, 1] - route_arr[best_idx, 1]))
    perp_miles = haversine_miles(lat, lon, proj_lat, proj_lon)

    seg_miles = float(cum_miles[best_idx + 1] - cum_miles[best_idx])
    milepost = float(cum_miles[best_idx]) + best_t * seg_miles
    return (milepost, perp_miles)


class StationSpatialIndex:
    """In-memory cKDTree index over geocoded US truckstops."""

    def __init__(self, stations: list[StationRecord]) -> None:
        self.stations: list[StationRecord] = stations
        if stations:
            lats = np.array([s.lat for s in stations], dtype=np.float64)
            lons = np.array([s.lon for s in stations], dtype=np.float64)
            self._ecef = _to_ecef_array(lats, lons)
            self._tree: cKDTree | None = cKDTree(self._ecef)
        else:
            self._ecef = np.zeros((0, 3), dtype=np.float64)
            self._tree = None

    @classmethod
    def from_stations(cls, stations: Iterable[StationRecord]) -> StationSpatialIndex:
        return cls(list(stations))

    @classmethod
    def from_db(cls) -> StationSpatialIndex:
        from apps.routing.models import FuelStation

        rows = FuelStation.objects.filter(
            country="US",
            latitude__isnull=False,
            longitude__isnull=False,
        ).values_list(
            "opis_id",
            "name",
            "brand",
            "address",
            "city",
            "state",
            "rack_id",
            "price_median",
            "price_mean",
            "price_min",
            "price_max",
            "quote_count",
            "is_rolling_avg",
            "latitude",
            "longitude",
            "interstate",
            "exit_number",
            "geocode_precision",
        )
        records = [
            StationRecord(
                opis_id=int(r[0]),
                name=str(r[1]),
                brand=str(r[2]),
                address=str(r[3]),
                city=str(r[4]),
                state=str(r[5]),
                rack_id=int(r[6]),
                price_per_gallon=float(r[7]),
                price_mean=float(r[8]),
                price_min=float(r[9]),
                price_max=float(r[10]),
                quote_count=int(r[11]),
                is_rolling_avg=bool(r[12]),
                lat=float(r[13]),
                lon=float(r[14]),
                interstate=str(r[15] or ""),
                exit_number=str(r[16] or ""),
                geocode_precision=str(r[17] or "city_centroid"),
            )
            for r in rows.iterator(chunk_size=5000)
        ]
        return cls(records)

    def __len__(self) -> int:
        return len(self.stations)

    def find_corridor_stations(
        self,
        route_coords: list[tuple[float, float]],
        corridor_miles: float = 5.0,
        *,
        cum_miles: np.ndarray | None = None,
        route_distance_miles: float | None = None,
    ) -> list[CorridorCandidate]:
        """Find all stations within corridor_miles of route_coords.

        Returns candidates deduplicated and sorted by (milepost_miles, price, opis_id).
        """
        if not self.stations or self._tree is None or len(route_coords) < 2:
            return []

        route_arr = np.asarray(route_coords, dtype=np.float64)
        cum = cum_miles if cum_miles is not None else compute_cumulative_miles(route_coords)
        geom_total = float(cum[-1])
        scale = (
            route_distance_miles / geom_total
            if route_distance_miles and geom_total > 0
            else 1.0
        )

        # Sample route vertices at spacing <= corridor_miles while keeping endpoints.
        # Query radius = corridor_miles + half_max_gap guarantees zero missed stations.
        sample_step = max(2.0, corridor_miles * 0.8)
        sample_indices: list[int] = [0]
        last_m = 0.0
        max_gap = 0.0
        for i in range(1, len(cum) - 1):
            if float(cum[i]) - last_m >= sample_step:
                max_gap = max(max_gap, float(cum[i]) - last_m)
                sample_indices.append(i)
                last_m = float(cum[i])
        max_gap = max(max_gap, geom_total - last_m)
        sample_indices.append(len(cum) - 1)

        sample_coords = route_arr[sample_indices]
        sample_ecef = _to_ecef_array(sample_coords[:, 0], sample_coords[:, 1])
        search_radius = _chord_distance(corridor_miles + max_gap * 0.55 + 0.5)

        neighbor_lists = self._tree.query_ball_point(sample_ecef, r=search_radius)
        candidate_indices: set[int] = set()
        for nbrs in neighbor_lists:
            candidate_indices.update(nbrs)

        if not candidate_indices:
            return []

        # Deduplicate stations sharing identical rounded coordinates (e.g. city centroids),
        # keeping the cheapest station (tie-break: lowest opis_id) to prevent phantom
        # detour micro-stops between co-located competitors.
        best_by_coord: dict[tuple[float, float], CorridorCandidate] = {}
        for idx in candidate_indices:
            station = self.stations[idx]
            milepost, perp = _project_point_onto_polyline(
                station.lat, station.lon, route_arr, cum
            )
            if perp <= corridor_miles:
                scaled_milepost = min(
                    route_distance_miles if route_distance_miles is not None else geom_total,
                    max(0.0, milepost * scale),
                )
                cand = CorridorCandidate(
                    station=station,
                    milepost_miles=round(scaled_milepost, 2),
                    perpendicular_miles=round(perp, 2),
                    detour_miles=round(2.0 * perp, 2),
                )
                coord_key = (round(station.lat, 5), round(station.lon, 5))
                prev = best_by_coord.get(coord_key)
                if prev is None or (
                    station.price_per_gallon,
                    station.opis_id,
                ) < (
                    prev.station.price_per_gallon,
                    prev.station.opis_id,
                ):
                    best_by_coord[coord_key] = cand

        results: list[CorridorCandidate] = list(best_by_coord.values())
        results.sort(
            key=lambda c: (
                c.milepost_miles,
                c.station.price_per_gallon,
                c.station.opis_id,
            )
        )
        return results

    def estimate_states_crossed(
        self,
        route_coords: list[tuple[float, float]],
        *,
        cum_miles: np.ndarray | None = None,
        route_distance_miles: float | None = None,
        sample_step_miles: float = 15.0,
    ) -> list[dict[str, Any]]:
        """Estimate route miles driven per US state (IFTA context hint)."""
        if not self.stations or self._tree is None or len(route_coords) < 2:
            return []

        cum = cum_miles if cum_miles is not None else compute_cumulative_miles(route_coords)
        geom_total = float(cum[-1])
        if geom_total <= 0:
            return []
        target_total = route_distance_miles if route_distance_miles else geom_total
        scale = target_total / geom_total

        # Build evenly spaced mileposts along the route
        n_samples = max(2, min(400, int(math.ceil(geom_total / sample_step_miles)) + 1))
        sample_m = np.linspace(0.0, geom_total, n_samples)
        route_arr = np.asarray(route_coords, dtype=np.float64)
        s_lats = np.interp(sample_m, cum, route_arr[:, 0])
        s_lons = np.interp(sample_m, cum, route_arr[:, 1])
        s_ecef = _to_ecef_array(s_lats, s_lons)

        _, nearest_idx = self._tree.query(s_ecef)

        state_miles: dict[str, float] = {}
        state_order: list[str] = []
        for i in range(n_samples - 1):
            seg_len = float(sample_m[i + 1] - sample_m[i]) * scale
            st = self.stations[int(nearest_idx[i])].state
            if st not in state_miles:
                state_miles[st] = 0.0
                state_order.append(st)
            state_miles[st] += seg_len

        return [
            {
                "state": st,
                "estimated_miles": round(state_miles[st], 1),
                "pct_of_route": round((state_miles[st] / target_total) * 100.0, 1),
            }
            for st in state_order
        ]


_INDEX_LOCK = threading.Lock()
_GLOBAL_INDEX: StationSpatialIndex | None = None


def get_spatial_index() -> StationSpatialIndex:
    """Return the process-wide lazy singleton StationSpatialIndex."""
    global _GLOBAL_INDEX
    if _GLOBAL_INDEX is not None:
        return _GLOBAL_INDEX
    with _INDEX_LOCK:
        if _GLOBAL_INDEX is None:
            _GLOBAL_INDEX = StationSpatialIndex.from_db()
            logger.info("Built StationSpatialIndex with %d US stations", len(_GLOBAL_INDEX))
        return _GLOBAL_INDEX


def reset_spatial_index() -> None:
    """Clear the cached singleton index (e.g., after reloading fuel CSV data)."""
    global _GLOBAL_INDEX
    with _INDEX_LOCK:
        _GLOBAL_INDEX = None
