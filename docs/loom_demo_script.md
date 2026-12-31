# Spotter AI FuelSeek Route Optimization API — 5-Minute Loom Demo Script

> **Goal:** Show a working, production-quality, sub-second Django 6.1 API in Postman + live interactive map, framed around Spotter AI's freight profitability & FuelSeek vision. Target runtime: **4:30 – 4:55** (hard cap **5:00**).

---

## Pre-Recording Checklist (30 seconds before hitting Record)
- Local server running: `uv run python manage.py runserver 0.0.0.0:8000`
- Open tabs ready:
  1. **Postman** with `docs/spotter_fuel_api.postman_collection.json` imported
  2. **Browser Tab 1:** `http://127.0.0.1:8000/` (FuelSeek Route Explorer)
  3. **Browser Tab 2:** `http://127.0.0.1:8000/api/docs/` (Swagger UI)
  4. **Editor:** VS Code with `apps/routing/services/router.py`, `spatial_index.py`, and `optimizer.py` side-by-side

---

## Timestamped Walkthrough

### 0:00 – 0:30 · Hook & System Overview
**Show:** Postman Request **#1 (`GET /api/v1/health/`)** → Hit **Send**
- **Say:**
  > "Hi Spotter team — I built a FuelSeek-inspired fuel route optimization API on **Django 6.1.4**, **DRF 3.18.3**, and **Python 3.14**. Every station in the provided CSV is cleaned, deduplicated by OPIS ID, and pre-geocoded offline — zero runtime geocoding calls per truckstop."
- **Point at:** `us_total`, `us_geocoded`, `geocode_precision_breakdown` (`exit` vs `city_centroid`), `primary_provider: "valhalla"`, and `cache.backend`.

### 0:30 – 1:45 · Flagship Cross-Country Route in Postman (1 External Call → 0 on Cache!)
**Show:** Postman Request **#2 (`POST /api/v1/route/optimize/` — Los Angeles, CA → New York, NY)** → Hit **Send**
- **Say:**
  > "Let's run a real **2,810.7-mile** cross-country haul with the assessment defaults: 500-mile max range, 10 MPG, full starting tank. Notice it makes **exactly 1 external routing call** — our router knows the public Valhalla demo caps commercial truck distance around 850 miles, so mid-haul routes like Dallas → Chicago use Valhalla `truck` costing while coast-to-coast routes jump straight to OSRM in a single call, saving a wasted round-trip."
- **Point at response JSON + Headers:**
  - `Headers`: `X-Response-Time-Ms` (~3.3s cold), `X-Cache-Status: MISS`, `X-External-Calls: 1`, `X-Routing-Provider: osrm`
  - `fuel_plan`: **14 stops**, **$722.14** purchased (`$874.89` est. full-trip), **$0.311/mi** (CPM), **$87.41 saved (10.8%)** vs corridor average
  - `ifta_summary.states_crossed`: estimated miles per state for IFTA context
  - `map.interactive_url`: copied automatically into `{{last_route_id}}` by the Postman test script
- **Click Send a SECOND time!**
  > "Hit Send again — `X-Cache-Status: HIT`, `X-External-Calls: 0`, API time drops to **~4.2 ms**."

### 1:45 – 2:30 · Interactive Map Reveal & FuelSeek Explorer UI
**Show:** Cmd/Ctrl-click `map.interactive_url` (or Request **#10**) in Browser
- **Say:**
  > "Every API response returns both machine-readable GeoJSON AND a shareable standalone Leaflet map URL."
- Click 1–2 price-pill fuel stop markers on the map to reveal: brand, highway exit, price/gal, gallons purchased, stop cost, tank telemetry before/after, detour miles, and geocode precision badge.
- Quickly flip to **Browser Tab 1 (`http://127.0.0.1:8000/`)**, click **Dark Map**, and compare **Dallas → Chicago** (`optimal`: **4 stops, $136.63**) vs **Full Tank (DP)** (**4 stops, $140.57**) — optimal partial fill saves **$3.94** out-of-pocket (**$9.54** full-trip adjusted)! Also note **Denver → Seattle** cleanly finds **6 stops** with zero duplicate-centroid micro-stops.

### 2:30 – 3:25 · Edge Cases, Validation & OpenAPI Docs
**Show:** Run these 3 Postman requests quickly:
1. **#4 (`Austin, TX → Houston, TX`)** — Short direct trip: `stop_count: 0`, `total_fuel_cost_usd: 0` (en-route purchase) AND `estimated_trip_fuel_cost_usd` clearly separated so dispatchers never confuse fuel bought vs fuel consumed.
2. **#5 (`Atlanta, GA → Miami, FL`)** — Custom `initial_fuel_pct: 60` + `reserve_miles: 50` safety buffer.
3. **#8 (`Honolulu, HI → Anchorage, AK`)** — Clean `400 out_of_coverage` error handling (and mention `422` infeasible gap + `502` upstream outage mappings).
- Quickly show **Browser Tab 2 (`/api/docs/`)** — auto-generated, validated OpenAPI 3 schema via `drf-spectacular`.

### 3:25 – 4:25 · 60-Second Architecture & Code Tour
**Show:** VS Code quick jump through 3 files:
1. **`apps/routing/services/router.py`** — Single-call Valhalla `truck` costing (`units: miles`, `polyline6`), OSRM automatic fallback, thread-safe circuit breaker, two-tier cache (`LocMem`/Redis + `RouteCache` table).
2. **`apps/routing/services/spatial_index.py`** — Unit-sphere 3D ECEF `scipy.spatial.cKDTree` with gap-padded query radius and exact segment projection for true `milepost_miles` & round-trip `detour_miles`.
3. **`apps/routing/services/optimizer.py`** — Provably optimal partial-fill greedy algorithm (honestly accounting for detour fuel and reserve buffer) **plus** exact 1D DP `full_tank` mode. Mention the **data cleaning discovery**: 1,256 rows had 40-char padded city names creating 382 phantom cities, 620 Canadian rows filtered cleanly, 1 mojibake line repaired (`Stuckey’s`), and median pricing chosen over min across duplicate OPIS IDs so we don't chase stale quotes.

### 4:25 – 4:45 · Tests & Closing
**Show:** Terminal showing `.venv/bin/pytest` summary (**93 passed, 0 warnings**, green offline unit + DRF integration suite).
- **Say:**
  > "Everything is covered by fast, 100% offline pytest suites, includes a `Dockerfile` + `docker-compose.yml` with optional Redis, and ships with the Postman collection and README. Thanks for watching — happy to walk through any tradeoff in the interview!"
