from urllib.parse import urlencode

from django.shortcuts import render
from django.urls import reverse
from rest_framework.response import Response
from rest_framework.views import APIView

from .exceptions import RoutePlannerError
from .serializers import LocationField, RouteRequestSerializer
from .services.planner import plan_route


def _location_param(value) -> str:
    return LocationField().to_representation(value)


class RoutePlanView(APIView):
    """Plan a trip between two US locations with cost-optimal fuel stops.

    POST /api/v1/route/  {"start": "Chicago, IL", "finish": {"lat": 29.76, "lon": -95.37}}
    GET  /api/v1/route/?start=Chicago, IL&finish=29.76,-95.37
    """

    def get(self, request):
        return self._handle(request, request.query_params)

    def post(self, request):
        return self._handle(request, request.data)

    def _handle(self, request, data):
        serializer = RouteRequestSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        start, finish = data["start"], data["finish"]

        payload = plan_route(start, finish, data.get("stop_penalty_usd"))
        if not data["include_geometry"]:
            payload["route"]["geometry"] = None
        params = {"start": _location_param(start), "finish": _location_param(finish)}
        if data.get("stop_penalty_usd") is not None:
            params["stop_penalty_usd"] = data["stop_penalty_usd"]
        query = urlencode(params)
        payload["map_url"] = request.build_absolute_uri(f"{reverse('routing:route-map')}?{query}")
        return Response(payload)


def route_map_view(request):
    """Interactive Leaflet map (OpenStreetMap tiles) of the route and fuel stops.

    It uses the same planner and cache as the JSON API, so opening the
    ``map_url`` returned by the API makes no extra calls to external services.
    """
    serializer = RouteRequestSerializer(data=request.GET)
    if not serializer.is_valid():
        return render(request, "routing/map.html", {"error": serializer.errors}, status=400)
    try:
        data = serializer.validated_data
        payload = plan_route(data["start"], data["finish"], data.get("stop_penalty_usd"))
    except RoutePlannerError as exc:
        return render(request, "routing/map.html", {"error": exc.message}, status=exc.status_code)
    return render(request, "routing/map.html", {"plan": payload})
