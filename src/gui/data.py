"""Data access for the Dash GUI.

The GUI is a second front end on the same catalog: every function here calls the
function the JSON API already uses, so numbers, filtering and translation stay
defined in one place. Imports are lazy on purpose — ``api`` imports the Dash app
back (to mount it), and a module-level import would close that circle.
"""

import base64
import binascii
import re
import uuid
from pathlib import Path

MAX_UPLOAD_BYTES = 100 * 1024 * 1024
UPLOAD_NAME = re.compile(r"[\w .()\-]+\.xlsx", re.IGNORECASE)


class GuiDataError(Exception):
    """A failure the user should see as text, not as a stack trace."""


def _call(function_path, *args, **kwargs):
    """Call a server-side helper and convert its HTTP errors into GUI errors."""
    module_name, function_name = function_path.rsplit(".", 1)
    module = __import__(module_name, fromlist=[function_name])
    function = getattr(module, function_name)
    try:
        return function(*args, **kwargs)
    except GuiDataError:
        raise
    except Exception as exc:
        detail = getattr(exc, "detail", None)
        raise GuiDataError(str(detail or exc)) from exc


# --- catalog and dashboard -------------------------------------------------

def catalog():
    """Datasets with their sheets and columns of the latest successful runs."""
    return _call("insights.catalog")["datasets"]


def insight(dataset, sheet):
    """KPIs, category breakdowns, yearly trend and scatter for one sheet."""
    return _call("insights.insight", dataset, sheet)


def quality():
    """Quality checks across the loaded workbooks."""
    return _call("dashboards.quality")


def translation_status():
    """How much of the categorical data is already translated."""
    return _call("api.translation_status")


def health():
    """Catalog, Airflow and object-storage status for the header indicator."""
    return _call("api.health")


# --- object passports ------------------------------------------------------

def objects_datasets():
    """Workbooks that contributed rows to the passport index."""
    return _call("objects.datasets")


def objects_search(query="", limit=30, datasets=None):
    """Objects by GEM identifier, source identifier, name or country."""
    return _call("objects.search_objects", query, limit, datasets)


def objects_count(query="", datasets=None):
    """How many objects match the query (for the counter and the load-more button)."""
    return _call("objects.count_objects", query, datasets)


def object_passport(object_id, datasets=None, with_points=True):
    """Identity, sources, original row and map context of one object."""
    return _call("objects.object_passport", object_id, datasets, with_points)


def index_objects():
    """Rebuild the passport index from the current Silver layer (slow)."""
    return _call("objects.index_objects")


# --- tables ----------------------------------------------------------------

def tables():
    """Every Silver/Bronze/Gold table of the latest runs."""
    return _call("api.data_tables")


def table_page(layer, table_id, offset=0, limit=50, search="", column="", value="",
               lang="ru"):
    """One page of a table, filtered and translated exactly like /api/data-tables."""
    return _call("api.data_table_preview", layer, int(table_id), offset=offset, limit=limit,
                 search=search or "", column=column or "", value=value or "", lang=lang)


# --- runs and upload -------------------------------------------------------

def runs(limit=12):
    return _call("api.runs", limit=limit)


def save_upload(filename, contents):
    """Store an uploaded workbook in the landing folder and start its run.

    Mirrors ``POST /api/upload``: same name and size rules, same auto-start, but it
    takes the bytes Dash already holds instead of a multipart request.
    """
    name = Path(filename or "").name
    if not name.lower().endswith(".xlsx") or not UPLOAD_NAME.fullmatch(name):
        raise GuiDataError("Загрузите файл .xlsx с простым именем")
    if not contents:
        raise GuiDataError("Файл пустой")

    import api

    api.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    destination = api.UPLOAD_DIR / name
    temporary = api.UPLOAD_DIR / f".{uuid.uuid4().hex}-{name}.uploading"
    try:
        temporary.write_bytes(contents)
        temporary.replace(destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    try:
        result = api.start_run({"filename": name})
        return {"filename": name, "auto_started": True, **result}
    except Exception as exc:  # the file is on disk; a failed trigger is a warning
        detail = getattr(exc, "detail", None) or str(exc)
        return {"filename": name, "auto_started": False, "warning": detail}


def decode_upload(contents):
    """Turn a dcc.Upload payload ("data:...;base64,...") into bytes and a size check."""
    if not contents:
        raise GuiDataError("Файл не получен")
    _, _, payload = contents.partition(",")
    try:
        raw = base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise GuiDataError(f"Не удалось прочитать файл: {exc}") from exc
    if len(raw) > MAX_UPLOAD_BYTES:
        raise GuiDataError("Максимальный размер файла — 100 МБ")
    return raw
