import re

from rest_framework import serializers

from .services.geo import is_in_usa

_COORD_RE = re.compile(r"^\s*(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


class LocationField(serializers.Field):
    """A US location given as any of:

    * free text:            "Chicago, IL" or "1600 Pennsylvania Ave, Washington DC"
    * "lat,lon" string:     "41.8781,-87.6298"
    * object:               {"lat": 41.8781, "lon": -87.6298}

    Coordinates become a ``(lat, lon)`` tuple (no geocoding call needed);
    text stays a string and is geocoded later.
    """

    default_error_messages = {
        "invalid": 'Expected a place name, a "lat,lon" string, or an object {{"lat": .., "lon": ..}}.',
        "outside_usa": "Coordinates ({lat}, {lon}) are outside the USA.",
        "out_of_range": "Latitude must be within [-90, 90] and longitude within [-180, 180].",
        "too_long": "Location text must be at most 200 characters.",
    }

    def to_internal_value(self, data):
        if isinstance(data, dict):
            try:
                lat = float(data["lat"])
                lon = float(data.get("lon", data.get("lng")))
            except (KeyError, TypeError, ValueError):
                self.fail("invalid")
            return self._validate_coords(lat, lon)

        if isinstance(data, str):
            text = data.strip()
            if not text:
                self.fail("invalid")
            if len(text) > 200:
                self.fail("too_long")
            match = _COORD_RE.match(text)
            if match:
                return self._validate_coords(float(match.group(1)), float(match.group(2)))
            return text

        self.fail("invalid")

    def _validate_coords(self, lat: float, lon: float):
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            self.fail("out_of_range")
        if not is_in_usa(lat, lon):
            self.fail("outside_usa", lat=lat, lon=lon)
        return (lat, lon)

    def to_representation(self, value):
        return f"{value[0]},{value[1]}" if isinstance(value, tuple) else value


class RouteRequestSerializer(serializers.Serializer):
    start = LocationField()
    finish = LocationField()
    include_geometry = serializers.BooleanField(default=True, required=False)
    stop_penalty_usd = serializers.FloatField(
        required=False,
        min_value=0,
        max_value=1000,
        help_text="Cost per fuel stop used by the optimiser (default from settings; 0 = cheapest plan).",
    )

    def validate(self, attrs):
        if attrs["start"] == attrs["finish"]:
            raise serializers.ValidationError("Start and finish must be different locations.")
        return attrs
