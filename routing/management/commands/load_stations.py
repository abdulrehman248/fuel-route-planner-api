"""Load the fuel price CSV into the database, joined with the city coordinates.

Fully offline and idempotent: it reads the supplied CSV and the committed
``data/city_coordinates.csv`` (produced by ``build_city_coordinates``), then
replaces the FuelStation table in a single transaction.
"""

import csv
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from routing.models import FuelStation
from routing.services.fuel_data import read_stations
from routing.services.station_index import reset_station_index


class Command(BaseCommand):
    help = "Import fuel stations (deduplicated, US only, geolocated) into the database."

    def add_arguments(self, parser):
        parser.add_argument("--csv", help="Path to the fuel prices CSV (defaults to the bundled file).")

    def handle(self, *args, **opts):
        cfg = settings.FUEL_ROUTE
        csv_path = opts["csv"] or cfg["FUEL_PRICES_CSV"]
        coords_path = cfg["CITY_COORDINATES_CSV"]
        if not coords_path.exists():
            raise CommandError(f"{coords_path} not found. Run `python manage.py build_city_coordinates` first.")

        with open(coords_path, encoding="utf-8", newline="") as fh:
            coords = {(r["state"], r["city"]): (float(r["latitude"]), float(r["longitude"])) for r in csv.DictReader(fh)}

        stations, stats = read_stations(csv_path)
        objects, unlocated = [], []
        for s in stations:
            point = coords.get((s.state, s.city))
            if point is None:
                unlocated.append(f"{s.city}, {s.state}")
                continue
            objects.append(
                FuelStation(
                    opis_id=s.opis_id,
                    name=s.name,
                    address=s.address,
                    city=s.city,
                    state=s.state,
                    rack_id=s.rack_id,
                    retail_price=Decimal(str(s.retail_price)),
                    latitude=point[0],
                    longitude=point[1],
                )
            )

        with transaction.atomic():
            FuelStation.objects.all().delete()
            FuelStation.objects.bulk_create(objects, batch_size=1000)
        reset_station_index()

        self.stdout.write(
            f"CSV rows: {stats['rows']} | non-US rows skipped: {stats['non_us_rows']} | "
            f"invalid rows: {stats['invalid_rows']} | duplicate rows merged: {stats['duplicate_rows_merged']}"
        )
        if unlocated:
            self.stdout.write(self.style.WARNING(f"{len(unlocated)} stations without coordinates skipped: {sorted(set(unlocated))}"))
        self.stdout.write(self.style.SUCCESS(f"Loaded {len(objects)} fuel stations."))
