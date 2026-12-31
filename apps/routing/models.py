"""Database models for Spotter AI Fuel Route Optimization API."""

from django.db import models


class FuelStation(models.Model):
    """Deduplicated, pre-geocoded commercial truckstop / diesel station."""

    opis_id = models.IntegerField(unique=True, db_index=True)
    name = models.CharField(max_length=200)
    brand = models.CharField(max_length=80, db_index=True)
    address = models.CharField(max_length=255)
    city = models.CharField(max_length=120)
    city_normalized = models.CharField(max_length=120, db_index=True)
    state = models.CharField(max_length=2, db_index=True)
    country = models.CharField(max_length=2, default="US", db_index=True)
    rack_id = models.IntegerField()
    price_median = models.DecimalField(max_digits=10, decimal_places=6)
    price_mean = models.DecimalField(max_digits=10, decimal_places=6)
    price_min = models.DecimalField(max_digits=10, decimal_places=6)
    price_max = models.DecimalField(max_digits=10, decimal_places=6)
    quote_count = models.PositiveIntegerField(default=1)
    is_rolling_avg = models.BooleanField(default=False)
    latitude = models.FloatField(null=True, blank=True, db_index=True)
    longitude = models.FloatField(null=True, blank=True, db_index=True)
    interstate = models.CharField(max_length=20, blank=True, default="")
    exit_number = models.CharField(max_length=20, blank=True, default="")
    geocode_precision = models.CharField(max_length=32, default="city_centroid")

    class Meta:
        ordering = ["price_median", "state", "city"]
        indexes = [
            models.Index(fields=["country", "state", "city_normalized"]),
            models.Index(fields=["country", "latitude", "longitude"]),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.city}, {self.state}) — ${float(self.price_median):.3f}"


class CityLocation(models.Model):
    """Offline US city/place centroid for zero-call geocoding."""

    name = models.CharField(max_length=120)
    name_normalized = models.CharField(max_length=120, db_index=True)
    state = models.CharField(max_length=2, db_index=True)
    latitude = models.FloatField()
    longitude = models.FloatField()
    population = models.IntegerField(default=0)
    source = models.CharField(max_length=32, default="census")

    class Meta:
        ordering = ["state", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["name_normalized", "state"],
                name="uniq_citylocation_name_state",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name}, {self.state} ({self.latitude:.4f}, {self.longitude:.4f})"


class RouteCache(models.Model):
    """Persistent cache for external routing API responses (Valhalla / OSRM)."""

    cache_key = models.CharField(max_length=64, unique=True, db_index=True)
    start_lat = models.FloatField()
    start_lon = models.FloatField()
    end_lat = models.FloatField()
    end_lon = models.FloatField()
    provider = models.CharField(max_length=32)
    distance_miles = models.FloatField()
    duration_minutes = models.FloatField()
    encoded_polyline = models.TextField()
    coordinates_json = models.JSONField()
    bbox_json = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return (
            f"{self.provider}: ({self.start_lat:.2f},{self.start_lon:.2f}) -> "
            f"({self.end_lat:.2f},{self.end_lon:.2f}) [{self.distance_miles:.1f} mi]"
        )


class OptimizationRecord(models.Model):
    """Persisted optimization results enabling shareable interactive map URLs."""

    route_id = models.CharField(max_length=32, unique=True, db_index=True)
    start_label = models.CharField(max_length=200)
    finish_label = models.CharField(max_length=200)
    response_json = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.route_id}: {self.start_label} -> {self.finish_label}"
