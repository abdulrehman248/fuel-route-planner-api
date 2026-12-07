"""Thin clients for the free, key-less OpenStreetMap services.

* Nominatim: geocoding of free-text start / finish locations.
* OSRM: driving route (geometry + distance) in a single request.

Both are cached so that repeated requests do not hit the public servers again.
"""

import hashlib
import logging
import threading
import time
from dataclasses import dataclass, field

import requests
from django.conf import settings
from django.core.cache import cache

from ..exceptions import LocationNotFound, LocationOutsideUSA, NoRouteFound, UpstreamServiceError
from .geo import METERS_PER_MILE, is_in_usa
from .places import lookup_city_state

logger = logging.getLogger(__name__)


def _config(key):
    return settings.FUEL_ROUTE[key]


_session = requests.Session()


def _get_json(url: str, params: dict):
    try:
        resp = _session.get(
            url,
            params=params,
            headers={"User-Agent": _config("HTTP_USER_AGENT")},
            timeout=_config("HTTP_TIMEOUT_SECONDS"),
        )
    except requests.RequestException as exc:
        logger.warning("Request to %s failed: %s", url, exc)
        raise UpstreamServiceError("The map/routing service is unreachable, please retry.") from exc
    if resp.status_code == 429:
        raise UpstreamServiceError("The free map/routing service is rate limiting us, please retry shortly.")
    if resp.status_code >= 500:
        raise UpstreamServiceError(f"The map/routing service returned HTTP {resp.status_code}.")
    try:
        return resp.json()
    except ValueError as exc:
        raise UpstreamServiceError("The map/routing service returned an invalid response.") from exc


@dataclass
class CallCounter:
    """Counts real (non-cached) external API calls made while serving one request."""

    geocoding: int = 0
    routing: int = 0
    cache_hits: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.geocoding + self.routing


@dataclass(frozen=True)
class Location:
    lat: float
    lon: float
    label: str
    source: str  # "coordinates" or "geocoded"

    def as_dict(self) -> dict:
        return {"label": self.label, "lat": round(self.lat, 6), "lon": round(self.lon, 6), "source": self.source}


# ---------------------------------------------------------------------------
# Geocoding (Nominatim)
# ---------------------------------------------------------------------------
_nominatim_lock = threading.Lock()
_last_nominatim_call = 0.0


def _respect_nominatim_rate_limit():
    """Nominatim's policy allows at most one request per second."""
    global _last_nominatim_call
    with _nominatim_lock:
        wait = 1.0 - (time.monotonic() - _last_nominatim_call)
        if wait > 0:
            time.sleep(wait)
        _last_nominatim_call = time.monotonic()


def nominatim_search(params: dict) -> list:
    _respect_nominatim_rate_limit()
    return _get_json(f"{_config('NOMINATIM_BASE_URL')}/search", {"format": "jsonv2", "limit": 1, **params})


def geocode(query: str, counter: CallCounter) -> Location:
    """Resolve a free-text US location (e.g. "Chicago, IL") to coordinates."""
    normalized = " ".join(query.lower().split())
    key = "geocode:" + hashlib.sha256(normalized.encode()).hexdigest()
    cached = cache.get(key)
    if cached is not None:
        counter.cache_hits.append("geocode")
        return Location(**cached)

    # "City, ST" is resolved offline from Census data (no external call).
    local = lookup_city_state(query)
    if local:
        location = Location(lat=local[0], lon=local[1], label=local[2], source="geocoded_offline")
        cache.set(key, location.__dict__, _config("GEOCODE_CACHE_SECONDS"))
        return location

    counter.geocoding += 1
    results = nominatim_search({"q": query, "countrycodes": "us"})
    if not results:
        raise LocationNotFound(f"Could not find a US location matching '{query}'.", query=query)
    hit = results[0]
    location = Location(lat=float(hit["lat"]), lon=float(hit["lon"]), label=hit.get("display_name", query), source="geocoded")
    if not is_in_usa(location.lat, location.lon):
        raise LocationOutsideUSA(f"'{query}' resolved to a point outside the USA.", query=query)
    cache.set(key, location.__dict__, _config("GEOCODE_CACHE_SECONDS"))
    return location


# ---------------------------------------------------------------------------
# Routing (OSRM)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Route:
    coordinates: list  # [[lon, lat], ...] full-resolution GeoJSON order
    distance_miles: float
    duration_hours: float


def fetch_route(start: Location, finish: Location, counter: CallCounter) -> Route:
    """One OSRM request returns the whole driving route with full geometry."""
    coords = f"{start.lon:.6f},{start.lat:.6f};{finish.lon:.6f},{finish.lat:.6f}"
    key = "route:" + hashlib.sha256(coords.encode()).hexdigest()
    cached = cache.get(key)
    if cached is not None:
        counter.cache_hits.append("route")
        return Route(**cached)

    counter.routing += 1
    data = _get_json(
        f"{_config('OSRM_BASE_URL')}/route/v1/driving/{coords}",
        {"overview": "full", "geometries": "geojson", "alternatives": "false", "steps": "false"},
    )
    if data.get("code") != "Ok" or not data.get("routes"):
        raise NoRouteFound(
            "No drivable route was found between the two locations.",
            upstream_code=data.get("code"),
            upstream_message=data.get("message"),
        )
    best = data["routes"][0]
    route = Route(
        coordinates=best["geometry"]["coordinates"],
        distance_miles=best["distance"] / METERS_PER_MILE,
        duration_hours=best["duration"] / 3600,
    )
    cache.set(key, route.__dict__, _config("ROUTE_CACHE_SECONDS"))
    return route
