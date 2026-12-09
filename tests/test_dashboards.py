"""Tests for the dashboard helpers that do not need a database."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("CATALOG_DATABASE_URL", "postgresql://postgres:postgres@localhost/postgres")

from dashboards import _first, _production  # noqa: E402


def test_first_skips_blank_aliases():
    row = {"country": "", "country_area": "Chile"}
    assert _first(row, ("country", "country_area")) == "Chile"
    assert _first(row, ("missing",)) == ""


def test_production_prefers_the_latest_year_column():
    row = {"coal_output_annual_mt_2023": "12.5", "coal_output_annual_mt_2022": "10", "production_mtpa": "1"}
    assert _production(row) == "12.5"


def test_production_ignores_short_ton_columns():
    row = {"coal_output_annual_mst_2023": "99", "coal_output_annual_mt_2021": "7"}
    assert _production(row) == "7"


def test_production_falls_back_to_capacity():
    assert _production({"production_mtpa": "3.5"}) == "3.5"
    assert _production({}) == ""
