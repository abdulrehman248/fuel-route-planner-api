"""In-memory spatial index of fuel stations, and matching of stations to a route.

All ~6.7k US stations are loaded from the database once per process into numpy
arrays (well under 1 MB). Matching a route is fully vectorised:

1. Densify the route polyline so vertices are at most 0.5 miles apart.
2. Build a KD-tree over the route vertices (unit-sphere xyz, so Euclidean
   distance is monotonic with great-circle distance).
3. Query every station (pre-filtered by the route's bounding box) for its
   nearest route vertex within ``max_off_route_miles``.

The nearest vertex gives both how far the station is from the road
(``off_route_miles``) and where it sits along the route (``mile``).
A cross-country route takes a few milliseconds.
"""

import threading
from dataclasses import dataclass

import numpy as np
from scipy.spatial import cKDTree

from ..exceptions import StationDataMissing
from .geo import chord_to_miles, cumulative_miles, densify, miles_to_chord, to_unit_xyz

DENSIFY_STEP_MILES = 0.5


@dataclass(frozen=True)
class StationIndex:
    ids: np.ndarray  # FuelStation primary keys
    lat: np.ndarray
    lon: np.ndarray
    price: np.ndarray
    xyz: np.ndarray
    info: dict  # pk -> display fields

    @classmethod
    def from_queryset(cls, queryset) -> "StationIndex":
        rows = list(
            queryset.values_list("id", "opis_id", "name", "address", "city", "state", "retail_price", "latitude", "longitude")
        )
        if not rows:
            raise StationDataMissing(
                "No fuel stations are loaded. Run `python manage.py load_stations` first."
            )
        ids = np.array([r[0] for r in rows], dtype=np.int64)
        lat = np.array([r[7] for r in rows], dtype=float)
        lon = np.array([r[8] for r in rows], dtype=float)
        price = np.array([float(r[6]) for r in rows], dtype=float)
        info = {
            r[0]: {"opis_id": r[1], "name": r[2], "address": r[3], "city": r[4], "state": r[5], "price": r[6]}
            for r in rows
        }
        return cls(ids=ids, lat=lat, lon=lon, price=price, xyz=to_unit_xyz(lat, lon), info=info)


@dataclass(frozen=True)
class RouteMatch:
    station_id: int
    mile: float
    off_route_miles: float
    price: float
    lat: float
    lon: float


_index: StationIndex | None = None
_lock = threading.Lock()


def get_station_index() -> StationIndex:
    """Process-wide, lazily built index (rebuilt only via ``reset_station_index``)."""
    global _index
    if _index is None:
        with _lock:
            if _index is None:
                from ..models import FuelStation

                _index = StationIndex.from_queryset(FuelStation.objects.all())
    return _index


def reset_station_index():
    global _index
    with _lock:
        _index = None


@dataclass(frozen=True)
class PreparedRoute:
    lat: np.ndarray
    lon: np.ndarray
    cum_miles: np.ndarray  # scaled so the last value equals the routing engine's distance


def prepare_route(coordinates: list, route_distance_miles: float) -> PreparedRoute:
    coords = np.asarray(coordinates, dtype=float)
    lon, lat = coords[:, 0], coords[:, 1]
    lat, lon = densify(lat, lon, DENSIFY_STEP_MILES)
    cum = cumulative_miles(lat, lon)
    # Haversine over the polyline differs slightly from the router's distance;
    # scale so station mile markers agree with the reported route distance.
    if cum[-1] > 0 and route_distance_miles > 0:
        cum = cum * (route_distance_miles / cum[-1])
    return PreparedRoute(lat=lat, lon=lon, cum_miles=cum)


def match_stations_to_route(route: PreparedRoute, index: StationIndex, max_off_route_miles: float) -> list[RouteMatch]:
    # Cheap bounding-box prefilter (a degree of latitude is about 69 miles).
    pad_lat = max_off_route_miles / 69.0 + 0.05
    max_abs_lat = min(89.0, float(np.abs(route.lat).max()) + pad_lat)
    pad_lon = pad_lat / np.cos(np.radians(max_abs_lat))
    in_box = (
        (index.lat >= route.lat.min() - pad_lat)
        & (index.lat <= route.lat.max() + pad_lat)
        & (index.lon >= route.lon.min() - pad_lon)
        & (index.lon <= route.lon.max() + pad_lon)
    )
    candidates = np.flatnonzero(in_box)
    if candidates.size == 0:
        return []

    tree = cKDTree(to_unit_xyz(route.lat, route.lon))
    dist, vertex = tree.query(index.xyz[candidates], k=1, distance_upper_bound=miles_to_chord(max_off_route_miles))
    hit = np.isfinite(dist)
    candidates, dist, vertex = candidates[hit], dist[hit], vertex[hit]

    off_miles = chord_to_miles(dist)
    along = route.cum_miles[vertex]
    return [
        RouteMatch(
            station_id=int(index.ids[c]),
            mile=float(m),
            off_route_miles=float(o),
            price=float(index.price[c]),
            lat=float(index.lat[c]),
            lon=float(index.lon[c]),
        )
        for c, m, o in zip(candidates, along, off_miles)
    ]
