"""End-to-end orchestration pipeline for route fuel optimization."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import time
from typing import Any

import httpx

from .exceptions import NoFeasibleRouteError
from .geocoder import GeocodedLocation, geocode_location
from .map_renderer import build_geojson
from .optimizer import optimize_fuel_stops
from .router import DEFAULT_VEHICLE_PROFILE, RouteResult, get_route
from .spatial_index import (
    CorridorCandidate,
    StationSpatialIndex,
    compute_cumulative_miles,
    get_spatial_index,
)

logger = logging.getLogger(__name__)

RESPONSE_CACHE_TTL_SECONDS = 60 * 60  # 1 hour

DEFAULT_OPTIONS: dict[str, Any] = {
    "max_range_miles": 500.0,
    "mpg": 10.0,
    "initial_fuel_pct": 100.0,
    "reserve_miles": 0.0,
    "corridor_miles": 5.0,
    "refill_strategy": "optimal",
    "vehicle_profile": DEFAULT_VEHICLE_PROFILE,
    "include_geojson": True,
}


def normalize_options(raw_options: dict[str, Any] | None) -> dict[str, Any]:
    """Merge user options with assessment defaults and validate numeric bounds."""
    opts = dict(DEFAULT_OPTIONS)
    if raw_options:
        for key in DEFAULT_OPTIONS:
            if key in raw_options and raw_options[key] is not None:
                opts[key] = raw_options[key]

    opts["max_range_miles"] = float(opts["max_range_miles"])
    opts["mpg"] = float(opts["mpg"])
    opts["initial_fuel_pct"] = float(opts["initial_fuel_pct"])
    opts["reserve_miles"] = float(opts["reserve_miles"])
    opts["corridor_miles"] = float(opts["corridor_miles"])
    opts["refill_strategy"] = str(opts["refill_strategy"]).strip().lower()
    opts["vehicle_profile"] = str(opts["vehicle_profile"]).strip().lower()
    opts["include_geojson"] = bool(opts["include_geojson"])

    if opts["max_range_miles"] <= 0:
        raise ValueError("max_range_miles must be greater than 0.")
    if opts["mpg"] <= 0:
        raise ValueError("mpg must be greater than 0.")
    if not (0.0 <= opts["initial_fuel_pct"] <= 100.0):
        raise ValueError("initial_fuel_pct must be between 0 and 100.")
    if not (0.0 <= opts["reserve_miles"] < opts["max_range_miles"]):
        raise ValueError("reserve_miles must be >= 0 and less than max_range_miles.")
    if not (0.5 <= opts["corridor_miles"] <= 50.0):
        raise ValueError("corridor_miles must be between 0.5 and 50.0.")
    if opts["refill_strategy"] not in ("optimal", "full_tank"):
        raise ValueError("refill_strategy must be 'optimal' or 'full_tank'.")
    if opts["vehicle_profile"] not in ("truck_default", "auto"):
        opts["vehicle_profile"] = DEFAULT_VEHICLE_PROFILE
    return opts


def make_route_id(
    start_loc: GeocodedLocation,
    finish_loc: GeocodedLocation,
    opts: dict[str, Any],
) -> str:
    """Deterministic 12-char SHA-256 ID for caching and shareable map URLs."""
    key_material = json.dumps(
        {
            "s": [round(start_loc.lat, 4), round(start_loc.lon, 4)],
            "f": [round(finish_loc.lat, 4), round(finish_loc.lon, 4)],
            "r": round(opts["max_range_miles"], 2),
            "m": round(opts["mpg"], 3),
            "i": round(opts["initial_fuel_pct"], 2),
            "b": round(opts["reserve_miles"], 2),
            "c": round(opts["corridor_miles"], 2),
            "st": opts["refill_strategy"],
            "vp": opts["vehicle_profile"],
        },
        sort_keys=True,
    )
    return hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:12]


def _resp_cache_get(route_id: str) -> dict[str, Any] | None:
    try:
        from django.core.cache import cache

        return cache.get(f"spotter:opt:v1:{route_id}")
    except Exception:
        return None


def _resp_cache_set(route_id: str, payload: dict[str, Any]) -> None:
    try:
        from django.core.cache import cache

        cache.set(f"spotter:opt:v1:{route_id}", payload, timeout=RESPONSE_CACHE_TTL_SECONDS)
    except Exception:
        pass


def _build_corridor_radii(base_miles: float) -> list[float]:
    radii = [base_miles, max(10.0, base_miles * 2.0), 20.0, 35.0]
    deduped: list[float] = []
    for r in radii:
        if r >= base_miles and r not in deduped:
            deduped.append(round(r, 1))
    return deduped


def _optimize_with_widening(
    route: RouteResult,
    index: StationSpatialIndex,
    opts: dict[str, Any],
) -> tuple[Any, list[CorridorCandidate], float, bool, float, float]:
    """Run corridor lookup + optimizer, auto-widening on sparse highway legs."""
    cum_miles = compute_cumulative_miles(route.coordinates)
    radii = _build_corridor_radii(opts["corridor_miles"])

    corridor_ms = 0.0
    optimize_ms = 0.0
    last_error: NoFeasibleRouteError | None = None

    for i, radius in enumerate(radii):
        t_c = time.perf_counter()
        candidates = index.find_corridor_stations(
            route.coordinates,
            corridor_miles=radius,
            cum_miles=cum_miles,
            route_distance_miles=route.distance_miles,
        )
        corridor_ms += (time.perf_counter() - t_c) * 1000.0

        t_o = time.perf_counter()
        try:
            opt_res = optimize_fuel_stops(
                route.distance_miles,
                candidates,
                max_range_miles=opts["max_range_miles"],
                mpg=opts["mpg"],
                initial_fuel_pct=opts["initial_fuel_pct"],
                reserve_miles=opts["reserve_miles"],
                refill_strategy=opts["refill_strategy"],
            )
            optimize_ms += (time.perf_counter() - t_o) * 1000.0
            return opt_res, candidates, radius, (i > 0), corridor_ms, optimize_ms
        except NoFeasibleRouteError as exc:
            optimize_ms += (time.perf_counter() - t_o) * 1000.0
            last_error = exc
            logger.info(
                "Corridor radius %.1f mi infeasible (%s); widening search.",
                radius,
                exc.message,
            )

    assert last_error is not None
    raise last_error


def optimize_route(
    start: str | dict[str, Any],
    finish: str | dict[str, Any],
    options: dict[str, Any] | None = None,
    *,
    http_client: httpx.Client | None = None,
    spatial_index: StationSpatialIndex | None = None,
    use_cache: bool = True,
    allow_external_geocode: bool = True,
) -> dict[str, Any]:
    """Run the full geocode -> route -> corridor -> optimize -> GeoJSON pipeline."""
    t_start = time.perf_counter()
    opts = normalize_options(options)

    # 1. Geocode origin & destination (0 external calls on local US cities)
    t_geo = time.perf_counter()
    start_loc = geocode_location(
        start,
        field_name="start",
        http_client=http_client,
        allow_external=allow_external_geocode,
    )
    finish_loc = geocode_location(
        finish,
        field_name="finish",
        http_client=http_client,
        allow_external=allow_external_geocode,
    )
    geocode_ms = (time.perf_counter() - t_geo) * 1000.0
    geo_external_calls = start_loc.external_calls + finish_loc.external_calls

    route_id = make_route_id(start_loc, finish_loc, opts)

    # Fast path: full optimization response cache
    if use_cache:
        cached_resp = _resp_cache_get(route_id)
        if isinstance(cached_resp, dict):
            payload = copy.deepcopy(cached_resp)
            if not opts["include_geojson"] and "map" in payload:
                payload["map"].pop("geojson", None)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            meta = payload.setdefault("meta", {})
            meta["cache_hit"] = True
            meta["external_api_calls"] = geo_external_calls
            meta["latency_ms"] = {
                "total": round(total_ms, 2),
                "geocode": round(geocode_ms, 2),
                "routing": 0.0,
                "corridor": 0.0,
                "optimize": 0.0,
            }
            return payload

    # 2. Single-call routing (Valhalla truck primary -> OSRM fallback)
    t_route = time.perf_counter()
    route = get_route(
        start_loc.lat,
        start_loc.lon,
        finish_loc.lat,
        finish_loc.lon,
        vehicle_profile=opts["vehicle_profile"],
        http_client=http_client,
        use_cache=use_cache,
    )
    routing_ms = (time.perf_counter() - t_route) * 1000.0

    # 3. Spatial corridor matching + exact fuel optimization (with auto-widening)
    index = spatial_index if spatial_index is not None else get_spatial_index()
    cum_miles = compute_cumulative_miles(route.coordinates)
    opt_res, _cands, corridor_used, widened, corridor_ms, optimize_ms = (
        _optimize_with_widening(route, index, opts)
    )

    # 4. IFTA-style state mileage breakdown along route
    states_crossed = index.estimate_states_crossed(
        route.coordinates,
        cum_miles=cum_miles,
        route_distance_miles=route.distance_miles,
    )

    # 5. GeoJSON FeatureCollection for maps & API consumers
    geojson = build_geojson(route, start_loc, finish_loc, opt_res.stops)

    total_ms = (time.perf_counter() - t_start) * 1000.0
    total_external_calls = geo_external_calls + route.external_calls

    full_payload: dict[str, Any] = {
        "route_id": route_id,
        "route": {
            "distance_miles": route.distance_miles,
            "duration_minutes": route.duration_minutes,
            "provider": route.provider,
            "encoded_polyline": route.encoded_polyline,
            "start": start_loc.to_dict(),
            "finish": finish_loc.to_dict(),
            "bbox": route.bbox,
        },
        "fuel_plan": {
            "stops": opt_res.stops,
            "stop_count": len(opt_res.stops),
            "refill_strategy": opt_res.refill_strategy,
            "corridor_miles_used": corridor_used,
            "corridor_widened": widened,
            "total_gallons_purchased": opt_res.total_gallons_purchased,
            "total_fuel_consumed_gal": opt_res.total_fuel_consumed_gal,
            "total_detour_miles": opt_res.total_detour_miles,
            "total_fuel_cost_usd": opt_res.total_fuel_cost_usd,
            "estimated_trip_fuel_cost_usd": opt_res.estimated_trip_fuel_cost_usd,
            "fuel_cost_per_mile_usd": opt_res.fuel_cost_per_mile_usd,
            "out_of_pocket_cost_per_mile_usd": opt_res.out_of_pocket_cost_per_mile_usd,
            "weighted_avg_price_per_gallon": opt_res.weighted_avg_price_per_gallon,
            "final_fuel_gal": opt_res.final_fuel_gal,
            "final_range_miles": opt_res.final_range_miles,
            "baseline_comparison": opt_res.baseline_comparison,
        },
        "ifta_summary": {
            "states_crossed": states_crossed,
        },
        "map": {
            "interactive_url": f"/api/v1/maps/{route_id}/",
            "geojson": geojson,
        },
        "meta": {
            "external_api_calls": total_external_calls,
            "cache_hit": route.cache_hit and (geo_external_calls == 0),
            "latency_ms": {
                "total": round(total_ms, 2),
                "geocode": round(geocode_ms, 2),
                "routing": round(routing_ms, 2),
                "corridor": round(corridor_ms, 2),
                "optimize": round(optimize_ms, 2),
            },
            "assumptions": {
                "max_range_miles": opts["max_range_miles"],
                "mpg": opts["mpg"],
                "tank_capacity_gal": round(opts["max_range_miles"] / opts["mpg"], 2),
                "initial_fuel_pct": opts["initial_fuel_pct"],
                "reserve_miles": opts["reserve_miles"],
                "corridor_miles_requested": opts["corridor_miles"],
                "refill_strategy": opts["refill_strategy"],
                "vehicle_profile": opts["vehicle_profile"],
                "price_metric": "OPIS median retail/rack-average diesel price (deduplicated)",
            },
        },
    }

    if use_cache:
        _resp_cache_set(route_id, full_payload)

    if not opts["include_geojson"]:
        response = copy.deepcopy(full_payload)
        response["map"].pop("geojson", None)
        return response

    return full_payload
