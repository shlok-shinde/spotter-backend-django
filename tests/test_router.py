"""Unit tests for apps.routing.services.router."""

from __future__ import annotations

import json

import httpx
import pytest

from apps.routing.services.exceptions import RoutingProviderError
from apps.routing.services.router import (
    decode_polyline,
    encode_polyline,
    get_route,
    reset_circuit_breakers,
)


class TestPolylineCodec:
    @pytest.mark.parametrize("precision", [5, 6])
    def test_round_trip(self, precision: int):
        pts = [(32.7767, -96.7970), (35.4676, -97.5164), (39.7392, -104.9903)]
        encoded = encode_polyline(pts, precision=precision)
        decoded = decode_polyline(encoded, precision=precision)
        assert len(decoded) == len(pts)
        for (a_lat, a_lon), (b_lat, b_lon) in zip(pts, decoded, strict=True):
            assert abs(a_lat - b_lat) < 1e-4
            assert abs(a_lon - b_lon) < 1e-4


class TestRouterProvidersAndCircuitBreaker:
    def test_valhalla_primary_single_call_uses_truck_costing(self):
        captured: list[dict] = []
        # Dallas -> Chicago (~802 mi great-circle <= 850 mi public Valhalla demo cap)
        pts = [(32.7767, -96.7970), (36.1540, -95.9928), (41.8781, -87.6298)]
        shape6 = encode_polyline(pts, precision=6)

        def handler(request: httpx.Request) -> httpx.Response:
            assert "valhalla1.openstreetmap.de" in str(request.url)
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "trip": {
                        "summary": {"length": 958.65, "time": 51000},
                        "legs": [{"shape": shape6}],
                    }
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        rt = get_route(32.7767, -96.7970, 41.8781, -87.6298, http_client=client, use_cache=False)
        assert rt.provider == "valhalla"
        assert rt.external_calls == 1
        assert rt.distance_miles == pytest.approx(958.65, abs=0.1)
        assert len(rt.coordinates) == 3
        assert captured[0]["costing"] == "truck"
        assert captured[0]["units"] == "miles"
        assert captured[0]["shape_format"] == "polyline6"

    def test_osrm_fallback_and_circuit_breaker_skips_open_provider(self):
        reset_circuit_breakers()
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            calls.append(url)
            if "valhalla" in url:
                return httpx.Response(429, text="rate limited")
            return httpx.Response(
                200,
                json={
                    "code": "Ok",
                    "routes": [
                        {
                            "distance": 500.0 * 1609.344,
                            "duration": 27000.0,
                            "geometry": {
                                "type": "LineString",
                                "coordinates": [[-96.797, 32.7767], [-101.8313, 35.2220]],
                            },
                        }
                    ],
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        # Call 1: Valhalla fails (1/2) -> OSRM succeeds (2 external calls)
        rt1 = get_route(32.7767, -96.7970, 35.2220, -101.8313, http_client=client, use_cache=False)
        assert rt1.provider == "osrm"
        assert rt1.external_calls == 2

        # Call 2: Valhalla fails (2/2 -> breaker opens) -> OSRM succeeds
        rt2 = get_route(32.7767, -96.7970, 35.2220, -101.8313, http_client=client, use_cache=False)
        assert rt2.provider == "osrm"
        assert rt2.external_calls == 2

        # Call 3: Valhalla breaker is OPEN -> skipped immediately (1 external call directly to OSRM!)
        calls.clear()
        rt3 = get_route(32.7767, -96.7970, 35.2220, -101.8313, http_client=client, use_cache=False)
        assert rt3.provider == "osrm"
        assert rt3.external_calls == 1
        assert len(calls) == 1 and "project-osrm.org" in calls[0]

    def test_all_providers_fail_raises_502_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="down")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(RoutingProviderError) as exc_info:
            get_route(32.7767, -96.7970, 35.2220, -101.8313, http_client=client, use_cache=False)
        assert exc_info.value.http_status == 502

    def test_cache_hit_makes_zero_external_calls(self, monkeypatch):
        from dataclasses import replace

        mem: dict[str, object] = {}

        def fake_get(k):
            hit = mem.get(k)
            return replace(hit, cache_hit=True, external_calls=0) if hit is not None else None

        monkeypatch.setattr("apps.routing.services.router._django_cache_get", fake_get)
        monkeypatch.setattr("apps.routing.services.router._django_cache_set", lambda k, v: mem.__setitem__(k, v))
        monkeypatch.setattr("apps.routing.services.router._db_cache_get", lambda k: None)
        monkeypatch.setattr("apps.routing.services.router._db_cache_set", lambda *a, **kw: None)

        call_count = 0
        shape6 = encode_polyline([(32.7767, -96.7970), (35.2220, -101.8313)], precision=6)

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            return httpx.Response(
                200,
                json={"trip": {"summary": {"length": 365.0, "time": 20000}, "legs": [{"shape": shape6}]}},
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        rt1 = get_route(32.7767, -96.7970, 35.2220, -101.8313, http_client=client, use_cache=True)
        rt2 = get_route(32.7767, -96.7970, 35.2220, -101.8313, http_client=client, use_cache=True)
        assert rt1.cache_hit is False and rt1.external_calls == 1
        assert rt2.cache_hit is True and rt2.external_calls == 0
        assert call_count == 1

    def test_cross_country_route_skips_public_valhalla_cap_in_one_call(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(
                200,
                json={
                    "code": "Ok",
                    "routes": [
                        {
                            "distance": 2800.0 * 1609.344,
                            "duration": 144000.0,
                            "geometry": {
                                "type": "LineString",
                                "coordinates": [[-118.2437, 34.0522], [-74.0060, 40.7128]],
                            },
                        }
                    ],
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        # LA -> NY (~2,446 mi great-circle > 850 mi public Valhalla demo cap)
        rt = get_route(34.0522, -118.2437, 40.7128, -74.0060, http_client=client, use_cache=False)
        assert rt.provider == "osrm"
        assert rt.external_calls == 1
        assert len(calls) == 1 and "project-osrm.org" in calls[0]
