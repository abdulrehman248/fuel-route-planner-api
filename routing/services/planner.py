"""Orchestrates one route plan: locate → route → match stations → optimise → present."""

import hashlib
import json
import logging
import time
from decimal import ROUND_HALF_UP, Decimal

import numpy as np
from django.conf import settings
from django.core.cache import cache

from . import clients
from .clients import CallCounter, Location
from .geo import simplify_by_distance
from .optimizer import StationOnRoute, plan_fuel_stops
from .station_index import get_station_index, match_stations_to_route, prepare_route

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
MAX_RESPONSE_VERTICES = 2000
PLAN_CACHE_VERSION = 1


def _money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def resolve_location(value, counter: CallCounter) -> Location:
    """``value`` is either a (lat, lon) tuple (already validated) or free text to geocode."""
    if isinstance(value, tuple):
        lat, lon = value
        return Location(lat=lat, lon=lon, label=f"{lat:.6f},{lon:.6f}", source="coordinates")
    return clients.geocode(value, counter)


def _plan_cache_key(start, finish, stop_penalty: float) -> str:
    cfg = settings.FUEL_ROUTE
    raw = json.dumps(
        [
            PLAN_CACHE_VERSION,
            start if isinstance(start, tuple) else " ".join(start.lower().split()),
            finish if isinstance(finish, tuple) else " ".join(finish.lower().split()),
            stop_penalty,
            cfg["VEHICLE_RANGE_MILES"],
            cfg["VEHICLE_MPG"],
            cfg["MAX_OFF_ROUTE_MILES"],
        ]
    )
    return "plan:" + hashlib.sha256(raw.encode()).hexdigest()


def plan_route(start, finish, stop_penalty: float | None = None) -> dict:
    """Return the full API payload for a trip. Results are cached per input pair."""
    started = time.perf_counter()
    if stop_penalty is None:
        stop_penalty = settings.FUEL_ROUTE["FUEL_STOP_PENALTY_USD"]
    key = _plan_cache_key(start, finish, stop_penalty)
    cached = cache.get(key)
    if cached is not None:
        cached["meta"].update(
            cached=True,
            external_api_calls={"geocoding": 0, "routing": 0, "total": 0},
            response_time_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return cached

    payload = _compute_plan(start, finish, stop_penalty)
    payload["meta"]["response_time_ms"] = round((time.perf_counter() - started) * 1000, 1)
    cache.set(key, payload, settings.FUEL_ROUTE["PLAN_CACHE_SECONDS"])
    return payload


def _compute_plan(start, finish, stop_penalty: float) -> dict:
    cfg = settings.FUEL_ROUTE
    range_miles, mpg = cfg["VEHICLE_RANGE_MILES"], cfg["VEHICLE_MPG"]
    counter = CallCounter()

    start_loc = resolve_location(start, counter)
    finish_loc = resolve_location(finish, counter)
    route = clients.fetch_route(start_loc, finish_loc, counter)

    t0 = time.perf_counter()
    prepared = prepare_route(route.coordinates, route.distance_miles)
    index = get_station_index()
    matches = match_stations_to_route(prepared, index, cfg["MAX_OFF_ROUTE_MILES"])
    candidates = [StationOnRoute(ref=m, mile=m.mile, price=m.price) for m in matches]
    plan = plan_fuel_stops(candidates, route.distance_miles, range_miles, mpg, stop_penalty=stop_penalty)
    # The absolute cheapest plan (no stop penalty), reported for transparency.
    cheapest = plan if stop_penalty == 0 else plan_fuel_stops(candidates, route.distance_miles, range_miles, mpg)
    compute_ms = (time.perf_counter() - t0) * 1000

    stops = []
    total_cost = Decimal("0")
    total_gallons = Decimal("0")
    for seq, purchase in enumerate(plan.purchases, start=1):
        m = purchase.station.ref
        info = index.info[m.station_id]
        gallons = Decimal(str(purchase.gallons)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        price = Decimal(str(info["price"]))
        cost = _money(gallons * price)
        total_cost += cost
        total_gallons += gallons
        stops.append(
            {
                "stop_number": seq,
                "station_id": info["opis_id"],
                "name": info["name"],
                "address": info["address"],
                "city": info["city"],
                "state": info["state"],
                "location": {"lat": round(m.lat, 6), "lon": round(m.lon, 6)},
                "price_per_gallon": float(price),
                "miles_from_start": round(m.mile, 1),
                "distance_from_route_miles": round(m.off_route_miles, 1),
                "fuel_on_arrival_gallons": round(purchase.fuel_on_arrival_gallons, 2),
                "gallons_purchased": float(gallons),
                "cost": float(cost),
            }
        )

    trip_gallons = route.distance_miles / mpg
    avg_price = (total_cost / total_gallons) if total_gallons else None
    payload = {
        "start": start_loc.as_dict(),
        "finish": finish_loc.as_dict(),
        "route": {
            "distance_miles": round(route.distance_miles, 1),
            "duration_hours": round(route.duration_hours, 2),
            "geometry": _geometry(prepared, route.distance_miles),
        },
        "fuel_stops": stops,
        "summary": {
            "total_fuel_cost": float(total_cost),
            "total_gallons_purchased": float(total_gallons),
            "number_of_fuel_stops": len(stops),
            "average_price_paid_per_gallon": float(_money(avg_price)) if avg_price is not None else None,
            "trip_fuel_used_gallons": round(trip_gallons, 2),
            "fuel_remaining_at_finish_gallons": round(plan.fuel_at_finish_gallons, 2),
            "stations_considered_along_route": len(matches),
            "cheapest_possible_plan": {
                "total_fuel_cost": float(_money(cheapest.total_cost)),
                "number_of_fuel_stops": len(cheapest.purchases),
                "note": "Fuel-only optimum (stop_penalty_usd = 0); it may use many small top-ups.",
            },
        },
        "assumptions": {
            "vehicle_range_miles": range_miles,
            "miles_per_gallon": mpg,
            "tank_capacity_gallons": round(range_miles / mpg, 2),
            "starts_with_full_tank": True,
            "total_fuel_cost_covers": "fuel purchased along the route (the starting full tank is not charged)",
            "stop_penalty_usd": stop_penalty,
            "optimization_objective": "minimise fuel cost + stop_penalty_usd x number of stops",
            "max_station_distance_from_route_miles": cfg["MAX_OFF_ROUTE_MILES"],
            "station_location_precision": "city centroid (the price file has no coordinates)",
        },
        "meta": {
            "cached": False,
            "external_api_calls": {
                "geocoding": counter.geocoding,
                "routing": counter.routing,
                "total": counter.total,
            },
            "computation_ms": round(compute_ms, 1),
        },
    }
    logger.info(
        "Planned %.0f mi route: %d stops, $%s, %d external calls, %.1f ms compute",
        route.distance_miles, len(stops), total_cost, counter.total, compute_ms,
    )
    return payload


def _geometry(prepared, distance_miles: float) -> dict:
    """GeoJSON LineString reduced to at most ~MAX_RESPONSE_VERTICES vertices."""
    coords = np.column_stack((prepared.lon, prepared.lat))
    step = max(0.1, distance_miles / MAX_RESPONSE_VERTICES)
    reduced = simplify_by_distance(coords, prepared.cum_miles, step)
    return {"type": "LineString", "coordinates": np.round(reduced, 5).tolist()}
