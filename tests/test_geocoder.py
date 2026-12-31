"""Unit tests for apps.routing.services.geocoder."""

from __future__ import annotations

import httpx
import pytest

from apps.routing.services.exceptions import InvalidLocationError, OutOfCoverageError
from apps.routing.services.geocoder import _LocalCityIndex, geocode_location


class TestLocalGeocoding:
    @pytest.mark.parametrize(
        ("query", "expected_state", "expected_city"),
        [
            ("Dallas, TX", "TX", "Dallas"),
            ("dallas, texas", "TX", "Dallas"),
            ("Salt Lake City, Utah", "UT", "Salt Lake City"),
            ("Dallas TX", "TX", "Dallas"),
            ("NYC", "NY", "New York"),
            ("LA", "CA", "Los Angeles"),
            ("DFW", "TX", "Dallas"),
            ("Washington, DC", "DC", "Washington"),
            ("Saint Louis, MO", "MO", "St. Louis"),
            ("Ft Worth, TX", "TX", "Fort Worth"),
            ("Chicago", "IL", "Chicago"),
        ],
    )
    def test_zero_call_local_resolution(
        self,
        sample_city_index: _LocalCityIndex,
        query: str,
        expected_state: str,
        expected_city: str,
    ):
        loc = geocode_location(query, city_index=sample_city_index, allow_external=False)
        assert loc.external_calls == 0
        assert loc.source == "local_city"
        assert loc.state == expected_state
        assert loc.city == expected_city

    def test_explicit_coord_dict_and_lng_alias(self, sample_city_index: _LocalCityIndex):
        loc = geocode_location(
            {"lat": 32.7767, "lng": -96.7970, "label": "My Warehouse"},
            city_index=sample_city_index,
        )
        assert loc.source == "coordinates"
        assert loc.external_calls == 0
        assert loc.label == "My Warehouse"
        assert loc.lon == pytest.approx(-96.7970)

    def test_coord_string_shorthand(self, sample_city_index: _LocalCityIndex):
        loc = geocode_location("39.7392, -104.9903", city_index=sample_city_index)
        assert loc.source == "coordinates"
        assert loc.external_calls == 0
        assert loc.lat == pytest.approx(39.7392)

    @pytest.mark.parametrize(
        "bad_input",
        [
            {"lat": 61.2181, "lon": -149.9003, "label": "Anchorage, AK"},
            {"lat": 21.3069, "lon": -157.8583, "label": "Honolulu, HI"},
            {"lat": 51.5074, "lon": -0.1278, "label": "London, UK"},
            "Anchorage, AK",
            "Honolulu, Hawaii",
            "Toronto, ON",
            "Vancouver, BC",
        ],
    )
    def test_out_of_coverage_rejected(self, sample_city_index: _LocalCityIndex, bad_input):
        with pytest.raises(OutOfCoverageError) as exc_info:
            geocode_location(bad_input, city_index=sample_city_index, allow_external=False)
        assert exc_info.value.http_status == 400

    @pytest.mark.parametrize("bad_input", ["", "   ", {"lat": 32.0}, {"lat": "nope", "lon": -96.0}, {"lat": 95.0, "lon": -96.0}])
    def test_invalid_inputs_rejected(self, sample_city_index: _LocalCityIndex, bad_input):
        with pytest.raises(InvalidLocationError) as exc_info:
            geocode_location(bad_input, city_index=sample_city_index, allow_external=False)
        assert exc_info.value.http_status == 400


class TestExternalGeocodingFallback:
    def test_census_fallback_used_for_street_address_and_tracks_call(
        self, sample_city_index: _LocalCityIndex, monkeypatch
    ):
        calls: list[str] = []
        mem_cache: dict[str, object] = {}
        monkeypatch.setattr("apps.routing.services.geocoder._cache_get", lambda k: mem_cache.get(k))
        monkeypatch.setattr("apps.routing.services.geocoder._cache_set", lambda k, v, timeout=0: mem_cache.__setitem__(k, v))

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(
                200,
                json={
                    "result": {
                        "addressMatches": [
                            {
                                "matchedAddress": "1600 PENNSYLVANIA AVE NW, WASHINGTON, DC, 20500",
                                "coordinates": {"x": -77.0365, "y": 38.8977},
                            }
                        ]
                    }
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        loc1 = geocode_location(
            "1600 Pennsylvania Ave NW, Washington, DC 20500",
            http_client=client,
            city_index=sample_city_index,
        )
        assert loc1.source == "census_api"
        assert loc1.external_calls == 1
        assert len(calls) == 1

        # Second identical lookup hits cache -> 0 external calls
        loc2 = geocode_location(
            "1600 Pennsylvania Ave NW, Washington, DC 20500",
            http_client=client,
            city_index=sample_city_index,
        )
        assert loc2.source == "cache"
        assert loc2.cache_hit is True
        assert loc2.external_calls == 0
        assert len(calls) == 1

    def test_nominatim_fallback_when_census_returns_no_match(
        self, sample_city_index: _LocalCityIndex, monkeypatch
    ):
        monkeypatch.setattr("apps.routing.services.geocoder._cache_get", lambda k: None)
        monkeypatch.setattr("apps.routing.services.geocoder._cache_set", lambda k, v, timeout=0: None)

        def handler(request: httpx.Request) -> httpx.Response:
            if "census.gov" in str(request.url):
                return httpx.Response(200, json={"result": {"addressMatches": []}})
            return httpx.Response(
                200,
                json=[
                    {
                        "lat": "35.1234",
                        "lon": "-101.9876",
                        "display_name": "Cadillac Ranch, Amarillo, TX",
                    }
                ],
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        loc = geocode_location(
            "Cadillac Ranch, Amarillo TX",
            http_client=client,
            city_index=sample_city_index,
        )
        assert loc.source == "nominatim_api"
        assert loc.external_calls == 2
        assert loc.lat == pytest.approx(35.1234)
