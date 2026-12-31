"""Idempotent Django management command to load offline cities and OPIS fuel stations."""

from __future__ import annotations

import csv
import gzip
from collections import Counter
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.routing.models import CityLocation, FuelStation
from apps.routing.services.csv_etl import (
    DEFAULT_CITIES_PATH,
    DEFAULT_EXITS_PATH,
    DEFAULT_OUTPUT_CSV,
    run_etl,
)

BATCH_SIZE = 1000


class Command(BaseCommand):
    help = "Load pre-geocoded US cities and OPIS fuel stations into the database (idempotent)."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--csv",
            type=str,
            default=str(Path(settings.BASE_DIR) / "fuel-prices-for-be-assessment.csv"),
            help="Path to raw OPIS CSV (used if --rebuild or stations_geocoded.csv is missing).",
        )
        parser.add_argument(
            "--cities",
            type=str,
            default=str(DEFAULT_CITIES_PATH),
            help="Path to us_cities.csv.gz lookup file.",
        )
        parser.add_argument(
            "--exits",
            type=str,
            default=str(DEFAULT_EXITS_PATH),
            help="Path to optional interstate_exits.json.gz lookup file.",
        )
        parser.add_argument(
            "--stations-csv",
            type=str,
            default=str(DEFAULT_OUTPUT_CSV),
            help="Path to pre-geocoded stations_geocoded.csv.",
        )
        parser.add_argument(
            "--rebuild",
            action="store_true",
            help="Regenerate stations_geocoded.csv from raw CSV before loading.",
        )

    def handle(self, *args, **options) -> None:
        cities_path = Path(options["cities"])
        exits_path = Path(options["exits"])
        stations_csv = Path(options["stations_csv"])
        raw_csv = Path(options["csv"])

        if not cities_path.exists():
            self.stderr.write(self.style.ERROR(f"Cities file not found: {cities_path}"))
            raise SystemExit(1)

        etl_stats: dict[str, int] = {}
        if options["rebuild"] or not stations_csv.exists():
            self.stdout.write(f"Running offline ETL: {raw_csv} -> {stations_csv}")
            _, etl_stats = run_etl(
                raw_csv,
                cities_path=cities_path,
                exits_path=exits_path if exits_path.exists() else None,
                output_path=stations_csv,
            )

        city_created, city_updated = self._load_cities(cities_path)
        stn_created, stn_updated, prec_counts = self._load_stations(stations_csv)

        self.stdout.write(self.style.SUCCESS("=== load_fuel_data complete ==="))
        self.stdout.write(
            f"  CityLocation: total={CityLocation.objects.count()} "
            f"(created={city_created}, updated={city_updated})"
        )
        self.stdout.write(
            f"  FuelStation:  total={FuelStation.objects.count()} "
            f"(created={stn_created}, updated={stn_updated})"
        )
        self.stdout.write(
            f"  Geocode precision: exit={prec_counts.get('exit', 0)}, "
            f"city_centroid={prec_counts.get('city_centroid', 0)}, "
            f"unresolved={prec_counts.get('unresolved', 0)}"
        )
        if etl_stats:
            self.stdout.write(
                f"  Raw rows={etl_stats.get('raw_rows', 0)}, "
                f"CA excluded={etl_stats.get('canadian_rows_excluded', 0)}, "
                f"dupes collapsed={etl_stats.get('duplicate_rows_collapsed', 0)}"
            )

    def _load_cities(self, cities_path: Path) -> tuple[int, int]:
        opener = gzip.open if cities_path.suffix == ".gz" else open
        incoming: dict[tuple[str, str], CityLocation] = {}
        with opener(cities_path, "rt", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                name_norm = row["name_normalized"].strip().upper()
                state = row["state"].strip().upper()
                key = (name_norm, state)
                incoming[key] = CityLocation(
                    name=row["name"].strip(),
                    name_normalized=name_norm,
                    state=state,
                    latitude=float(row["latitude"]),
                    longitude=float(row["longitude"]),
                    population=int(row.get("population") or 0),
                    source=(row.get("source") or "census").strip(),
                )

        existing = {
            (c.name_normalized, c.state): c
            for c in CityLocation.objects.all()
        }
        to_create: list[CityLocation] = []
        to_update: list[CityLocation] = []

        for key, obj in incoming.items():
            cur = existing.get(key)
            if cur is None:
                to_create.append(obj)
            elif (
                cur.name != obj.name
                or cur.latitude != obj.latitude
                or cur.longitude != obj.longitude
                or cur.population != obj.population
                or cur.source != obj.source
            ):
                cur.name = obj.name
                cur.latitude = obj.latitude
                cur.longitude = obj.longitude
                cur.population = obj.population
                cur.source = obj.source
                to_update.append(cur)

        with transaction.atomic():
            if to_create:
                CityLocation.objects.bulk_create(to_create, batch_size=BATCH_SIZE)
            if to_update:
                CityLocation.objects.bulk_update(
                    to_update,
                    ["name", "latitude", "longitude", "population", "source"],
                    batch_size=BATCH_SIZE,
                )
        return len(to_create), len(to_update)

    def _load_stations(self, stations_csv: Path) -> tuple[int, int, Counter[str]]:
        incoming: list[FuelStation] = []
        prec_counts: Counter[str] = Counter()

        with stations_csv.open("r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                lat_raw = row["latitude"].strip()
                lon_raw = row["longitude"].strip()
                prec = row["geocode_precision"].strip()
                prec_counts[prec] += 1
                incoming.append(
                    FuelStation(
                        opis_id=int(row["opis_id"]),
                        name=row["name"].strip(),
                        brand=row["brand"].strip(),
                        address=row["address"].strip(),
                        city=row["city"].strip(),
                        city_normalized=row["city_normalized"].strip().upper(),
                        state=row["state"].strip().upper(),
                        country=row["country"].strip().upper() or "US",
                        rack_id=int(row["rack_id"]),
                        price_median=Decimal(row["price_median"]),
                        price_mean=Decimal(row["price_mean"]),
                        price_min=Decimal(row["price_min"]),
                        price_max=Decimal(row["price_max"]),
                        quote_count=int(row["quote_count"]),
                        is_rolling_avg=row["is_rolling_avg"].strip().lower() == "true",
                        latitude=float(lat_raw) if lat_raw else None,
                        longitude=float(lon_raw) if lon_raw else None,
                        interstate=row["interstate"].strip(),
                        exit_number=row["exit_number"].strip(),
                        geocode_precision=prec,
                    )
                )

        existing = {s.opis_id: s for s in FuelStation.objects.all()}
        update_fields = [
            "name",
            "brand",
            "address",
            "city",
            "city_normalized",
            "state",
            "country",
            "rack_id",
            "price_median",
            "price_mean",
            "price_min",
            "price_max",
            "quote_count",
            "is_rolling_avg",
            "latitude",
            "longitude",
            "interstate",
            "exit_number",
            "geocode_precision",
        ]
        to_create: list[FuelStation] = []
        to_update: list[FuelStation] = []

        for obj in incoming:
            cur = existing.get(obj.opis_id)
            if cur is None:
                to_create.append(obj)
            else:
                changed = False
                for field in update_fields:
                    if getattr(cur, field) != getattr(obj, field):
                        setattr(cur, field, getattr(obj, field))
                        changed = True
                if changed:
                    to_update.append(cur)

        with transaction.atomic():
            if to_create:
                FuelStation.objects.bulk_create(to_create, batch_size=BATCH_SIZE)
            if to_update:
                FuelStation.objects.bulk_update(to_update, update_fields, batch_size=BATCH_SIZE)

        return len(to_create), len(to_update), prec_counts
