"""Parsing and cleaning of the supplied fuel price CSV."""

import csv
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean

US_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH "
    "NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split()
)


@dataclass(frozen=True)
class StationRecord:
    opis_id: int
    name: str
    address: str
    city: str
    state: str
    rack_id: int | None
    retail_price: float  # averaged over duplicate rows
    price_samples: int


def clean_city(value: str) -> str:
    """Trim padding and collapse inner whitespace (the CSV pads some cities)."""
    return re.sub(r"\s+", " ", value).strip()


def read_stations(csv_path: Path) -> tuple[list[StationRecord], dict]:
    """Read the CSV, drop non-US rows, and merge duplicate station IDs.

    Returns the cleaned stations and a stats dict for reporting.
    """
    grouped: dict[int, list[dict]] = defaultdict(list)
    stats = {"rows": 0, "non_us_rows": 0, "invalid_rows": 0}

    with open(csv_path, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            stats["rows"] += 1
            state = row["State"].strip().upper()
            if state not in US_STATES:
                stats["non_us_rows"] += 1  # Canadian provinces are in the file
                continue
            try:
                opis_id = int(row["OPIS Truckstop ID"])
                price = float(row["Retail Price"])
            except (TypeError, ValueError):
                stats["invalid_rows"] += 1
                continue
            if price <= 0:
                stats["invalid_rows"] += 1
                continue
            row["_price"] = price
            row["_state"] = state
            grouped[opis_id].append(row)

    stations = []
    for opis_id, rows in grouped.items():
        first = rows[0]
        rack = first.get("Rack ID", "").strip()
        stations.append(
            StationRecord(
                opis_id=opis_id,
                name=first["Truckstop Name"].strip(),
                address=first["Address"].strip(),
                city=clean_city(first["City"]),
                state=first["_state"],
                rack_id=int(rack) if rack.isdigit() else None,
                retail_price=round(mean(r["_price"] for r in rows), 4),
                price_samples=len(rows),
            )
        )
    stats["unique_us_stations"] = len(stations)
    stats["duplicate_rows_merged"] = sum(len(r) - 1 for r in grouped.values())
    return stations, stats
