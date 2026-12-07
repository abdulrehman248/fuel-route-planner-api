"""Fuel-stop optimisation along a fixed route.

Problem
-------
Stations sit at known distances along the route, each with a price per
gallon. The tank holds ``range_miles / mpg`` gallons and the vehicle starts
full. Choose where to stop and how much to buy so that

    total fuel cost  +  stop_penalty × number_of_stops

is minimal. ``stop_penalty`` (USD) is the time and detour cost of one stop.
With 0 the plan is the cheapest possible, but it may suggest a $3 top-up just
to reach a station 0.5¢ cheaper 10 miles later. A few dollars per stop removes
those stops and costs almost nothing extra.

Algorithm: exact dynamic programme
----------------------------------
Key fact (Khuller, Malekian & Mestre, "To fill or not to fill", 2007): some
optimal plan has every stop either **fill the tank** or **buy just enough to
reach the next stop**. So arriving at a stop ``v``, the tank holds either

* 0 gallons (the previous stop bought just enough), or
* ``tank - fuel(w → v)`` (the previous stop ``w``, or the start, filled up).

That gives O(n²) states. Processing stations from the finish backwards, each
state's best action takes O(W log W) numpy work (W = stations within range),
which is a few milliseconds for a cross-country route.

``greedy_min_cost`` is the textbook O(n log n) greedy for ``stop_penalty = 0``.
It is kept as an independent reference; the tests check that the DP matches
it, and both match a linear-programming solver.
"""

from bisect import bisect_right
from dataclasses import dataclass, field

import numpy as np

from ..exceptions import RouteNotFeasible

EPS = 1e-9
INF = float("inf")

# DP action codes
_JUST, _FILL, _FINISH = 0, 1, 2


@dataclass(frozen=True)
class StationOnRoute:
    ref: object  # opaque payload owned by the caller
    mile: float  # distance from the start along the route
    price: float  # USD per gallon


@dataclass(frozen=True)
class Purchase:
    station: StationOnRoute
    gallons: float
    fuel_on_arrival_gallons: float


@dataclass
class FuelPlan:
    purchases: list[Purchase] = field(default_factory=list)
    route_miles: float = 0.0
    tank_gallons: float = 0.0
    fuel_at_finish_gallons: float = 0.0

    @property
    def total_gallons(self) -> float:
        return sum(p.gallons for p in self.purchases)

    @property
    def total_cost(self) -> float:
        return sum(p.gallons * p.station.price for p in self.purchases)


def _prepare(stations, route_miles, range_miles, mpg):
    if range_miles <= 0 or mpg <= 0:
        raise ValueError("range_miles and mpg must be positive")
    # Buying at the start or the finish is pointless, so keep strictly interior stations.
    stops = sorted((s for s in stations if EPS < s.mile < route_miles - EPS), key=lambda s: (s.mile, s.price))
    _check_feasible(stops, route_miles, range_miles)
    return stops, range_miles / mpg


def _check_feasible(stops, route_miles, range_miles):
    """Every gap between consecutive refuelling points must fit in one tank."""
    points = [0.0] + [s.mile for s in stops] + [route_miles]
    for a, b in zip(points, points[1:]):
        if b - a > range_miles + EPS:
            raise RouteNotFeasible(
                f"No fuel station within {range_miles:.0f} miles after mile {a:.0f} of the route; "
                "the trip cannot be completed with the given vehicle range.",
                gap_starts_at_mile=round(a, 1),
                next_option_at_mile=round(b, 1),
            )


# ---------------------------------------------------------------------------
# Production optimiser: exact DP over (station, fuel-on-arrival) states
# ---------------------------------------------------------------------------
def plan_fuel_stops(
    stations: list[StationOnRoute],
    route_miles: float,
    range_miles: float,
    mpg: float,
    stop_penalty: float = 0.0,
) -> FuelPlan:
    stops, tank = _prepare(stations, route_miles, range_miles, mpg)
    plan = FuelPlan(route_miles=route_miles, tank_gallons=tank)
    finish_need = route_miles / mpg
    if finish_need <= tank + EPS:  # one tank is enough
        plan.fuel_at_finish_gallons = tank - finish_need
        return plan

    n = len(stops)
    # Node 0 = start, nodes 1..n = stations, all positions in gallons of fuel.
    pos = np.array([0.0] + [s.mile / mpg for s in stops])
    price = np.array([INF] + [s.price for s in stops])
    finish = finish_need

    # empty[v]       : best cost-to-go arriving at v with an empty tank
    # filled[v, w]   : best cost-to-go arriving at v right after filling up at w (w=0: start)
    empty = np.full(n + 1, INF)
    filled = np.full((n + 1, n + 1), INF)
    empty_act = np.zeros((n + 1, 2), dtype=np.int32)  # (action, next node)
    filled_act = np.zeros((n + 1, n + 1, 2), dtype=np.int32)

    for v in range(n, 0, -1):
        hi = bisect_right(pos, pos[v] + tank + EPS)  # nodes v+1..hi-1 are reachable
        js = np.arange(v + 1, hi)
        dist = pos[js] - pos[v]
        p = price[v]
        reach_finish = finish - pos[v] <= tank + EPS
        d_fin = finish - pos[v]

        # Option "just enough to j" with arrival fuel g: p*(dist_j - g) + E[j], needs dist_j > g.
        # a_j = p*dist_j + E[j]; take the best a_j over the j with dist_j > g (suffix minimum).
        a = p * dist + empty[js]
        suffix_min = np.minimum.accumulate(a[::-1])[::-1] if len(a) else a
        suffix_arg = _suffix_argmin(a)

        # Option "fill up, go to j": p*(tank - g) + F[j, v]; best j is independent of g.
        fill_vals = filled[js, v]
        best_fill_k = int(np.argmin(fill_vals)) if len(js) else -1
        best_fill = fill_vals[best_fill_k] if len(js) else INF

        def best_action(g: np.ndarray):
            """Vectorised over arrival fuel levels ``g``; returns (cost, action, next node)."""
            cost = np.full(g.shape, INF)
            act = np.zeros(g.shape, dtype=np.int64)
            nxt = np.zeros(g.shape, dtype=np.int64)
            if len(js):
                k = np.searchsorted(dist, g + EPS, side="right")  # first j with dist_j > g
                ok = k < len(js)
                kk = np.where(ok, k, 0)
                c = np.where(ok, suffix_min[kk] - p * g, INF)
                better = c < cost
                cost[better], act[better], nxt[better] = c[better], _JUST, js[suffix_arg[kk]][better]

                c = np.where(g < tank - EPS, p * (tank - g) + best_fill, INF)
                better = c < cost
                cost[better], act[better], nxt[better] = c[better], _FILL, js[best_fill_k]
            if reach_finish:
                c = np.where(g < d_fin - EPS, p * (d_fin - g), INF)
                better = c < cost
                cost[better], act[better], nxt[better] = c[better], _FINISH, -1
            return cost + stop_penalty, act, nxt

        # Arrival with an empty tank.
        c, act, nxt = best_action(np.zeros(1))
        empty[v], empty_act[v] = c[0], (act[0], nxt[0])

        # Arrival right after filling up at w (or leaving the start full).
        lo = int(np.searchsorted(pos, pos[v] - tank - EPS, side="left"))
        ws = np.arange(lo, v)
        if len(ws):
            g = tank - (pos[v] - pos[ws])
            c, act, nxt = best_action(g)
            filled[v, ws] = c
            filled_act[v, ws, 0], filled_act[v, ws, 1] = act, nxt

    # From the start (full tank, nothing to buy): drive to the first stop.
    hi = bisect_right(pos, tank + EPS)
    first_options = filled[np.arange(1, hi), 0]
    if not len(first_options) or not np.isfinite(first_options.min()):
        raise RouteNotFeasible("No feasible refuelling plan was found for this route.")
    v, w, arrived_empty = 1 + int(np.argmin(first_options)), 0, False

    # Walk the stored decisions forward to rebuild the plan.
    while True:
        g = 0.0 if arrived_empty else tank - (pos[v] - pos[w])
        action, nxt = empty_act[v] if arrived_empty else filled_act[v, w]
        if action == _FINISH:
            buy = finish - pos[v] - g
        elif action == _JUST:
            buy = pos[nxt] - pos[v] - g
        else:
            buy = tank - g
        plan.purchases.append(Purchase(stops[v - 1], gallons=max(0.0, buy), fuel_on_arrival_gallons=max(0.0, g)))
        if action == _FINISH:
            plan.fuel_at_finish_gallons = 0.0
            return plan
        v, w, arrived_empty = int(nxt), v, action == _JUST


def _suffix_argmin(a: np.ndarray) -> np.ndarray:
    """out[k] = index of the minimum of a[k:] (the nearest one on ties)."""
    out = np.empty(len(a), dtype=np.int64)
    best = -1
    for k in range(len(a) - 1, -1, -1):
        if best < 0 or a[k] <= a[best]:
            best = k
        out[k] = best
    return out


# ---------------------------------------------------------------------------
# Reference implementation: classic greedy (exact when stop_penalty == 0)
# ---------------------------------------------------------------------------
def greedy_min_cost(stations: list[StationOnRoute], route_miles: float, range_miles: float, mpg: float) -> FuelPlan:
    """At each station: if a strictly cheaper station is within range, buy just enough
    to reach the nearest one; otherwise, if the finish is in range, buy just enough
    to finish; otherwise fill up and go to the cheapest station within range."""
    stops, tank = _prepare(stations, route_miles, range_miles, mpg)
    plan = FuelPlan(route_miles=route_miles, tank_gallons=tank)
    if route_miles <= range_miles + EPS:
        plan.fuel_at_finish_gallons = tank - route_miles / mpg
        return plan

    miles = [s.mile for s in stops]
    n = len(stops)
    next_cheaper = [None] * n
    stack: list[int] = []
    for i in range(n - 1, -1, -1):
        while stack and stops[stack[-1]].price >= stops[i].price:
            stack.pop()
        next_cheaper[i] = stack[-1] if stack else None
        stack.append(i)

    def window_end(position):
        return bisect_right(miles, position + range_miles + EPS)

    def cheapest(lo, hi):
        best = lo
        for k in range(lo + 1, hi):
            if stops[k].price <= stops[best].price:
                best = k
        return best

    def record(station, gallons, fuel_on_arrival):
        if gallons > EPS:
            plan.purchases.append(Purchase(station, gallons, max(0.0, fuel_on_arrival)))

    i = cheapest(0, window_end(0.0))
    fuel = tank - miles[i] / mpg
    while True:
        here = stops[i]
        end = window_end(here.mile)
        j = next_cheaper[i]
        if j is not None and j < end:
            need = (stops[j].mile - here.mile) / mpg
            buy = max(0.0, need - fuel)
            record(here, buy, fuel)
            fuel, i = fuel + buy - need, j
            continue
        to_finish = route_miles - here.mile
        if to_finish <= range_miles + EPS:
            need = to_finish / mpg
            buy = max(0.0, need - fuel)
            record(here, buy, fuel)
            plan.fuel_at_finish_gallons = max(0.0, fuel + buy - need)
            return plan
        record(here, tank - fuel, fuel)
        k = cheapest(i + 1, end)
        fuel, i = tank - (stops[k].mile - here.mile) / mpg, k
