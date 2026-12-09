"""Unit tests for the translation queue helpers (no database, no model)."""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("CATALOG_DATABASE_URL", "postgresql://postgres:postgres@localhost/postgres")

from translation import (column_priority, needs_translation, text_hash,  # noqa: E402
                         translatable_column)


@pytest.mark.parametrize("value,expected", [
    ("China", True),
    ("微山金源煤矿", True),
    ("Central Térmica 9 de Julio", True),
    ("Шахта Вэйшань", False),          # already Russian
    ("Угольная шахта", False),
    ("n/a", False),
    ("12 MW", False),
    ("U1", False),
    ("GEM-12345", False),
    ("https://example.org", False),
    ("", False),
    (None, False),
    ("123", False),
    ("A", False),
])
def test_needs_translation(value, expected):
    assert needs_translation(value) is expected


@pytest.mark.parametrize("column,header,expected", [
    ("plant_project_name", "Plant / Project name", False),
    ("mine_name", "Mine Name", False),
    ("owner_s", "Owner(s)", False),
    ("operator_s", "Operator(s)", False),
    ("city", "City", False),
    ("plant_name_in_local_language_script", "Plant name in local language/script", False),
    ("country_area", "Country/area", True),
    ("status", "Status", True),
    ("type", "Type", True),
    ("fuel", "Fuel (combustion only)", True),
    ("region", "Region", True),
    ("other_ids_unit_phase", "Other IDs (unit/phase)", False),
    ("other_ids_location", "Other IDs (location)", False),
    ("gem_unit_phase_id", "GEM unit/phase ID", False),
    ("wiki_url", "GEM.Wiki URL", False),
    ("_edl_source_sheet", "_edl_source_sheet", False),
])
def test_translatable_column(column, header, expected):
    assert translatable_column(column, header) is expected


def test_priority_puts_categories_before_names():
    assert column_priority("Status") < column_priority("Plant / Project name")
    assert column_priority("Plant / Project name") < column_priority("Random note")


def test_hash_ignores_spacing_and_unicode_form():
    assert text_hash("Café ") == text_hash("Cafe\u0301")
