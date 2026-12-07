"""Domain errors and a DRF exception handler that maps them to clean JSON responses."""

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler


class RoutePlannerError(Exception):
    """Base class for errors that should be reported to the API client."""

    status_code = status.HTTP_400_BAD_REQUEST
    code = "route_planner_error"

    def __init__(self, message: str, **details):
        super().__init__(message)
        self.message = message
        self.details = details


class LocationNotFound(RoutePlannerError):
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    code = "location_not_found"


class LocationOutsideUSA(RoutePlannerError):
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    code = "location_outside_usa"


class NoRouteFound(RoutePlannerError):
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    code = "no_route_found"


class RouteNotFeasible(RoutePlannerError):
    """A stretch of the route is longer than the vehicle range with no station in between."""

    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    code = "route_not_feasible"


class UpstreamServiceError(RoutePlannerError):
    status_code = status.HTTP_502_BAD_GATEWAY
    code = "upstream_service_error"


class StationDataMissing(RoutePlannerError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "station_data_missing"


def api_exception_handler(exc, context):
    if isinstance(exc, RoutePlannerError):
        body = {"error": {"code": exc.code, "message": exc.message}}
        if exc.details:
            body["error"]["details"] = exc.details
        return Response(body, status=exc.status_code)

    response = exception_handler(exc, context)
    if response is not None and not (isinstance(response.data, dict) and "error" in response.data):
        response.data = {
            "error": {
                "code": getattr(exc, "default_code", "error"),
                "message": "Invalid request." if response.status_code == 400 else str(exc),
                "details": response.data,
            }
        }
    return response
