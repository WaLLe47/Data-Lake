"""The GEM passport parser: header detection, CSV scanning, row lookup."""

import os
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("CATALOG_DATABASE_URL", "postgresql://postgres:postgres@localhost/postgres")

import objects  # noqa: E402

POWER_HEADER = ["gem_unit_phase_id", "gem_location_id", "plant_project_name",
                "country_area", "latitude", "longitude", "gem_wiki_url", "type",
                "owner_s_gem_entity_id"]

MINE_HEADER = ["gem_mine_id", "mine_name", "country_area", "latitude", "longitude",
               "gem_wiki_page_eng", "coal_type"]


def test_detect_columns_prefers_the_plant_location_over_the_unit():
    layout = objects.detect_columns(POWER_HEADER)
    assert layout["ids"][0] == "gem_location_id"
    assert "gem_unit_phase_id" in layout["ids"]
    # owner ids describe another entity, not the object of the row
    assert "owner_s_gem_entity_id" not in layout["ids"]
    assert layout["name"] == "plant_project_name"
    assert layout["country"] == "country_area"
    assert layout["latitude"] == "latitude"
    assert layout["longitude"] == "longitude"
    assert layout["wiki"] == "gem_wiki_url"
    assert layout["kind"] == "type"


def test_detect_columns_reads_the_mine_workbook():
    layout = objects.detect_columns(MINE_HEADER)
    assert layout["ids"][0] == "gem_mine_id"
    assert layout["wiki"] == "gem_wiki_page_eng"
    assert layout["kind"] == "coal_type"
    assert layout["name"] == "mine_name"


def test_detect_columns_without_an_id_returns_an_empty_list():
    assert objects.detect_columns(["name", "value"])["ids"] == []


def test_object_types_come_from_the_gem_prefix():
    assert objects.object_type("M3354") == "mine"
    assert objects.object_type("L100001050201") == "location"
    assert objects.object_type("G100001057899") == "unit"
    assert objects.object_type("E100002009654") == "entity"
    assert objects.object_type("X1") == "object"


def test_wiki_values_must_be_urls():
    assert objects.clean_wiki("https://www.gem.wiki/Ayno") == "https://www.gem.wiki/Ayno"
    assert objects.clean_wiki(" www.gem.wiki/Ayno ") == ""
    assert objects.clean_wiki(None) == ""


def test_numbers_accept_commas_and_blanks():
    assert objects.to_float("36,1") == 36.1
    assert objects.to_float(" 36.1 ") == 36.1
    assert objects.to_float("") is None
    assert objects.to_float("n/a") is None


def _write(tmp_path, header, rows, name="silver.csv"):
    path = tmp_path / name
    lines = [",".join(header)]
    lines += [",".join(row) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_scan_sheet_merges_rows_of_one_plant(tmp_path):
    path = _write(tmp_path, POWER_HEADER, [
        ["G1", "L1", "Ayno Mena solar farm", "Afghanistan", "36.1", "69.2",
         "https://www.gem.wiki/Ayno", "Solar"],
        ["G2", "L1", "Ayno Mena solar farm", "Afghanistan", "", "",
         "https://www.gem.wiki/Ayno", "Solar"],
    ])
    found_objects, rows, sources = {}, [], Counter()
    found = objects._scan_sheet(path, "gem_power", "Power facilities", "run-1",
                                found_objects, rows, sources)

    assert found == 2
    assert list(found_objects) == ["L1"]
    plant = found_objects["L1"]
    assert plant["name"] == "Ayno Mena solar farm"
    assert plant["country"] == "Afghanistan"
    assert plant["latitude"] == 36.1 and plant["longitude"] == 69.2
    assert plant["wiki_url"] == "https://www.gem.wiki/Ayno"
    assert plant["object_type"] == "location"
    assert len(rows) == 2  # both units are sources of the plant
    assert rows[0][1] == "G1"  # the row keeps its own unit id as source_id


def test_scan_sheet_limits_sources_per_object(tmp_path):
    rows_in = [["G%d" % index, "L1", "Plant", "Chile", "-20.5", "-70.1",
                "https://www.gem.wiki/Plant", "Solar"] for index in range(20)]
    path = _write(tmp_path, POWER_HEADER, rows_in)
    found_objects, rows, sources = {}, [], Counter()
    objects._scan_sheet(path, "gem_power", "Power facilities", "run-1",
                        found_objects, rows, sources)
    assert len(rows) == objects.MAX_SOURCES_PER_OBJECT
    assert sources[("L1", "run-1", "Power facilities")] == 20


def test_scan_sheet_skips_rows_without_an_id(tmp_path):
    path = _write(tmp_path, POWER_HEADER, [
        ["", "", "No id", "Chile", "", "", "", ""],
        ["G1", "L1", "Plant", "Chile", "", "", "", ""],
    ])
    found_objects, rows, _ = {}, [], Counter()
    found = objects._scan_sheet(path, "ds", "Sheet", "run-1", found_objects, rows,
                                Counter())
    assert found == 1
    assert list(found_objects) == ["L1"]


def test_scan_sheet_ignores_a_sheet_without_identifiers(tmp_path):
    path = _write(tmp_path, ["name", "value"], [["a", "1"]])
    found_objects = {}
    assert objects._scan_sheet(path, "ds", "Sheet", "run-1", found_objects, [],
                               Counter()) == 0
    assert found_objects == {}


def test_search_filter_covers_id_name_country_and_source_id():
    where, params = objects._search_filter("Germany")
    assert "o.object_id" in where
    assert "o.name ILIKE" in where
    assert "o.country ILIKE" in where
    assert "sr.source_id" in where  # EXISTS sub-query, no JOIN + DISTINCT
    assert params["like"] == "%Germany%"


def test_dataset_clause_is_empty_without_a_filter():
    params = {}
    assert objects._dataset_clause(None, params) == ""
    assert params == {}


def test_dataset_clause_restricts_to_the_selected_books():
    params = {}
    clause = objects._dataset_clause(["gem_power", "gem_mines"], params)
    assert "EXISTS" in clause and "catalog.object_rows" in clause
    assert params["datasets"] == ["gem_power", "gem_mines"]


def test_attributes_are_ordered_with_identifiers_first():
    names = ["_edl_ingested_at", "capacity_mw", "gem_unit_phase_id"]
    ordered = sorted(names, key=lambda name: (objects.attribute_rank(name), name))
    assert ordered == ["gem_unit_phase_id", "capacity_mw", "_edl_ingested_at"]


def test_read_row_returns_the_requested_line(tmp_path, monkeypatch):
    path = _write(tmp_path, ["name", "mw"], [["A", "1"], ["B", "2"]])
    monkeypatch.setattr(objects, "STORAGE_ROOT", tmp_path)
    assert objects.read_row(path, 2) == {"name": "B", "mw": "2"}
    assert objects.read_row(path, 99) == {}


def test_read_row_refuses_paths_outside_the_storage_root(tmp_path, monkeypatch):
    outside = tmp_path.parent / "outside.csv"
    outside.write_text("name,mw\nA,1\n", encoding="utf-8")
    storage = tmp_path / "storage"
    storage.mkdir()
    monkeypatch.setattr(objects, "STORAGE_ROOT", storage)
    assert objects.read_row(outside, 1) == {}
