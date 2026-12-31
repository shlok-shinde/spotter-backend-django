"""Unit tests for apps.routing.services.spatial_index."""

from __future__ import annotations

import pytest

from apps.routing.services.spatial_index import (
    StationSpatialIndex,
    compute_cumulative_miles,
    haversine_miles,
)
from tests.conftest import make_station

I40_ROUTE = [
    (35.4676, -97.5164),  # Oklahoma City, OK
    (35.2220, -101.8313),  # Amarillo, TX
    (35.1717, -103.7250),  # Tucumcari, NM
    (35.0844, -106.6504),  # Albuquerque, NM
    (35.5281, -108.7426),  # Gallup, NM
    (35.1983, -111.6513),  # Flagstaff, AZ
]


class TestSpatialIndex:
    def test_haversine_and_cumulative_miles_consistency(self):
        cum = compute_cumulative_miles(I40_ROUTE)
        assert len(cum) == len(I40_ROUTE)
        assert cum[0] == 0.0
        # Roughly ~800 miles along I-40 straight-line segments OKC -> Flagstaff
        assert 750.0 < cum[-1] < 850.0
        direct = haversine_miles(*I40_ROUTE[0], *I40_ROUTE[1])
        assert abs(cum[1] - direct) < 1e-6

    def test_corridor_filter_includes_on_route_and_excludes_far_station(
        self, i40_station_index: StationSpatialIndex
    ):
        cands = i40_station_index.find_corridor_stations(I40_ROUTE, corridor_miles=5.0)
        ids = [c.station.opis_id for c in cands]
        assert ids == [1, 2, 3, 4, 5, 6]
        assert 7 not in ids  # Off-corridor cheap station must be filtered out
        # Sorted monotonically by milepost
        mileposts = [c.milepost_miles for c in cands]
        assert mileposts == sorted(mileposts)
        assert all(c.perpendicular_miles <= 0.1 for c in cands)
        assert all(c.detour_miles == pytest.approx(2 * c.perpendicular_miles, abs=0.02) for c in cands)

    def test_perpendicular_detour_accuracy(self):
        # 1 degree of latitude is ~69.09 miles; 0.05 deg north is ~3.45 miles off route
        route = [(35.0, -100.0), (35.0, -96.0)]
        station = make_station(99, lat=35.05, lon=-98.0)
        idx = StationSpatialIndex.from_stations([station])
        cands = idx.find_corridor_stations(route, corridor_miles=5.0)
        assert len(cands) == 1
        assert 3.3 < cands[0].perpendicular_miles < 3.6
        assert 6.6 < cands[0].detour_miles < 7.2
        assert idx.find_corridor_stations(route, corridor_miles=2.0) == []

    def test_empty_index_and_short_route_safe(self):
        empty = StationSpatialIndex.from_stations([])
        assert empty.find_corridor_stations(I40_ROUTE) == []
        assert empty.estimate_states_crossed(I40_ROUTE) == []

    def test_states_crossed_sums_to_total_distance(
        self, i40_station_index: StationSpatialIndex
    ):
        total = float(compute_cumulative_miles(I40_ROUTE)[-1])
        states = i40_station_index.estimate_states_crossed(
            I40_ROUTE, route_distance_miles=total, sample_step_miles=15.0
        )
        state_codes = [s["state"] for s in states]
        assert "OK" in state_codes
        assert "TX" in state_codes
        assert "NM" in state_codes
        assert "AZ" in state_codes
        sum_miles = sum(s["estimated_miles"] for s in states)
        sum_pct = sum(s["pct_of_route"] for s in states)
        assert abs(sum_miles - total) < 1.0
        assert abs(sum_pct - 100.0) < 0.5

    def test_duplicate_centroid_keeps_only_cheapest_station(self):
        route = [(41.59, -110.0), (41.59, -108.5)]
        stations = [
            make_station(586, city="Rock Springs", state="WY", price=3.199, lat=41.594705, lon=-109.220921),
            make_station(741, city="Rock Springs", state="WY", price=3.3073, lat=41.594705, lon=-109.220921),
            make_station(500, city="Rock Springs", state="WY", price=3.199, lat=41.594705, lon=-109.220921),
        ]
        idx = StationSpatialIndex.from_stations(stations)
        cands = idx.find_corridor_stations(route, corridor_miles=5.0)
        assert len(cands) == 1
        assert cands[0].station.opis_id == 500  # tied price -> lowest opis_id wins
        assert cands[0].station.price_per_gallon == pytest.approx(3.199)
