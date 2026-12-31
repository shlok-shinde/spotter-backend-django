"""DRF integration tests covering API endpoints, error mapping, OpenAPI docs, and HTML maps."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from django.core.cache import cache
from django.test import Client

from apps.routing.models import CityLocation, FuelStation, OptimizationRecord, RouteCache
from apps.routing.services.exceptions import (
    InvalidLocationError,
    NoFeasibleRouteError,
    OutOfCoverageError,
    RoutingProviderError,
)
from apps.routing.services.geocoder import reset_city_index_cache
from apps.routing.services.router import encode_polyline, reset_circuit_breakers
from apps.routing.services.spatial_index import reset_spatial_index


@pytest.fixture(autouse=True)
def _clean_runtime_caches():
    cache.clear()
    reset_city_index_cache()
    reset_spatial_index()
    reset_circuit_breakers()
    yield
    cache.clear()
    reset_city_index_cache()
    reset_spatial_index()
    reset_circuit_breakers()


@pytest.fixture
def seeded_db(db) -> dict[str, Any]:
    """Seed representative US cities and I-20 truckstops (Dallas -> Atlanta corridor)."""
    cities = [
        CityLocation(
            name="Dallas",
            name_normalized="DALLAS",
            state="TX",
            latitude=32.7767,
            longitude=-96.7970,
            population=1304379,
            source="test",
        ),
        CityLocation(
            name="Shreveport",
            name_normalized="SHREVEPORT",
            state="LA",
            latitude=32.5252,
            longitude=-93.7502,
            population=187593,
            source="test",
        ),
        CityLocation(
            name="Monroe",
            name_normalized="MONROE",
            state="LA",
            latitude=32.5093,
            longitude=-92.1193,
            population=47702,
            source="test",
        ),
        CityLocation(
            name="Atlanta",
            name_normalized="ATLANTA",
            state="GA",
            latitude=33.7490,
            longitude=-84.3880,
            population=498715,
            source="test",
        ),
        CityLocation(
            name="Houston",
            name_normalized="HOUSTON",
            state="TX",
            latitude=29.7604,
            longitude=-95.3698,
            population=2304580,
            source="test",
        ),
    ]
    CityLocation.objects.bulk_create(cities)

    stations = [
        FuelStation(
            opis_id=101,
            name="LOVES TRAVEL STOP #412",
            brand="Love's",
            address="I-20, EXIT 120",
            city="Monroe",
            city_normalized="MONROE",
            state="LA",
            country="US",
            rack_id=44,
            price_median=Decimal("2.959000"),
            price_mean=Decimal("2.959000"),
            price_min=Decimal("2.939000"),
            price_max=Decimal("2.989000"),
            quote_count=2,
            is_rolling_avg=False,
            latitude=32.5093,
            longitude=-92.1193,
            interstate="I-20",
            exit_number="120",
            geocode_precision="exit",
        ),
        FuelStation(
            opis_id=102,
            name="PILOT TRAVEL CENTER #108",
            brand="Pilot",
            address="I-20, EXIT 154",
            city="Meridian",
            city_normalized="MERIDIAN",
            state="MS",
            country="US",
            rack_id=52,
            price_median=Decimal("3.047333"),
            price_mean=Decimal("3.047333"),
            price_min=Decimal("3.047333"),
            price_max=Decimal("3.047333"),
            quote_count=1,
            is_rolling_avg=True,
            latitude=32.3643,
            longitude=-88.7037,
            interstate="I-20",
            exit_number="154",
            geocode_precision="exit",
        ),
        FuelStation(
            opis_id=103,
            name="TA DALLAS SOUTH #210",
            brand="TA",
            address="I-20, EXIT 470",
            city="Dallas",
            city_normalized="DALLAS",
            state="TX",
            country="US",
            rack_id=12,
            price_median=Decimal("3.299000"),
            price_mean=Decimal("3.349000"),
            price_min=Decimal("3.199000"),
            price_max=Decimal("3.499000"),
            quote_count=3,
            is_rolling_avg=False,
            latitude=32.6480,
            longitude=-96.7600,
            interstate="I-20",
            exit_number="470",
            geocode_precision="city_centroid",
        ),
        FuelStation(
            opis_id=104,
            name="FLYING J SHREVEPORT #645",
            brand="Flying J",
            address="I-20, EXIT 8",
            city="Shreveport",
            city_normalized="SHREVEPORT",
            state="LA",
            country="US",
            rack_id=41,
            price_median=Decimal("3.129000"),
            price_mean=Decimal("3.129000"),
            price_min=Decimal("3.129000"),
            price_max=Decimal("3.129000"),
            quote_count=1,
            is_rolling_avg=False,
            latitude=32.5252,
            longitude=-93.7502,
            interstate="I-20",
            exit_number="8",
            geocode_precision="exit",
        ),
        FuelStation(
            opis_id=901,
            name="CANADIAN STATION #1",
            brand="Petro-Canada",
            address="HWY 401",
            city="Toronto",
            city_normalized="TORONTO",
            state="ON",
            country="CA",
            rack_id=900,
            price_median=Decimal("4.550000"),
            price_mean=Decimal("4.550000"),
            price_min=Decimal("4.550000"),
            price_max=Decimal("4.550000"),
            quote_count=6,
            is_rolling_avg=True,
            latitude=None,
            longitude=None,
            interstate="",
            exit_number="",
            geocode_precision="excluded_non_us",
        ),
    ]
    FuelStation.objects.bulk_create(stations)
    return {"cities": cities, "stations": stations}


def _make_sample_result(route_id: str = "deadbeef1234", cache_hit: bool = False) -> dict[str, Any]:
    return {
        "route_id": route_id,
        "route": {
            "distance_miles": 781.4,
            "duration_minutes": 694.0,
            "provider": "valhalla",
            "encoded_polyline": encode_polyline(
                [(32.7767, -96.7970), (32.5093, -92.1193), (33.7490, -84.3880)],
                precision=6,
            ),
            "start": {"lat": 32.7767, "lon": -96.7970, "label": "Dallas, TX"},
            "finish": {"lat": 33.7490, "lon": -84.3880, "label": "Atlanta, GA"},
            "bbox": [-96.7970, 32.5093, -84.3880, 33.7490],
        },
        "fuel_plan": {
            "stops": [
                {
                    "stop_order": 1,
                    "opis_id": 101,
                    "name": "LOVES TRAVEL STOP #412",
                    "brand": "Love's",
                    "address": "I-20, EXIT 120",
                    "city": "Monroe",
                    "state": "LA",
                    "lat": 32.5093,
                    "lon": -92.1193,
                    "milepost_miles": 295.2,
                    "detour_miles": 0.4,
                    "price_per_gallon": 2.959,
                    "gallons_purchased": 28.14,
                    "stop_cost_usd": 83.27,
                    "fuel_before_gal": 20.48,
                    "fuel_after_gal": 48.62,
                    "range_after_miles": 486.2,
                    "geocode_precision": "exit",
                }
            ],
            "stop_count": 1,
            "refill_strategy": "optimal",
            "corridor_miles_used": 5.0,
            "corridor_widened": False,
            "total_gallons_purchased": 28.14,
            "total_fuel_consumed_gal": 78.14,
            "total_detour_miles": 0.4,
            "total_fuel_cost_usd": 83.27,
            "estimated_trip_fuel_cost_usd": 243.5,
            "fuel_cost_per_mile_usd": 0.312,
            "out_of_pocket_cost_per_mile_usd": 0.107,
            "weighted_avg_price_per_gallon": 2.959,
            "final_fuel_gal": 0.0,
            "final_range_miles": 0.0,
            "baseline_comparison": {
                "corridor_avg_price": 3.15,
                "naive_cost_usd": 88.64,
                "savings_usd": 5.37,
                "savings_pct": 6.1,
            },
        },
        "ifta_summary": {
            "states_crossed": [
                {"state": "TX", "estimated_miles": 180.0, "pct_of_route": 23.0},
                {"state": "LA", "estimated_miles": 200.0, "pct_of_route": 25.6},
                {"state": "MS", "estimated_miles": 160.0, "pct_of_route": 20.5},
                {"state": "AL", "estimated_miles": 180.0, "pct_of_route": 23.0},
                {"state": "GA", "estimated_miles": 61.4, "pct_of_route": 7.9},
            ]
        },
        "map": {
            "interactive_url": f"/api/v1/maps/{route_id}/",
            "geojson": {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[-96.7970, 32.7767], [-92.1193, 32.5093], [-84.3880, 33.7490]],
                        },
                        "properties": {"role": "route"},
                    }
                ],
            },
        },
        "meta": {
            "external_api_calls": 0 if cache_hit else 1,
            "cache_hit": cache_hit,
            "latency_ms": {
                "total": 4.2 if cache_hit else 128.5,
                "geocode": 0.4,
                "routing": 0.0 if cache_hit else 118.2,
                "corridor": 2.1,
                "optimize": 0.3,
            },
            "assumptions": {
                "max_range_miles": 500.0,
                "mpg": 10.0,
                "tank_capacity_gal": 50.0,
                "initial_fuel_pct": 100.0,
                "reserve_miles": 0.0,
                "corridor_miles_requested": 5.0,
                "refill_strategy": "optimal",
                "vehicle_profile": "truck_default",
            },
        },
    }


@pytest.mark.django_db
def test_explorer_and_docs_pages_render(seeded_db):
    client = Client()
    for path in ("/", "/api/docs/", "/api/redoc/", "/api/schema/"):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} returned {resp.status_code}"

    explorer_html = client.get("/").content.decode()
    assert "Spotter" in explorer_html
    assert "FuelSeek" in explorer_html
    assert "Dallas, TX" in explorer_html
    assert "/api/docs/" in explorer_html


@pytest.mark.django_db
def test_health_endpoint_reports_counts_and_precision(seeded_db):
    client = Client()
    resp = client.get("/api/v1/health/")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["database"]["connected"] is True
    assert data["stations"]["total_all"] == 5
    assert data["stations"]["us_total"] == 4
    assert data["stations"]["us_geocoded"] == 4
    assert data["stations"]["geocode_precision_breakdown"] == {"exit": 3, "city_centroid": 1}
    assert data["cities"]["total"] == 5
    assert data["routing"]["primary_provider"] == "valhalla"
    assert "backend" in data["cache"]


@pytest.mark.django_db
def test_stations_filtering_search_and_ordering(seeded_db):
    client = Client()

    # Default returns US only, ordered by price_median asc
    resp = client.get("/api/v1/stations/")
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 4
    prices = [r["price_median"] for r in data["results"]]
    assert prices == sorted(prices)
    assert data["results"][0]["opis_id"] == 101
    assert data["results"][0]["price_spread"] == pytest.approx(0.05, abs=1e-4)

    # Filter by state
    assert client.get("/api/v1/stations/?state=la").json()["count"] == 2
    # Filter by brand
    assert client.get("/api/v1/stations/?brand=Pilot").json()["results"][0]["opis_id"] == 102
    # Filter by city
    assert client.get("/api/v1/stations/?city=dallas").json()["results"][0]["opis_id"] == 103
    # Search by OPIS ID or interstate
    assert client.get("/api/v1/stations/?q=104").json()["results"][0]["opis_id"] == 104
    assert client.get("/api/v1/stations/?q=I-20").json()["count"] == 4
    # Filter by geocode_precision
    assert client.get("/api/v1/stations/?geocode_precision=exit").json()["count"] == 3
    # Descending ordering
    desc_prices = [r["price_median"] for r in client.get("/api/v1/stations/?ordering=-price_median").json()["results"]]
    assert desc_prices == sorted(desc_prices, reverse=True)
    # Include Canadian rows explicitly
    assert client.get("/api/v1/stations/?country=all").json()["count"] == 5


@pytest.mark.django_db
def test_optimize_post_and_get_persist_record_and_headers(seeded_db):
    client = Client()
    sample = _make_sample_result(route_id="abc123def456", cache_hit=False)

    with patch("apps.routing.services.pipeline.optimize_route", return_value=sample) as mock_opt:
        resp = client.post(
            "/api/v1/route/optimize/",
            data=json.dumps(
                {
                    "start": "Dallas, TX",
                    "finish": "Atlanta, GA",
                    "options": {"max_range_miles": 500, "mpg": 10, "refill_strategy": "optimal"},
                }
            ),
            content_type="application/json",
        )
    assert resp.status_code == 200
    mock_opt.assert_called_once()
    assert resp.headers["X-Cache-Status"] == "MISS"
    assert resp.headers["X-External-Calls"] == "1"
    assert resp.headers["X-Routing-Provider"] == "valhalla"
    assert float(resp.headers["X-Response-Time-Ms"]) > 0

    body = resp.json()
    assert body["route_id"] == "abc123def456"
    assert body["fuel_plan"]["stop_count"] == 1
    assert OptimizationRecord.objects.filter(route_id="abc123def456").exists()

    # GET alias with cache hit
    cached_sample = _make_sample_result(route_id="abc123def456", cache_hit=True)
    with patch("apps.routing.services.pipeline.optimize_route", return_value=cached_sample) as mock_get:
        resp_get = client.get(
            "/api/v1/route/optimize/?start=Dallas,%20TX&finish=Atlanta,%20GA&include_geojson=false&vehicle_profile=auto"
        )
    assert resp_get.status_code == 200
    assert resp_get.headers["X-Cache-Status"] == "HIT"
    assert resp_get.headers["X-External-Calls"] == "0"
    passed_opts = mock_get.call_args.kwargs["options"]
    assert passed_opts["include_geojson"] is False
    assert passed_opts["vehicle_profile"] == "auto"


@pytest.mark.django_db
def test_optimize_end_to_end_offline_with_mocked_valhalla(seeded_db):
    """Full Django view -> pipeline -> geocoder -> router -> spatial_index -> optimizer -> map HTML."""
    coords = [
        (32.7767, -96.7970),  # Dallas, TX
        (32.5252, -93.7502),  # Shreveport, LA
        (32.5093, -92.1193),  # Monroe, LA (Love's $2.959)
        (32.3643, -88.7037),  # Meridian, MS (Pilot $3.047)
        (33.7490, -84.3880),  # Atlanta, GA
    ]
    encoded = encode_polyline(coords, precision=6)
    valhalla_payload = {
        "trip": {
            "summary": {"length": 781.4, "time": 41640.0},
            "legs": [{"shape": encoded}],
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=valhalla_payload)

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client(transport=transport)

    client = Client()
    with patch("apps.routing.services.router.httpx.Client", return_value=real_client):
        resp = client.post(
            "/api/v1/route/optimize/",
            data=json.dumps({"start": "Dallas, TX", "finish": "Atlanta, GA"}),
            content_type="application/json",
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["route"]["provider"] == "valhalla"
    assert data["route"]["distance_miles"] == pytest.approx(781.4, abs=0.5)
    assert data["meta"]["external_api_calls"] == 1
    assert data["fuel_plan"]["stop_count"] >= 1
    assert data["fuel_plan"]["total_fuel_cost_usd"] > 0
    assert data["fuel_plan"]["fuel_cost_per_mile_usd"] > 0
    assert data["map"]["geojson"]["type"] == "FeatureCollection"
    assert RouteCache.objects.count() == 1

    # Standalone map URL works immediately
    map_url = data["map"]["interactive_url"]
    map_resp = client.get(map_url)
    assert map_resp.status_code == 200
    map_html = map_resp.content.decode()
    assert "Dallas, TX" in map_html
    assert "Atlanta, GA" in map_html
    assert data["route_id"] in map_html


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_code"),
    [
        (InvalidLocationError("Bad city", details={"field": "start"}), 400, "invalid_location"),
        (OutOfCoverageError("Outside contiguous USA"), 400, "out_of_coverage"),
        (NoFeasibleRouteError("Gap exceeds 500 mi tank"), 422, "no_feasible_route"),
        (RoutingProviderError("Valhalla & OSRM unavailable"), 502, "routing_provider_error"),
    ],
)
def test_optimize_domain_error_mapping(exc, expected_status, expected_code):
    client = Client()
    with patch("apps.routing.services.pipeline.optimize_route", side_effect=exc):
        resp = client.post(
            "/api/v1/route/optimize/",
            data=json.dumps({"start": "Dallas, TX", "finish": "Atlanta, GA"}),
            content_type="application/json",
        )
    assert resp.status_code == expected_status
    body = resp.json()
    assert body["code"] == expected_code
    assert body["error"]


@pytest.mark.django_db
def test_optimize_validation_errors():
    client = Client()

    # Empty start
    resp = client.post(
        "/api/v1/route/optimize/",
        data=json.dumps({"start": "  ", "finish": "Atlanta, GA"}),
        content_type="application/json",
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == "validation_error"

    # Dict missing lon
    resp2 = client.post(
        "/api/v1/route/optimize/",
        data=json.dumps({"start": {"lat": 32.77}, "finish": "Atlanta, GA"}),
        content_type="application/json",
    )
    assert resp2.status_code == 400

    # Reserve >= max range
    resp3 = client.post(
        "/api/v1/route/optimize/",
        data=json.dumps(
            {
                "start": "Dallas, TX",
                "finish": "Atlanta, GA",
                "options": {"max_range_miles": 300, "reserve_miles": 350},
            }
        ),
        content_type="application/json",
    )
    assert resp3.status_code == 400


@pytest.mark.django_db
def test_route_map_view_200_and_404():
    client = Client()
    assert client.get("/api/v1/maps/nonexistent99/").status_code == 404

    sample = _make_sample_result(route_id="maptest12345")
    OptimizationRecord.objects.create(
        route_id="maptest12345",
        start_label="Dallas, TX",
        finish_label="Atlanta, GA",
        response_json=sample,
    )
    resp = client.get("/api/v1/maps/maptest12345/")
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "Spotter" in html
    assert "Dallas, TX" in html
    assert "Atlanta, GA" in html
    assert "LOVES TRAVEL STOP #412" in html
    assert "maptest12345" in html
