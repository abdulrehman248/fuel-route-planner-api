"""US place names: normalisation and an offline "City, ST" geocoder.

Built from the US Census Bureau Gazetteer (public domain). Used in two places:

* ``build_city_coordinates`` matches every city in the fuel CSV to a point;
* request handling resolves inputs like "Chicago, IL" or "Austin, Texas"
  locally, so the common case needs no external geocoding call. Anything
  else (street addresses, landmarks, ambiguous names) still goes to Nominatim.
"""

import csv
import re
import threading

from django.conf import settings

from .geo import haversine_miles

AMBIGUITY_MILES = 15

STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "district of columbia": "DC",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL",
    "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA",
    "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
    "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}
STATE_CODES = frozenset(STATE_NAMES.values())

_SUFFIX = re.compile(
    r"\s+(city and borough|consolidated government.*|unified government.*|metropolitan government.*|"
    r"urban county|charter township|city|town|village|borough|cdp|township|municipality|plantation|"
    r"ccd|gore|grant|location|purchase|unorganized territory|corporation)$"
)
_ABBREVIATIONS = {
    "saint": "st", "ste": "st", "sainte": "st", "fort": "ft", "mount": "mt",
    "north": "n", "south": "s", "east": "e", "west": "w",
}


def name_keys(name: str, strip_suffix: bool = False) -> list[str]:
    """Normalised lookup keys for a place name, most specific first.

    "Mc Calla" and "McCalla", "Saint Johns" and "St. Johns",
    "Nashville-Davidson metropolitan government (balance)" and "Nashville" all
    end up sharing a key. ``strip_suffix`` removes the legal-status word that
    Census names carry ("Lake City city" -> "lake city"). It is applied once,
    and only to Census names, so a city like "Lake City" is never shortened to "lake".
    """
    s = name.lower().replace("&", " and ")
    s = re.sub(r"\(.*?\)", "", s).strip()
    if strip_suffix:
        s = _SUFFIX.sub("", s).strip()
    variants = [s]
    if "-" in s or "/" in s:
        variants.append(re.split(r"[-/]", s)[0])  # consolidated city names
    keys = []
    for v in variants:
        words = re.sub(r"[.'`,\-/]", " ", v).split()
        spaced = " ".join(_ABBREVIATIONS.get(w, w) for w in words)
        keys += [spaced, spaced.replace(" ", "")]
    return list(dict.fromkeys(k for k in keys if k))


def build_lookup(rows) -> dict:
    """(state, key) -> (lat, lon), or None when the name is ambiguous in that state.

    ``rows`` yields (state, census_name, lat, lon).
    """
    candidates: dict[tuple, list] = {}
    for state, name, lat, lon in rows:
        for key in name_keys(name, strip_suffix=True):
            candidates.setdefault((state, key), []).append((lat, lon))
    table = {}
    for key, points in candidates.items():
        lat0, lon0 = points[0]
        unique = all(haversine_miles(lat0, lon0, lat, lon) <= AMBIGUITY_MILES for lat, lon in points[1:])
        table[key] = points[0] if unique else None
    return table


# ---------------------------------------------------------------------------
# Offline geocoder for "City, ST" inputs
# ---------------------------------------------------------------------------
_places: dict | None = None
_lock = threading.Lock()


def _load_places() -> dict:
    """Load data/us_places.csv: precomputed (state, key) -> point, ambiguous names already removed."""
    global _places
    if _places is None:
        with _lock:
            if _places is None:
                path = settings.FUEL_ROUTE["US_PLACES_CSV"]
                table = {}
                if path.exists():
                    with open(path, encoding="utf-8", newline="") as fh:
                        for r in csv.DictReader(fh):
                            table[(r["state"], r["key"])] = (float(r["latitude"]), float(r["longitude"]))
                _places = table
    return _places


_CITY_STATE = re.compile(r"^\s*(?P<city>[^,]+?)\s*,\s*(?P<state>[A-Za-z .]+?)\s*(?:,\s*(?:usa|us|united states))?\s*$", re.I)


def lookup_city_state(query: str):
    """Resolve "City, ST" / "City, State" locally. Returns (lat, lon, label) or None."""
    match = _CITY_STATE.match(query)
    if not match:
        return None
    state_raw = match["state"].strip().replace(".", "").lower()
    state = state_raw.upper() if state_raw.upper() in STATE_CODES else STATE_NAMES.get(state_raw)
    if not state:
        return None
    places = _load_places()
    for key in name_keys(match["city"]):
        point = places.get((state, key))
        if point:
            return point[0], point[1], f"{match['city'].strip()}, {state}"
    return None  # unknown or ambiguous: the caller falls back to Nominatim
