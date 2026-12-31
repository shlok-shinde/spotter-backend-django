"""GeoJSON FeatureCollection builder for routes, endpoints, and fuel stops."""

from __future__ import annotations

from typing import Any

from .geocoder import GeocodedLocation
from .router import RouteResult


def downsample_coordinates(
    coords: list[tuple[float, float]],
    max_points: int = 1200,
) -> list[list[float]]:
    """Convert (lat, lon) pairs to GeoJSON [lon, lat], downsampling uniformly if huge."""
    n = len(coords)
    if n <= max_points:
        return [[round(lon, 5), round(lat, 5)] for lat, lon in coords]

    step = (n - 1) / (max_points - 1)
    sampled: list[list[float]] = []
    for i in range(max_points - 1):
        lat, lon = coords[int(round(i * step))]
        sampled.append([round(lon, 5), round(lat, 5)])
    last_lat, last_lon = coords[-1]
    sampled.append([round(last_lon, 5), round(last_lat, 5)])
    return sampled


def build_geojson(
    route: RouteResult,
    start_loc: GeocodedLocation,
    finish_loc: GeocodedLocation,
    stops: list[dict[str, Any]],
    *,
    max_route_points: int = 1200,
) -> dict[str, Any]:
    """Build a valid RFC 7946 GeoJSON FeatureCollection for map rendering."""
    features: list[dict[str, Any]] = [
        {
            "type": "Feature",
            "id": "route-line",
            "properties": {
                "feature_type": "route",
                "provider": route.provider,
                "distance_miles": route.distance_miles,
                "duration_minutes": route.duration_minutes,
            },
            "geometry": {
                "type": "LineString",
                "coordinates": downsample_coordinates(
                    route.coordinates, max_points=max_route_points
                ),
            },
        },
        {
            "type": "Feature",
            "id": "origin",
            "properties": {
                "feature_type": "start",
                "label": start_loc.label,
                "city": start_loc.city,
                "state": start_loc.state,
            },
            "geometry": {
                "type": "Point",
                "coordinates": [round(start_loc.lon, 6), round(start_loc.lat, 6)],
            },
        },
        {
            "type": "Feature",
            "id": "destination",
            "properties": {
                "feature_type": "finish",
                "label": finish_loc.label,
                "city": finish_loc.city,
                "state": finish_loc.state,
            },
            "geometry": {
                "type": "Point",
                "coordinates": [round(finish_loc.lon, 6), round(finish_loc.lat, 6)],
            },
        },
    ]

    for stop in stops:
        features.append(
            {
                "type": "Feature",
                "id": f"stop-{stop['stop_order']}",
                "properties": {
                    "feature_type": "fuel_stop",
                    **stop,
                },
                "geometry": {
                    "type": "Point",
                    "coordinates": [stop["lon"], stop["lat"]],
                },
            }
        )

    return {
        "type": "FeatureCollection",
        "bbox": route.bbox,
        "features": features,
    }
