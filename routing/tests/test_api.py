"""API, station matching and data-loading tests. External services are mocked."""

import tempfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

import numpy as np
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from routing.exceptions import UpstreamServiceError
from routing.models import FuelStation
from routing.services import clients, geo
from routing.services.fuel_data import read_stations
from routing.services.places import lookup_city_state, name_keys
from routing.services.station_index import get_station_index, match_stations_to_route, prepare_route, reset_station_index

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "tests"}}

# A synthetic straight route along the 40th parallel, from 80°W to 100°W (about 1,060 miles).
ROUTE_COORDS = [[-80.0, 40.0], [-100.0, 40.0]]
_lat, _lon = geo.densify(np.array([40.0, 40.0]), np.array([-80.0, -100.0]), 0.5)
ROUTE_MILES = float(geo.cumulative_miles(_lat, _lon)[-1])
MILES_PER_DEG = ROUTE_MILES / 20


def lon_at_mile(mile: float) -> float:
    return -80.0 - mile / MILES_PER_DEG


def fake_route(start, finish, counter):
    counter.routing += 1
    return clients.Route(coordinates=ROUTE_COORDS, distance_miles=ROUTE_MILES, duration_hours=16.0)


@override_settings(CACHES=LOCMEM)
class RouteApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def station(opis, mile, price, lat_offset=0.0, city="Town"):
            return FuelStation(
                opis_id=opis, name=f"STATION {opis}", address=f"I-99 EXIT {opis}", city=city, state="OH",
                retail_price=Decimal(str(price)), latitude=40.0 + lat_offset, longitude=lon_at_mile(mile),
            )

        FuelStation.objects.bulk_create(
            [
                station(1, 300, 3.50),
                station(2, 450, 3.10),
                station(3, 700, 3.40),
                station(4, 900, 2.90),
                station(5, 500, 1.00, lat_offset=1.0),  # very cheap but ~69 miles off the route: must be ignored
            ]
        )

    def setUp(self):
        cache.clear()
        reset_station_index()
        self.client = APIClient()
        patcher = mock.patch("routing.services.clients.fetch_route", side_effect=fake_route)
        self.fetch_route = patcher.start()
        self.addCleanup(patcher.stop)
        # Fail loudly if anything tries to reach Nominatim in these tests.
        nominatim = mock.patch("routing.services.clients.nominatim_search", side_effect=AssertionError("network"))
        nominatim.start()
        self.addCleanup(nominatim.stop)

    def post(self, body):
        return self.client.post("/api/v1/route/", body, format="json")

    def test_plan_is_consistent_and_uses_one_routing_call(self):
        resp = self.post({"start": "40.0,-80.0", "finish": {"lat": 40.0, "lon": -100.0}})
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()

        self.assertEqual(data["meta"]["external_api_calls"], {"geocoding": 0, "routing": 1, "total": 1})
        self.assertEqual(self.fetch_route.call_count, 1)
        stops = data["fuel_stops"]
        self.assertTrue(stops)
        self.assertNotIn(5, [s["station_id"] for s in stops], "off-route station must not be used")

        # Money adds up: each stop is gallons x price, and the total is the sum of the stops.
        for s in stops:
            self.assertAlmostEqual(s["cost"], round(s["gallons_purchased"] * s["price_per_gallon"], 2), places=2)
        self.assertAlmostEqual(data["summary"]["total_fuel_cost"], round(sum(s["cost"] for s in stops), 2), places=2)
        # Starting full (50 gal), the trip needs distance/10 - 50 gallons bought along the way.
        expected_gallons = ROUTE_MILES / 10 - 50
        self.assertAlmostEqual(data["summary"]["total_gallons_purchased"], expected_gallons, delta=0.01)
        # The cheap station at mile 900 should supply the bulk, the pricey one at 300 nothing.
        self.assertNotIn(1, [s["station_id"] for s in stops])
        self.assertIn(4, [s["station_id"] for s in stops])
        self.assertEqual(data["route"]["geometry"]["type"], "LineString")
        self.assertIn("/api/v1/route/map/?start=40.0%2C-80.0", data["map_url"])

    def test_repeat_request_is_served_from_cache(self):
        body = {"start": "40.0,-80.0", "finish": "40.0,-100.0"}
        self.post(body)
        resp = self.post(body)
        self.assertTrue(resp.json()["meta"]["cached"])
        self.assertEqual(resp.json()["meta"]["external_api_calls"]["total"], 0)
        self.assertEqual(self.fetch_route.call_count, 1)

    def test_city_state_inputs_are_geocoded_offline(self):
        resp = self.post({"start": "Columbus, OH", "finish": "Denver, Colorado", "include_geometry": False})
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["start"]["source"], "geocoded_offline")
        self.assertEqual(data["finish"]["source"], "geocoded_offline")
        self.assertEqual(data["meta"]["external_api_calls"]["geocoding"], 0)
        self.assertIsNone(data["route"]["geometry"])

    def test_get_with_query_params(self):
        resp = self.client.get("/api/v1/route/", {"start": "40.0,-80.0", "finish": "40.0,-100.0", "stop_penalty_usd": 0})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["assumptions"]["stop_penalty_usd"], 0)

    def test_validation_errors(self):
        cases = [
            ({"start": "40.0,-80.0"}, "finish"),
            ({"start": "48.85,2.35", "finish": "40.0,-100.0"}, "start"),  # Paris
            ({"start": {"lat": "x"}, "finish": "40.0,-100.0"}, "start"),
            ({"start": "40.0,-80.0", "finish": "40.0,-80.0"}, "non_field_errors"),
            ({"start": "40.0,-80.0", "finish": "40.0,-100.0", "stop_penalty_usd": -5}, "stop_penalty_usd"),
        ]
        for body, field in cases:
            with self.subTest(body=body):
                resp = self.post(body)
                self.assertEqual(resp.status_code, 400)
                self.assertIn(field, resp.json()["error"]["details"])

    def test_unreachable_upstream_returns_502(self):
        self.fetch_route.side_effect = UpstreamServiceError("down")
        resp = self.post({"start": "40.0,-80.0", "finish": "40.0,-100.0"})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()["error"]["code"], "upstream_service_error")

    def test_route_with_a_gap_longer_than_range_returns_422(self):
        FuelStation.objects.filter(opis_id__in=[2, 3]).delete()  # leaves 300 -> 900: a 600 mile gap
        reset_station_index()
        resp = self.post({"start": "40.0,-80.0", "finish": "40.0,-100.0"})
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(resp.json()["error"]["code"], "route_not_feasible")

    def test_map_page_renders(self):
        resp = self.client.get("/api/v1/route/map/", {"start": "40.0,-80.0", "finish": "40.0,-100.0"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "leaflet")
        self.assertContains(resp, 'id="plan-data"')


@override_settings(CACHES=LOCMEM)
class StationMatchingTests(TestCase):
    def test_matches_with_mile_marker_and_distance(self):
        FuelStation.objects.bulk_create(
            [
                FuelStation(opis_id=1, name="A", address="", city="X", state="OH", retail_price=3, latitude=40.0, longitude=lon_at_mile(250)),
                FuelStation(opis_id=2, name="B", address="", city="X", state="OH", retail_price=3, latitude=40.1, longitude=lon_at_mile(600)),
                FuelStation(opis_id=3, name="C", address="", city="X", state="OH", retail_price=3, latitude=40.5, longitude=lon_at_mile(600)),
            ]
        )
        reset_station_index()
        matches = {m.station_id: m for m in match_stations_to_route(prepare_route(ROUTE_COORDS, ROUTE_MILES), get_station_index(), 10)}
        by_opis = {FuelStation.objects.get(pk=pk).opis_id: m for pk, m in matches.items()}
        self.assertEqual(set(by_opis), {1, 2})  # C is ~35 miles off the route
        self.assertAlmostEqual(by_opis[1].mile, 250, delta=1)
        self.assertAlmostEqual(by_opis[2].mile, 600, delta=1)
        self.assertAlmostEqual(by_opis[2].off_route_miles, 6.9, delta=0.2)  # 0.1° of latitude


class FuelDataTests(SimpleTestCase):
    def test_dedupes_ids_averages_prices_and_drops_non_us(self):
        csv_text = (
            "OPIS Truckstop ID,Truckstop Name,Address,City,State,Rack ID,Retail Price\n"
            "1,A,I-1,Springfield   ,IL,10,3.00\n"
            "1,A,I-1,Springfield   ,IL,10,3.50\n"
            "2,B,HWY-2,Toronto,ON,11,4.00\n"
            "3,C,I-3,Austin,TX,12,not-a-price\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prices.csv"
            path.write_text(csv_text)
            stations, stats = read_stations(path)
        self.assertEqual(len(stations), 1)
        self.assertEqual(stations[0].city, "Springfield")
        self.assertAlmostEqual(stations[0].retail_price, 3.25)
        self.assertEqual(stats["non_us_rows"], 1)
        self.assertEqual(stats["invalid_rows"], 1)
        self.assertEqual(stats["duplicate_rows_merged"], 1)


class PlacesTests(SimpleTestCase):
    def test_name_normalisation(self):
        self.assertIn("mccalla", name_keys("Mc Calla"))
        self.assertEqual(name_keys("Saint Johns")[0], name_keys("St. Johns")[0])
        self.assertIn("lake city", name_keys("Lake City city", strip_suffix=True))
        self.assertIn("lake city", name_keys("Lake City"))  # never shortened to "lake"
        self.assertIn("nashville", name_keys("Nashville-Davidson metropolitan government (balance)", strip_suffix=True))

    def test_offline_city_state_lookup(self):
        lat, lon, _ = lookup_city_state("Chicago, IL")
        self.assertAlmostEqual(lat, 41.84, delta=0.1)
        self.assertAlmostEqual(lon, -87.68, delta=0.1)
        self.assertIsNotNone(lookup_city_state("houston, texas"))
        self.assertIsNotNone(lookup_city_state("St. Louis, MO, USA"))
        self.assertIsNone(lookup_city_state("1600 Pennsylvania Ave NW, Washington, DC"))
        self.assertIsNone(lookup_city_state("Paris, France"))
