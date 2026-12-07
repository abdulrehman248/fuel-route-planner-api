# Fuel Route Planner API

A Django REST API that takes a start and a finish location in the USA and returns:

- the driving route, as GeoJSON plus an interactive map page;
- cost-optimal fuel stops along the route, for a vehicle with a **500 mile range**;
- the **total fuel cost** at **10 miles per gallon**, using the supplied fuel price file.

**Free services, no API keys or sign-ups:** OSRM for routing and OpenStreetMap / Leaflet for the map. Geocoding uses US Census data offline, with Nominatim (OpenStreetMap) as a fallback.

| | |
|---|---|
| External calls per request | **1** for "City, ST" or coordinate inputs (the route). 2–3 only if free-text addresses need Nominatim. **0** when cached. |
| Response time | about 0.2–2 s on a cold request (almost all of it waiting on the free OSRM server); **under 20 ms** when cached. Our own computation takes about 20–80 ms. |
| Optimiser | Exact dynamic programme. Tests check it against a linear-programming solver and against brute force. |

---

## Quick start

Requires Python 3.12+ (developed on 3.13).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py load_stations     # imports the fuel CSV (offline, under 1 s)
python manage.py runserver
```

Then:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/route/ \
  -H "Content-Type: application/json" \
  -d '{"start": "Chicago, IL", "finish": "Houston, TX"}'
```

Open the `map_url` from the response in a browser to see the map.
A Postman collection is in [`postman/`](postman/fuel-route-planner.postman_collection.json).

Run the tests (offline, external services mocked): `python manage.py test routing`

---

## API

### `POST /api/v1/route/` (or `GET` with the same fields as query parameters)

| Field | Type | Description |
|---|---|---|
| `start`, `finish` | string or object | `"Chicago, IL"`, `"Austin, Texas"`, a street address, `"41.8781,-87.6298"`, or `{"lat": 41.8781, "lon": -87.6298}` |
| `include_geometry` | bool, default `true` | Include the route polyline (GeoJSON) in the JSON |
| `stop_penalty_usd` | number, default `5` | Cost of one stop for the optimiser (see below). `0` = absolute cheapest fuel |

Response (abbreviated, real output):

```json
{
  "start":  {"label": "Chicago, IL", "lat": 41.83705, "lon": -87.68494, "source": "geocoded_offline"},
  "finish": {"label": "Houston, TX", "lat": 29.78574, "lon": -95.38881, "source": "geocoded_offline"},
  "route":  {"distance_miles": 1083.1, "duration_hours": 19.82, "geometry": {"type": "LineString", "coordinates": [[-87.68, 41.84], "..."]}},
  "fuel_stops": [
    {"stop_number": 1, "name": "DEERFIELD TRAVEL CENTER", "address": "I-55, EXIT 8", "city": "Steele", "state": "MO",
     "price_per_gallon": 2.9757, "miles_from_start": 449.1, "fuel_on_arrival_gallons": 5.09,
     "gallons_purchased": 28.824, "cost": 85.77, "...": "..."},
    {"stop_number": 2, "name": "Quiktrip #7900", "city": "Texarkana", "state": "TX",
     "price_per_gallon": 2.8573, "miles_from_start": 788.2, "gallons_purchased": 29.487, "cost": 84.25, "...": "..."}
  ],
  "summary": {
    "total_fuel_cost": 170.02,
    "total_gallons_purchased": 58.311,
    "number_of_fuel_stops": 2,
    "trip_fuel_used_gallons": 108.31,
    "cheapest_possible_plan": {"total_fuel_cost": 169.18, "number_of_fuel_stops": 5}
  },
  "assumptions": {"vehicle_range_miles": 500, "miles_per_gallon": 10, "starts_with_full_tank": true, "stop_penalty_usd": 5, "...": "..."},
  "meta": {"cached": false, "external_api_calls": {"geocoding": 0, "routing": 1, "total": 1}, "computation_ms": 108.9},
  "map_url": "http://127.0.0.1:8000/api/v1/route/map/?start=Chicago%2C+IL&finish=Houston%2C+TX"
}
```

Errors use one format, `{"error": {"code", "message", "details"}}`:
`400` invalid input · `422` location not found, outside the USA, or route not feasible (a gap over 500 mi with no station) · `502` free routing/geocoding service unavailable.

### `GET /api/v1/route/map/?start=…&finish=…`

An interactive Leaflet map with the route, the numbered fuel stops (click for price, gallons and cost) and a summary panel. It uses the same cache as the JSON API, so opening `map_url` makes **no** additional external calls.

The base map uses OpenStreetMap tiles, with the page sending the `Referer` header that OSM's tile policy requires. On load, the page checks one OSM tile. If OSM refuses (it serves an "Access blocked" image with a 403 status to clients it rate-limits), the map switches to Esri World Street Map tiles, which also need no key.

---

## How it works

```
request ─► validate ─► locate start/finish ─► 1 × OSRM route ─► match stations to route ─► optimise ─► JSON + map
              │          (Census offline,        (cached)          (KD-tree, ~5 ms)          (DP, ~25 ms)
              │           Nominatim fallback)
              └─ whole result cached by input
```

### 1. Station data (offline, one time)

The price file has **no coordinates**, and its addresses look like `I-44, EXIT 283 & US-69`, which no geocoder can resolve reliably. I located each station at its **city's centroid**:

- **Cleaning:** 8,151 rows → **6,626 US stations**. 620 Canadian rows are dropped. 905 duplicate rows (the same OPIS ID listed with different prices) are merged into one station at the **average** price.
- **Geocoding the 3,813 (city, state) pairs** (`manage.py build_city_coordinates`), in tiers:
  1. a US Census Gazetteer place with the same name (3,563);
  2. the "X City" form (3; e.g. the CSV's "Johnson, KS" on US-160 is Johnson City);
  3. a Census county subdivision, i.e. a township (91);
  4. Nominatim for the rest (156).

  A name that appears more than once in a state, at points over 15 miles apart, counts as ambiguous and goes to Nominatim instead of being guessed. Hand-verified corrections live in `data/city_coordinate_overrides.csv`.
- **Validation:** I cross-checked a sample of 151 cities against Nominatim. They disagreed on 3: in 2 our point was the right one (e.g. Canton, MI, where Nominatim returned Canton, *Mississippi*), and the third (Colfax, NC) was fixed with an override.
- The results (`data/city_coordinates.csv`, `data/us_places.csv`) are **committed**, so `load_stations` runs offline and no geocoding ever happens in the request path.

### 2. Locating start and finish

`"City, ST"` / `"City, State"` inputs are resolved **offline** from the Census places table, in microseconds and with no external call. Coordinates skip geocoding entirely. Anything else (street addresses, landmarks, ambiguous names) goes to Nominatim, throttled to its 1 request/second policy and cached for 30 days.

### 3. Route: one OSRM call

A single request to the public OSRM server returns the full-resolution geometry, the distance and the duration. It's cached for 7 days.

### 4. Matching stations to the route

All stations are loaded once per process into numpy arrays. For each request:

- the route polyline is densified to one vertex every ≤ 0.5 mi, so long straight interstate segments don't hide stations;
- a KD-tree over the route vertices (on the unit sphere, so the distances are great-circle) finds each station's nearest point on the route;
- a station is **on the route** if it lies within **10 miles**. That margin allows for the city-centroid approximation, because truck stops sit at highway exits, not city centres;
- the nearest vertex also gives the station's **mile marker** along the route.

### 5. Choosing the fuel stops: an exact optimiser

**Objective:** minimise `fuel cost + stop_penalty × number of stops`, with a 50 gal tank (500 mi ÷ 10 mpg) that starts full.

- With `stop_penalty = 0` you get the cheapest possible fuel bill. On real routes, though, this suggests things like "buy 1.1 gal to reach a station 0.7¢ cheaper 11 miles on" (NY → LA: **16 stops**).
- The default **$5 per stop** (time and detour) gives **6 stops for +1.4% fuel cost** on NY → LA, and +$0.84 on Chicago → Houston. The response always reports the fuel-only optimum (`cheapest_possible_plan`) so the trade-off is visible, and a client can send `stop_penalty_usd: 0` to get it.

| Route | `stop_penalty_usd = 0` | default `$5` |
|---|---|---|
| New York → Los Angeles (2,810 mi) | 16 stops, $699.29 | 6 stops, $709.20 (+1.4%) |
| Chicago → Houston (1,083 mi) | 5 stops, $169.18 | 2 stops, $170.02 (+0.5%) |
| Seattle → Miami (3,303 mi) | 22 stops, $848.80 | 8 stops, $852.24 (+0.4%) |
| Denver → Atlanta (1,394 mi) | 11 stops, $259.46 | 3 stops, $259.98 (+0.2%) |

**Algorithm** (`routing/services/optimizer.py`): some optimal plan has every stop either *fill the tank* or *buy just enough to reach the next stop* (Khuller, Malekian & Mestre, *To Fill or not to Fill*, 2007). So on arrival at a stop the tank holds either **0** or **tank − fuel used since the previous fill-up**. That gives O(n²) states. A backward dynamic programme, vectorised with numpy, solves a cross-country route with about 450 candidate stations in about 25 ms. The plan is then rebuilt forward from the stored decisions.

**How the optimiser is verified** (`routing/tests/test_optimizer.py`):
- with no penalty, the DP's cost equals both a **linear-programming solver** (scipy HiGHS) and the classic **greedy algorithm**, on 300 random routes;
- with a penalty, it equals **brute force over every subset of stops**, on 150 random routes;
- every plan is simulated: the tank never goes below 0 or above capacity, and the truck reaches the finish;
- hand-computed cases, and gaps longer than 500 miles (reported as a `422`).

### 6. Speed and calls

- 1 external call for typical inputs. Each stage is cached separately (geocodes 30 days, routes 7 days, full plans 1 hour) in a file-based cache that survives restarts. The response reports `meta.external_api_calls` and `meta.cached`, so it's easy to check.
- Our own work per request: densify about 7 ms, KD-tree matching about 5–8 ms, optimiser about 10–30 ms (×2, including the reported fuel-only optimum).
- Money is computed with `Decimal`: each stop's cost is `round(gallons × price, 2)`, and the total is the exact sum of the stop costs.

---

## Assumptions

- The vehicle **starts with a full tank** (500 miles). `total_fuel_cost` is the fuel **bought along the route**; the starting tank isn't charged. Trips under 500 miles therefore need no stops and cost $0.
- Fuel can be bought in any amount, up to the 50 gal tank.
- A station's location is its city's centroid (the file has no coordinates). It counts as on the route within 10 miles, and the small detour isn't added to the distance.
- For stations listed several times at different prices, the average price is used.
- Only stations in the 50 states + DC are used (the file also has Canadian ones).
- The route is OSRM's fastest driving route. Fuel stops don't change the route.

## Known limitations

- Station positions are only accurate to the city: the supplied file has no coordinates.
- Coordinate inputs are checked against a USA bounding box, which also covers border areas of Canada and Mexico. Text inputs are restricted to the USA by the geocoder.
- The free public OSRM and Nominatim servers have no uptime guarantee. Failures return a clear `502`, and caching keeps repeated demos independent of them.

## Configuration

All settings can be overridden with environment variables (see `config/settings.py` → `FUEL_ROUTE`):
`VEHICLE_RANGE_MILES` (500), `VEHICLE_MPG` (10), `MAX_OFF_ROUTE_MILES` (10), `FUEL_STOP_PENALTY_USD` (5), `OSRM_BASE_URL`, `NOMINATIM_BASE_URL`, `HTTP_TIMEOUT_SECONDS`.
The public OSRM and Nominatim servers are free demo services with fair-use limits. For production, point the two URLs at self-hosted instances; no code changes are needed.

## Project layout

```
config/                      Django settings and URLs
routing/
  views.py                   API view + map view
  serializers.py             input validation (place text / "lat,lon" / {lat, lon})
  exceptions.py              domain errors -> consistent JSON errors
  models.py                  FuelStation
  services/
    planner.py               orchestration, caching, response building
    optimizer.py             exact fuel-stop DP (+ greedy reference)
    station_index.py         in-memory station arrays, KD-tree route matching
    clients.py               OSRM + Nominatim clients (cached, rate-limited)
    places.py                name normalisation, offline "City, ST" geocoder
    fuel_data.py             CSV cleaning / de-duplication
    geo.py                   vectorised geometry helpers
  management/commands/
    build_city_coordinates.py   one-time: Census Gazetteer + Nominatim -> data/*.csv
    load_stations.py            CSV + coordinates -> database
  templates/routing/map.html Leaflet map
  tests/                     optimiser proofs, API, matching, data tests
data/                        fuel price CSV (supplied) + generated coordinate files
postman/                     Postman collection
```
