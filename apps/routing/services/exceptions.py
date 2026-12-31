"""Domain exceptions for the Spotter Fuel Route Optimization service layer."""

from __future__ import annotations

from typing import Any


class FuelRouteError(Exception):
    """Base exception for all routing and fuel optimization errors."""

    code: str = "fuel_route_error"
    http_status: int = 500

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        self.details: dict[str, Any] = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": self.code,
            "message": self.message,
        }
        if self.details:
            payload["details"] = self.details
        return payload


class InvalidLocationError(FuelRouteError):
    """Raised when a start/finish location cannot be parsed or resolved."""

    code = "invalid_location"
    http_status = 400


class OutOfCoverageError(FuelRouteError):
    """Raised when coordinates fall outside the contiguous United States."""

    code = "out_of_coverage"
    http_status = 400


class NoFeasibleRouteError(FuelRouteError):
    """Raised when no valid refueling plan exists within the vehicle range."""

    code = "no_feasible_route"
    http_status = 422


class RoutingProviderError(FuelRouteError):
    """Raised when all upstream routing providers fail or are unavailable."""

    code = "routing_provider_error"
    http_status = 502
