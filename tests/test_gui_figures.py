"""Plotly figures and view builders of the Dash GUI: no database, no browser."""

import json
import os
import sys
from pathlib import Path

import dash_leaflet as dl

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("CATALOG_DATABASE_URL", "postgresql://postgres:postgres@localhost/postgres")

from gui import components, figures  # noqa: E402


def test_bucket_by_decade_keeps_short_series_yearly():
    points = [{"year": year, "count": 1, "total": 0} for year in range(2010, 2020)]
    assert figures.bucket_by_decade(points) == points


def test_bucket_by_decade_sums_long_series():
    points = [{"year": 2000 + index, "count": index, "total": index * 2.0} for index in range(30)]
    buckets = figures.bucket_by_decade(points)
    assert [bucket["year"] for bucket in buckets] == [2000, 2010, 2020]
    assert sum(bucket["count"] for bucket in buckets) == sum(point["count"] for point in points)
    assert sum(bucket["total"] for bucket in buckets) == sum(point["total"] for point in points)


def test_donut_uses_a_hole_and_all_items():
    figure = figures.donut([{"name": "Solar", "count": 6}, {"name": "Coal", "count": 4}])
    trace = figure.data[0]
    assert trace.type == "pie"
    assert trace.hole == 0.62
    assert list(trace.labels) == ["Solar", "Coal"]
    assert sum(trace.values) == 10
    assert figure.layout.showlegend is True


def test_donut_without_items_is_an_empty_figure():
    figure = figures.donut([])
    assert not figure.data
    assert "Нет данных" in figure.layout.annotations[0].text


def test_trend_draws_bars_and_the_measured_sum():
    points = [{"year": 2019, "count": 5, "total": 12.5},
              {"year": 2020, "count": 2, "total": 7.0}]
    figure = figures.trend(points)
    assert [trace.type for trace in figure.data] == ["bar", "scatter"]
    assert figure.data[1].yaxis == "y2"
    assert figure.layout.showlegend is True


def test_trend_without_measure_has_only_bars():
    figure = figures.trend([{"year": 2020, "count": 3, "total": 0}])
    assert [trace.type for trace in figure.data] == ["bar"]


def test_bars_are_horizontal_and_largest_last():
    figure = figures.bars([{"name": "A", "count": 9}, {"name": "B", "count": 3}])
    trace = figure.data[0]
    assert trace.orientation == "h"
    # reversed input: the largest group ends up on top of the horizontal axis
    assert list(trace.y) == ["B", "A"]
    assert list(trace.x) == [3, 9]


def test_scatter_drops_non_positive_values_because_the_axis_is_logarithmic():
    figure = figures.scatter([{"x": 2020, "y": 100}, {"x": 2021, "y": 0}])
    assert figure.layout.yaxis.type == "log"
    assert list(figure.data[0].x) == [2020]
    assert list(figure.data[0].y) == [100]


def test_kpi_row_reports_missing_measure_and_category():
    cards = components.kpi_row({"rows": 1234, "columns": 5, "measure_total": None,
                                "distinct": None})
    values = [card.children[1].children for card in cards]
    labels = [card.children[0].children for card in cards]
    assert labels == ["Строк", "Колонок", "Сумма", "Значений"]
    assert values[0] == "1\u00a0234"
    assert values[2] == "—" and values[3] == "—"


def test_quality_row_adds_translation_only_when_there_is_something_to_translate():
    quality = {"totals": {"passed": 7, "warnings": 1, "failed": 0},
               "unknown_columns": 3, "drift_findings": 2}
    assert len(components.quality_row(quality, None)) == 5
    assert len(components.quality_row(quality, {"total": 10, "done": 4})) == 6


def test_runs_view_marks_status_and_handles_an_empty_list():
    runs = [{"filename": "book.xlsx", "status": "succeeded", "row_count": 42,
             "created_at": "2026-12-01T10:00:00+08:00"}]
    view = components.runs_view(runs)
    assert view[0].children[1].children == "Готово"
    assert "42" in view[0].children[0].children[1].children
    assert components.runs_view([])[0].children == "Запусков пока нет"


def test_table_view_renders_only_the_page_it_received():
    page = {"columns": ["name", "mw"], "rows": [{"name": "Plant", "mw": "120"}],
            "total": 500, "offset": 50, "limit": 50, "lang": "source", "translated_cells": 0}
    table = components.table_view(page)
    assert table.rowData == [{"name": "Plant", "mw": "120"}]
    assert [column["field"] for column in table.columnDefs] == ["name", "mw"]
    json.dumps(table.to_plotly_json(), ensure_ascii=False)  # must be serialisable as is
    assert components.table_footer(page, 50) == "51–51 из 500"


def test_table_view_without_rows_explains_why():
    view = components.table_view({"columns": [], "rows": [], "total": 0})
    assert view.children == "По фильтру строк нет."


def test_map_skeleton_has_tiles_and_empty_layers():
    component = components.map_skeleton()
    assert isinstance(component, dl.Map)
    layers = [child for child in component.children if isinstance(child, dl.LayersControl)]
    assert len(layers) == 1
    assert [layer.name for layer in layers[0].children] == ["Спутник", "Схема"]
    groups = [child for child in component.children if isinstance(child, dl.LayerGroup)]
    assert len(groups) == 1 and groups[0].id == "object-map-points"
    selected = [child for child in component.children if isinstance(child, dl.CircleMarker)]
    assert len(selected) == 1
    assert selected[0].id == "object-map-selected" and selected[0].radius == 0


def test_map_markers_build_one_clickable_dot_per_object():
    markers = components.map_markers({"points": [
        {"object_id": "L1", "latitude": 50.0, "longitude": 10.0},
        {"object_id": "L2", "latitude": 50.1, "longitude": 10.1},
        {"object_id": "L3", "latitude": None, "longitude": None},
    ]})
    assert len(markers) == 2
    assert markers[0].id == {"type": "map-point", "index": "L1"}
    assert markers[0].n_clicks == 0


def test_map_focus_fits_the_country():
    center, zoom = components.map_focus({"bounds": [[47.0, 5.0], [55.0, 15.0]]})
    assert center == [51.0, 10.0]
    assert 2 <= zoom <= 9
    assert components.map_focus({}) == (None, None)


def test_map_caption_reports_shown_and_total():
    caption = components.map_caption({
        "points": [{"latitude": 50.0, "longitude": 10.0},
                   {"latitude": 50.1, "longitude": 10.1}],
        "center": {"latitude": 50.0, "longitude": 10.0},
        "total": 4228,
    })
    assert caption == "★ выбранный объект · • 2 из 4\u00a0228 объектов страны"


def test_map_caption_without_points():
    assert components.map_caption({"points": [], "center": {}}) == "—"
