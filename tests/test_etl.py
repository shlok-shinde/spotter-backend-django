"""Unit tests for apps.routing.services.csv_etl."""

from __future__ import annotations

import csv
import gzip
import json
from decimal import Decimal
from pathlib import Path

import pytest

from apps.routing.services.csv_etl import (
    extract_brand,
    geocode_stations,
    load_and_clean_csv,
    normalize_city_key,
    normalize_whitespace,
    parse_interstate_exit,
    repair_mojibake,
)

RAW_HEADER = [
    "OPIS Truckstop ID",
    "Truckstop Name",
    "Address",
    "City",
    "State",
    "Rack ID",
    "Retail Price",
]


def _write_raw_csv(path: Path, rows: list[list[str]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(RAW_HEADER)
        writer.writerows(rows)
    return path


def _write_cities_gz(path: Path, rows: list[list[str]]) -> Path:
    with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["name", "name_normalized", "state", "latitude", "longitude", "population", "source"]
        )
        writer.writerows(rows)
    return path


def _write_exits_gz(path: Path, mapping: dict[str, list[float]]) -> Path:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        json.dump(mapping, fh)
    return path


class TestTextCleaning:
    def test_mojibake_repair_stuckeys_and_smart_quotes(self):
        assert repair_mojibake("Stuckeyâ€™s Travel Center West") == "Stuckey's Travel Center West"
        assert repair_mojibake("Driver\u2019s Stop") == "Driver's Stop"
        assert repair_mojibake("Plain ASCII Name #12") == "Plain ASCII Name #12"

    def test_whitespace_collapse_and_city_key_normalization(self):
        padded = "Effingham" + " " * 31
        assert len(padded) == 40
        assert normalize_whitespace(padded) == "Effingham"
        assert normalize_city_key(padded) == "EFFINGHAM"
        assert normalize_whitespace("  DUCK   THRU #55  ") == "DUCK THRU #55"
        assert normalize_city_key("St. Louis") == "ST LOUIS"
        assert normalize_city_key("Springfield CDP") == "SPRINGFIELD"


class TestBrandExtraction:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("LOVE'S TRAVEL STOP #301", "Love's"),
            ("PILOT TRAVEL CENTER #1243", "Pilot"),
            ("FLYING J #655", "Flying J"),
            ("TA EXPRESS #12", "TA Express"),
            ("TA TRAVEL CENTER", "TA"),
            ("PETRO STOPPING CENTER #304", "Petro"),
            ("KWIK TRIP #812", "Kwik Trip"),
            ("Kwik Star #1184", "Kwik Trip"),
            ("CIRCLE K #2704", "Circle K"),
            ("CASEY'S #3752", "Casey's"),
            ("BUC-EE'S #44", "Buc-ee's"),
            ("Stuckey's Travel Center West", "Stuckey's"),
            ("MOM AND POP DIESEL MART", "Independent"),
        ],
    )
    def test_extract_brand(self, name: str, expected: str):
        assert extract_brand(name) == expected


class TestInterstateExitParsing:
    @pytest.mark.parametrize(
        ("address", "expected"),
        [
            ("I-44, EXIT 283", ("I-44", "283")),
            ("I-40, EXIT 280 & I-55, EXIT 4", ("I-40", "280")),
            ("I 90 EXIT 42", ("I-90", "42")),
            ("I 35W EXIT 15-B", ("I-35W", "15B")),
            ("I-80 EXIT #144B", ("I-80", "144B")),
            ("I-70, EXIT B-3", ("I-70", "B3")),
            ("I-70, MM 209", ("I-70", "")),
            ("US-66", ("", "")),
            ("INTERSTATE 10 EXIT 5", ("I-10", "5")),
            (",", ("", "")),
            ("", ("", "")),
        ],
    )
    def test_parse_interstate_exit(self, address: str, expected: tuple[str, str]):
        assert parse_interstate_exit(address) == expected


class TestLoadCleanAndDedup:
    def test_excludes_canada_repairs_text_and_deduplicates_opis(self, tmp_path: Path):
        csv_path = _write_raw_csv(
            tmp_path / "raw.csv",
            [
                # Duplicate OPIS 100: shorter vs longer name, differing prices (incl. 8-dec rolling avg)
                ["100", "PILOT #1243", "I-40, EXIT 75", "Amarillo" + " " * 32, "TX", "10", "3.199"],
                ["100", "PILOT TRAVEL CENTER #1243", "I-40, EXIT 75", "AMARILLO", "TX", "10", "3.00733333"],
                ["100", "PILOT #1243", "I-40, EXIT 75", "Amarillo", "TX", "10", "3.599"],
                # Mojibake + leading space
                ["200", " Stuckeyâ€™s Travel Center West", "I-80, EXIT 12", "Effingham" + " " * 31, "IL", "20", "3.299"],
                # Casing collision preference ('McComb' over 'Mccomb')
                ["300", "LOVE'S #101", "I-55, EXIT 17", "Mccomb", "MS", "30", "2.999"],
                ["300", "LOVE'S #101", "I-55, EXIT 17", "McComb", "MS", "30", "3.099"],
                # Corrupt address ','
                ["400", "CASEYS #3752", ",", "Mountain Lake", "MN", "40", "3.459"],
                # Canadian provinces (must be excluded)
                ["9001", "HUSKY TORONTO", "HWY 401", "Toronto", "ON", "99", "4.899"],
                ["9002", "PETRO CALGARY", "HWY 1", "Calgary", "AB", "98", "4.499"],
            ],
        )

        stations, stats = load_and_clean_csv(csv_path)
        by_id = {s.opis_id: s for s in stations}

        assert stats["raw_rows"] == 9
        assert stats["canadian_rows_excluded"] == 2
        assert stats["us_rows"] == 7
        assert stats["unique_us_stations"] == 4
        assert stats["duplicate_rows_collapsed"] == 3
        assert stats["mojibake_repaired"] == 1
        assert stats["corrupt_addresses_cleared"] == 1
        assert set(by_id.keys()) == {100, 200, 300, 400}

        # OPIS 100 dedup checks
        s100 = by_id[100]
        assert s100.name == "PILOT TRAVEL CENTER #1243"
        assert s100.brand == "Pilot"
        assert s100.city_normalized == "AMARILLO"
        assert s100.quote_count == 3
        assert s100.is_rolling_avg is True
        assert s100.price_min == Decimal("3.007333")
        assert s100.price_max == Decimal("3.599000")
        assert s100.price_median == Decimal("3.199000")
        assert s100.price_mean == Decimal("3.268444")
        assert s100.interstate == "I-40"
        assert s100.exit_number == "75"

        # Mojibake repaired
        assert by_id[200].name == "Stuckey's Travel Center West"
        assert by_id[200].brand == "Stuckey's"
        assert by_id[200].city == "Effingham"

        # Mixed-case internal cap preferred
        assert by_id[300].city == "McComb"
        assert by_id[300].price_median == Decimal("3.049000")

        # Corrupt address cleared safely
        assert by_id[400].address == ""
        assert by_id[400].interstate == ""


class TestOfflineGeocodeTiers:
    def test_exit_city_unresolved_and_deviation_guard(self, tmp_path: Path):
        csv_path = _write_raw_csv(
            tmp_path / "raw.csv",
            [
                # Matches exit near city centroid -> tier 'exit'
                ["1", "LOVE'S #1", "I-40, EXIT 75", "Amarillo", "TX", "1", "3.00"],
                # Exit exists in lookup BUT 150 mi away from city -> rejected, falls back to 'city_centroid'
                ["2", "PILOT #2", "I-40, EXIT 99", "Amarillo", "TX", "1", "3.10"],
                # No exit match, known city via Saint/St alias -> 'city_centroid'
                ["3", "TA #3", "US-66", "St. Louis", "MO", "2", "3.20"],
                # Unknown town and no exit -> 'unresolved'
                ["4", "UNKNOWN STOP", "CR-99", "Nonexistent Hamlet", "WY", "3", "3.30"],
            ],
        )
        cities_path = _write_cities_gz(
            tmp_path / "us_cities.csv.gz",
            [
                ["Amarillo", "AMARILLO", "TX", "35.2220", "-101.8313", "200393", "census"],
                ["Saint Louis", "SAINT LOUIS", "MO", "38.6270", "-90.1994", "301578", "census"],
            ],
        )
        exits_path = _write_exits_gz(
            tmp_path / "interstate_exits.json.gz",
            {
                "TX|I-40|75": [35.1925, -101.7920],  # ~3 mi from Amarillo centroid -> accept
                "TX|I-40|99": [35.2000, -98.5000],  # ~188 mi from Amarillo centroid -> reject
            },
        )

        stations, _ = load_and_clean_csv(csv_path)
        stats = geocode_stations(
            stations,
            cities_path=cities_path,
            exits_path=exits_path,
            max_exit_deviation_miles=25.0,
        )
        by_id = {s.opis_id: s for s in stations}

        assert by_id[1].geocode_precision == "exit"
        assert by_id[1].latitude == pytest.approx(35.1925)
        assert by_id[2].geocode_precision == "city_centroid"
        assert by_id[2].latitude == pytest.approx(35.2220)
        assert by_id[3].geocode_precision == "city_centroid"
        assert by_id[3].latitude == pytest.approx(38.6270)
        assert by_id[4].geocode_precision == "unresolved"
        assert by_id[4].latitude is None and by_id[4].longitude is None

        assert stats["exit"] == 1
        assert stats["city_centroid"] == 2
        assert stats["unresolved"] == 1
        assert stats["exit_rejected_distance"] == 1
