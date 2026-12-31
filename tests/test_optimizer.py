"""Unit and property tests for apps.routing.services.optimizer."""

from __future__ import annotations

import random

import pytest

from apps.routing.services.exceptions import NoFeasibleRouteError
from apps.routing.services.optimizer import optimize_fuel_stops
from tests.conftest import make_candidate


class TestOptimizerExactSolutions:
    def test_short_trip_within_tank_requires_zero_stops(self):
        result = optimize_fuel_stops(
            distance_miles=300.0,
            candidates=[make_candidate(1, 150.0, 3.00)],
            max_range_miles=500.0,
            mpg=10.0,
            initial_fuel_pct=100.0,
        )
        assert result.stops == []
        assert result.total_gallons_purchased == 0.0
        assert result.total_fuel_cost_usd == 0.0
        assert result.estimated_trip_fuel_cost_usd == 90.0
        assert result.fuel_cost_per_mile_usd == 0.3
        assert result.final_fuel_gal == 20.0
        assert result.final_range_miles == 200.0

    def test_zero_length_trip_succeeds(self):
        result = optimize_fuel_stops(0.0, [])
        assert result.stops == []
        assert result.total_fuel_cost_usd == 0.0
        assert result.estimated_trip_fuel_cost_usd == 0.0

    def test_exact_optimal_partial_fill_known_minimum(self):
        # 1000 mi, 500 mi range, 10 MPG (50 gal full start)
        # Skip A@200 ($4.00); at B@400 (10 gal left) buy 20 gal @ $3.00 ($60) to reach C@700;
        # at C@700 (0 gal left) buy 30 gal @ $2.50 ($75) to reach 1000. Total = $135.00.
        cands = [
            make_candidate(1, 200.0, 4.00),
            make_candidate(2, 400.0, 3.00),
            make_candidate(3, 700.0, 2.50),
            make_candidate(4, 900.0, 5.00),
        ]
        res = optimize_fuel_stops(1000.0, cands, refill_strategy="optimal")
        assert [s["opis_id"] for s in res.stops] == [2, 3]
        assert res.total_gallons_purchased == pytest.approx(50.0, abs=1e-3)
        assert res.total_fuel_cost_usd == pytest.approx(135.0, abs=1e-2)
        assert res.final_fuel_gal == pytest.approx(0.0, abs=1e-3)
        assert res.baseline_comparison["savings_usd"] > 0

    def test_full_tank_dp_known_minimum(self):
        cands = [
            make_candidate(1, 200.0, 4.00),
            make_candidate(2, 400.0, 3.00),
            make_candidate(3, 700.0, 2.50),
            make_candidate(4, 900.0, 5.00),
        ]
        # Fill full at B (buy 40 gal @ $3.00 = $120), fill full at C (buy 30 gal @ $2.50 = $75)
        res = optimize_fuel_stops(1000.0, cands, refill_strategy="full_tank")
        assert [s["opis_id"] for s in res.stops] == [2, 3]
        assert res.total_gallons_purchased == pytest.approx(70.0, abs=1e-3)
        assert res.total_fuel_cost_usd == pytest.approx(195.0, abs=1e-2)
        assert res.final_fuel_gal == pytest.approx(20.0, abs=1e-2)
        assert all(s["fuel_after_gal"] == pytest.approx(50.0, abs=1e-3) for s in res.stops)

    def test_early_cheaper_station_beats_waiting_for_expensive_station(self):
        # 700 mi, full start (50 gal). A@100 ($2.80), B@480 ($3.50).
        # Fill 10 gal at A ($28) + 10 gal at B ($35) = $63 (vs $70 skipping A).
        cands = [make_candidate(1, 100.0, 2.80), make_candidate(2, 480.0, 3.50)]
        res = optimize_fuel_stops(700.0, cands, refill_strategy="optimal")
        assert [s["opis_id"] for s in res.stops] == [1, 2]
        assert res.total_fuel_cost_usd == pytest.approx(63.0, abs=1e-2)

    def test_detour_miles_accounted_in_fuel_consumed_and_purchased(self):
        # 700 mi route + 10 mi round-trip detour = 710 mi = 71 gal total; start w/ 50 gal -> buy 21 gal
        cands = [make_candidate(1, 350.0, 3.00, detour_miles=10.0)]
        res = optimize_fuel_stops(700.0, cands, refill_strategy="optimal")
        assert res.total_detour_miles == pytest.approx(10.0, abs=1e-2)
        assert res.total_fuel_consumed_gal == pytest.approx(71.0, abs=1e-3)
        assert res.total_gallons_purchased == pytest.approx(21.0, abs=1e-3)
        assert res.total_fuel_cost_usd == pytest.approx(63.0, abs=1e-2)

    def test_reserve_buffer_never_violated(self):
        cands = [make_candidate(1, 100.0, 2.80), make_candidate(2, 450.0, 3.50)]
        res = optimize_fuel_stops(700.0, cands, reserve_miles=50.0, refill_strategy="optimal")
        for stop in res.stops:
            assert stop["fuel_before_gal"] >= 5.0 - 1e-3
        assert res.final_fuel_gal >= 5.0 - 1e-3

    def test_partial_starting_fuel_pct(self):
        cands = [make_candidate(1, 200.0, 3.00), make_candidate(2, 500.0, 2.80)]
        res = optimize_fuel_stops(700.0, cands, initial_fuel_pct=50.0)
        assert [s["opis_id"] for s in res.stops] == [1, 2]
        assert res.total_gallons_purchased == pytest.approx(45.0, abs=1e-3)
        assert res.stops[0]["fuel_before_gal"] == pytest.approx(5.0, abs=1e-3)

    def test_competing_stations_at_same_milepost_picks_cheaper(self):
        cands = [
            make_candidate(1, 300.0, 3.412),
            make_candidate(2, 300.0, 3.007),
        ]
        res = optimize_fuel_stops(700.0, cands)
        assert [s["opis_id"] for s in res.stops] == [2]
        assert res.stops[0]["price_per_gallon"] == pytest.approx(3.007, abs=1e-3)

    def test_same_milepost_with_detour_never_creates_phantom_micro_stop(self):
        # Reproduces Rock Springs WY / Texarkana TX regression:
        # Station 586 ($3.199) and pricier Station 741 ($3.3073) share milepost 339.11 & 1.01 mi perp.
        cands = [
            make_candidate(586, 339.11, 3.199, detour_miles=2.02, state="WY"),
            make_candidate(741, 339.11, 3.3073, detour_miles=2.02, state="WY"),
            make_candidate(900, 720.0, 3.40, detour_miles=0.5, state="UT"),
        ]
        res = optimize_fuel_stops(900.0, cands, refill_strategy="optimal")
        stop_ids = [s["opis_id"] for s in res.stops]
        assert 741 not in stop_ids
        assert all(s["gallons_purchased"] >= 1.0 for s in res.stops)

    def test_infeasible_gap_raises_422_error(self):
        with pytest.raises(NoFeasibleRouteError) as exc_info:
            optimize_fuel_stops(1200.0, [make_candidate(1, 600.0, 3.00)])
        assert exc_info.value.http_status == 422
        assert exc_info.value.details.get("reason") == "gap_exceeds_range"

    def test_empty_candidates_on_long_trip_raises_422(self):
        with pytest.raises(NoFeasibleRouteError) as exc_info:
            optimize_fuel_stops(800.0, [])
        assert exc_info.value.http_status == 422
        assert exc_info.value.details.get("reason") == "no_stations_in_corridor"

    def test_invalid_parameters_raise_value_error(self):
        with pytest.raises(ValueError):
            optimize_fuel_stops(100.0, [], max_range_miles=0)
        with pytest.raises(ValueError):
            optimize_fuel_stops(100.0, [], mpg=-5)
        with pytest.raises(ValueError):
            optimize_fuel_stops(100.0, [], initial_fuel_pct=150)
        with pytest.raises(ValueError):
            optimize_fuel_stops(100.0, [], reserve_miles=500, max_range_miles=500)
        with pytest.raises(ValueError):
            optimize_fuel_stops(100.0, [], refill_strategy="magic")


class TestOptimizerPropertyInvariants:
    def test_randomized_optimal_never_exceeds_full_tank_and_tank_stays_valid(self):
        rng = random.Random(42)
        for trial in range(40):
            distance = rng.uniform(650.0, 2600.0)
            # Build guaranteed-feasible corridor stations every 60..220 miles
            milepost = rng.uniform(40.0, 200.0)
            cands = []
            opis = 1
            while milepost < distance - 30.0:
                price = round(rng.uniform(2.75, 4.50), 3)
                detour = round(rng.choice([0.0, 0.0, 1.5, 4.0, 8.0]), 2)
                cands.append(make_candidate(opis, round(milepost, 2), price, detour_miles=detour))
                milepost += rng.uniform(60.0, 220.0)
                opis += 1

            reserve = rng.choice([0.0, 25.0])
            init_pct = rng.choice([60.0, 80.0, 100.0])
            res_opt = optimize_fuel_stops(
                distance,
                cands,
                max_range_miles=500.0,
                mpg=10.0,
                initial_fuel_pct=init_pct,
                reserve_miles=reserve,
                refill_strategy="optimal",
            )
            res_ft = optimize_fuel_stops(
                distance,
                cands,
                max_range_miles=500.0,
                mpg=10.0,
                initial_fuel_pct=init_pct,
                reserve_miles=reserve,
                refill_strategy="full_tank",
            )

            reserve_gal = reserve / 10.0
            for res in (res_opt, res_ft):
                assert res.final_fuel_gal >= reserve_gal - 1e-2, (trial, res)
                for stop in res.stops:
                    assert stop["fuel_before_gal"] >= reserve_gal - 1e-2, (trial, stop)
                    assert stop["fuel_after_gal"] <= 50.0 + 1e-3, (trial, stop)
                    assert stop["gallons_purchased"] > 0

            # Optimal partial-fill must always be <= full_tank DP cost (small rounding tolerance)
            assert res_opt.total_fuel_cost_usd <= res_ft.total_fuel_cost_usd + 0.05, (
                f"Trial {trial}: optimal {res_opt.total_fuel_cost_usd} > "
                f"full_tank {res_ft.total_fuel_cost_usd}"
            )
