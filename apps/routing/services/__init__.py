"""Core routing, spatial matching, geocoding, and fuel optimization services."""

from .exceptions import (
    FuelRouteError,
    InvalidLocationError,
    NoFeasibleRouteError,
    OutOfCoverageError,
    RoutingProviderError,
)
from .geocoder import GeocodedLocation, geocode_location, reset_city_index_cache
from .map_renderer import build_geojson
from .optimizer import OptimizationResult, optimize_fuel_stops
from .pipeline import DEFAULT_OPTIONS, normalize_options, optimize_route
from .router import RouteResult, get_route, reset_circuit_breakers
from .spatial_index import (
    CorridorCandidate,
    StationRecord,
    StationSpatialIndex,
    get_spatial_index,
    reset_spatial_index,
)

__all__ = [
    "CorridorCandidate",
    "DEFAULT_OPTIONS",
    "FuelRouteError",
    "GeocodedLocation",
    "InvalidLocationError",
    "NoFeasibleRouteError",
    "OptimizationResult",
    "OutOfCoverageError",
    "RouteResult",
    "RoutingProviderError",
    "StationRecord",
    "StationSpatialIndex",
    "build_geojson",
    "geocode_location",
    "get_route",
    "get_spatial_index",
    "normalize_options",
    "optimize_fuel_stops",
    "optimize_route",
    "reset_circuit_breakers",
    "reset_city_index_cache",
    "reset_spatial_index",
]
