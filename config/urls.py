"""Root URL configuration for Spotter AI Fuel Route Optimization API."""

from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)

from apps.routing.views import RouteExplorerView

urlpatterns = [
    path("", RouteExplorerView.as_view(), name="route-explorer"),
    path("admin/", admin.site.urls),
    # OpenAPI Schema & Interactive Docs
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
    path("api/redoc/", SpectacularRedocView.as_view(url_name="schema"), name="redoc"),
    # Versioned Routing API
    path("api/v1/", include("apps.routing.urls")),
]
