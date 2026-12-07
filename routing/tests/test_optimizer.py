"""Correctness tests for the fuel-stop optimiser.

The DP is checked three independent ways:
* against hand-computed cases,
* against a linear-programming solver (the true optimum) when stop_penalty = 0,
* against brute force over every subset of stops when stop_penalty > 0.
Every plan is also simulated to confirm the tank never runs dry or overflows.
"""

import itertools
import random

import numpy as np
from django.test import SimpleTestCase
from scipy.optimize import linprog

from routing.exceptions import RouteNotFeasible
from routing.services.optimizer import StationOnRoute, greedy_min_cost, plan_fuel_stops

RANGE, MPG = 500.0, 10.0
TANK = RANGE / MPG


def stations(*pairs):
    return [StationOnRoute(ref=i, mile=m, price=p) for i, (m, p) in enumerate(pairs)]


def objective(plan, penalty):
    return plan.total_cost + penalty * len(plan.purchases)


def assert_plan_is_valid(test, plan, route_miles):
    """Drive the plan: fuel must stay within [0, tank] and reach the finish."""
    fuel, position = TANK, 0.0
    for p in plan.purchases:
        fuel -= (p.station.mile - position) / MPG
        test.assertGreaterEqual(fuel, -1e-6, "ran out of fuel before a stop")
        test.assertAlmostEqual(fuel, p.fuel_on_arrival_gallons, places=6)
        test.assertGreater(p.gallons, 0)
        fuel += p.gallons
        test.assertLessEqual(fuel, TANK + 1e-6, "bought more than the tank holds")
        position = p.station.mile
    fuel -= (route_miles - position) / MPG
    test.assertGreaterEqual(fuel, -1e-6, "ran out of fuel before the finish")


def lp_optimum(sts, route_miles):
    """Exact minimum cost via linear programming (full tank at the start)."""
    sts = sorted((s for s in sts if 0 < s.mile < route_miles), key=lambda s: s.mile)
    n = len(sts)
    if n == 0:
        return 0.0
    a_ub, b_ub = [], []
    for k, s in enumerate(sts):
        # fuel on arrival at k >= 0  ->  -sum_{i<k} g_i <= TANK - mile_k/MPG
        a_ub.append([-1.0 if i < k else 0.0 for i in range(n)])
        b_ub.append(TANK - s.mile / MPG)
        # fuel after buying at k <= TANK  ->  sum_{i<=k} g_i <= mile_k/MPG
        a_ub.append([1.0 if i <= k else 0.0 for i in range(n)])
        b_ub.append(s.mile / MPG)
    a_ub.append([-1.0] * n)  # reach the finish
    b_ub.append(TANK - route_miles / MPG)
    res = linprog([s.price for s in sts], A_ub=a_ub, b_ub=b_ub, bounds=[(0, None)] * n, method="highs")
    assert res.status == 0, res.message
    return res.fun


def random_route(rng, n_stations, route_miles):
    """Random stations, guaranteed feasible (no gap longer than the range)."""
    while True:
        miles = sorted(rng.uniform(1, route_miles - 1) for _ in range(n_stations))
        points = [0.0, *miles, route_miles]
        if max(b - a for a, b in zip(points, points[1:])) < RANGE:
            return stations(*[(m, round(rng.uniform(2.7, 4.5), 3)) for m in miles])


class HandComputedCases(SimpleTestCase):
    def test_short_trip_needs_no_stop(self):
        plan = plan_fuel_stops(stations((100, 3.0)), 450, RANGE, MPG)
        self.assertEqual(plan.purchases, [])
        self.assertAlmostEqual(plan.fuel_at_finish_gallons, 5.0)

    def test_buys_only_what_is_needed_to_finish(self):
        # 600 mi trip: the start tank covers 500 mi, so buy 10 gal (100 mi) at the stop.
        plan = plan_fuel_stops(stations((300, 3.0)), 600, RANGE, MPG)
        self.assertEqual(len(plan.purchases), 1)
        self.assertAlmostEqual(plan.purchases[0].gallons, 10.0)
        self.assertAlmostEqual(plan.total_cost, 30.0)

    def test_skips_expensive_station_for_cheaper_one_in_range(self):
        # Both stations can supply the extra 400 mi; the cheaper one must win.
        plan = plan_fuel_stops(stations((200, 4.0), (450, 3.0)), 900, RANGE, MPG)
        self.assertEqual([p.station.price for p in plan.purchases], [3.0])
        self.assertAlmostEqual(plan.total_cost, 40 * 3.0)

    def test_fills_up_at_cheap_station_before_expensive_stretch(self):
        # Cheap at mile 400, pricey at 800, finish at 1200; the trip needs 70 gal beyond the start tank.
        # Optimal: at 400 fill up (arrive with 10 gal, buy 40); at 800 arrive with 10, buy the last 30.
        plan = plan_fuel_stops(stations((400, 3.0), (800, 5.0)), 1200, RANGE, MPG)
        self.assertEqual([round(float(p.gallons), 6) for p in plan.purchases], [40.0, 30.0])
        self.assertAlmostEqual(plan.total_cost, 40 * 3.0 + 30 * 5.0)

    def test_gap_longer_than_range_is_reported(self):
        with self.assertRaises(RouteNotFeasible) as ctx:
            plan_fuel_stops(stations((300, 3.0), (900, 3.0)), 1000, RANGE, MPG)
        self.assertEqual(ctx.exception.details["gap_starts_at_mile"], 300.0)

    def test_no_station_at_all_on_a_long_trip(self):
        with self.assertRaises(RouteNotFeasible):
            plan_fuel_stops([], 800, RANGE, MPG)

    def test_stop_penalty_removes_tiny_top_up(self):
        # Arrive at mile 480 with 2 gal. Station B (510) is 1 cent cheaper but 30 mi away.
        # Cheapest: buy 1 gal at 480, then 46 gal at 510 -> $141.01, 2 stops.
        # With a $5/stop penalty: buy 47 gal at 480 and finish -> $141.47, 1 stop.
        sts = stations((480, 3.01), (510, 3.00))
        cheapest = plan_fuel_stops(sts, 970, RANGE, MPG, stop_penalty=0)
        practical = plan_fuel_stops(sts, 970, RANGE, MPG, stop_penalty=5)
        self.assertEqual(len(cheapest.purchases), 2)
        self.assertAlmostEqual(cheapest.total_cost, 141.01)
        self.assertEqual(len(practical.purchases), 1)
        self.assertAlmostEqual(practical.total_cost, 141.47)


class AgainstIndependentSolvers(SimpleTestCase):
    def test_zero_penalty_matches_linear_programming_and_greedy(self):
        rng = random.Random(42)
        for _ in range(300):
            route = rng.uniform(600, 3000)
            sts = random_route(rng, rng.randint(5, 60), route)
            dp = plan_fuel_stops(sts, route, RANGE, MPG, stop_penalty=0)
            assert_plan_is_valid(self, dp, route)
            self.assertAlmostEqual(dp.total_cost, lp_optimum(sts, route), places=6)
            self.assertAlmostEqual(dp.total_cost, greedy_min_cost(sts, route, RANGE, MPG).total_cost, places=6)

    def test_positive_penalty_matches_brute_force(self):
        rng = random.Random(7)
        for _ in range(150):
            route = rng.uniform(600, 1400)
            sts = random_route(rng, rng.randint(3, 9), route)
            penalty = rng.choice([0.5, 2.0, 5.0, 15.0, 50.0])
            dp = plan_fuel_stops(sts, route, RANGE, MPG, stop_penalty=penalty)
            assert_plan_is_valid(self, dp, route)

            best = np.inf
            for r in range(1, len(sts) + 1):
                for subset in itertools.combinations(sts, r):
                    try:
                        plan = greedy_min_cost(list(subset), route, RANGE, MPG)
                    except RouteNotFeasible:
                        continue
                    best = min(best, objective(plan, penalty))
            self.assertAlmostEqual(objective(dp, penalty), best, places=6)

    def test_large_route_is_fast(self):
        import time

        rng = random.Random(1)
        sts = random_route(rng, 800, 2800)
        t0 = time.perf_counter()
        plan = plan_fuel_stops(sts, 2800, RANGE, MPG, stop_penalty=5)
        elapsed = time.perf_counter() - t0
        assert_plan_is_valid(self, plan, 2800)
        self.assertLess(elapsed, 1.0)
