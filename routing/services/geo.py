"""Small, vectorised geometry helpers (numpy only, no GIS stack required)."""

import numpy as np

EARTH_RADIUS_MILES = 3958.7613
METERS_PER_MILE = 1609.344

# Rough bounding boxes (lat_min, lat_max, lon_min, lon_max) for the USA.
_US_BOXES = (
    (24.3, 49.5, -125.0, -66.8),  # contiguous states
    (51.0, 71.6, -180.0, -129.9),  # Alaska
    (18.8, 22.4, -160.5, -154.7),  # Hawaii
)


def is_in_usa(lat: float, lon: float) -> bool:
    """Cheap bounding-box test used to validate coordinate inputs."""
    return any(a <= lat <= b and c <= lon <= d for a, b, c, d in _US_BOXES)


def haversine_miles(lat1, lon1, lat2, lon2):
    """Great-circle distance in miles. Works on scalars or numpy arrays."""
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def to_unit_xyz(lat, lon) -> np.ndarray:
    """Project lat/lon (degrees) onto the unit sphere, for Euclidean KD-tree queries."""
    lat, lon = np.radians(lat), np.radians(lon)
    cos_lat = np.cos(lat)
    return np.column_stack((cos_lat * np.cos(lon), cos_lat * np.sin(lon), np.sin(lat)))


def miles_to_chord(miles: float) -> float:
    """Convert a surface distance to the straight-line chord length on the unit sphere."""
    return 2 * np.sin(miles / (2 * EARTH_RADIUS_MILES))


def chord_to_miles(chord):
    return 2 * EARTH_RADIUS_MILES * np.arcsin(np.clip(np.asarray(chord) / 2, 0.0, 1.0))


def cumulative_miles(lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    """Distance along a polyline from its first vertex, in miles."""
    seg = haversine_miles(lats[:-1], lons[:-1], lats[1:], lons[1:])
    return np.concatenate(([0.0], np.cumsum(seg)))


def densify(lats: np.ndarray, lons: np.ndarray, max_step_miles: float):
    """Insert points so consecutive vertices are at most ``max_step_miles`` apart.

    OSRM geometries can have long straight segments (e.g. empty interstates);
    without densifying, a station beside the middle of such a segment would
    look far from every vertex.
    """
    seg = haversine_miles(lats[:-1], lons[:-1], lats[1:], lons[1:])
    pieces = np.maximum(1, np.ceil(seg / max_step_miles).astype(int))
    if (pieces == 1).all():
        return lats, lons
    # Vectorised: segment i contributes points at fractions 0, 1/n_i, ..., (n_i-1)/n_i.
    seg_idx = np.repeat(np.arange(len(pieces)), pieces)
    starts = np.cumsum(pieces) - pieces
    frac = (np.arange(len(seg_idx)) - starts[seg_idx]) / pieces[seg_idx]
    out_lat = lats[seg_idx] + (lats[seg_idx + 1] - lats[seg_idx]) * frac
    out_lon = lons[seg_idx] + (lons[seg_idx + 1] - lons[seg_idx]) * frac
    return np.append(out_lat, lats[-1]), np.append(out_lon, lons[-1])


def simplify_by_distance(coords: np.ndarray, cum_miles: np.ndarray, step_miles: float) -> np.ndarray:
    """Keep roughly one vertex per ``step_miles`` (always keeps first and last).

    Used only to shrink the geometry sent to clients; calculations use the
    full-resolution route.
    """
    if len(coords) <= 2:
        return coords
    buckets = np.floor(cum_miles / step_miles)
    keep = np.concatenate(([True], buckets[1:] != buckets[:-1]))
    keep[-1] = True
    return coords[keep]
