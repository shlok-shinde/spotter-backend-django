"""API and HTML views for the Spotter AI Fuel Route Optimization API."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from django.conf import settings
from django.db import connection
from django.db.models import Avg, Count, Max, Min, Q
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.views import View
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    extend_schema,
)
from rest_framework import status
from rest_framework.generics import ListAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import CityLocation, FuelStation, OptimizationRecord, RouteCache
from .serializers import (
    ErrorResponseSerializer,
    FuelStationSerializer,
    HealthResponseSerializer,
    OptimizeRequestSerializer,
    OptimizeResponseSerializer,
)

logger = logging.getLogger(__name__)

ALLOWED_STATION_ORDERING = {
    "price_median",
    "-price_median",
    "price_min",
    "-price_min",
    "price_max",
    "-price_max",
    "state",
    "-state",
    "city",
    "-city",
    "name",
    "-name",
    "brand",
    "-brand",
}

PRESET_CORRIDORS = [
    {
        "label": "Dallas → Atlanta",
        "tag": "I-20 Freight · ~781 mi",
        "start": "Dallas, TX",
        "finish": "Atlanta, GA",
    },
    {
        "label": "Chicago → Denver",
        "tag": "I-80 Midwest · ~1,004 mi",
        "start": "Chicago, IL",
        "finish": "Denver, CO",
    },
    {
        "label": "Los Angeles → New York",
        "tag": "Cross-Country · ~2,790 mi",
        "start": "Los Angeles, CA",
        "finish": "New York, NY",
    },
    {
        "label": "Miami → Seattle",
        "tag": "Diagonal Coast · ~3,300 mi",
        "start": "Miami, FL",
        "finish": "Seattle, WA",
    },
    {
        "label": "Dallas → Houston",
        "tag": "Single Tank · ~239 mi",
        "start": "Dallas, TX",
        "finish": "Houston, TX",
    },
]


def _extract_location_label(loc: Any) -> str:
    if isinstance(loc, dict):
        label = loc.get("label")
        if label:
            return str(label)[:200]
        return f"{float(loc['lat']):.4f}, {float(loc['lon']):.4f}"
    return str(loc)[:200]


def _parse_bool_param(raw: str | None, default: bool = True) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _build_get_payload(query_params) -> dict[str, Any]:
    """Convert GET query parameters into the same dict shape as POST body."""
    payload: dict[str, Any] = {
        "start": query_params.get("start", ""),
        "finish": query_params.get("finish", ""),
    }
    options: dict[str, Any] = {}
    float_keys = ("max_range_miles", "mpg", "initial_fuel_pct", "reserve_miles", "corridor_miles")
    for key in float_keys:
        val = query_params.get(key)
        if val is not None and val != "":
            options[key] = val
    refill_strategy = query_params.get("refill_strategy")
    if refill_strategy:
        options["refill_strategy"] = refill_strategy
    vehicle_profile = query_params.get("vehicle_profile")
    if vehicle_profile:
        options["vehicle_profile"] = vehicle_profile
    include_geojson = query_params.get("include_geojson")
    if include_geojson is not None and include_geojson != "":
        options["include_geojson"] = _parse_bool_param(include_geojson, default=True)
    if options:
        payload["options"] = options
    return payload


def _persist_optimization_record(result: dict[str, Any], start_raw: Any, finish_raw: Any) -> None:
    """Persist result for shareable interactive map rendering."""
    route_id = result.get("route_id")
    if not route_id:
        return
    route = result.get("route", {})
    start_label = (
        route.get("start", {}).get("label")
        if isinstance(route.get("start"), dict)
        else None
    ) or _extract_location_label(start_raw)
    finish_label = (
        route.get("finish", {}).get("label")
        if isinstance(route.get("finish"), dict)
        else None
    ) or _extract_location_label(finish_raw)

    OptimizationRecord.objects.update_or_create(
        route_id=route_id,
        defaults={
            "start_label": str(start_label)[:200],
            "finish_label": str(finish_label)[:200],
            "response_json": result,
        },
    )


def _attach_telemetry_headers(response: Response, result: dict[str, Any], elapsed_ms: float) -> Response:
    meta = result.get("meta", {}) if isinstance(result, dict) else {}
    route = result.get("route", {}) if isinstance(result, dict) else {}
    latency_meta = meta.get("latency_ms", {}) if isinstance(meta, dict) else {}
    total_ms = latency_meta.get("total", elapsed_ms)

    response["X-Response-Time-Ms"] = f"{float(total_ms):.2f}"
    response["X-Cache-Status"] = "HIT" if meta.get("cache_hit") else "MISS"
    response["X-External-Calls"] = str(meta.get("external_api_calls", 0))
    response["X-Routing-Provider"] = str(route.get("provider", "unknown"))
    return response


class OptimizeRouteView(APIView):
    """Optimize fuel stops along a US freight route using truck-aware routing and exact LP/DP math."""

    @extend_schema(
        tags=["Optimization"],
        summary="Optimize fuel stops (POST)",
        description=(
            "Computes the minimum-cost refueling plan between two contiguous USA locations. "
            "Defaults to a 500-mile max vehicle range at 10 MPG with a full starting tank."
        ),
        request=OptimizeRequestSerializer,
        responses={
            200: OptimizeResponseSerializer,
            400: ErrorResponseSerializer,
            422: ErrorResponseSerializer,
            502: ErrorResponseSerializer,
        },
        examples=[
            OpenApiExample(
                "Dallas to Atlanta (I-20)",
                value={
                    "start": "Dallas, TX",
                    "finish": "Atlanta, GA",
                    "options": {
                        "max_range_miles": 500,
                        "mpg": 10,
                        "initial_fuel_pct": 100,
                        "reserve_miles": 0,
                        "corridor_miles": 5,
                        "refill_strategy": "optimal",
                        "include_geojson": True,
                    },
                },
                request_only=True,
            ),
            OpenApiExample(
                "Cross-country LA to NYC (coordinates)",
                value={
                    "start": {"lat": 34.0522, "lon": -118.2437, "label": "Los Angeles, CA"},
                    "finish": {"lat": 40.7128, "lon": -74.006, "label": "New York, NY"},
                    "options": {"refill_strategy": "optimal"},
                },
                request_only=True,
            ),
        ],
    )
    def post(self, request: Request) -> Response:
        return self._handle(request.data)

    @extend_schema(
        tags=["Optimization"],
        summary="Optimize fuel stops (GET alias)",
        description="Convenience GET alias accepting start, finish, and option query parameters.",
        parameters=[
            OpenApiParameter("start", OpenApiTypes.STR, required=True, description="Origin city/state, e.g. 'Dallas, TX'"),
            OpenApiParameter("finish", OpenApiTypes.STR, required=True, description="Destination city/state, e.g. 'Atlanta, GA'"),
            OpenApiParameter("max_range_miles", OpenApiTypes.FLOAT, required=False, description="Max tank range in miles (default 500)"),
            OpenApiParameter("mpg", OpenApiTypes.FLOAT, required=False, description="Vehicle MPG (default 10)"),
            OpenApiParameter("initial_fuel_pct", OpenApiTypes.FLOAT, required=False, description="Starting tank % (default 100)"),
            OpenApiParameter("reserve_miles", OpenApiTypes.FLOAT, required=False, description="Safety reserve miles (default 0)"),
            OpenApiParameter("corridor_miles", OpenApiTypes.FLOAT, required=False, description="Corridor search half-width miles (default 5)"),
            OpenApiParameter("refill_strategy", OpenApiTypes.STR, required=False, enum=["optimal", "full_tank"], description="Solver strategy"),
            OpenApiParameter("vehicle_profile", OpenApiTypes.STR, required=False, enum=["truck_default", "auto"], description="Routing costing profile"),
            OpenApiParameter("include_geojson", OpenApiTypes.BOOL, required=False, description="Include GeoJSON FeatureCollection (default true)"),
        ],
        responses={
            200: OptimizeResponseSerializer,
            400: ErrorResponseSerializer,
            422: ErrorResponseSerializer,
            502: ErrorResponseSerializer,
        },
    )
    def get(self, request: Request) -> Response:
        return self._handle(_build_get_payload(request.query_params))

    def _handle(self, raw_data: Any) -> Response:
        t0 = time.perf_counter()
        serializer = OptimizeRequestSerializer(data=raw_data)
        if not serializer.is_valid():
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            resp = Response(
                {
                    "error": "Invalid request parameters.",
                    "code": "validation_error",
                    "details": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
            resp["X-Response-Time-Ms"] = f"{elapsed_ms:.2f}"
            resp["X-Cache-Status"] = "BYPASS"
            resp["X-External-Calls"] = "0"
            resp["X-Routing-Provider"] = "none"
            return resp

        from apps.routing.services.exceptions import (
            FuelRouteError,
            InvalidLocationError,
            NoFeasibleRouteError,
            OutOfCoverageError,
            RoutingProviderError,
        )
        from apps.routing.services.pipeline import optimize_route

        start = serializer.validated_data["start"]
        finish = serializer.validated_data["finish"]
        options = serializer.validated_data.get("options", {})

        try:
            result = optimize_route(start, finish, options=options)
        except (InvalidLocationError, OutOfCoverageError) as exc:
            return self._error_response(exc, status.HTTP_400_BAD_REQUEST, t0)
        except NoFeasibleRouteError as exc:
            return self._error_response(exc, status.HTTP_422_UNPROCESSABLE_ENTITY, t0)
        except RoutingProviderError as exc:
            return self._error_response(exc, status.HTTP_502_BAD_GATEWAY, t0)
        except FuelRouteError as exc:
            return self._error_response(exc, status.HTTP_400_BAD_REQUEST, t0)

        try:
            _persist_optimization_record(result, start, finish)
        except Exception:
            logger.exception("Failed to persist OptimizationRecord for route_id=%s", result.get("route_id"))

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        resp = Response(result, status=status.HTTP_200_OK)
        return _attach_telemetry_headers(resp, result, elapsed_ms)

    @staticmethod
    def _error_response(exc: Exception, http_status: int, t0: float) -> Response:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        code = getattr(exc, "code", "routing_error")
        message = getattr(exc, "message", str(exc))
        details = getattr(exc, "details", None) or {}
        resp = Response(
            {"error": message, "code": code, "details": details},
            status=http_status,
        )
        resp["X-Response-Time-Ms"] = f"{elapsed_ms:.2f}"
        resp["X-Cache-Status"] = "MISS"
        resp["X-External-Calls"] = str(details.get("external_calls", 0))
        resp["X-Routing-Provider"] = str(details.get("provider", "none"))
        return resp


class RouteMapView(View):
    """Standalone shareable interactive Leaflet map rendered from a persisted OptimizationRecord."""

    def get(self, request: HttpRequest, route_id: str) -> HttpResponse:
        record = get_object_or_404(OptimizationRecord, route_id=route_id)
        data = record.response_json
        if not isinstance(data, dict):
            raise Http404("Optimization record payload is invalid.")
        context = {
            "record": record,
            "data_json": json.dumps(data),
            "route": data.get("route", {}),
            "fuel_plan": data.get("fuel_plan", {}),
            "ifta_summary": data.get("ifta_summary", {}),
            "meta": data.get("meta", {}),
        }
        return render(request, "routing/route_map.html", context)


class RouteExplorerView(View):
    """Spotter AI FuelSeek-inspired interactive Route Explorer console."""

    def get(self, request: HttpRequest) -> HttpResponse:
        station_qs = FuelStation.objects.filter(country="US")
        stats = station_qs.aggregate(
            total=Count("id"),
            avg_price=Avg("price_median"),
            min_price=Min("price_median"),
            max_price=Max("price_median"),
            geocoded=Count("id", filter=Q(latitude__isnull=False, longitude__isnull=False)),
        )
        exit_count = station_qs.filter(geocode_precision="exit").count()
        context = {
            "presets_json": json.dumps(PRESET_CORRIDORS),
            "presets": PRESET_CORRIDORS,
            "station_count": stats["total"] or 0,
            "geocoded_count": stats["geocoded"] or 0,
            "exit_count": exit_count,
            "avg_price": round(float(stats["avg_price"]), 3) if stats["avg_price"] is not None else 3.417,
            "min_price": round(float(stats["min_price"]), 3) if stats["min_price"] is not None else 2.687,
            "city_count": CityLocation.objects.count(),
        }
        return render(request, "routing/explorer.html", context)


@extend_schema(
    tags=["Stations"],
    summary="List & filter truckstops",
    description="Paginated list of cleaned, deduplicated, pre-geocoded diesel stations.",
    parameters=[
        OpenApiParameter("state", OpenApiTypes.STR, required=False, description="2-letter state code, e.g. TX"),
        OpenApiParameter("brand", OpenApiTypes.STR, required=False, description="Truckstop brand filter, e.g. Love's"),
        OpenApiParameter("city", OpenApiTypes.STR, required=False, description="City substring filter"),
        OpenApiParameter("q", OpenApiTypes.STR, required=False, description="Search name, city, address, brand, interstate, or OPIS ID"),
        OpenApiParameter("geocode_precision", OpenApiTypes.STR, required=False, description="Filter by geocode precision (exit, city_centroid, etc.)"),
        OpenApiParameter("country", OpenApiTypes.STR, required=False, description="Country filter (default 'US'; use 'all' for all)"),
        OpenApiParameter("ordering", OpenApiTypes.STR, required=False, description="Sort field (default 'price_median')"),
    ],
)
class FuelStationListView(ListAPIView):
    """Filterable, paginated fuel station directory."""

    serializer_class = FuelStationSerializer

    def get_queryset(self):
        qs = FuelStation.objects.all()
        params = self.request.query_params

        country = params.get("country", "US").strip()
        if country and country.lower() != "all":
            qs = qs.filter(country__iexact=country)

        state = params.get("state", "").strip()
        if state:
            qs = qs.filter(state__iexact=state)

        brand = params.get("brand", "").strip()
        if brand:
            qs = qs.filter(brand__icontains=brand)

        city = params.get("city", "").strip()
        if city:
            qs = qs.filter(city__icontains=city)

        precision = params.get("geocode_precision", "").strip()
        if precision:
            qs = qs.filter(geocode_precision__iexact=precision)

        q = params.get("q", "").strip()
        if q:
            query_filter = (
                Q(name__icontains=q)
                | Q(city__icontains=q)
                | Q(address__icontains=q)
                | Q(brand__icontains=q)
                | Q(interstate__icontains=q)
            )
            if q.isdigit():
                query_filter |= Q(opis_id=int(q))
            qs = qs.filter(query_filter)

        ordering = params.get("ordering", "price_median").strip()
        if ordering not in ALLOWED_STATION_ORDERING:
            ordering = "price_median"
        return qs.order_by(ordering, "opis_id")


class HealthCheckView(APIView):
    """Operational telemetry: DB readiness, station/city coverage, geocoding precision, routing config."""

    @extend_schema(
        tags=["System"],
        summary="Health & telemetry check",
        responses={200: HealthResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        db_ok = True
        db_error = None
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
        except Exception as exc:
            db_ok = False
            db_error = str(exc)

        precision_rows = (
            FuelStation.objects.filter(country="US")
            .values("geocode_precision")
            .annotate(count=Count("id"))
        )
        precision_breakdown = {row["geocode_precision"]: row["count"] for row in precision_rows}
        us_stats = FuelStation.objects.filter(country="US").aggregate(
            total=Count("id"),
            geocoded=Count("id", filter=Q(latitude__isnull=False, longitude__isnull=False)),
            avg_price=Avg("price_median"),
            min_price=Min("price_median"),
            max_price=Max("price_median"),
        )
        total_all = FuelStation.objects.count()
        city_count = CityLocation.objects.count()
        cache_backend = settings.CACHES["default"]["BACKEND"]
        route_cache_count = RouteCache.objects.count()
        opt_record_count = OptimizationRecord.objects.count()

        payload = {
            "status": "ok" if db_ok else "degraded",
            "database": {
                "connected": db_ok,
                "engine": settings.DATABASES["default"]["ENGINE"].split(".")[-1],
                "error": db_error,
            },
            "stations": {
                "total_all": total_all,
                "us_total": us_stats["total"] or 0,
                "us_geocoded": us_stats["geocoded"] or 0,
                "geocode_precision_breakdown": precision_breakdown,
                "price_median_avg_usd": (
                    round(float(us_stats["avg_price"]), 4) if us_stats["avg_price"] is not None else None
                ),
                "price_min_usd": (
                    round(float(us_stats["min_price"]), 4) if us_stats["min_price"] is not None else None
                ),
                "price_max_usd": (
                    round(float(us_stats["max_price"]), 4) if us_stats["max_price"] is not None else None
                ),
            },
            "cities": {
                "total": city_count,
            },
            "routing": {
                "primary_provider": settings.ROUTING_PRIMARY_PROVIDER,
                "valhalla_base_url": settings.VALHALLA_BASE_URL,
                "osrm_base_url": settings.OSRM_BASE_URL,
                "timeout_seconds": settings.ROUTING_HTTP_TIMEOUT_SECONDS,
                "cached_routes": route_cache_count,
                "saved_optimizations": opt_record_count,
            },
            "cache": {
                "backend": cache_backend,
                "using_redis": "redis" in cache_backend.lower(),
            },
        }
        return Response(payload, status=status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE)
