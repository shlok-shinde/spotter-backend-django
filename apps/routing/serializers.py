"""DRF serializers for route optimization, stations, and OpenAPI schema generation."""

from rest_framework import serializers

from .models import FuelStation


def _validate_location_value(value, field_name: str):
    """Validate location input as either a non-empty string or {lat, lon, label?} object."""
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise serializers.ValidationError(f"{field_name} cannot be empty.")
        if len(stripped) > 250:
            raise serializers.ValidationError(f"{field_name} must be 250 characters or fewer.")
        return stripped

    if isinstance(value, dict):
        if "lat" not in value or "lon" not in value:
            raise serializers.ValidationError(
                f"{field_name} object must include both 'lat' and 'lon' numeric fields."
            )
        try:
            lat = float(value["lat"])
            lon = float(value["lon"])
        except (TypeError, ValueError) as exc:
            raise serializers.ValidationError(
                f"{field_name} 'lat' and 'lon' must be valid numbers."
            ) from exc
        cleaned = {"lat": lat, "lon": lon}
        if "label" in value and value["label"] is not None:
            cleaned["label"] = str(value["label"]).strip()[:200]
        return cleaned

    raise serializers.ValidationError(
        f"{field_name} must be a location string (e.g. 'Dallas, TX') or a "
        "{'lat': ..., 'lon': ...} object."
    )


class OptimizeOptionsSerializer(serializers.Serializer):
    """Configurable vehicle, tank, corridor, and solver parameters."""

    max_range_miles = serializers.FloatField(
        required=False,
        default=500.0,
        min_value=50.0,
        max_value=2000.0,
        help_text="Maximum vehicle range on a full tank (miles). Assessment default: 500.",
    )
    mpg = serializers.FloatField(
        required=False,
        default=10.0,
        min_value=1.0,
        max_value=100.0,
        help_text="Fuel efficiency in miles per gallon. Assessment default: 10.",
    )
    initial_fuel_pct = serializers.FloatField(
        required=False,
        default=100.0,
        min_value=0.0,
        max_value=100.0,
        help_text="Starting tank level percentage (0–100). Default: 100 (full tank).",
    )
    reserve_miles = serializers.FloatField(
        required=False,
        default=0.0,
        min_value=0.0,
        max_value=400.0,
        help_text="Minimum safety reserve to keep in tank (miles). Default: 0.",
    )
    corridor_miles = serializers.FloatField(
        required=False,
        default=5.0,
        min_value=0.5,
        max_value=50.0,
        help_text="Max perpendicular distance from route centerline to search for fuel stops.",
    )
    refill_strategy = serializers.ChoiceField(
        required=False,
        default="optimal",
        choices=[("optimal", "Optimal partial fill"), ("full_tank", "Full tank DP")],
        help_text="Refueling solver: 'optimal' (exact min-cost partial fills) or 'full_tank' (DP).",
    )
    vehicle_profile = serializers.ChoiceField(
        required=False,
        default="truck_default",
        choices=[("truck_default", "Commercial truck"), ("auto", "Passenger car")],
        help_text="Routing costing profile: 'truck_default' (Valhalla truck costing) or 'auto'.",
    )
    include_geojson = serializers.BooleanField(
        required=False,
        default=True,
        help_text="Whether to include the full GeoJSON FeatureCollection in response.map.geojson.",
    )

    def validate(self, attrs):
        max_range = attrs.get("max_range_miles", 500.0)
        reserve = attrs.get("reserve_miles", 0.0)
        if reserve >= max_range:
            raise serializers.ValidationError(
                {"reserve_miles": "reserve_miles must be strictly less than max_range_miles."}
            )
        return attrs


class OptimizeRequestSerializer(serializers.Serializer):
    """Input payload for POST /api/v1/route/optimize/."""

    start = serializers.JSONField(
        help_text="Origin in the contiguous USA: e.g. 'Dallas, TX' or {'lat': 32.7767, 'lon': -96.7970}."
    )
    finish = serializers.JSONField(
        help_text="Destination in the contiguous USA: e.g. 'Atlanta, GA' or {'lat': 33.749, 'lon': -84.388}."
    )
    options = OptimizeOptionsSerializer(required=False)

    def validate_start(self, value):
        return _validate_location_value(value, "start")

    def validate_finish(self, value):
        return _validate_location_value(value, "finish")


class ErrorResponseSerializer(serializers.Serializer):
    error = serializers.CharField()
    code = serializers.CharField()
    details = serializers.DictField(required=False)


class FuelStationSerializer(serializers.ModelSerializer):
    """Public representation of a cleaned, pre-geocoded US truckstop."""

    price_median = serializers.FloatField()
    price_mean = serializers.FloatField()
    price_min = serializers.FloatField()
    price_max = serializers.FloatField()
    price_spread = serializers.SerializerMethodField()

    class Meta:
        model = FuelStation
        fields = [
            "opis_id",
            "name",
            "brand",
            "address",
            "city",
            "state",
            "country",
            "rack_id",
            "price_median",
            "price_mean",
            "price_min",
            "price_max",
            "price_spread",
            "quote_count",
            "is_rolling_avg",
            "latitude",
            "longitude",
            "interstate",
            "exit_number",
            "geocode_precision",
        ]

    def get_price_spread(self, obj: FuelStation) -> float:
        return round(float(obj.price_max) - float(obj.price_min), 4)


class HealthResponseSerializer(serializers.Serializer):
    status = serializers.CharField()
    database = serializers.DictField()
    stations = serializers.DictField()
    cities = serializers.DictField()
    routing = serializers.DictField()
    cache = serializers.DictField()


class OptimizeResponseSerializer(serializers.Serializer):
    """Documentation schema matching apps.routing.services.pipeline.optimize_route output."""

    route_id = serializers.CharField()
    route = serializers.DictField()
    fuel_plan = serializers.DictField()
    ifta_summary = serializers.DictField()
    map = serializers.DictField()
    meta = serializers.DictField()
