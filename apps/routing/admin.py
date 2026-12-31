from django.contrib import admin

from .models import CityLocation, FuelStation, OptimizationRecord, RouteCache


@admin.register(FuelStation)
class FuelStationAdmin(admin.ModelAdmin):
    list_display = (
        "opis_id",
        "name",
        "brand",
        "city",
        "state",
        "price_median",
        "quote_count",
        "geocode_precision",
        "interstate",
        "exit_number",
    )
    list_filter = ("state", "brand", "geocode_precision", "is_rolling_avg", "country")
    search_fields = ("opis_id", "name", "brand", "city", "address", "interstate")
    ordering = ("price_median",)
    list_per_page = 50


@admin.register(CityLocation)
class CityLocationAdmin(admin.ModelAdmin):
    list_display = ("name", "state", "latitude", "longitude", "population", "source")
    list_filter = ("state", "source")
    search_fields = ("name", "state")
    ordering = ("-population",)
    list_per_page = 50


@admin.register(RouteCache)
class RouteCacheAdmin(admin.ModelAdmin):
    list_display = ("cache_key", "provider", "distance_miles", "duration_minutes", "created_at")
    list_filter = ("provider",)
    search_fields = ("cache_key",)
    readonly_fields = ("created_at",)


@admin.register(OptimizationRecord)
class OptimizationRecordAdmin(admin.ModelAdmin):
    list_display = ("route_id", "start_label", "finish_label", "created_at")
    search_fields = ("route_id", "start_label", "finish_label")
    readonly_fields = ("created_at",)
