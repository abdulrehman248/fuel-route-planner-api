"""One-time, offline build of the coordinate data the app needs.

The supplied fuel CSV has no latitude/longitude, and its addresses
("I-44, EXIT 283 & US-69") cannot be geocoded reliably, so each station is
located at the centroid of its city. The (city, state) pairs are matched in tiers:

1. a US Census Gazetteer *place* (city, town, village, CDP) with the same name;
2. a place named "<city> City" (postal names drop it: the CSV's "Johnson, KS"
   on US-160 is Johnson City);
3. a Census *county subdivision* (township / New England town);
4. Nominatim for whatever is left, at 1 request/second.

A name that occurs more than once in a state, at points more than 15 miles
apart, is ambiguous: it goes to Nominatim instead of being guessed.
Hand-verified corrections in ``data/city_coordinate_overrides.csv`` are applied last.

Outputs, both committed to the repository so this never runs per request and
reviewers do not need to run it:

* ``data/city_coordinates.csv``: (state, city) -> lat/lon for every fuel CSV city;
* ``data/us_places.csv``: all unambiguous US places, used to geocode
  "City, ST" API inputs offline.
"""

import csv
import io
import zipfile

import requests
from django.conf import settings
from django.core.management.base import BaseCommand

from routing.services.clients import nominatim_search
from routing.services.fuel_data import read_stations
from routing.services.geo import is_in_usa
from routing.services.places import build_lookup, name_keys

_GAZETTEER = "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/"
PLACES_URL = _GAZETTEER + "2024_Gaz_place_national.zip"
SUBDIVISIONS_URL = _GAZETTEER + "2024_Gaz_cousubs_national.zip"


class Command(BaseCommand):
    help = "Build data/city_coordinates.csv and data/us_places.csv (Census Gazetteer + Nominatim fallback)."

    def add_arguments(self, parser):
        parser.add_argument("--no-nominatim", action="store_true", help="Skip the Nominatim fallback.")

    def handle(self, *args, **opts):
        cfg = settings.FUEL_ROUTE
        stations, _ = read_stations(cfg["FUEL_PRICES_CSV"])
        pairs = sorted({(s.state, s.city) for s in stations})
        self.stdout.write(f"{len(pairs)} distinct US (state, city) pairs in the fuel CSV")

        places = build_lookup(self._download(PLACES_URL))
        subdivisions = build_lookup(self._download(SUBDIVISIONS_URL))
        self._write_places(places, cfg["US_PLACES_CSV"])

        results, unmatched = {}, []
        tiers = {"place": 0, "place_city_suffix": 0, "county_subdivision": 0}
        for state, city in pairs:
            hit = self._match(state, city, places, subdivisions)
            if hit:
                lat, lon, tier = hit
                tiers[tier] += 1
                results[(state, city)] = (lat, lon, f"census_{tier}")
            else:
                unmatched.append((state, city))
        self.stdout.write(f"Gazetteer matches by tier: {tiers}; {len(unmatched)} left")

        if unmatched and not opts["no_nominatim"]:
            self.stdout.write(f"Geocoding {len(unmatched)} cities with Nominatim (~1/s)...")
            for state, city in list(unmatched):
                hit = self._nominatim(city, state)
                if hit:
                    results[(state, city)] = (*hit, "nominatim")
                    unmatched.remove((state, city))

        overrides_path = cfg["CITY_COORDINATES_CSV"].with_name("city_coordinate_overrides.csv")
        if overrides_path.exists():
            with open(overrides_path, encoding="utf-8", newline="") as fh:
                for r in csv.DictReader(fh):
                    key = (r["state"], r["city"])
                    if key in results or key in unmatched:
                        results[key] = (float(r["latitude"]), float(r["longitude"]), "manual_override")
                        if key in unmatched:
                            unmatched.remove(key)
            self.stdout.write(f"Applied manual overrides from {overrides_path.name}")

        out = cfg["CITY_COORDINATES_CSV"]
        with open(out, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["state", "city", "latitude", "longitude", "source"])
            for (state, city), (lat, lon, source) in sorted(results.items()):
                writer.writerow([state, city, f"{lat:.6f}", f"{lon:.6f}", source])

        self.stdout.write(self.style.SUCCESS(f"Wrote {len(results)} cities to {out}"))
        if unmatched:
            self.stdout.write(self.style.WARNING(f"Unresolved ({len(unmatched)}): {unmatched}"))

    @staticmethod
    def _match(state: str, city: str, places: dict, subdivisions: dict):
        """Most trustworthy tier first; an ambiguous name (None) stops the search."""
        keys = name_keys(city)
        for tier, table, candidates in (
            ("place", places, keys),
            ("place_city_suffix", places, name_keys(f"{city} City")),
            ("county_subdivision", subdivisions, keys),
        ):
            for key in candidates:
                if (state, key) in table:
                    point = table[(state, key)]
                    return (*point, tier) if point else None
        return None

    def _download(self, url: str):
        """Return (state, census_name, lat, lon) rows from a Gazetteer zip file."""
        self.stdout.write(f"Downloading {url.rsplit('/', 1)[-1]} ...")
        resp = requests.get(url, timeout=120)
        resp.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            text = zf.read(zf.namelist()[0]).decode("latin-1")
        rows = []
        for row in csv.DictReader(io.StringIO(text), delimiter="\t"):
            row = {k.strip(): (v or "").strip() for k, v in row.items()}
            rows.append((row["USPS"], row["NAME"], float(row["INTPTLAT"]), float(row["INTPTLONG"])))
        return rows

    def _write_places(self, places: dict, path):
        with open(path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["state", "key", "latitude", "longitude"])
            count = 0
            for (state, key), point in sorted(places.items()):
                if point:  # ambiguous names are left out, so they go to Nominatim
                    writer.writerow([state, key, f"{point[0]:.5f}", f"{point[1]:.5f}"])
                    count += 1
        self.stdout.write(f"Wrote {count} unambiguous place keys to {path.name}")

    def _nominatim(self, city: str, state: str):
        for params in (
            {"city": city, "state": state, "country": "us"},
            {"q": f"{city}, {state}, USA", "countrycodes": "us"},
        ):
            try:
                hits = nominatim_search(params)
            except Exception as exc:  # noqa: BLE001 - keep going, report at the end
                self.stdout.write(self.style.WARNING(f"  {city}, {state}: {exc}"))
                return None
            if hits:
                lat, lon = float(hits[0]["lat"]), float(hits[0]["lon"])
                if is_in_usa(lat, lon):
                    return lat, lon
        return None
