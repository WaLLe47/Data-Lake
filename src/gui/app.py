"""Dash front end for the Energy Data Lake.

Sidebar navigation over four pages: the automatic dashboard, the server-paginated
table browser, object passports (GEM id → wiki page → source rows → map) and the
upload/run screen. Server-side work stays where it was — this module only shapes
components and figures.

The app runs two ways: mounted into the FastAPI application at ``/dash`` (the
Docker route, one port for everything) and standalone with ``python -m gui`` on
8050 for development.

The layout is static on purpose: Dash evaluates a layout *function* when the app
is created, and the API imports this module while its own catalog schema may not
exist yet. Lists arrive by callback on page load instead.
"""

import json
from pathlib import Path

import dash
from dash import ALL, Input, Output, State, ctx, dcc, html, no_update

from gui import components, data, figures
from gui.theme import PLOTLY_CONFIG, integer

ASSETS = Path(__file__).parent / "assets"
TABLE_LIMIT = components.TABLE_LIMIT
SEARCH_LIMIT = 100

PAGES = (("dashboard", "Дашборд"), ("tables", "Таблицы"),
         ("objects", "Объекты"), ("loads", "Загрузка"))


def create_app(server=None, requests_pathname_prefix="/", routes_pathname_prefix="/",
               **kwargs):
    """Build the Dash app.

    ``server`` is an existing FastAPI/Flask application; when it is given, Dash
    registers its routes there instead of creating its own. Both prefixes must
    match the mount point and end with a slash.
    """
    options = dict(
        title="Energy Data Lake",
        update_title=None,
        assets_folder=str(ASSETS),
        requests_pathname_prefix=requests_pathname_prefix,
        routes_pathname_prefix=routes_pathname_prefix,
        **kwargs,
    )
    if server is not None:
        options["server"] = server
    app = dash.Dash(__name__, **options)
    app.layout = serve_layout()
    register_callbacks(app)
    return app


# --- layout ----------------------------------------------------------------

def serve_layout():
    return html.Div(className="app", children=[
        html.Aside(className="sidebar", children=[
            html.Div(className="brand", children=[
                html.Div("EDL", className="brand-mark"),
                html.Span("Energy Data Lake"),
            ]),
            html.Nav(className="nav", children=[
                html.Button(title, id=f"nav-{name}", n_clicks=0,
                            className="nav-item" + (" active" if name == "dashboard" else ""))
                for name, title in PAGES
            ]),
            html.Div(className="sidebar-foot", children=[
                html.A("Старый интерфейс", href="/"),
                html.Span("GEM · Data Lake"),
            ]),
        ]),
        html.Main(className="content", children=[
            html.Div(className="content-top", children=[
                html.H1("Дашборд", id="page-title"),
                html.Div(id="health", className="health"),
            ]),
            html.Div(id="banner"),
            html.Div(id="page-dashboard", className="page active", children=dashboard_tab()),
            html.Div(id="page-tables", className="page", children=tables_tab()),
            html.Div(id="page-objects", className="page", children=objects_tab()),
            html.Div(id="page-loads", className="page", children=loads_tab()),
        ]),
        dcc.Store(id="page-store", data="dashboard"),
        dcc.Store(id="init-store", data={"start": True}),
        dcc.Store(id="catalog-store", data=[]),
        dcc.Store(id="tables-store", data=[]),
        dcc.Store(id="table-offset", data=0),
        dcc.Store(id="object-query-store", data={"q": "", "n": 0}),
        dcc.Store(id="object-selected", data=None),
        dcc.Store(id="map-country", data=None),
        dcc.Interval(id="runs-tick", interval=10_000, n_intervals=0),
        dcc.Interval(id="health-tick", interval=60_000, n_intervals=0),
        html.Button(id="runs-now", n_clicks=0, style={"display": "none"}),
        html.Div(id="resize-tick", style={"display": "none"}),
    ])


def dashboard_tab():
    return html.Div(children=[
        html.Div(className="toolbar", children=[
            html.Div(className="field", children=[
                html.Label("Набор данных", className="label"),
                dcc.Dropdown(id="ds", options=[], value=None, clearable=False),
            ]),
            html.Div(className="field small", children=[
                html.Label("Лист", className="label"),
                dcc.Dropdown(id="sh", options=[], value=None, clearable=False),
            ]),
            html.Button("Обновить", id="refresh-btn", n_clicks=0, className="action"),
            html.Span("—", id="last-run", className="badge"),
        ]),
        dcc.Loading(html.Div(id="kpis", className="kpis"), type="circle"),
        dcc.Loading(html.Div(className="grid", children=[
            graph_card("Структура", "donut"),
            graph_card("Динамика по годам", "trend"),
            graph_card("Распределение", "bars"),
            graph_card("Год и мощность", "scatter"),
            html.Div(className="card wide", children=[
                html.H2("Качество данных и перевод"),
                html.P("проверки по загруженным книгам и прогресс перевода", className="sub"),
                html.Div(id="quality", className="quality"),
            ]),
        ]), type="circle"),
    ])


def graph_card(title, name):
    return html.Div(className="card", children=[
        html.H2(title),
        html.P("", id=f"{name}-sub", className="sub"),
        dcc.Graph(id=f"{name}-graph", figure=figures.empty(), config=PLOTLY_CONFIG,
                  style={"height": "260px", "width": "100%"}),
    ])


def tables_tab():
    return html.Div(className="card", children=[
        html.Div(className="card-head", children=[
            html.H2("Просмотр таблиц"),
            html.Span(id="table-total", className="badge"),
        ]),
        html.Div(className="toolbar", style={"marginTop": "12px"}, children=[
            html.Div(className="field", children=[
                html.Label("Таблица", className="label"),
                dcc.Dropdown(id="table-select", options=[], value=None,
                             placeholder="Выберите таблицу…", clearable=False),
            ]),
            html.Div(className="field", children=[
                html.Label("Поиск", className="label"),
                dcc.Input(id="table-search", type="text", placeholder="Текст"),
            ]),
            html.Div(className="field small", children=[
                html.Label("Столбец", className="label"),
                dcc.Dropdown(id="filter-column", options=[], value=None,
                             placeholder="Любой", clearable=True),
            ]),
            html.Div(className="field small", children=[
                html.Label("Содержит", className="label"),
                dcc.Input(id="filter-value", type="text", placeholder="Значение"),
            ]),
            html.Button("Найти", id="filter-apply", n_clicks=0, className="action"),
            html.Button("Паспорт", id="table-passport-btn", n_clicks=0,
                        className="action ghost"),
        ]),
        html.Div(className="toolbar", style={"margin": "10px 0 0"}, children=[
            dcc.Checklist(id="lang-ru",
                          options=[{"label": "Переводить на русский", "value": "ru"}],
                          value=["ru"], className="badge",
                          inputStyle={"marginRight": "7px"}),
            html.Span(id="translation-progress", className="badge"),
            html.A("Скачать перевод", id="download-ru", className="badge", href="#"),
            html.A("Скачать исходник", id="download-source", className="badge", href="#"),
        ]),
        html.Div(id="table-body", children=components.empty_table("Выберите таблицу.")),
        html.Div(className="foot", children=[
            html.Span(id="table-range"),
            html.Div(className="pager", children=[
                html.Button("Назад", id="page-prev", n_clicks=0, disabled=True),
                html.Button("Дальше", id="page-next", n_clicks=0, disabled=True),
            ]),
        ]),
    ])


def objects_tab():
    return html.Div(className="stack", children=[
        html.Div(className="card", children=[
            html.Div(className="card-head", children=[
                html.H2("Паспорта объектов"),
                html.Span("GEM ID · wiki · координаты", className="badge"),
            ]),
            html.P("Найдите GEM ID, ID строки, название или страну, откройте паспорт "
                   "и посмотрите, из какой таблицы и строки пришли цифры.", className="sub"),
            html.Div(className="toolbar", style={"marginTop": "10px"}, children=[
                html.Div(className="field grow", children=[
                    html.Label("Поиск", className="label"),
                    dcc.Input(id="object-query", type="text",
                              placeholder="G100001057899, 1023.77kWp, Germany, шахта…"),
                ]),
                html.Div(className="field", children=[
                    html.Label("Книги", className="label"),
                    dcc.Dropdown(id="object-datasets", options=[], value=[], multi=True,
                                 placeholder="Все книги"),
                ]),
                html.Button("Найти", id="object-search-btn", n_clicks=0,
                            className="action"),
                html.Button("Пересобрать паспорта", id="object-index-btn", n_clicks=0,
                            className="action ghost"),
            ]),
            html.Div(id="object-index-status", className="note"),
        ]),
        html.Div(className="grid", children=[
            html.Div(className="card", children=[
                html.Div(className="card-head", children=[
                    html.H2("Результаты"),
                    html.Span(id="object-status", className="badge"),
                ]),
                html.P("", className="sub"),
                html.Div(id="object-results", className="object-results",
                         children=html.Div("Введите запрос", className="empty")),
                html.Div(className="foot", children=[
                    html.Button("Показать ещё", id="object-more-btn", n_clicks=0,
                                className="action ghost", disabled=True),
                ]),
            ]),
            html.Div(className="card", children=[
                html.H2("Паспорт"),
                html.P("", className="sub"),
                html.Div(id="object-passport",
                         children=html.Div("Выберите объект", className="empty")),
            ]),
        ]),
        html.Div(className="card", children=[
            html.H2("Карта"),
            html.P("клик по точке открывает её паспорт; слой «Спутник / Схема» — "
                   "в левом верхнем углу карты", className="sub"),
            html.Div(id="object-map-wrap", children=components.map_skeleton()),
            html.Div(id="object-map-caption", className="sub",
                     style={"marginTop": "6px"}),
        ]),
        html.Div(className="card", children=[
            html.H2("Источники данных"),
            html.P("таблицы и строки, из которых собран паспорт", className="sub"),
            html.Div(id="object-sources", children=html.Div("—", className="empty")),
        ]),
    ])


def loads_tab():
    return html.Div(children=[
        html.Div(className="card", style={"marginBottom": "14px"}, children=[
            html.H2("Загрузить книгу"),
            html.P("Файл сразу уйдёт в обработку и в хранилище", className="sub"),
            dcc.Upload(id="upload", multiple=False, children=html.Div([
                html.Div("⇧", className="upload-icon"),
                html.Div("Перетащите .xlsx сюда или выберите файл"),
                html.Div("до 100 МБ, обработка запустится сразу", className="upload-hint"),
            ], className="upload")),
            html.Div(id="upload-msg", className="note"),
        ]),
        html.Div(className="card", children=[
            html.Div(className="card-head", children=[
                html.H2("Запуски"),
                html.Span("0", id="run-count", className="badge"),
            ]),
            html.Div(id="runs", className="runs",
                     children=[html.Div("Загрузка…", className="empty")]),
        ]),
    ])


# --- callbacks -------------------------------------------------------------
# Defined at module level so tests can call them without a Dash request context;
# register_callbacks only wires ids to them.

def switch_page(_dashboard, _tables, _objects, _loads):
    trigger = _triggered() or "nav-dashboard"
    return str(trigger).replace("nav-", "", 1)


def resize_map(page, current):
    """Ask Leaflet to re-measure.

    The map lives on a hidden page at startup, so it mounts with a 0×0 container
    and renders no tiles. React-Leaflet calls ``invalidateSize`` whenever this
    prop changes, so bumping it on a page switch fixes the blank map.
    """
    return int(current or 0) + 1


def apply_page(page):
    page = page if page in dict(PAGES) else "dashboard"
    pages = tuple(f"page{' active' if name == page else ''}" for name, _ in PAGES)
    navs = tuple(f"nav-item{' active' if name == page else ''}" for name, _ in PAGES)
    return (*pages, *navs, dict(PAGES)[page])


def load_catalog(_init, _refresh, _clicks, current_dataset, current_table):
    """Datasets and tables lists, loaded on page load and on "Обновить"."""
    banner = ""
    try:
        datasets = data.catalog()
    except data.GuiDataError as exc:
        datasets = []
        banner = html.Div(f"Каталог недоступен: {exc}", className="alert")
    try:
        tables = data.tables()
    except data.GuiDataError:
        tables = []
    try:
        books = components.book_options(data.objects_datasets())
    except data.GuiDataError:
        books = []

    options = components.dataset_options(datasets)
    values = [item["value"] for item in options]
    value = current_dataset if current_dataset in values else (values[0] if values else None)

    table_options = components.table_options(tables)
    table_values = [item["value"] for item in table_options]
    table_value = (current_table if current_table in table_values
                   else (table_values[0] if table_values else None))
    return (options, value, datasets, tables, table_options, banner, table_value, books)


def fill_sheets(code, datasets, current):
    dataset = next((item for item in datasets or [] if item.get("code") == code), None)
    options = components.sheet_options(dataset)
    values = [item["value"] for item in options]
    value = current if current in values else (values[0] if values else None)
    return options, value


def poll_runs(_ticks, _clicks):
    recent = []
    try:
        recent = data.runs(limit=12)
    except Exception:
        recent = []

    try:
        progress = components.translation_progress(data.translation_status())
    except Exception:
        progress = "перевод: —"

    return (components.runs_view(recent), str(len(recent)),
            components.last_run_badge(recent), progress)


def poll_health(_ticks, _clicks):
    """Health is polled slower than the run list: it talks to Airflow and S3."""
    try:
        status = data.health()
        healthy = status.get("status") == "ok" and status.get("storage") != "unavailable"
        text = "Система работает" if healthy else (
            "Хранилище недоступно" if status.get("storage") == "unavailable"
            else "Есть проблемы")
    except Exception:
        healthy, text = False, "Нет подключения"
    return components.health_view(text, healthy)


def refresh_dashboard(dataset, sheet, _clicks):
    quality = _quality_cards()
    if not dataset or not sheet:
        return (_error_cards("Выберите набор и лист"), figures.empty(), "",
                figures.empty(), "", figures.empty(), "", figures.empty(), "", quality)
    try:
        payload = data.insight(dataset, sheet)
    except data.GuiDataError as exc:
        return (_error_cards(str(exc)), figures.empty(), "", figures.empty(), "",
                figures.empty(), "", figures.empty(), "", quality)

    rows = payload.get("rows") or 0
    kpis = payload.get("kpis") or {}
    donut = payload.get("donut")
    bars = payload.get("bars")
    measure_label = (payload.get("measure") or {}).get("label") or ""
    year_label = (payload.get("year") or {}).get("label") or ""

    donut_figure = (figures.donut(components.donut_with_rest(donut, rows))
                    if donut and rows else figures.empty())
    donut_sub = f"по колонке «{donut['column']}», топ-7" if donut else "категория не найдена"
    trend_sub = (f"годы «{year_label}»" + (f", сумма «{measure_label}»" if measure_label else "")
                 if payload.get("trend") and year_label else "годы не найдены")
    bars_sub = f"по колонке «{bars['column']}», топ-10" if bars else "категория не найдена"
    scatter_sub = ("год × мощность, логарифмическая шкала" if payload.get("scatter")
                   else "нет пары «год × показатель»")
    return (components.kpi_row(kpis), donut_figure, donut_sub,
            figures.trend(payload.get("trend")), trend_sub,
            figures.bars((bars or {}).get("items")), bars_sub,
            figures.scatter(payload.get("scatter")), scatter_sub, quality)


def show_table(value, _prev, _next, _apply, lang_choice, _submit,
               offset, search, column, filter_value, tables):
    offset = int(offset or 0)
    trigger = _triggered()
    if trigger == "page-prev":
        offset = max(0, offset - TABLE_LIMIT)
    elif trigger == "page-next":
        offset += TABLE_LIMIT
    else:
        offset = 0

    layer, _, table_id = (value or "").partition(":")
    if not layer or not table_id:
        return (components.empty_table("Выберите таблицу."), "Нет строк", "", 0, [],
                True, True, "#", "#")

    lang = "ru" if "ru" in (lang_choice or []) else "source"
    try:
        page = data.table_page(layer, table_id, offset=offset, limit=TABLE_LIMIT,
                               search=search or "", column=column or "",
                               value=filter_value or "", lang=lang)
    except data.GuiDataError as exc:
        return (components.empty_table(str(exc)), "—", "", offset, [], offset == 0, True,
                "#", "#")

    total = int(page.get("total") or 0)
    shown = len(page.get("rows") or [])
    columns = [{"label": name, "value": name} for name in page.get("columns") or []]
    run_id = _run_for(tables, layer, table_id)
    download_ru = f"/api/runs/{run_id}/sheets/{table_id}/data?lang=ru" if run_id else "#"
    download_source = f"/api/runs/{run_id}/sheets/{table_id}/data" if run_id else "#"
    return (components.table_view(page), components.table_footer(page, offset),
            components.table_caption(page), offset, columns,
            offset == 0, offset + shown >= total, download_ru, download_source)


def handle_upload(contents, filename, clicks):
    if not contents:
        return "", clicks
    try:
        payload = data.decode_upload(contents)
        result = data.save_upload(filename, payload)
    except data.GuiDataError as exc:
        return html.Span(str(exc), className="msg-bad"), (clicks or 0) + 1
    if result.get("auto_started"):
        message = html.Span(f"Книга «{result['filename']}» загружена, обработка запущена.",
                            className="msg-ok")
    else:
        message = html.Span(
            f"Книга «{result['filename']}» загружена, но обработку запустить не удалось: "
            f"{result.get('warning') or ''}", className="msg-bad")
    return message, (clicks or 0) + 1


# --- object passports ------------------------------------------------------

def queue_search(_clicks, _submit, query, current):
    previous = int((current or {}).get("n") or 0)
    return {"q": str(query or "").strip(), "n": previous + 1, "limit": SEARCH_LIMIT}


def more_objects(_clicks, current):
    """Load another page of results: the query store carries the limit."""
    store = dict(current or {})
    store["limit"] = int(store.get("limit") or SEARCH_LIMIT) + SEARCH_LIMIT
    store["n"] = int(store.get("n") or 0) + 1
    return store


def run_search(store, datasets=None, selected=None):
    query = str((store or {}).get("q") or "")
    limit = max(SEARCH_LIMIT, min(int((store or {}).get("limit") or SEARCH_LIMIT), 500))
    try:
        rows = data.objects_search(query, limit=limit, datasets=datasets)
    except data.GuiDataError as exc:
        return ([html.Div(str(exc), className="empty")], no_update,
                html.Span("паспорта недоступны", className="msg-bad"), True)
    try:
        total = data.objects_count(query, datasets=datasets)
    except Exception:
        total = len(rows)

    if not rows:
        if not query:
            return ([html.Div("Паспорта ещё не собраны", className="empty")], no_update,
                    html.Span("нажмите «Пересобрать паспорта»", className="msg-bad"), True)
        return ([html.Div("Ничего не найдено", className="empty")], no_update,
                html.Span("Ничего не найдено", className="msg-bad"), True)

    ids = {str(row.get("object_id")) for row in rows}
    keep = str(selected) if selected in ids else None
    if keep:
        picked = no_update  # already shown, no need to re-render the passport
    elif len(rows) == 1:
        picked = str(rows[0]["object_id"])
    else:
        picked = no_update
    if query:
        status = html.Span(f"найдено: {integer(total)} · показано: {integer(len(rows))}",
                           className="badge")
    else:
        status = html.Span(f"в индексе: {integer(total)} · показано: {integer(len(rows))}",
                           className="badge")
    return (components.object_results(rows, keep), picked, status, len(rows) >= total)


def select_object(_clicks):
    index = _pattern_index()
    return index if index else no_update


def pick_map_point(_clicks):
    """Clicking a dot on the map opens that object's passport."""
    index = _pattern_index()
    return index if index else no_update


def show_object(object_id, datasets=None, shown=None):
    """Passport, selected marker and — only when the country changes — the dots.

    Rebuilding the whole map on every click re-mounted Leaflet with thousands of
    markers and froze the browser, so the map itself is static and the dots are
    refreshed only when the country or the book filter changes.
    """
    nothing = (html.Div("Выберите объект", className="empty"),
               no_update, no_update, no_update,
               no_update, no_update, "—", html.Div("—", className="empty"),
               no_update)
    if not object_id:
        return nothing
    try:
        passport = data.object_passport(object_id, datasets=datasets)
    except data.GuiDataError as exc:
        return (html.Div(str(exc), className="empty"),
                no_update, no_update, no_update,
                no_update, no_update, "—", html.Div("—", className="empty"),
                no_update)

    context = passport.get("map") or {}
    obj = passport.get("object") or {}
    signature = {"country": obj.get("country"), "datasets": sorted(datasets or [])}
    same = bool(shown) and shown == signature

    points = no_update if same else components.map_markers(context)
    center, zoom = components.map_focus(context)
    has_coordinates = obj.get("latitude") is not None and obj.get("longitude") is not None
    return (components.passport_view(passport),
            points,
            [obj["latitude"], obj["longitude"]] if has_coordinates else no_update,
            9 if has_coordinates else 0,
            no_update if same or center is None else center,
            no_update if same or zoom is None else zoom,
            components.map_caption(context),
            components.source_list(passport.get("sources")),
            signature)


def open_source(_clicks, apply_clicks):
    payload = _pattern_payload()
    if not payload:
        return no_update, no_update, no_update, no_update
    return ("tables", payload.get("table") or no_update,
            payload.get("search") or "", (int(apply_clicks or 0)) + 1)


def open_passport_from_tables(_clicks, search, filter_value, current):
    query = str(search or "").strip() or str(filter_value or "").strip()
    previous = int((current or {}).get("n") or 0)
    return "objects", {"q": query, "n": previous + 1, "limit": SEARCH_LIMIT}


def reindex_objects(_clicks):
    if not _clicks:
        return no_update, no_update
    try:
        result = data.index_objects()
    except data.GuiDataError as exc:
        return html.Span(f"Не удалось: {exc}", className="msg-bad"), no_update
    status = html.Span(
        f"паспорта: {result.get('objects', 0)}, строк: {result.get('rows', 0)}, "
        f"с координатами: {result.get('with_coordinates', 0)}, "
        f"с wiki: {result.get('with_wiki', 0)}", className="badge")
    try:
        books = components.book_options(data.objects_datasets())
    except data.GuiDataError:
        books = no_update
    return status, books


# --- wiring ----------------------------------------------------------------

def register_callbacks(app):
    app.callback(
        Output("runs", "children"),
        Output("run-count", "children"),
        Output("last-run", "children"),
        Output("translation-progress", "children"),
        Input("runs-tick", "n_intervals"),
        Input("runs-now", "n_clicks"),
    )(poll_runs)

    app.callback(
        Output("health", "children"),
        Input("health-tick", "n_intervals"),
        Input("runs-now", "n_clicks"),
    )(poll_health)

    app.callback(
        Output("page-store", "data"),
        Input("nav-dashboard", "n_clicks"),
        Input("nav-tables", "n_clicks"),
        Input("nav-objects", "n_clicks"),
        Input("nav-loads", "n_clicks"),
    )(switch_page)

    app.callback(
        Output("object-map", "invalidateSize"),
        Input("page-store", "data"),
        State("object-map", "invalidateSize"),
        prevent_initial_call=True,
    )(resize_map)

    app.callback(
        Output("page-dashboard", "className"),
        Output("page-tables", "className"),
        Output("page-objects", "className"),
        Output("page-loads", "className"),
        Output("nav-dashboard", "className"),
        Output("nav-tables", "className"),
        Output("nav-objects", "className"),
        Output("nav-loads", "className"),
        Output("page-title", "children"),
        Input("page-store", "data"),
    )(apply_page)

    app.callback(
        Output("ds", "options"),
        Output("ds", "value"),
        Output("catalog-store", "data"),
        Output("tables-store", "data"),
        Output("table-select", "options"),
        Output("banner", "children"),
        Output("table-select", "value"),
        Output("object-datasets", "options"),
        Input("init-store", "data"),
        Input("refresh-btn", "n_clicks"),
        Input("runs-now", "n_clicks"),
        State("ds", "value"),
        State("table-select", "value"),
    )(load_catalog)

    app.callback(
        Output("sh", "options"),
        Output("sh", "value"),
        Input("ds", "value"),
        Input("catalog-store", "data"),
        State("sh", "value"),
    )(fill_sheets)

    app.callback(
        Output("kpis", "children"),
        Output("donut-graph", "figure"),
        Output("donut-sub", "children"),
        Output("trend-graph", "figure"),
        Output("trend-sub", "children"),
        Output("bars-graph", "figure"),
        Output("bars-sub", "children"),
        Output("scatter-graph", "figure"),
        Output("scatter-sub", "children"),
        Output("quality", "children"),
        Input("ds", "value"),
        Input("sh", "value"),
        Input("refresh-btn", "n_clicks"),
    )(refresh_dashboard)

    app.callback(
        Output("table-body", "children"),
        Output("table-range", "children"),
        Output("table-total", "children"),
        Output("table-offset", "data"),
        Output("filter-column", "options"),
        Output("page-prev", "disabled"),
        Output("page-next", "disabled"),
        Output("download-ru", "href"),
        Output("download-source", "href"),
        Input("table-select", "value"),
        Input("page-prev", "n_clicks"),
        Input("page-next", "n_clicks"),
        Input("filter-apply", "n_clicks"),
        Input("lang-ru", "value"),
        Input("table-search", "n_submit"),
        State("table-offset", "data"),
        State("table-search", "value"),
        State("filter-column", "value"),
        State("filter-value", "value"),
        State("tables-store", "data"),
        prevent_initial_call=True,
    )(show_table)

    app.callback(
        Output("upload-msg", "children"),
        Output("runs-now", "n_clicks"),
        Input("upload", "contents"),
        State("upload", "filename"),
        State("runs-now", "n_clicks"),
        prevent_initial_call=True,
    )(handle_upload)

    app.callback(
        Output("object-query-store", "data"),
        Input("object-search-btn", "n_clicks"),
        Input("object-query", "n_submit"),
        State("object-query", "value"),
        State("object-query-store", "data"),
    )(queue_search)

    app.callback(
        Output("object-results", "children"),
        Output("object-selected", "data"),
        Output("object-status", "children"),
        Output("object-more-btn", "disabled"),
        Input("object-query-store", "data"),
        Input("object-datasets", "value"),
        State("object-selected", "data"),
    )(run_search)

    app.callback(
        Output("object-query-store", "data", allow_duplicate=True),
        Input("object-more-btn", "n_clicks"),
        State("object-query-store", "data"),
        prevent_initial_call=True,
    )(more_objects)

    app.callback(
        Output("object-selected", "data", allow_duplicate=True),
        Input({"type": "object-result", "index": ALL}, "n_clicks"),
        prevent_initial_call=True,
    )(select_object)

    app.callback(
        Output("object-selected", "data", allow_duplicate=True),
        Input({"type": "map-point", "index": ALL}, "n_clicks"),
        prevent_initial_call=True,
    )(pick_map_point)

    app.callback(
        Output("object-passport", "children"),
        Output("object-map-points", "children"),
        Output("object-map-selected", "center"),
        Output("object-map-selected", "radius"),
        Output("object-map", "center"),
        Output("object-map", "zoom"),
        Output("object-map-caption", "children"),
        Output("object-sources", "children"),
        Output("map-country", "data"),
        Input("object-selected", "data"),
        Input("object-datasets", "value"),
        State("map-country", "data"),
    )(show_object)

    app.callback(
        Output("page-store", "data", allow_duplicate=True),
        Output("table-select", "value", allow_duplicate=True),
        Output("table-search", "value"),
        Output("filter-apply", "n_clicks"),
        Input({"type": "object-source", "index": ALL}, "n_clicks"),
        State("filter-apply", "n_clicks"),
        prevent_initial_call=True,
    )(open_source)

    app.callback(
        Output("page-store", "data", allow_duplicate=True),
        Output("object-query-store", "data", allow_duplicate=True),
        Input("table-passport-btn", "n_clicks"),
        State("table-search", "value"),
        State("filter-value", "value"),
        State("object-query-store", "data"),
        prevent_initial_call=True,
    )(open_passport_from_tables)

    app.callback(
        Output("object-index-status", "children"),
        Output("object-datasets", "options", allow_duplicate=True),
        Input("object-index-btn", "n_clicks"),
        prevent_initial_call=True,
    )(reindex_objects)

    # Plotly measures its container when the figure is drawn. Pages other than the
    # dashboard used to be hidden with display:none, so their charts kept a zero
    # width until the window was resized. The pages now keep their layout, and this
    # nudge covers the remaining cases (width changes after a sidebar/scrollbar
    # shift); the window resize event also makes Leaflet re-run invalidateSize.
    app.clientside_callback(
        """
        function(page) {
            window.setTimeout(function () {
                document.querySelectorAll('.js-plotly-plot').forEach(function (node) {
                    if (window.Plotly && node.data) { window.Plotly.Plots.resize(node); }
                });
                window.dispatchEvent(new Event('resize'));
            }, 150);
            return page || 'resize';
        }
        """,
        Output("resize-tick", "children"),
        Input("page-store", "data"),
    )


# --- helpers ---------------------------------------------------------------

def _triggered():
    try:
        return ctx.triggered_id
    except Exception:  # called outside a Dash request (tests, direct calls)
        return None


def _changed_value():
    """(prop_id, value) of the last pattern-matching input that actually fired."""
    try:
        triggered = ctx.triggered
    except Exception:
        return None, None
    for item in reversed(triggered or []):
        if item.get("value"):
            return item.get("prop_id", ""), item.get("value")
    return None, None


def _pattern_payload():
    prop_id, value = _changed_value()
    if not value or not prop_id:
        return None
    try:
        return json.loads(prop_id.rsplit(".", 1)[0])
    except (json.JSONDecodeError, IndexError):
        return None


def _pattern_index():
    payload = _pattern_payload()
    return (payload or {}).get("index")


def _run_for(tables, layer, table_id):
    for table in tables or []:
        if (str(table.get("layer")) == layer
                and str(table.get("table_id")) == str(table_id)):
            return table.get("run_id")
    return None


def _quality_cards():
    try:
        quality = data.quality()
    except Exception:
        return [html.Div("Качество данных недоступно", className="empty")]
    try:
        translation = data.translation_status()
    except Exception:
        translation = None
    return components.quality_row(quality, translation)


def _error_cards(message):
    return [html.Div(str(message), className="empty")]
