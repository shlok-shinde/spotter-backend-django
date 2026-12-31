"""Shared fixtures and factories for offline service unit tests."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from apps.routing.services.geocoder import _LocalCityIndex
from apps.routing.services.router import reset_circuit_breakers
from apps.routing.services.spatial_index import (
    CorridorCandidate,
    StationRecord,
    StationSpatialIndex,
)


@pytest.fixture(autouse=True)
def _reset_breakers():
    """Keep upstream routing circuit breakers clean between tests."""
    reset_circuit_breakers()
    yield
    reset_circuit_breakers()


def make_station(
    opis_id: int,
    *,
    name: str | None = None,
    brand: str = "Love's",
    city: str = "Test City",
    state: str = "TX",
    price: float = 3.25,
    lat: float = 35.0,
    lon: float = -100.0,
    interstate: str = "I-40",
    exit_number: str = "100",
    geocode_precision: str = "exit",
) -> StationRecord:
    return StationRecord(
        opis_id=opis_id,
        name=name or f"{brand} #{opis_id}",
        brand=brand,
        address=f"{interstate} EXIT {exit_number}" if exit_number else interstate,
        city=city,
        state=state,
        rack_id=100 + (opis_id % 50),
        price_per_gallon=price,
        price_mean=price,
        price_min=round(price - 0.02, 4),
        price_max=round(price + 0.02, 4),
        quote_count=1,
        is_rolling_avg=False,
        lat=lat,
        lon=lon,
        interstate=interstate,
        exit_number=exit_number,
        geocode_precision=geocode_precision,
    )


def make_candidate(
    opis_id: int,
    milepost: float,
    price: float,
    *,
    detour_miles: float = 0.0,
    state: str = "TX",
    brand: str = "Love's",
    lat: float = 35.0,
    lon: float = -100.0,
) -> CorridorCandidate:
    return CorridorCandidate(
        station=make_station(
            opis_id,
            price=price,
            state=state,
            brand=brand,
            lat=lat,
            lon=lon,
        ),
        milepost_miles=milepost,
        perpendicular_miles=detour_miles / 2.0,
        detour_miles=detour_miles,
    )


@pytest.fixture
def sample_city_index(tmp_path: Path) -> _LocalCityIndex:
    """Self-contained offline US cities index for deterministic geocoder tests."""
    csv_path = tmp_path / "us_cities.csv.gz"
    rows = [
        "name,name_normalized,state,latitude,longitude,population,source",
        "New York,NEW YORK,NY,40.7128,-74.0060,8804190,census",
        "Los Angeles,LOS ANGELES,CA,34.0522,-118.2437,3898747,census",
        "Chicago,CHICAGO,IL,41.8781,-87.6298,2746388,census",
        "Dallas,DALLAS,TX,32.7767,-96.7970,1304379,census",
        "Phoenix,PHOENIX,AZ,33.4484,-112.0740,1608139,census",
        "Denver,DENVER,CO,39.7392,-104.9903,715522,census",
        "St. Louis,ST LOUIS,MO,38.6270,-90.1994,301578,census",
        "Fort Worth,FORT WORTH,TX,32.7555,-97.3308,918915,census",
        "Washington,WASHINGTON,DC,38.9072,-77.0369,689545,census",
        "Salt Lake City,SALT LAKE CITY,UT,40.7608,-111.8910,199723,census",
        "Anchorage,ANCHORAGE,AK,61.2181,-149.9003,291247,census",
        "Honolulu,HONOLULU,HI,21.3069,-157.8583,350964,census",
        "Springfield,SPRINGFIELD,IL,39.7817,-89.6501,114394,census",
        "Springfield,SPRINGFIELD,MO,37.2090,-93.2923,169176,census",
    ]
    with gzip.open(csv_path, mode="wt", encoding="utf-8", newline="") as fh:
        fh.write("\n".join(rows) + "\n")
    idx = _LocalCityIndex(csv_path=csv_path)
    # Bypass DB so fixture always reads the deterministic temp CSV
    idx._load_from_db = lambda: 0  # type: ignore[method-assign]
    return idx


@pytest.fixture
def i40_station_index() -> StationSpatialIndex:
    """Small realistic station index along the I-40 corridor (OK -> TX -> NM -> AZ)."""
    stations = [
        make_station(1, city="Oklahoma City", state="OK", price=3.05, lat=35.4676, lon=-97.5164),
        make_station(2, city="Amarillo", state="TX", price=2.89, lat=35.2220, lon=-101.8313),
        make_station(3, city="Tucumcari", state="NM", price=3.19, lat=35.1717, lon=-103.7250),
        make_station(4, city="Albuquerque", state="NM", price=3.09, lat=35.0844, lon=-106.6504),
        make_station(5, city="Gallup", state="NM", price=3.29, lat=35.5281, lon=-108.7426),
        make_station(6, city="Flagstaff", state="AZ", price=3.49, lat=35.1983, lon=-111.6513),
        make_station(7, city="Off Corridor South", state="TX", price=1.99, lat=31.0, lon=-101.8),
    ]
    return StationSpatialIndex.from_stations(stations)
