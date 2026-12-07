"""Tests for gem_workbook on small synthetic workbooks that copy the layouts seen in real GEM files."""
import sys
from pathlib import Path

import pytest
from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gem_workbook import (ACRONYMS, DATA, METADATA, analyze_workbook, classify_sheet,  # noqa: E402
                          detect_header_row, release_hint, schema_drift, schema_snapshot, tracker_slug)


def make(path, sheets):
    book = Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
    book.save(path)
    return path


@pytest.mark.parametrize("name,role", [
    ("About", METADATA), ("README", METADATA), ("Metadata", METADATA), ("Data dictionary", METADATA),
    ("Data Dictionary", METADATA), ("column dictionary", METADATA), ("Column Key", METADATA),
    ("About Coal plants", METADATA), ("Introduction & Terminology", METADATA),
    ("Acronyms", ACRONYMS), ("Units", DATA), ("Data", DATA), ("Non-closed mines", DATA),
    ("Power facilities", DATA),
])
def test_sheet_roles(name, role):
    assert classify_sheet(name) == role


def test_header_row_skips_title_lines_and_accepts_year_columns():
    title_lines = [(1, ["Finance Data (July 2026)"]), (3, ["Some note"]),
                   (8, ["Financier", "Type", "Country"]), (9, ["Bank", "Public", "US"])]
    assert detect_header_row(title_lines) == 8
    years = [(1, ["GEM plant ID", "Name", "Type", 2019.0, 2020.0, 2021.0]), (2, ["P1", "A", "x", 1, 2, 3])]
    assert detect_header_row(years) == 1


def test_column_table_with_units_and_status_definitions(tmp_path):
    path = make(tmp_path / "Global-Solar-Power-Tracker-February-2026.xlsx", {
        "About": [
            ["Global Solar Power Tracker - February 2026"],
            ["Copyright © Global Energy Monitor. Distributed under CC BY 4.0"],
            ["Contact: Someone, Project Manager"],
            [],
            ["Definitions"],
            ["Column", "Full Name", "Notes"],
            ["Status", "operating", "Commercial operation date achieved."],
            ["Status", "retired", "Dismantled."],
            [],
            ["Columns"],
            ["Column Name", "Units", "Definition", "Notes"],
            ["Country/Area", "n/a", "Country the project is in", ""],
            ["Capacity (MW)", "Megawatt (MW)", "Nameplate capacity", ""],
        ],
        "Data": [["Country/Area", "Capacity (MW)", "Status"], ["Chile", 10, "operating"]],
    })
    model = analyze_workbook(path)
    fields = {e.name: e for e in model.fields()}
    assert fields["Capacity (MW)"].units == "Megawatt (MW)"
    assert fields["Capacity (MW)"].definition == "Nameplate capacity"
    values = [(e.parent_field, e.name) for e in model.entries if e.entry_type == "value"]
    assert ("Status", "operating") in values and ("Status", "retired") in values
    assert model.info["title"].startswith("Global Solar Power Tracker")
    assert model.info["license"].startswith("Copyright")
    assert model.tracker_slug == "global_solar_power_tracker" and model.release_hint == "February 2026"


def test_tab_scoped_dictionary_and_shifted_columns(tmp_path):
    path = make(tmp_path / "Iron unit data - Tracker - September 2026 (V1).xlsx", {
        "Metadata": [
            ['"Blast furnaces" tab'],
            ["Column name", "Description"],
            ["GEM unit ID", "Unique unit id"],
            [],
            ['"Relinings" tab'],
            ["Column name", "Description"],
            ["GEM unit ID", "Unit id used for relining"],
        ],
        "Blast furnaces": [["GEM unit ID"], ["U1"]],
        "Relinings": [["GEM unit ID"], ["U1"]],
    })
    defs = {(e.data_sheet, e.definition) for e in analyze_workbook(path).fields()}
    assert ("Blast furnaces", "Unique unit id") in defs
    assert ("Relinings", "Unit id used for relining") in defs
    # shifted one column to the right by merged cells
    shifted = make(tmp_path / "Chem.xlsx", {
        "Metadata": [[None, '"Plant Data" tab'], [None, "Column Name", "Description"],
                     [None, "GEM Plant ID", "Unique plant id"]],
        "Plant Data": [["GEM Plant ID"], ["P1"]],
    })
    assert [e.definition for e in analyze_workbook(shifted).fields()] == ["Unique plant id"]


def test_value_and_field_are_told_apart_by_real_headers(tmp_path):
    path = make(tmp_path / "t.xlsx", {
        "README": [["Dictionary (Mines)"], ["Column Name", "Definition", "Notes"],
                   ["Status", "Lifecycle stage", ""], ["Operating", "Coal is being removed", ""],
                   ["Mine Name", "Name of the mine", ""]],
        "Mines": [["Status", "Mine Name"], ["Operating", "A"]],
    })
    model = analyze_workbook(path)
    assert {e.name for e in model.fields()} == {"Status", "Mine Name"}
    assert [(e.parent_field, e.name) for e in model.entries if e.entry_type == "value"] == [("Status", "Operating")]


def test_column_options_block_and_loose_names(tmp_path):
    path = make(tmp_path / "t.xlsx", {
        "About": [['"Status" column options', "Notes"], ["announced", "Publicly reported"], [],
                  ["Column name", "Units", "Definition"], ["Owner", "n/a", "Company that owns the unit"]],
        "Data": [["Status", "Owner(s)"], ["announced", "X"]],
    })
    model = analyze_workbook(path)
    assert [(e.parent_field, e.name) for e in model.entries if e.entry_type == "value"] == [("Status", "announced")]
    assert [e.name for e in model.fields()] == ["Owner"] or [e.name for e in model.fields()] == ["Owner(s)"]


def test_definition_inherited_by_sibling_sheet_is_marked(tmp_path):
    path = make(tmp_path / "t.xlsx", {
        "README": [["Dictionary (Non-closed mines)"], ["Column Name", "Definition"], ["Mine Name", "Name"]],
        "Non-closed mines": [["Mine Name"], ["A"]],
        "Closed mines": [["Mine Name"], ["B"]],
    })
    model = analyze_workbook(path)
    inherited = [e for e in model.fields() if e.data_sheet == "Closed mines"]
    assert inherited and inherited[0].inherited_from == "Non-closed mines"
    assert model.coverage()["Closed mines"]["missing"] == []


def test_portal_style_about_sheets_scope_to_following_data(tmp_path):
    path = make(tmp_path / "Portal.xlsx", {
        "About Coal": [["Column name", "Definition"], ["Plant name", "Coal plant"]],
        "Coal data": [["Plant name"], ["A"]],
        "About Wind": [["Column name", "Definition"], ["Plant name", "Wind farm"]],
        "Wind data": [["Plant name"], ["B"]],
    })
    by_sheet = {e.data_sheet: e.definition for e in analyze_workbook(path).fields()}
    assert by_sheet == {"Coal data": "Coal plant", "Wind data": "Wind farm"}


def test_undocumented_columns_are_reported_not_fatal(tmp_path):
    path = make(tmp_path / "t.xlsx", {
        "Data dictionary": [["Column", "Description"], ["A", "first"]],
        "Data": [["A", "B"], [1, 2]],
    })
    assert analyze_workbook(path).coverage()["Data"] == {"columns": 2, "defined": 1, "missing": ["B"]}


def test_tracker_identity_ignores_release_words():
    assert tracker_slug("Global-Coal-Plant-Tracker-July-2026.xlsx") == tracker_slug("Global Coal Plant Tracker January 2025.xlsx")
    assert tracker_slug("Global Coal Mine Tracker, August 2026.xlsx") == "global_coal_mine_tracker"
    assert tracker_slug("Global-Coal-Mine-Tracker-September-2024-Supplement-v2.xlsx") != "global_coal_mine_tracker"
    assert release_hint("Global-Wind-Power-Tracker-February-2026.xlsx") == "February 2026"


def test_schema_drift_between_releases():
    old = {"Data": ["A", "B", "C"], "Closed": ["A"]}
    new = {"Data": ["A", "b", "D"], "Extra": ["X"]}
    kinds = {(f["kind"], f["sheet"]) for f in schema_drift(new, old)}
    assert kinds == {("sheet_added", "Extra"), ("sheet_removed", "Closed"), ("columns_changed", "Data")}
    changed = next(f for f in schema_drift(new, old) if f["kind"] == "columns_changed")
    assert changed["added"] == ["D"] and changed["removed"] == ["C"]       # 'B' vs 'b' is not a change
    assert schema_drift(old, old) == []
    assert schema_drift({"Data": ["B", "A"]}, {"Data": ["A", "B"]}) == [{"kind": "columns_reordered", "sheet": "Data"}]


REAL = Path("/home/claude/gem-data")


@pytest.mark.skipif(not REAL.exists(), reason="real GEM workbooks not available")
@pytest.mark.parametrize("pattern,expected_slug,expected_header", [
    ("Global-Coal-Plant-Tracker-July-2026.xlsx", "global_coal_plant_tracker", {"Units": 1}),
    ("Global Coal Project Finance Tracker_August 2026_*.xlsx", "global_coal_project_finance_tracker", {"Data": 8}),
    ("Plant-level data - Global Iron and Steel*.xlsx", "plant_level_global_iron_and_steel_tracker", {"Plant production": 1}),
    ("GEM-GGIT-Gas-Pipelines-2026-10.xlsx", "gem_ggit_gas_pipelines", {"Data": 1}),
])
def test_real_workbooks(pattern, expected_slug, expected_header):
    path = next(REAL.glob(pattern))
    model = analyze_workbook(path)
    assert model.tracker_slug == expected_slug
    headers = {s.name: s.header_row for s in model.data_sheets()}
    for name, row in expected_header.items():
        assert headers[name] == row
    assert model.info.get("license")
    assert schema_drift(schema_snapshot(model), schema_snapshot(model)) == []
