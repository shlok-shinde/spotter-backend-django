from django.urls import path

from .views import (
    FuelStationListView,
    HealthCheckView,
    OptimizeRouteView,
    RouteMapView,
)

app_name = "routing"

urlpatterns = [
    path("route/optimize/", OptimizeRouteView.as_view(), name="route-optimize"),
    path("maps/<str:route_id>/", RouteMapView.as_view(), name="route-map"),
    path("stations/", FuelStationListView.as_view(), name="station-list"),
    path("health/", HealthCheckView.as_view(), name="health-check"),
]
