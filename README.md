# Spotter AI — FuelSeek Route Fuel Optimization API

> A production-grade, **FuelSeek-inspired commercial freight fuel optimizer** built with **Django 6.1.4**, **DRF 3.18.3**, and **drf-spectacular 0.30.0** on **Python 3.14**.

Given any two locations in the contiguous United States, this API fetches **one** truck-aware route (Valhalla commercial `truck` costing with automatic OSRM circuit-breaker fallback), queries **6,626 deduplicated, 100%-pre-geocoded OPIS truckstops** via a unit-sphere `scipy.spatial.cKDTree`, and solves for the **provably minimum-cost refueling plan** for a 500-mile tank at 10 MPG (configurable) — returning machine-ready **GeoJSON**, a **shareable interactive Leaflet route map**, cost-per-mile (CPM), savings vs. corridor average, and IFTA-style state mileage estimates.

---

## Architecture

```mermaid
flowchart LR
    Client["Postman / TMS / Browser"] --> DRF["Django 6.1.4 + DRF 3.18.3"]
    DRF --> Geo["Local US Geocoder (46,292 places, 0 calls)"]
    Geo --> OptCache{"Response Cache (LocMem / Redis)"}
    OptCache -- "HIT (0 calls, <10ms)" --> DRF
    OptCache -- "MISS" --> Router["Single-Call Router (Valhalla truck → OSRM fallback)"]
    Router --> RouteCache[("RouteCache DB + Cache")]
    Router --> Spatial["SciPy 3D ECEF cKDTree Corridor Index"]
    Spatial --> Solver["Exact Fuel Solver (optimal partial-fill / full_tank DP)"]
    Solver --> Render["GeoJSON Builder + Standalone Leaflet Map"]
    Render --> DB[("OptimizationRecord DB")]
    Render --> DRF
```

### Key Engineering Decisions
| Concern | Choice | Why |
|---|---|---|
| **Routing Provider** | **Valhalla FOSSGIS** (`costing: "truck"`, `units: "miles"`, `polyline6`) + **OSRM** fallback (`>850 mi` great-circle fast path) | Commercial truck costing with **no API key**, **1 HTTP call** returns full distance, duration, and geometry. Routes `>850 mi` great-circle directly via OSRM when using the public Valhalla demo host (which caps `truck` distance), preserving **1 cold external call** even coast-to-coast. |
| **Geocoding** | Pre-built offline **46,292-place** US dataset (`Census 2024 Places + County Subdivisions + verified Nominatim`) | **0 external calls** for US cities and **0 runtime geocoding calls** per truckstop. Optional cached Census/Nominatim fallback only for raw street addresses. |
| **Spatial Search** | Unit-sphere **3D ECEF `scipy.spatial.cKDTree`** + tangent-plane segment projection | Zero projection distortion, sub-few-millisecond corridor lookups even across 3,000-mile routes, accurate `milepost_miles` and round-trip `detour_miles`. |
| **Caching** | Two-tier (`LocMemCache` or `REDIS_URL` + persistent `RouteCache` SQL table) | Repeat queries return in single-digit ms with `X-Cache-Status: HIT` and `X-External-Calls: 0`. |
| **Observability** | `X-Response-Time-Ms`, `X-Cache-Status`, `X-External-Calls`, `X-Routing-Provider` + `/api/v1/health/` | Every response exposes exact latency, provider, and external call counts directly in headers and `meta`. |

---

## Quick Start

### Local Development (`uv` + Python 3.14)

```bash
# 1. Install dependencies into .venv
uv sync

# 2. Apply migrations & load the pre-geocoded US dataset (idempotent)
uv run python manage.py migrate
uv run python manage.py load_fuel_data

# 3. Run the development server
uv run python manage.py runserver 0.0.0.0:8000
```

Open:
- **Interactive Route Explorer (FuelSeek UI):** [http://127.0.0.1:8000/](http://127.0.0.1:8000/)
- **Swagger / OpenAPI Docs:** [http://127.0.0.1:8000/api/docs/](http://127.0.0.1:8000/api/docs/)
- **ReDoc:** [http://127.0.0.1:8000/api/redoc/](http://127.0.0.1:8000/api/redoc/)
- **Health & Dataset Telemetry:** [http://127.0.0.1:8000/api/v1/health/](http://127.0.0.1:8000/api/v1/health/)

### Tests & Linting

```bash
uv run pytest -v                 # Full offline unit + DRF integration suite (93 tests)
uv run ruff check .              # Lint check
uv run python manage.py check  # Django system check
uv run python manage.py spectacular --validate  # OpenAPI 3 schema validation
```

### Docker Compose (API + Optional Redis)

```bash
cp .env.example .env
docker compose up --build
```

The container automatically runs migrations, idempotently loads `stations_geocoded.csv` + `us_cities.csv.gz`, collects static assets with WhiteNoise, and serves via Gunicorn backed by Redis caching.

---

## API Reference

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/` | Spotter FuelSeek-inspired split-pane **Route Explorer UI** (presets, solver toggle, live map, stop ledger, IFTA bar, raw JSON modal) |
| `POST` | `/api/v1/route/optimize/` | Compute minimum-cost fuel plan (accepts city strings, street addresses, or `{lat, lon, label?}` dicts) |
| `GET` | `/api/v1/route/optimize/` | Query-param alias (`?start=Dallas,%20TX&finish=Atlanta,%20GA&refill_strategy=optimal`) |
| `GET` | `/api/v1/maps/<route_id>/` | Standalone shareable **interactive Leaflet map** with price-pill markers & floating summary card |
| `GET` | `/api/v1/stations/` | Paginated, filterable station directory (`state`, `brand`, `city`, `q`, `geocode_precision`, `country`, `ordering`) |
| `GET` | `/api/v1/health/` | DB readiness, station/city counts, geocode precision breakdown, routing provider & cache config |
| `GET` | `/api/schema/` · `/api/docs/` · `/api/redoc/` | OpenAPI 3 schema, Swagger UI, and ReDoc via `drf-spectacular 0.30.0` |

### Sample Request (`POST /api/v1/route/optimize/`)

```json
{
  "start": "Dallas, TX",
  "finish": "Atlanta, GA",
  "options": {
    "max_range_miles": 500,
    "mpg": 10,
    "initial_fuel_pct": 100,
    "reserve_miles": 0,
    "corridor_miles": 5,
    "refill_strategy": "optimal",
    "vehicle_profile": "truck_default",
    "include_geojson": true
  }
}
```

### Sample Response (abbreviated)

```json
{
  "route_id": "a1b2c3d4e5f6",
  "route": {
    "distance_miles": 781.4,
    "duration_minutes": 694.0,
    "provider": "valhalla",
    "encoded_polyline": "...",
    "start": { "lat": 32.7767, "lon": -96.797, "label": "Dallas, TX" },
    "finish": { "lat": 33.749, "lon": -84.388, "label": "Atlanta, GA" },
    "bbox": [-96.797, 32.364, -84.388, 33.749]
  },
  "fuel_plan": {
    "stop_count": 1,
    "refill_strategy": "optimal",
    "corridor_miles_used": 5.0,
    "total_gallons_purchased": 28.14,
    "total_fuel_consumed_gal": 78.14,
    "total_fuel_cost_usd": 83.27,
    "estimated_trip_fuel_cost_usd": 243.5,
    "fuel_cost_per_mile_usd": 0.312,
    "weighted_avg_price_per_gallon": 2.959,
    "baseline_comparison": {
      "corridor_avg_price": 3.15,
      "naive_cost_usd": 88.64,
      "savings_usd": 5.37,
      "savings_pct": 6.1
    },
    "stops": [
      {
        "stop_order": 1,
        "opis_id": 101,
        "name": "LOVES TRAVEL STOP #412",
        "brand": "Love's",
        "city": "Monroe",
        "state": "LA",
        "interstate": "I-20",
        "exit_number": "120",
        "milepost_miles": 295.2,
        "detour_miles": 0.4,
        "price_per_gallon": 2.959,
        "gallons_purchased": 28.14,
        "stop_cost_usd": 83.27,
        "fuel_before_gal": 20.48,
        "fuel_after_gal": 48.62,
        "range_after_miles": 486.2,
        "geocode_precision": "city_centroid"
      }
    ]
  },
  "ifta_summary": {
    "states_crossed": [
      { "state": "TX", "estimated_miles": 180.0, "pct_of_route": 23.0 },
      { "state": "LA", "estimated_miles": 200.0, "pct_of_route": 25.6 }
    ]
  },
  "map": {
    "interactive_url": "/api/v1/maps/a1b2c3d4e5f6/",
    "geojson": { "type": "FeatureCollection", "features": ["..."] }
  },
  "meta": {
    "external_api_calls": 1,
    "cache_hit": false,
    "latency_ms": { "total": 128.5, "geocode": 0.4, "routing": 118.2, "corridor": 2.1, "optimize": 0.3 }
  }
}
```

### Error Responses
| HTTP Status | `code` | Trigger |
|---|---|---|
| `400` | `validation_error` | Missing/malformed fields, invalid numeric bounds, `reserve_miles >= max_range_miles` |
| `400` | `invalid_location` | Unrecognized place string or non-numeric coordinates |
| `400` | `out_of_coverage` | Outside contiguous USA bounding box (e.g. `Honolulu, HI`, `Anchorage, AK`, Canada) |
| `422` | `no_feasible_route` | Unreachable gap exceeds `max_range_miles` even after corridor auto-widening (`[5, 10, 20, 35]` mi) |
| `502` | `routing_provider_error` | Both Valhalla and OSRM unavailable or timed out |

---

## Optimization Math & Assumptions

Let effective range be $R_{\text{eff}} = \text{max\_range\_miles} - \text{reserve\_miles}$ and tank capacity $C = \text{max\_range\_miles} / \text{mpg}$.
Driving between station $i$ and station $j$ accounts honestly for round-trip highway detours:

$$d(i, j) = (m_j - m_i) + \frac{\text{detour}_i}{2} + \frac{\text{detour}_j}{2}$$

1. **`refill_strategy: "optimal"` (default — provably globally minimum-cost partial fills):**
   - At current station $i$ (price $p_i$, fuel $f$), inspect all reachable stations $j$ within $R_{\text{eff}}$ that pass a backward reachability check.
   - If a strictly cheaper reachable station $k$ ($p_k < p_i$) exists, buy **just enough** fuel to reach the *first* such cheaper station (keeping reserve buffer).
   - Otherwise, if the destination is reachable, buy **just enough** to reach the destination; else fill to full tank $C$ and advance to the cheapest reachable station ahead.
2. **`refill_strategy: "full_tank"` (exact 1D Dynamic Programming):**
   - Minimizes total cost under the operational constraint of filling to **100%** at every stop — fewer stops for OTR driver convenience.
3. **Transparent Cost & Savings Framing:**
   - `total_fuel_cost_usd`: **actual dollars purchased en route** (equals `$0.00` for direct trips $\le$ starting range, e.g., Austin → Houston).
   - `estimated_trip_fuel_cost_usd`: **full trip fuel consumption cost** (never confused with en-route purchases).
   - `baseline_comparison`: compares purchased gallons against the **corridor average price** (apples-to-apples — never artificially inflated by starting-tank fuel).

---

## Data Quality & ETL Engineering

A full profile of `fuel-prices-for-be-assessment.csv` uncovered critical data defects resolved deterministically by [`apps/routing/services/csv_etl.py`](apps/routing/services/csv_etl.py) and [`scripts/build_offline_geodata.py`](scripts/build_offline_geodata.py):

| Metric | Count | Handling |
|---|---|---|
| Raw CSV rows | **8,151** | UTF-8 CRLF, 7 columns |
| Canadian rows excluded | **620** | 9 provinces (`ON`, `AB`, `BC`, `MB`, `SK`, `YT`, `QC`, `NS`, `NB`) excluded from US routing |
| US raw rows | **7,531** | 48 contiguous US states (0 `AK`, `HI`, `DC` rows in source CSV) |
| Duplicate OPIS rows collapsed | **905** | 100% shared identical address/city/state/rack; merged by **longest descriptive name** + **median** price (preserving `min`, `mean`, `max`, `quote_count`, `is_rolling_avg`) |
| **Unique US stations loaded** | **6,626** | **100.0% geocoded (`0` unresolved, `0` nulls)** within contiguous US bounds |
| Offline place gazetteer | **46,292** | `census=31,266`, `census_cousub=14,889`, state-verified `nominatim=137` (`apps/routing/data/us_cities.csv.gz`, 852 KB) |
| Anomalies repaired | **1,145** | **1,143** whitespace-padded/40-char fixed-width cities (eliminated 382 phantom cities), **1** mojibake name (`OPIS 71108`: `Stuckeyâ€™s` → `Stuckey's`), **1** corrupt address (`OPIS 70745`: `","` → `""`) |

### Honest Transparency & Known Data Limitations
- **California sparsity:** The provided CSV contains only **8 unique OPIS stations in CA** (all in Imperial/Coachella Valley — 0 in LA/Bay Area/Sacramento). With a full 500-mile starting tank, LA-origin routes cleanly reach AZ/NV stations; auto-widening handles sparse Mountain West legs gracefully.
- **Geocode precision:** All 6,626 US stations are currently resolved at **`city_centroid`** precision (~2–8 mi typical accuracy) so builds run offline and fast with zero Overpass flakiness. Highway `interstate` and `exit_number` columns are already parsed and stored in the DB, and `scripts/build_offline_geodata.py` supports optional exit-level enrichment (`geocode_precision="exit"`) when Overpass is available.

---

## Performance Benchmarks

Verified live against real external routing APIs (`valhalla1.openstreetmap.de` & `router.project-osrm.org`) with `db.sqlite3` populated (**6,626 US stations**, **46,292 US places**) and a completely empty `RouteCache` / `LocMemCache` prior to cold runs:

| Corridor | Distance (mi) | Provider | Stops | Fuel Bought ($) | Est. Trip Fuel ($) | Cost / Mile (trip) | Savings vs Avg | Cold API / HTTP (ms) | Warm API / HTTP (ms) | Ext Calls (Cold / Warm) |
|---|---:|---|---:|---:|---:|---:|---|---:|---:|---:|
| **Los Angeles, CA → New York, NY** (`optimal`) | 2,810.70 | `osrm` | 14 | $722.14 | $874.89 | $0.3113 | $87.41 (10.80%) | 3,330.4 / 3,740.3 | 4.2 / 37.1 | **1** / **0** |
| **Dallas, TX → Chicago, IL** (`optimal`) | 958.65 | `valhalla` | 4 | $136.63 | $282.78 | $0.2950 | $17.86 (11.56%) | 1,660.8 / 1,677.1 | 2.0 / 19.6 | **1** / **0** |
| **Dallas, TX → Chicago, IL** (`full_tank`) | 958.65 | `valhalla` | 4 | $140.57 | $292.32 | $0.3049 | $12.19 (7.98%) | 55.7 / 72.8\* | 3.3 / 30.3 | **0\*** / **0** |
| **Austin, TX → Houston, TX** (`optimal`) | 159.88 | `valhalla` | 0 | $0.00 | $50.33 | $0.3148 | $0.00 (0.00%) | 1,077.1 / 1,096.4 | 2.9 / 23.3 | **1** / **0** |
| **Denver, CO → Seattle, WA** (GET `optimal`) | 1,306.10 | `osrm` | 6 | $263.60 | $424.94 | $0.3254 | $26.35 (9.09%) | 1,467.4 / 1,484.0 | 2.1 / 26.7 | **1** / **0** |
| **Honolulu, HI → Anchorage, AK** | — | — | — | — | — | — | — | `400 out_of_coverage` (3.6 ms) | — | **0** |

*\*`DAL→CHI (full_tank)` reused the cached Valhalla route geometry from `DAL→CHI (optimal)` (0 routing calls). `optimal` beat `full_tank` by **$3.94** out-of-pocket (**$9.54** full-trip adjusted).*

**Verified Invariants:**
- **1 cold external call** on every fresh corridor (including coast-to-coast `LA→NY` & `DEN→SEA` via the `850 mi` public-Valhalla distance-cap fast path); **0 external calls** and **2.0–4.2 ms** API latency on warm cache hits.
- **0 negative tank levels**, every leg `<= max_range_miles`, exact `sum(stop_cost_usd) == total_fuel_cost_usd`, valid GeoJSON `FeatureCollection`, and **0 duplicate-centroid phantom micro-stops** (cheapest station selected per identical `(lat, lon)` coordinate).
- **0 console errors, 0 JS exceptions, 0 failed network requests, 0 horizontal overflow** across desktop (`1440×900`) and mobile (`390×844`) headless Chromium checks.

---

## Demo & Submission Assets
- **Postman v2.1 Collection (10 requests + assertions):** [`docs/spotter_fuel_api.postman_collection.json`](docs/spotter_fuel_api.postman_collection.json)
- **5-Minute Loom Walkthrough Script:** [`docs/loom_demo_script.md`](docs/loom_demo_script.md)
- **Pre-Geocoded Dataset Artifact:** `apps/routing/data/stations_geocoded.csv` & `apps/routing/data/us_cities.csv.gz`
- **Reproducible Offline Geodata Builder:** [`scripts/build_offline_geodata.py`](scripts/build_offline_geodata.py)

### Submission Checklist
- [x] Latest stable Django (`6.1.4`) + DRF (`3.18.3`) + OpenAPI docs (`drf-spectacular 0.30.0`)
- [x] 500-mile range / 10 MPG defaults + configurable tank, reserve, corridor & solver strategy
- [x] Single-call free routing (Valhalla truck costing + OSRM fallback + circuit breaker + two-tier caching)
- [x] 100%-geocoded cleaned CSV dataset (`6,626` US stations, `0` unresolved)
- [x] GeoJSON + shareable interactive Leaflet map + FuelSeek explorer UI
- [x] 93 offline unit & DRF integration tests passing (`pytest`, 0 warnings) + `ruff` & OpenAPI schema clean
- [x] Postman collection + 5-min Loom demo script + Docker Compose setup
