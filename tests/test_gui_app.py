"""The Dash GUI wired to fake data: no database, no running server."""

import json
import os
import sys
from pathlib import Path

import pytest
from dash import no_update

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("CATALOG_DATABASE_URL", "postgresql://postgres:postgres@localhost/postgres")

from gui import app as gui_app  # noqa: E402
from gui import components, data as gui_data  # noqa: E402

CATALOG = [
    {"code": "coal", "name": "Уголь", "sheets": [{"name": "Mines", "rows": 120},
                                                 {"name": "Other", "rows": 5}]},
    {"code": "power", "name": "Энергетика",
     "sheets": [{"name": "Power facilities", "rows": 183404}]},
]

TABLES = [{"layer": "silver", "table_id": 7, "run_id": "run-1", "filename": "book.xlsx",
           "display_name": "Mines", "row_count": 120}]

INSIGHT = {
    "rows": 120, "columns": 3,
    "kpis": {"rows": 120, "columns": 3, "distinct": 12, "distinct_label": "Status",
             "measure_total": 456.5, "measure_label": "Capacity"},
    "primary": {"name": "status", "label": "Status"},
    "secondary": {"name": "country", "label": "Country"},
    "measure": {"name": "capacity", "label": "Capacity", "total": 456.5},
    "year": {"name": "start_year", "label": "Start year"},
    "donut": {"column": "Status", "items": [{"name": "Operating", "count": 100}]},
    "bars": {"column": "Country", "items": [{"name": "Chile", "count": 60}]},
    "trend": [{"year": 2019, "count": 10, "total": 100.0},
              {"year": 2020, "count": 20, "total": 200.0}],
    "scatter": [{"x": 2019, "y": 100}],
}

PAGE = {"columns": ["name", "mw"], "rows": [{"name": "A", "mw": "1"}], "total": 120,
        "offset": 0, "limit": 50, "lang": "ru", "translated_cells": 2}

BOOKS = [{"dataset_code": "gem_global_integrated_power",
          "display_name": "Global Integrated Power September 2026 V2",
          "objects": 152262, "rows": 325264}]


def walk(component):
    yield component
    children = getattr(component, "children", None)
    if isinstance(children, (list, tuple)):
        for child in children:
            yield from walk(child)
    elif children is not None and hasattr(children, "_prop_names"):
        yield from walk(children)


def ids(layout):
    return {getattr(component, "id", None) for component in walk(layout)} - {None}


@pytest.fixture
def app():
    return gui_app.create_app()


def test_layout_contains_every_component_the_callbacks_write_to(app):
    present = ids(app.layout)
    expected = {
        "health", "banner", "page-title", "page-store",
        "nav-dashboard", "nav-tables", "nav-objects", "nav-loads",
        "page-dashboard", "page-tables", "page-objects", "page-loads",
        "ds", "sh", "refresh-btn", "last-run", "kpis",
        "donut-graph", "donut-sub", "trend-graph", "trend-sub", "bars-graph", "bars-sub",
        "scatter-graph", "scatter-sub", "quality", "table-select", "table-search",
        "filter-column", "filter-value", "filter-apply", "table-passport-btn",
        "lang-ru", "table-total",
        "table-range", "table-body", "page-prev", "page-next", "download-ru",
        "download-source", "upload", "upload-msg", "runs", "run-count", "runs-tick",
        "health-tick", "runs-now", "init-store", "catalog-store", "tables-store",
        "table-offset", "translation-progress", "object-query", "object-query-store",
        "object-search-btn", "object-index-btn", "object-status", "object-results",
        "object-index-status", "object-more-btn", "object-datasets",
        "object-selected", "object-passport", "object-map-wrap", "object-map",
        "object-map-points", "object-map-selected", "map-country",
        "object-map-caption", "object-sources",
    }
    assert expected <= present


def test_create_app_registers_the_callbacks(app):
    registered = {entry["output"] for entry in app._callback_list}
    assert any("ds.options" in output for output in registered)
    assert any("table-body.children" in output for output in registered)
    assert any("upload-msg.children" in output for output in registered)


def test_poll_runs_renders_status_and_translation_progress(monkeypatch):
    monkeypatch.setattr(gui_data, "runs", lambda limit=12: [
        {"filename": "book.xlsx", "status": "queued", "row_count": None,
         "created_at": "2026-12-01T10:00:00+08:00"}])
    monkeypatch.setattr(gui_data, "translation_status", lambda: {
        "total": 10, "done": 4, "pending": 2, "failed": 1})
    children, count, last, progress = gui_app.poll_runs(1, 0)
    assert count == "1"
    assert "В очереди" in last
    assert children[0].children[1].children == "В очереди"
    assert "4" in progress and "очереди" in progress and "ошибок" in progress


def test_poll_health_reports_a_missing_backend(monkeypatch):
    def broken():
        raise RuntimeError("no catalog")

    monkeypatch.setattr(gui_data, "health", broken)
    marker, text = gui_app.poll_health(0, 0)
    assert marker.className == "dot"
    assert text.children == "Нет подключения"


def test_load_catalog_fills_datasets_tables_and_keeps_the_choice(monkeypatch):
    monkeypatch.setattr(gui_data, "catalog", lambda: CATALOG)
    monkeypatch.setattr(gui_data, "tables", lambda: TABLES)
    monkeypatch.setattr(gui_data, "objects_datasets", lambda: BOOKS)
    (options, value, datasets, tables, table_options, banner, table_value,
     books) = gui_app.load_catalog({"start": True}, None, None, "power", None)
    assert [option["value"] for option in options] == ["coal", "power"]
    assert value == "power"
    assert datasets == CATALOG and tables == TABLES
    assert table_options[0]["value"] == "silver:7"
    assert table_value == "silver:7"  # a table is preselected, Silver first
    assert banner == ""
    assert books[0]["value"] == "gem_global_integrated_power"


def test_book_options_show_the_object_count():
    labels = [option["label"] for option in components.book_options(BOOKS)]
    assert labels[0] == "Global Integrated Power September 2026 V2 · 152\u00a0262"


def test_book_options_mark_books_without_passports():
    books = [{"dataset_code": "gem_gmet", "display_name": "GMET_v4_12-9-2026",
              "objects": 0}]
    assert components.book_options(books)[0]["label"] == "GMET_v4_12-9-2026 · нет паспортов"


def test_load_catalog_prefers_silver_over_bronze(monkeypatch):
    tables = [
        {"layer": "bronze", "table_id": 1, "run_id": "run-1", "filename": "book.xlsx",
         "display_name": "Power facilities"},
        {"layer": "silver", "table_id": 7, "run_id": "run-1", "filename": "book.xlsx",
         "display_name": "Power facilities"},
    ]
    monkeypatch.setattr(gui_data, "catalog", lambda: CATALOG)
    monkeypatch.setattr(gui_data, "tables", lambda: tables)
    monkeypatch.setattr(gui_data, "objects_datasets", lambda: [])
    *_, table_options, _banner, table_value, _books = gui_app.load_catalog(
        None, None, None, "coal", "bronze:1")
    assert [option["value"] for option in table_options] == ["silver:7", "bronze:1"]
    assert table_value == "bronze:1"  # an existing choice is kept


def test_load_catalog_falls_back_to_the_first_dataset(monkeypatch):
    monkeypatch.setattr(gui_data, "catalog", lambda: CATALOG)
    monkeypatch.setattr(gui_data, "tables", lambda: [])
    monkeypatch.setattr(gui_data, "objects_datasets", lambda: [])
    _options, value, *_rest = gui_app.load_catalog(None, None, None, "gone", None)
    assert value == "coal"


def test_load_catalog_reports_a_failing_catalog(monkeypatch):
    def broken():
        raise gui_data.GuiDataError("нет связи с каталогом")

    monkeypatch.setattr(gui_data, "catalog", broken)
    monkeypatch.setattr(gui_data, "tables", lambda: [])
    monkeypatch.setattr(gui_data, "objects_datasets", lambda: [])
    (options, value, datasets, _tables, _table_options, banner, table_value,
     books) = gui_app.load_catalog(None, None, None, None, None)
    assert options == [] and value is None and datasets == []
    assert table_value is None and books == []
    assert "нет связи с каталогом" in banner.children


def test_fill_sheets_keeps_a_sheet_that_still_exists():
    options, value = gui_app.fill_sheets("coal", CATALOG, "Other")
    assert [option["value"] for option in options] == ["Mines", "Other"]
    assert value == "Other"
    options, value = gui_app.fill_sheets("coal", CATALOG, "Vanished")
    assert value == "Mines"


def test_refresh_dashboard_builds_all_four_figures(monkeypatch):
    monkeypatch.setattr(gui_data, "insight", lambda dataset, sheet: INSIGHT)
    monkeypatch.setattr(gui_data, "quality", lambda: {
        "totals": {"passed": 5, "warnings": 1, "failed": 0}, "unknown_columns": 2,
        "drift_findings": 0})
    monkeypatch.setattr(gui_data, "translation_status", lambda: {"total": 10, "done": 4})

    (kpis, donut, donut_sub, trend, trend_sub, bars, bars_sub, scatter, scatter_sub,
     quality) = gui_app.refresh_dashboard("coal", "Mines", None)

    labels = [card.children[0].children for card in kpis]
    assert labels == ["Строк", "Колонок", "Сумма", "Значений"]
    assert donut.data[0].type == "pie"
    assert donut_sub.startswith("по колонке «Status»")
    assert [trace.type for trace in trend.data] == ["bar", "scatter"]
    assert trend_sub.startswith("годы «Start year»")
    assert bars.data[0].orientation == "h"
    assert scatter.data[0].type == "scattergl"
    assert len(quality) == 6  # translation progress included


def test_refresh_dashboard_passes_the_insight_error_to_the_user(monkeypatch):
    def broken(dataset, sheet):
        raise gui_data.GuiDataError("Этот лист не найден среди загруженных данных")

    monkeypatch.setattr(gui_data, "insight", broken)
    monkeypatch.setattr(gui_data, "quality", lambda: {"totals": {}})
    monkeypatch.setattr(gui_data, "translation_status", lambda: {})
    kpis, donut, *_rest = gui_app.refresh_dashboard("coal", "Mines", None)
    assert "не найден" in kpis[0].children
    assert not donut.data


def test_refresh_dashboard_without_a_selection_asks_for_one(monkeypatch):
    monkeypatch.setattr(gui_data, "quality", lambda: {"totals": {}})
    monkeypatch.setattr(gui_data, "translation_status", lambda: {})
    kpis, *_rest = gui_app.refresh_dashboard(None, None, None)
    assert "Выберите набор и лист" in kpis[0].children


def test_show_table_fetches_the_next_page_and_updates_the_store(monkeypatch):
    monkeypatch.setattr(gui_data, "table_page",
                        lambda layer, table_id, **kwargs: dict(PAGE, offset=kwargs["offset"],
                                                               total=101))
    monkeypatch.setattr(gui_app, "_triggered", lambda: "page-next")

    body, footer, caption, offset, columns, prev_disabled, next_disabled, ru, source = (
        gui_app.show_table("silver:7", None, 1, None, ["ru"], None, 50, "", "", "", TABLES))

    assert offset == 100
    assert "101–101" in footer
    assert caption == "101 строк"
    assert [column["value"] for column in columns] == ["name", "mw"]
    assert prev_disabled is False
    assert next_disabled is True  # the last page is fully shown
    assert ru.endswith("/sheets/7/data?lang=ru")
    assert source.endswith("/sheets/7/data")


def test_show_table_restarts_paging_when_the_table_changes(monkeypatch):
    monkeypatch.setattr(gui_data, "table_page",
                        lambda layer, table_id, **kwargs: dict(PAGE, offset=kwargs["offset"]))
    monkeypatch.setattr(gui_app, "_triggered", lambda: "table-select")
    answer = gui_app.show_table("silver:7", 3, 3, None, ["ru"], None, 100,
                                "", "", "", TABLES)
    assert answer[3] == 0


def test_show_table_without_a_table_says_so():
    body, footer, *_rest = gui_app.show_table(None, None, None, None, ["ru"], None, 0,
                                              "", "", "", [])
    assert body.children == "Выберите таблицу."
    assert footer == "Нет строк"


def test_show_table_reports_a_failed_page(monkeypatch):
    def broken(layer, table_id, **kwargs):
        raise gui_data.GuiDataError("Столбец для фильтра не найден")

    monkeypatch.setattr(gui_data, "table_page", broken)
    monkeypatch.setattr(gui_app, "_triggered", lambda: "filter-apply")
    body, _footer, *_rest = gui_app.show_table("silver:7", None, None, 1, ["ru"], None, 0,
                                               "", "nope", "", TABLES)
    assert "Столбец для фильтра не найден" in body.children


def test_handle_upload_starts_a_run_and_pokes_the_run_list(monkeypatch):
    monkeypatch.setattr(gui_data, "save_upload",
                        lambda name, blob: {"filename": name, "auto_started": True})
    contents = "data:application/vnd.openxmlformats-officedocument.spreadsheetml.sheet;base64," \
               + "UEsDBAoAAAAAAA=="
    message, clicks = gui_app.handle_upload(contents, "book.xlsx", 4)
    assert "обработка запущена" in message.children
    assert clicks == 5


def test_handle_upload_shows_a_warning_when_airflow_is_down(monkeypatch):
    monkeypatch.setattr(gui_data, "save_upload",
                        lambda name, blob: {"filename": name, "auto_started": False,
                                            "warning": "Не удалось передать запуск в Airflow"})
    message, _clicks = gui_app.handle_upload("data:;base64,UEsDBAo=", "book.xlsx", 0)
    assert "Airflow" in message.children


def test_handle_upload_rejects_a_non_excel_name(monkeypatch):
    def reject(name, blob):
        raise gui_data.GuiDataError("Загрузите файл .xlsx с простым именем")

    monkeypatch.setattr(gui_data, "save_upload", reject)
    message, clicks = gui_app.handle_upload("data:;base64,UEsDBAo=", "evil.exe", 2)
    assert ".xlsx" in message.children and clicks == 3


def test_decode_upload_round_trip_and_limits(monkeypatch):
    assert gui_data.decode_upload("data:;base64,0KLQtdGB0YI=") == "Тест".encode()
    monkeypatch.setattr(gui_data, "MAX_UPLOAD_BYTES", 4)
    with pytest.raises(gui_data.GuiDataError):
        gui_data.decode_upload("data:;base64,0KLQtdGB0YI=")
    with pytest.raises(gui_data.GuiDataError):
        gui_data.decode_upload("")


def test_virtual_table_is_a_real_ag_grid():
    grid = components.table_view(PAGE)
    assert grid.id == "table-data"
    assert [column["field"] for column in grid.columnDefs] == ["name", "mw"]
    assert json.dumps(grid.to_plotly_json(), ensure_ascii=False)


def test_app_registers_its_routes_on_an_existing_fastapi_application():
    from fastapi import FastAPI

    api = FastAPI()
    gui_app.create_app(server=api, requests_pathname_prefix="/dash/",
                       routes_pathname_prefix="/dash/")
    paths = {getattr(route, "path", "") for route in api.routes}
    assert "/dash/" in paths
    assert "/dash/_dash-update-component" in paths
    assert "/dash/_dash-layout" in paths


# --- navigation ------------------------------------------------------------

def test_switch_page_reads_the_clicked_nav_button(monkeypatch):
    monkeypatch.setattr(gui_app, "_triggered", lambda: "nav-objects")
    assert gui_app.switch_page(1, None, None, None) == "objects"
    monkeypatch.setattr(gui_app, "_triggered", lambda: None)
    assert gui_app.switch_page(None, None, None, None) == "dashboard"


def test_resize_map_bumps_the_counter_so_leaflet_remeasures():
    assert gui_app.resize_map("objects", None) == 1
    assert gui_app.resize_map("dashboard", 4) == 5


def test_apply_page_marks_one_page_and_one_nav_item_active():
    classes = gui_app.apply_page("objects")
    assert classes[:4] == ("page", "page", "page active", "page")
    assert classes[4:8] == ("nav-item", "nav-item", "nav-item active", "nav-item")
    assert classes[8] == "Объекты"
    # an unknown value falls back to the dashboard instead of hiding everything
    classes = gui_app.apply_page("nonsense")
    assert classes[0] == "page active" and classes[8] == "Дашборд"


# --- object passports ------------------------------------------------------

def test_run_search_lists_results_and_selects_a_single_match(monkeypatch):
    monkeypatch.setattr(gui_data, "objects_search", lambda query, limit=30, **_kw: [
        {"object_id": "G1000", "object_type": "location", "name": "Ayno Mena solar farm",
         "country": "Afghanistan", "kind": "Solar"}])
    monkeypatch.setattr(gui_data, "objects_count", lambda query, **_kw: 1)
    children, selected, status, more_disabled = gui_app.run_search({"q": "Ayno", "n": 1})
    assert selected == "G1000"
    assert children[0].id == {"type": "object-result", "index": "G1000"}
    assert "найдено: 1" in status.children
    assert more_disabled is True  # everything fits on one page


def test_run_search_shows_how_many_match_and_offers_more(monkeypatch):
    monkeypatch.setattr(gui_data, "objects_search", lambda query, limit=30, **_kw: [
        {"object_id": f"G{index}", "name": f"Object {index}"} for index in range(100)])
    monkeypatch.setattr(gui_data, "objects_count", lambda query, **_kw: 1523)
    children, _selected, status, more_disabled = gui_app.run_search(
        {"q": "Germany", "n": 1, "limit": 100})
    assert len(children) == 100
    assert "найдено: 1\u00a0523" in status.children
    assert "показано: 100" in status.children
    assert more_disabled is False  # 1523 matches, only 100 are on screen


def test_run_search_calls_the_index_total_when_no_query_is_given(monkeypatch):
    monkeypatch.setattr(gui_data, "objects_search", lambda query, limit=30, **_kw: [
        {"object_id": "G1", "name": "One"}])
    monkeypatch.setattr(gui_data, "objects_count", lambda query, **_kw: 152262)
    _children, _selected, status, more_disabled = gui_app.run_search({"q": "", "n": 0})
    assert "в индексе: 152\u00a0262" in status.children
    assert more_disabled is False


def test_run_search_asks_for_the_limit_from_the_store(monkeypatch):
    seen = {}

    def fake_search(query, limit=30, **_kw):
        seen["limit"] = limit
        return [{"object_id": "G1", "name": "One"}]

    monkeypatch.setattr(gui_data, "objects_search", fake_search)
    monkeypatch.setattr(gui_data, "objects_count", lambda query, **_kw: 1)
    gui_app.run_search({"q": "G", "n": 1, "limit": 300})
    assert seen["limit"] == 300


def test_more_objects_grows_the_limit_and_reruns_the_search():
    store = gui_app.more_objects(1, {"q": "Germany", "n": 2, "limit": 100})
    assert store == {"q": "Germany", "n": 3, "limit": 200}
    assert gui_app.more_objects(1, None)["limit"] == 200


def test_run_search_reports_an_empty_result(monkeypatch):
    monkeypatch.setattr(gui_data, "objects_search", lambda query, limit=30, **_kw: [])
    monkeypatch.setattr(gui_data, "objects_count", lambda query, **_kw: 0)
    children, selected, status, more_disabled = gui_app.run_search({"q": "nope", "n": 2})
    assert selected is no_update
    assert children[0].children == "Ничего не найдено"
    assert "Ничего не найдено" in status.children
    assert more_disabled is True


def test_run_search_hints_that_the_index_is_empty(monkeypatch):
    monkeypatch.setattr(gui_data, "objects_search", lambda query, limit=30, **_kw: [])
    monkeypatch.setattr(gui_data, "objects_count", lambda query, **_kw: 0)
    children, _selected, status, _more = gui_app.run_search({"q": "", "n": 0})
    assert children[0].children == "Паспорта ещё не собраны"
    assert "Пересобрать паспорта" in status.children


def test_run_search_keeps_the_selection_when_many_results_arrive(monkeypatch):
    monkeypatch.setattr(gui_data, "objects_search", lambda query, limit=30, **_kw: [
        {"object_id": "G1", "name": "One"}, {"object_id": "G2", "name": "Two"}])
    monkeypatch.setattr(gui_data, "objects_count", lambda query, **_kw: 2)
    children, selected, _status, _more = gui_app.run_search(
        {"q": "G", "n": 3}, selected="G2")
    assert selected is no_update
    selected_buttons = [child for child in children
                        if getattr(child, "className", "").endswith("selected")]
    assert selected_buttons[0].id["index"] == "G2"


def test_run_search_does_not_keep_a_selection_that_left_the_results(monkeypatch):
    monkeypatch.setattr(gui_data, "objects_search", lambda query, limit=30, **_kw: [
        {"object_id": "G1", "name": "One"}])
    monkeypatch.setattr(gui_data, "objects_count", lambda query, **_kw: 1)
    _children, selected, _status, _more = gui_app.run_search({"q": "G", "n": 2},
                                                             selected="G9")
    assert selected == "G1"  # a single result is picked automatically


def test_run_search_shows_a_backend_error(monkeypatch):
    def broken(query, limit=30, **_kw):
        raise gui_data.GuiDataError("паспорта не собраны")

    monkeypatch.setattr(gui_data, "objects_search", broken)
    children, selected, status, more_disabled = gui_app.run_search({"q": "G", "n": 4})
    assert "паспорта не собраны" in children[0].children
    assert selected is no_update
    assert "недоступны" in status.children
    assert more_disabled is True


def test_queue_search_bumps_the_counter_and_resets_the_limit():
    assert gui_app.queue_search(1, None, "G1000", {"q": "old", "n": 3, "limit": 300}) == {
        "q": "G1000", "n": 4, "limit": 100}
    assert gui_app.queue_search(None, 1, None, None) == {"q": "", "n": 1, "limit": 100}


PASSPORT = {
    "object": {"object_id": "G1000", "object_type": "location",
               "name": "Ayno Mena solar farm", "country": "Afghanistan",
               "latitude": 36.1, "longitude": 69.2,
               "wiki_url": "https://www.gem.wiki/Ayno_Mena_solar_farm",
               "kind": "Solar", "dataset_code": "gem_power", "updated_at": ""},
    "sources": [{"filename": "book.xlsx", "sheet_name": "Power facilities",
                 "row_number": 7, "layer": "silver", "table_value": "silver:7",
                 "search_value": "G1000", "created_at": ""}],
    "attributes": {"type": "Solar", "country_area": "Afghanistan"},
    "map": {"points": [{"object_id": "G2", "name": "B", "latitude": 36.2,
                        "longitude": 69.3}],
            "center": {"object_id": "G1000", "name": "Ayno", "latitude": 36.1,
                       "longitude": 69.2},
            "total": 2,
            "bounds": [[36.1, 69.2], [36.2, 69.3]]},
}


def _text(component):
    children = getattr(component, "children", None)
    if isinstance(children, str):
        return children
    if isinstance(children, (list, tuple)):
        return " ".join(_text(child) for child in children)
    return ""


def test_show_object_builds_the_card_the_markers_and_the_sources(monkeypatch):
    monkeypatch.setattr(gui_data, "object_passport", lambda object_id, **_kw: PASSPORT)
    (card, markers, selected_center, selected_radius, map_center, map_zoom,
     caption, sources, signature) = gui_app.show_object("G1000")
    assert any(getattr(child, "className", "") == "passport" for child in card.children)
    assert "Ayno Mena solar farm" in _text(card)
    assert "Afghanistan" in _text(card)
    assert len(markers) == 1  # the neighbour; the selected object is its own marker
    assert markers[0].id["index"] == "G2"
    assert selected_center == [36.1, 69.2] and selected_radius == 9
    assert map_center == pytest.approx([36.15, 69.25])
    assert 2 <= map_zoom <= 9
    assert caption.startswith("★ выбранный объект")
    assert "1 из 2" in caption
    assert sources.children[1].children[1].id["type"] == "object-source"
    assert signature == {"country": "Afghanistan", "datasets": []}


def test_show_object_does_not_rebuild_the_points_of_the_same_country(monkeypatch):
    monkeypatch.setattr(gui_data, "object_passport", lambda object_id, **_kw: PASSPORT)
    answer = gui_app.show_object("G1000", shown={"country": "Afghanistan",
                                                 "datasets": []})
    markers, map_center, map_zoom = answer[1], answer[4], answer[5]
    assert markers is no_update  # the dots stay as they are
    assert map_center is no_update and map_zoom is no_update


def test_source_list_counts_the_rows_and_shows_the_row_id():
    sources = [{"filename": "book.xlsx", "sheet_name": "Power facilities",
                "row_number": 34412, "layer": "silver", "source_id": "G100000820448",
                "table_value": "silver:7", "search_value": "L100000817486"}]
    view = components.source_list(sources)
    assert "источников: 1" in view.children[0].children
    card = view.children[1]
    assert "ID G100000820448" in card.children[0].children[1].children


def test_source_list_explains_a_single_row():
    view = components.source_list([{"filename": "book.xlsx", "row_number": 1}])
    assert "одна строка" in view.children[0].children


def test_run_search_passes_the_selected_books(monkeypatch):
    seen = {}

    def fake_search(query, limit=30, datasets=None):
        seen["search"] = datasets
        return [{"object_id": "G1", "name": "One"}]

    def fake_count(query, datasets=None):
        seen["count"] = datasets
        return 1

    monkeypatch.setattr(gui_data, "objects_search", fake_search)
    monkeypatch.setattr(gui_data, "objects_count", fake_count)
    gui_app.run_search({"q": "G", "n": 1}, datasets=["gem_a"])
    assert seen == {"search": ["gem_a"], "count": ["gem_a"]}


def test_show_object_passes_the_selected_books(monkeypatch):
    seen = {}

    def fake_passport(object_id, datasets=None):
        seen["datasets"] = datasets
        return PASSPORT

    monkeypatch.setattr(gui_data, "object_passport", fake_passport)
    answer = gui_app.show_object("G1000", datasets=["gem_a"])
    assert seen["datasets"] == ["gem_a"]
    assert answer[8] == {"country": "Afghanistan", "datasets": ["gem_a"]}


def test_show_object_without_a_selection_keeps_the_map(monkeypatch):
    (card, markers, selected_center, selected_radius, map_center, map_zoom,
     caption, sources, signature) = gui_app.show_object(None)
    assert card.children == "Выберите объект"
    assert markers is no_update and selected_center is no_update
    assert selected_radius is no_update
    assert map_center is no_update and map_zoom is no_update
    assert caption == "—"
    assert sources.children == "—"
    assert signature is no_update


def test_show_object_reports_a_missing_passport(monkeypatch):
    def broken(object_id, **_kw):
        raise gui_data.GuiDataError("Объект не найден в паспортах")

    monkeypatch.setattr(gui_data, "object_passport", broken)
    (card, markers, _center, _radius, _map_center, _zoom, caption,
     _sources, signature) = gui_app.show_object("G0")
    assert "не найден" in card.children
    assert markers is no_update
    assert caption == "—"
    assert signature is no_update


def test_select_object_uses_the_clicked_button(monkeypatch):
    monkeypatch.setattr(gui_app, "_pattern_index", lambda: "G1000")
    assert gui_app.select_object(1) == "G1000"


def test_select_object_ignores_rendering_without_a_click():
    assert gui_app.select_object(0) is no_update


def test_pick_map_point_selects_the_clicked_marker(monkeypatch):
    monkeypatch.setattr(gui_app, "_pattern_index", lambda: "L9")
    assert gui_app.pick_map_point(1) == "L9"
    monkeypatch.setattr(gui_app, "_pattern_index", lambda: None)
    assert gui_app.pick_map_point(0) is no_update


def test_open_source_jumps_to_the_table_with_the_search(monkeypatch):
    monkeypatch.setattr(gui_app, "_pattern_payload",
                        lambda: {"table": "silver:7", "search": "G1000", "row": 7})
    page, table, search, clicks = gui_app.open_source(1, 4)
    assert page == "tables"
    assert table == "silver:7"
    assert search == "G1000"
    assert clicks == 5


def test_open_source_without_a_payload_does_nothing():
    assert gui_app.open_source(1, 4) == (no_update, no_update, no_update, no_update)


def test_open_passport_from_tables_carries_the_search_box():
    page, store = gui_app.open_passport_from_tables(1, "G1000", "", {"q": "", "n": 3})
    assert page == "objects"
    assert store == {"q": "G1000", "n": 4, "limit": 100}
    _page, store = gui_app.open_passport_from_tables(1, "", "G1000", {"q": "", "n": 0})
    assert store == {"q": "G1000", "n": 1, "limit": 100}


def test_reindex_objects_reports_counts_and_refreshes_the_book_list(monkeypatch):
    monkeypatch.setattr(gui_data, "index_objects", lambda: {
        "objects": 12, "rows": 30, "with_coordinates": 5, "with_wiki": 4})
    monkeypatch.setattr(gui_data, "objects_datasets", lambda: BOOKS)
    status, books = gui_app.reindex_objects(1)
    assert "12" in status.children and "30" in status.children
    assert "5" in status.children and "4" in status.children
    assert books[0]["value"] == "gem_global_integrated_power"


def test_reindex_objects_ignores_the_initial_call():
    assert gui_app.reindex_objects(0) == (no_update, no_update)
