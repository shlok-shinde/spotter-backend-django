"""Exact fuel stop optimization engine (optimal partial-fill & full-tank DP)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from .exceptions import NoFeasibleRouteError
from .spatial_index import CorridorCandidate

DEFAULT_CORRIDOR_AVG_PRICE = 3.40
_EPS = 1e-6


@dataclass(slots=True)
class OptimizationResult:
    """Complete result from a single optimization run."""

    stops: list[dict[str, Any]]
    refill_strategy: str
    total_gallons_purchased: float
    total_fuel_consumed_gal: float
    total_detour_miles: float
    total_fuel_cost_usd: float
    estimated_trip_fuel_cost_usd: float
    fuel_cost_per_mile_usd: float
    out_of_pocket_cost_per_mile_usd: float
    weighted_avg_price_per_gallon: float
    baseline_comparison: dict[str, Any]
    final_fuel_gal: float
    final_range_miles: float


def _leg_miles(
    mileposts: list[float],
    one_way_detours: list[float],
    i: int,
    j: int,
) -> float:
    """Effective driving distance between node i and node j including detours."""
    dest = len(mileposts) - 1
    forward = max(0.0, mileposts[j] - mileposts[i])
    # Co-located stations at the same milepost don't incur a second round-trip exit detour
    if 0 < i < dest and 0 < j < dest and forward < 0.01:
        return abs(one_way_detours[j] - one_way_detours[i])
    return forward + one_way_detours[i] + one_way_detours[j]


def _compute_reachability(
    mileposts: list[float],
    one_way_detours: list[float],
    usable_range_miles: float,
) -> list[bool]:
    """Backward pass identifying which nodes can eventually reach destination."""
    dest = len(mileposts) - 1
    can_reach = [False] * (dest + 1)
    can_reach[dest] = True
    for i in range(dest - 1, -1, -1):
        for j in range(i + 1, dest + 1):
            if can_reach[j] and _leg_miles(mileposts, one_way_detours, i, j) <= usable_range_miles + _EPS:
                can_reach[i] = True
                break
            if mileposts[j] - mileposts[i] > usable_range_miles + _EPS:
                break
    return can_reach


def _find_max_gap(
    mileposts: list[float],
    one_way_detours: list[float],
    initial_usable_miles: float,
    usable_range_miles: float,
) -> dict[str, Any]:
    """Diagnose the first unreachable gap along the corridor for helpful 422 errors."""
    dest = len(mileposts) - 1
    if dest == 1:
        return {
            "from_milepost": 0.0,
            "to_milepost": round(mileposts[dest], 1),
            "gap_miles": round(mileposts[dest], 1),
            "required_max_range_miles": round(usable_range_miles, 1),
            "reason": "no_stations_in_corridor",
        }
    prev_m = 0.0
    for j in range(1, dest + 1):
        limit = initial_usable_miles if prev_m == 0.0 else usable_range_miles
        gap = mileposts[j] - prev_m
        if gap > limit:
            return {
                "from_milepost": round(prev_m, 1),
                "to_milepost": round(mileposts[j], 1),
                "gap_miles": round(gap, 1),
                "allowed_miles": round(limit, 1),
                "reason": "gap_exceeds_range",
            }
        prev_m = mileposts[j]
    return {
        "from_milepost": 0.0,
        "to_milepost": round(mileposts[dest], 1),
        "allowed_miles": round(usable_range_miles, 1),
        "reason": "detour_gap_exceeds_range",
    }


def _format_stop(
    stop_order: int,
    cand: CorridorCandidate,
    gallons_purchased: float,
    fuel_before_gal: float,
    fuel_after_gal: float,
    mpg: float,
) -> dict[str, Any]:
    st = cand.station
    stop_cost = gallons_purchased * st.price_per_gallon
    return {
        "stop_order": stop_order,
        "opis_id": st.opis_id,
        "name": st.name,
        "brand": st.brand,
        "address": st.address,
        "city": st.city,
        "state": st.state,
        "rack_id": st.rack_id,
        "lat": round(st.lat, 6),
        "lon": round(st.lon, 6),
        "interstate": st.interstate,
        "exit_number": st.exit_number,
        "geocode_precision": st.geocode_precision,
        "milepost_miles": round(cand.milepost_miles, 2),
        "perpendicular_miles": round(cand.perpendicular_miles, 2),
        "detour_miles": round(cand.detour_miles, 2),
        "price_per_gallon": round(st.price_per_gallon, 4),
        "price_min": round(st.price_min, 4),
        "price_max": round(st.price_max, 4),
        "quote_count": st.quote_count,
        "is_rolling_avg": st.is_rolling_avg,
        "gallons_purchased": round(gallons_purchased, 3),
        "stop_cost_usd": round(stop_cost, 2),
        "fuel_before_gal": round(fuel_before_gal, 3),
        "fuel_after_gal": round(fuel_after_gal, 3),
        "range_after_miles": round(fuel_after_gal * mpg, 1),
    }


def _solve_optimal_partial(
    candidates: list[CorridorCandidate],
    mileposts: list[float],
    one_way_detours: list[float],
    prices: list[float],
    tank_capacity_gal: float,
    initial_fuel_gal: float,
    reserve_gal: float,
    mpg: float,
    usable_range_miles: float,
    can_reach: list[bool],
) -> tuple[list[dict[str, Any]], float]:
    """Globally optimal minimum-cost refueling plan allowing partial fills."""
    dest = len(mileposts) - 1
    initial_usable_miles = max(0.0, (initial_fuel_gal - reserve_gal) * mpg)

    # First leg from origin: pick the cheapest reachable station that can reach dest
    first_reachable: list[int] = []
    for j in range(1, dest):
        if not can_reach[j]:
            continue
        if _leg_miles(mileposts, one_way_detours, 0, j) <= initial_usable_miles + _EPS:
            first_reachable.append(j)
        elif mileposts[j] > initial_usable_miles + _EPS:
            break

    if not first_reachable:
        gap_info = _find_max_gap(
            mileposts, one_way_detours, initial_usable_miles, usable_range_miles
        )
        raise NoFeasibleRouteError(
            "No reachable fuel station found from the starting location within initial vehicle range.",
            details=gap_info,
        )

    # Pick cheapest first stop; break ties by smallest detour, then farthest milepost
    current = min(
        first_reachable,
        key=lambda j: (prices[j], one_way_detours[j], -mileposts[j]),
    )
    fuel = initial_fuel_gal - (_leg_miles(mileposts, one_way_detours, 0, current) / mpg)
    stops: list[dict[str, Any]] = []

    guard = 0
    max_iters = dest + 5
    while current < dest:
        guard += 1
        if guard > max_iters:
            raise NoFeasibleRouteError(
                "Optimization failed to converge on a valid refueling sequence."
            )

        # Find all reachable forward nodes (including destination)
        reachable: list[int] = []
        for j in range(current + 1, dest + 1):
            if not can_reach[j]:
                continue
            leg = _leg_miles(mileposts, one_way_detours, current, j)
            if leg <= usable_range_miles + _EPS:
                reachable.append(j)
            elif mileposts[j] - mileposts[current] > usable_range_miles + _EPS:
                break

        if not reachable:
            gap_info = _find_max_gap(
                mileposts, one_way_detours, initial_usable_miles, usable_range_miles
            )
            raise NoFeasibleRouteError(
                f"Cannot reach another fuel station from milepost {mileposts[current]:.1f}.",
                details=gap_info,
            )

        # Look for the FIRST reachable node strictly cheaper than current station
        # (destination has price 0.0, so if no cheaper station is reachable it buys just enough to finish)
        next_cheaper: int | None = None
        for j in reachable:
            if prices[j] < prices[current] - 1e-9:
                next_cheaper = j
                break

        if next_cheaper is not None:
            leg_to_next = _leg_miles(mileposts, one_way_detours, current, next_cheaper)
            required_fuel = (leg_to_next / mpg) + (reserve_gal if next_cheaper < dest else reserve_gal)
            target_fuel = min(tank_capacity_gal, required_fuel)
            buy = max(0.0, target_fuel - fuel)
            if buy > _EPS:
                fuel_after = fuel + buy
                stops.append(
                    _format_stop(
                        len(stops) + 1,
                        candidates[current - 1],
                        buy,
                        fuel,
                        fuel_after,
                        mpg,
                    )
                )
                fuel = fuel_after
            fuel = max(0.0, fuel - (leg_to_next / mpg))
            current = next_cheaper
        else:
            # No cheaper reachable station: fill tank to capacity and go to cheapest reachable ahead
            non_dest = [j for j in reachable if j < dest]
            if not non_dest:
                # Destination is somehow reachable (handled above unless prices tie with 0)
                leg_to_dest = _leg_miles(mileposts, one_way_detours, current, dest)
                buy = max(0.0, (leg_to_dest / mpg) + reserve_gal - fuel)
                if buy > _EPS:
                    stops.append(
                        _format_stop(
                            len(stops) + 1,
                            candidates[current - 1],
                            buy,
                            fuel,
                            fuel + buy,
                            mpg,
                        )
                    )
                    fuel += buy
                fuel = max(0.0, fuel - (leg_to_dest / mpg))
                current = dest
                break

            buy = max(0.0, tank_capacity_gal - fuel)
            if buy > _EPS:
                stops.append(
                    _format_stop(
                        len(stops) + 1,
                        candidates[current - 1],
                        buy,
                        fuel,
                        tank_capacity_gal,
                        mpg,
                    )
                )
                fuel = tank_capacity_gal

            best_next = min(
                non_dest,
                key=lambda j: (prices[j], one_way_detours[j], -mileposts[j]),
            )
            leg_to_next = _leg_miles(mileposts, one_way_detours, current, best_next)
            fuel = max(0.0, fuel - (leg_to_next / mpg))
            current = best_next

    return stops, fuel


def _solve_full_tank_dp(
    candidates: list[CorridorCandidate],
    mileposts: list[float],
    one_way_detours: list[float],
    prices: list[float],
    tank_capacity_gal: float,
    initial_fuel_gal: float,
    reserve_gal: float,
    mpg: float,
    usable_range_miles: float,
) -> tuple[list[dict[str, Any]], float]:
    """Exact 1D DP minimizing fuel cost when filling to 100% tank at every stop."""
    dest = len(mileposts) - 1
    initial_usable_miles = max(0.0, (initial_fuel_gal - reserve_gal) * mpg)

    inf = math.inf
    dp = [inf] * (dest + 1)
    parent = [-1] * (dest + 1)

    # Seed reachable first stops from origin
    for j in range(1, dest):
        leg = _leg_miles(mileposts, one_way_detours, 0, j)
        if leg <= initial_usable_miles + _EPS:
            arr_fuel = initial_fuel_gal - (leg / mpg)
            buy = max(0.0, tank_capacity_gal - arr_fuel)
            cost = buy * prices[j]
            if cost < dp[j]:
                dp[j] = cost
                parent[j] = 0
        elif mileposts[j] > initial_usable_miles + _EPS:
            break

    # Forward DP transitions (every visited station departs with full tank_capacity_gal)
    for i in range(1, dest):
        if dp[i] >= inf:
            continue
        for j in range(i + 1, dest + 1):
            leg = _leg_miles(mileposts, one_way_detours, i, j)
            if leg <= usable_range_miles + _EPS:
                if j == dest:
                    if dp[i] < dp[dest]:
                        dp[dest] = dp[i]
                        parent[dest] = i
                else:
                    buy = leg / mpg
                    cost = dp[i] + buy * prices[j]
                    if cost < dp[j]:
                        dp[j] = cost
                        parent[j] = i
            elif mileposts[j] - mileposts[i] > usable_range_miles + _EPS:
                break

    if dp[dest] >= inf:
        gap_info = _find_max_gap(
            mileposts, one_way_detours, initial_usable_miles, usable_range_miles
        )
        raise NoFeasibleRouteError(
            "No feasible full-tank refueling plan exists within the vehicle range.",
            details=gap_info,
        )

    # Reconstruct stop indices
    path: list[int] = []
    node = parent[dest]
    while node > 0:
        path.append(node)
        node = parent[node]
    path.reverse()

    stops: list[dict[str, Any]] = []
    prev = 0
    fuel = initial_fuel_gal
    for idx in path:
        leg = _leg_miles(mileposts, one_way_detours, prev, idx)
        fuel_before = max(0.0, fuel - (leg / mpg))
        buy = max(0.0, tank_capacity_gal - fuel_before)
        if buy > _EPS:
            stops.append(
                _format_stop(
                    len(stops) + 1,
                    candidates[idx - 1],
                    buy,
                    fuel_before,
                    tank_capacity_gal,
                    mpg,
                )
            )
        fuel = tank_capacity_gal
        prev = idx

    final_leg = _leg_miles(mileposts, one_way_detours, prev, dest)
    final_fuel = max(0.0, fuel - (final_leg / mpg))
    return stops, final_fuel


def optimize_fuel_stops(
    distance_miles: float,
    candidates: list[CorridorCandidate],
    *,
    max_range_miles: float = 500.0,
    mpg: float = 10.0,
    initial_fuel_pct: float = 100.0,
    reserve_miles: float = 0.0,
    refill_strategy: str = "optimal",
) -> OptimizationResult:
    """Compute the minimum-cost refueling plan along a route.

    Supports two exact algorithms:
    - ``optimal``: globally minimum-cost partial fills (next-cheaper-station greedy / LP optimum)
    - ``full_tank``: exact 1D DP when filling to 100% tank at every visited stop
    """
    if max_range_miles <= 0 or mpg <= 0:
        raise ValueError("max_range_miles and mpg must be positive.")
    if not (0.0 <= initial_fuel_pct <= 100.0):
        raise ValueError("initial_fuel_pct must be between 0 and 100.")
    if not (0.0 <= reserve_miles < max_range_miles):
        raise ValueError("reserve_miles must be >= 0 and < max_range_miles.")
    if refill_strategy not in ("optimal", "full_tank"):
        raise ValueError("refill_strategy must be 'optimal' or 'full_tank'.")

    tank_capacity_gal = max_range_miles / mpg
    reserve_gal = reserve_miles / mpg
    usable_range_miles = max_range_miles - reserve_miles
    initial_fuel_gal = tank_capacity_gal * (initial_fuel_pct / 100.0)
    initial_usable_miles = max(0.0, (initial_fuel_gal - reserve_gal) * mpg)

    if candidates:
        corridor_avg_price = sum(c.station.price_per_gallon for c in candidates) / len(candidates)
        corridor_min_price = min(c.station.price_per_gallon for c in candidates)
        corridor_max_price = max(c.station.price_per_gallon for c in candidates)
    else:
        corridor_avg_price = DEFAULT_CORRIDOR_AVG_PRICE
        corridor_min_price = DEFAULT_CORRIDOR_AVG_PRICE
        corridor_max_price = DEFAULT_CORRIDOR_AVG_PRICE

    # Direct trip reachable without stopping
    if distance_miles <= initial_usable_miles + _EPS:
        consumed_gal = distance_miles / mpg
        final_fuel_gal = max(0.0, initial_fuel_gal - consumed_gal)
        est_trip_cost = consumed_gal * corridor_avg_price
        cpm = (est_trip_cost / distance_miles) if distance_miles > 0 else 0.0
        return OptimizationResult(
            stops=[],
            refill_strategy=refill_strategy,
            total_gallons_purchased=0.0,
            total_fuel_consumed_gal=round(consumed_gal, 3),
            total_detour_miles=0.0,
            total_fuel_cost_usd=0.0,
            estimated_trip_fuel_cost_usd=round(est_trip_cost, 2),
            fuel_cost_per_mile_usd=round(cpm, 4),
            out_of_pocket_cost_per_mile_usd=0.0,
            weighted_avg_price_per_gallon=round(corridor_avg_price, 4),
            baseline_comparison={
                "corridor_station_count": len(candidates),
                "corridor_avg_price": round(corridor_avg_price, 4),
                "corridor_min_price": round(corridor_min_price, 4),
                "corridor_max_price": round(corridor_max_price, 4),
                "naive_cost_usd": 0.0,
                "savings_usd": 0.0,
                "savings_pct": 0.0,
                "note": "Entire trip is within starting tank range; no fuel stops required.",
            },
            final_fuel_gal=round(final_fuel_gal, 3),
            final_range_miles=round(final_fuel_gal * mpg, 1),
        )

    if not candidates:
        raise NoFeasibleRouteError(
            "No fuel stations found along the route corridor.",
            details={
                "distance_miles": round(distance_miles, 1),
                "allowed_miles": round(initial_usable_miles, 1),
                "reason": "no_stations_in_corridor",
            },
        )

    # Filter strictly within [0, distance_miles] and ensure sorted order
    valid_cands = sorted(
        (c for c in candidates if 0.0 <= c.milepost_miles <= distance_miles + _EPS),
        key=lambda c: (c.milepost_miles, c.station.price_per_gallon, c.station.opis_id),
    )

    mileposts = [0.0] + [min(distance_miles, c.milepost_miles) for c in valid_cands] + [distance_miles]
    one_way_detours = [0.0] + [c.detour_miles * 0.5 for c in valid_cands] + [0.0]
    prices = [math.inf] + [c.station.price_per_gallon for c in valid_cands] + [0.0]

    can_reach = _compute_reachability(mileposts, one_way_detours, usable_range_miles)

    if refill_strategy == "full_tank":
        stops, final_fuel_gal = _solve_full_tank_dp(
            valid_cands,
            mileposts,
            one_way_detours,
            prices,
            tank_capacity_gal,
            initial_fuel_gal,
            reserve_gal,
            mpg,
            usable_range_miles,
        )
    else:
        stops, final_fuel_gal = _solve_optimal_partial(
            valid_cands,
            mileposts,
            one_way_detours,
            prices,
            tank_capacity_gal,
            initial_fuel_gal,
            reserve_gal,
            mpg,
            usable_range_miles,
            can_reach,
        )

    total_detour_miles = sum(s["detour_miles"] for s in stops)
    total_gallons_purchased = sum(s["gallons_purchased"] for s in stops)
    total_fuel_cost = sum(s["stop_cost_usd"] for s in stops)
    total_consumed_gal = (distance_miles + total_detour_miles) / mpg

    if total_gallons_purchased > _EPS:
        weighted_avg_price = total_fuel_cost / total_gallons_purchased
    else:
        weighted_avg_price = corridor_avg_price

    # Full-trip fuel cost values every consumed gallon at weighted optimal price
    estimated_trip_fuel_cost = total_consumed_gal * weighted_avg_price
    fuel_cpm = (estimated_trip_fuel_cost / distance_miles) if distance_miles > 0 else 0.0
    oop_cpm = (total_fuel_cost / distance_miles) if distance_miles > 0 else 0.0

    # Apples-to-apples baseline: buying the EXACT same gallons at corridor average price
    naive_cost = total_gallons_purchased * corridor_avg_price
    savings_usd = naive_cost - total_fuel_cost
    savings_pct = (savings_usd / naive_cost * 100.0) if naive_cost > _EPS else 0.0
    full_trip_vs_avg_savings = (total_consumed_gal * corridor_avg_price) - estimated_trip_fuel_cost

    return OptimizationResult(
        stops=stops,
        refill_strategy=refill_strategy,
        total_gallons_purchased=round(total_gallons_purchased, 3),
        total_fuel_consumed_gal=round(total_consumed_gal, 3),
        total_detour_miles=round(total_detour_miles, 2),
        total_fuel_cost_usd=round(total_fuel_cost, 2),
        estimated_trip_fuel_cost_usd=round(estimated_trip_fuel_cost, 2),
        fuel_cost_per_mile_usd=round(fuel_cpm, 4),
        out_of_pocket_cost_per_mile_usd=round(oop_cpm, 4),
        weighted_avg_price_per_gallon=round(weighted_avg_price, 4),
        baseline_comparison={
            "corridor_station_count": len(valid_cands),
            "corridor_avg_price": round(corridor_avg_price, 4),
            "corridor_min_price": round(corridor_min_price, 4),
            "corridor_max_price": round(corridor_max_price, 4),
            "naive_cost_usd": round(naive_cost, 2),
            "savings_usd": round(savings_usd, 2),
            "savings_pct": round(savings_pct, 2),
            "full_trip_savings_vs_corridor_avg_usd": round(full_trip_vs_avg_savings, 2),
            "note": (
                "Apples-to-apples comparison of purchased gallons against corridor average "
                "station price (excludes starting tank fuel)."
            ),
        },
        final_fuel_gal=round(final_fuel_gal, 3),
        final_range_miles=round(final_fuel_gal * mpg, 1),
    )
