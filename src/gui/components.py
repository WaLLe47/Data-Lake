"""Small view builders for the Dash GUI.

Kept apart from ``app`` so the layout fragments can be inspected in tests
without a running server or a database.
"""

from datetime import datetime
import json
import math

import dash_leaflet as dl
from dash import html
from dash_ag_grid import AgGrid

from gui.theme import STATUS_NAMES, integer, number

TABLE_LIMIT = 50

TYPE_LABELS = {"mine": "шахта", "location": "площадка", "unit": "энергоблок",
               "project": "проект", "entity": "компания", "object": "объект"}
LAYER_ORDER = {"silver": 0, "gold": 1, "bronze": 2}

TILE_SATELLITE = ("https://server.arcgisonline.com/ArcGIS/rest/services/"
                  "World_Imagery/MapServer/tile/{z}/{y}/{x}")
TILE_SCHEME = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
SATELLITE_ATTRIBUTION = "Esri, Maxar, Earthstar Geographics"
SCHEME_ATTRIBUTION = "© OpenStreetMap contributors"


def kpi_cards(items):
    """items: (value, label, note) per card."""
    return [
        html.Div(className="kpi", children=[
            html.Div(str(label), className="kpi-label"),
            html.Div(str(value), className="kpi-value"),
            html.Div(str(note or ""), className="kpi-note"),
        ])
        for value, label, note in items
    ]


def kpi_row(kpis, measure=None):
    """The four headline numbers of one sheet."""
    measure_total = kpis.get("measure_total") if kpis else None
    distinct = kpis.get("distinct") if kpis else None
    measure_note = (f"«{kpis.get('measure_label')}»"
                    if kpis and kpis.get("measure_label")
                    else "числовой показатель не найден")
    distinct_note = (f"«{kpis.get('distinct_label')}»"
                     if kpis and kpis.get("distinct_label")
                     else "категория не найдена")
    items = [
        (integer(kpis.get("rows") if kpis else 0), "Строк", "в последней версии листа"),
        (integer(kpis.get("columns") if kpis else 0), "Колонок", "описано в каталоге"),
        (number(measure_total) if measure_total is not None else "—", "Сумма", measure_note),
        (integer(distinct) if distinct is not None else "—", "Значений", distinct_note),
    ]
    return kpi_cards(items)


def quality_cards(cards):
    return [html.Div(children=[html.B(str(value)), html.Span(str(label))])
            for value, label in cards]


def quality_row(quality, translation):
    """Data-quality counters and translation progress in one strip."""
    totals = (quality or {}).get("totals") or {}
    cards = [
        (integer(totals.get("passed")), "проверок пройдено"),
        (integer(totals.get("warnings")), "с замечаниями"),
        (integer(totals.get("failed")), "провалено"),
        (integer((quality or {}).get("unknown_columns")), "колонок не описано в словаре"),
        (integer((quality or {}).get("drift_findings")), "изменений схемы"),
    ]
    if translation and translation.get("total"):
        cards.append((integer(translation.get("done")),
                      f"переведено на русский из {integer(translation.get('total'))}"))
    return quality_cards(cards)


def _when(value):
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y %H:%M")
    if not value:
        return "—"
    return str(value)[:16].replace("T", " ")


def runs_view(runs):
    """The run list of the loads tab, newest first."""
    if not runs:
        return [html.Div("Запусков пока нет", className="empty")]
    rows = []
    for run in runs:
        status = str(run.get("status") or "")
        rows.append(html.Article(className="run", children=[
            html.Div(children=[
                html.Div(str(run.get("filename") or "—"), className="name"),
                html.Div(" · ".join(filter(None, [
                    _when(run.get("created_at")),
                    (f"{integer(run.get('row_count'))} строк"
                     if run.get("row_count") is not None else ""),
                ])), className="meta"),
            ]),
            html.Div(className="badge " + status, children=STATUS_NAMES.get(status, status)),
        ]))
    return rows


def last_run_badge(runs):
    if not runs:
        return "—"
    last = runs[0]
    status = STATUS_NAMES.get(last.get("status"), last.get("status"))
    return f"{status} · {_when(last.get('created_at'))}"


def health_view(status_text, healthy):
    return [html.Span(className="dot" + (" ok" if healthy else "")), html.Span(status_text)]


def translation_progress(translation):
    if not translation or not translation.get("total"):
        return "перевод: нет данных"
    text = (f"перевод: {integer(translation.get('done'))} "
            f"из {integer(translation.get('total'))}")
    if translation.get("failed"):
        text += f", ошибок {integer(translation.get('failed'))}"
    if translation.get("pending"):
        text += f" · в очереди {integer(translation.get('pending'))}"
    return text


def empty_table(message):
    return html.Div(message, className="empty")


def table_view(page):
    """Server-paginated table: the browser only ever receives this page.

    AG Grid rather than the deprecated dash_table, and no pagination of its own:
    paging is done by the callback against CSV/DuckDB, exactly like the JSON API.
    """
    if not page or not page.get("rows"):
        return empty_table("По фильтру строк нет.")
    names = list(page.get("columns") or [])
    row_data = [{name: ("" if row.get(name) is None else str(row.get(name)))
                 for name in names} for row in page["rows"]]
    return AgGrid(
        id="table-data",
        columnDefs=[{"field": name, "headerName": name, "resizable": True,
                     "sortable": False, "filter": False, "minWidth": 90} for name in names],
        rowData=row_data,
        defaultColDef={"resizable": True, "sortable": False, "filter": False,
                       "suppressHeaderMenuButton": True},
        dashGridOptions={"pagination": False, "rowHeight": 30, "headerHeight": 34,
                         "animateRows": False, "suppressCellFocus": True,
                         "tooltipShowDelay": 300},
        className="ag-theme-quartz data-grid",
        style={"height": "62vh", "width": "100%"},
    )


def table_footer(page, offset, limit=TABLE_LIMIT):
    if not page:
        return "Нет строк"
    total = int(page.get("total") or 0)
    shown = len(page.get("rows") or [])
    text = f"{offset + 1}–{offset + shown} из {integer(total)}" if total else "Нет строк"
    if page.get("lang") == "ru" and page.get("translated_cells"):
        text += f" · переведено ячеек на странице: {integer(page.get('translated_cells'))}"
    return text


def table_caption(page):
    if not page:
        return ""
    return f"{integer(page.get('total'))} строк"


def table_options(tables):
    """Silver first: that is the layer the dashboard and passports agree with."""
    ordered = sorted(tables or [], key=lambda table: LAYER_ORDER.get(
        str(table.get("layer")).lower(), 3))
    return [{"label": f"{table.get('filename')} · {str(table.get('layer', '')).upper()} · "
                      f"{table.get('display_name')}",
             "value": f"{table.get('layer')}:{table.get('table_id')}"}
            for table in ordered]


def dataset_options(datasets):
    return [{"label": dataset.get("name"), "value": dataset.get("code")} for dataset in datasets]


def book_options(books):
    """Workbook filter of the objects page: name plus how many objects it holds."""
    options = []
    for book in books or []:
        name = book.get("display_name") or book.get("dataset_code")
        objects = int(book.get("objects") or 0)
        label = f"{name} · {integer(objects)}" if objects else f"{name} · нет паспортов"
        options.append({"label": label, "value": book.get("dataset_code")})
    return options


def sheet_options(dataset):
    if not dataset:
        return []
    return [{"label": f"{sheet.get('name')} · {integer(sheet.get('rows'))}",
             "value": sheet.get("name")}
            for sheet in dataset.get("sheets") or []]


def donut_items(payload):
    """Top categories plus "Другое", so the ring always adds up to the row count."""
    if not payload:
        return []
    items = list(payload.get("items") or [])
    return items


def donut_with_rest(payload, rows):
    items = donut_items(payload)
    if items and rows:
        shown = sum(float(item.get("count") or 0) for item in items)
        rest = float(rows) - shown
        if rest > 0:
            items.append({"name": "Другое", "count": rest})
    return items


# --- object passports ------------------------------------------------------

def object_results(rows, selected=None):
    """Clickable search results; ids are pattern-matching ({'index': object_id})."""
    if not rows:
        return [html.Div("Ничего не найдено", className="empty")]
    buttons = []
    for row in rows:
        object_id = str(row.get("object_id") or "")
        title = str(row.get("name") or "(без названия)")
        meta = " · ".join(bit for bit in (object_id, row.get("country"),
                                          row.get("kind")) if bit)
        buttons.append(html.Button(
            id={"type": "object-result", "index": object_id},
            n_clicks=0,
            className="object-result" + (" selected" if object_id == selected else ""),
            children=[
                html.Div([html.Div(title, className="name"),
                          html.Div(meta, className="meta")]),
                html.Span(TYPE_LABELS.get(row.get("object_type"), "объект"),
                          className="badge"),
            ]))
    return buttons


def _value(value, empty="—"):
    text = str(value or "").strip()
    return text if text else empty


def passport_view(passport):
    """Identity of the object plus the attributes of its original row."""
    obj = (passport or {}).get("object") or {}
    attributes = (passport or {}).get("attributes") or {}
    coordinates = "—"
    if obj.get("latitude") is not None and obj.get("longitude") is not None:
        coordinates = f"{float(obj['latitude']):.4f}, {float(obj['longitude']):.4f}"
    wiki = obj.get("wiki_url")
    wiki_cell = (html.A("страница GEM ↗", href=wiki, target="_blank")
                 if wiki else html.Span("—"))

    rows = [
        ("GEM ID", html.Code(_value(obj.get("object_id")))),
        ("Название", _value(obj.get("name"))),
        ("Тип", TYPE_LABELS.get(obj.get("object_type"), "объект")),
        ("Страна", _value(obj.get("country"))),
        ("Вид", _value(obj.get("kind"))),
        ("Координаты", coordinates),
        ("Wiki", wiki_cell),
        ("Набор", _value(obj.get("dataset_code"))),
    ]
    return html.Div(children=[
        html.Dl(className="passport", children=[
            item
            for label, value in rows
            for item in (html.Dt(label), html.Dd(value))
        ]),
        html.Div("Атрибуты исходной строки", className="sub",
                 style={"marginTop": "14px"}),
        attributes_view(attributes),
    ])


def attributes_view(attributes):
    if not attributes:
        return html.Div("Атрибуты не найдены", className="empty")
    return html.Div(className="attributes", children=[
        html.Div(className="attribute", children=[html.Span(str(name)),
                                                  html.Span(str(value))])
        for name, value in attributes.items()
    ])


def source_list(sources):
    """Where the passport came from: workbook, sheet and row, with a jump button."""
    if not sources:
        return html.Div("Источники не найдены", className="empty")
    cards = []
    for source in sources:
        payload = json.dumps({"table": source.get("table_value") or "",
                              "search": source.get("search_value") or "",
                              "row": source.get("row_number")})
        cards.append(html.Div(className="source", children=[
            html.Div([
                html.Div(_value(source.get("filename")), className="name"),
                html.Div(" · ".join(filter(None, [
                    _value(source.get("sheet_name")),
                    f"строка {source.get('row_number')}",
                    str(source.get("layer") or "silver").upper(),
                    (f"ID {source.get('source_id')}" if source.get("source_id") else ""),
                ])), className="meta"),
            ]),
            html.Button("Открыть в таблицах",
                        id={"type": "object-source", "index": payload},
                        n_clicks=0, className="action ghost"),
        ]))
    note = " (в этой книге у объекта одна строка)" if len(sources) == 1 else ""
    header = html.Div(f"источников: {len(sources)}{note}", className="sub",
                      style={"margin": "0 0 6px"})
    return html.Div(className="sources", children=[header, *cards])


# --- map -------------------------------------------------------------------

def _plottable(points):
    return [point for point in points or []
            if point.get("latitude") is not None and point.get("longitude") is not None]


def _base_layer(title, url, attribution, checked=False):
    tile = dl.TileLayer(url=url, attribution=attribution, maxZoom=19)
    return dl.BaseLayer(children=[tile], name=title, checked=checked)


def map_skeleton(height="460px"):
    """The Leaflet map itself, built once.

    Markers live in their own LayerGroup and the selected object is its own
    CircleMarker, so picking another point only moves one marker. Rebuilding the
    whole map (with thousands of markers) on every click froze the browser.
    """
    return dl.Map(
        id="object-map",
        center=[20.0, 0.0],
        zoom=3,
        preferCanvas=True,
        invalidateSize=0,
        style={"height": height, "width": "100%"},
        children=[
            dl.LayersControl(children=[
                _base_layer("Спутник", TILE_SATELLITE, SATELLITE_ATTRIBUTION, checked=True),
                _base_layer("Схема", TILE_SCHEME, SCHEME_ATTRIBUTION),
            ]),
            dl.LayerGroup(id="object-map-points", children=[]),
            dl.CircleMarker(id="object-map-selected", center=[20.0, 0.0], radius=0,
                            color="#c2410c", fillColor="#f97316", fillOpacity=0.95,
                            weight=2),
        ])


def map_markers(context):
    """All objects of the country as small clickable dots (LayerGroup children)."""
    return [
        dl.CircleMarker(center=[point["latitude"], point["longitude"]],
                        radius=4, color="#1a4f75", fillColor="#1a4f75",
                        fillOpacity=0.55, weight=1,
                        id={"type": "map-point", "index": point.get("object_id")},
                        n_clicks=0)
        for point in _plottable((context or {}).get("points"))
    ]


def map_focus(context, width=1200, height=460):
    """Centre and zoom for the country's bounding box.

    Leaflet's fitBounds is client-side; the Dash callback needs plain numbers,
    so the zoom is approximated from the box and the map size.
    """
    bounds = (context or {}).get("bounds")
    if not bounds:
        return None, None
    (lat_min, lon_min), (lat_max, lon_max) = bounds
    center = [(lat_min + lat_max) / 2, (lon_min + lon_max) / 2]
    span_lon = max(lon_max - lon_min, 0.05)
    span_lat = max(lat_max - lat_min, 0.05)
    zoom_lon = math.log2(360.0 * width / (256.0 * span_lon))
    zoom_lat = math.log2(180.0 * height / (256.0 * span_lat))
    return center, max(2, min(9, int(round(min(zoom_lon, zoom_lat)))))


def map_caption(context):
    """How many objects are on the map. Rendered in HTML under the map: the
    in-plot caption used to be clipped by the map frame."""
    context = context or {}
    points = _plottable(context.get("points"))
    center = context.get("center") or {}
    if not points and center.get("latitude") is None:
        return "—"
    total = int(context.get("total") or 0)
    count = (f"{integer(len(points))} из {integer(total)}" if total
             else integer(len(points)))
    return f"★ выбранный объект · • {count} объектов страны"
