"""Object passports: GEM identifiers, wiki pages and coordinates for loaded rows.

Every GEM tracker carries an identifier column and most of them a wiki page URL.
The index below ties an identifier to its name, country, coordinates and wiki
page, and remembers which rows mentioned it — that is what the object card,
the map and the "where did this number come from" answer are built from.

The parser is header-driven rather than hard-coded per tracker: it looks for
``gem_*_id`` columns, a wiki column, coordinates and a name, so new workbooks
work without a code change.
"""

import csv
import json
import os
import sys
from collections import Counter
from pathlib import Path

from fastapi import APIRouter, HTTPException
from psycopg2.extras import RealDictCursor, execute_values

from catalog import connection

router = APIRouter(prefix="/api/objects", tags=["objects"])

STORAGE_ROOT = Path(os.environ.get("STORAGE_ROOT", "/opt/energy/storage"))

MAX_SOURCES_PER_OBJECT = 12
MAX_ATTRIBUTES = 40

# A row can carry several identifiers (unit, location, mine, owner). The object is
# the most specific meaningful one: a mine, then a plant location, then a unit.
ID_PRIORITY = ("gem_mine_id", "gem_location_id", "gem_unit_phase_id",
               "gem_project_id", "gem_id")
ID_EXCLUDE = ("entity", "owner", "parent", "conversion")
NAME_COLUMNS = ("plant_project_name", "mine_name", "plant_name", "project_name",
                "unit_name", "unit_phase_name", "pipeline_name", "terminal_name",
                "facility_name", "name")
COUNTRY_COLUMNS = ("country_area", "country", "country_or_area",
                   "gem_standard_country_name_area")
LAT_COLUMNS = ("latitude", "lat")
LON_COLUMNS = ("longitude", "long", "lon", "lng")
KIND_COLUMNS = ("type", "primary_fuel", "fuel", "technology", "coal_type",
                "project_type")


# --- column detection ------------------------------------------------------

def _norm(value):
    return str(value or "").strip().lower()


def detect_columns(header):
    """Which columns of a Silver CSV carry the passport fields."""
    names = [_norm(name) for name in header or []]
    ids = [name for name in names
           if name.endswith("_id") and "gem" in name
           and not any(bad in name for bad in ID_EXCLUDE)]

    def rank(name):
        return ID_PRIORITY.index(name) if name in ID_PRIORITY else len(ID_PRIORITY)

    ids = sorted(dict.fromkeys(ids), key=rank)
    return {
        "ids": ids,
        "name": _first_present(names, NAME_COLUMNS),
        "name_fallback": next((n for n in names if n.endswith("_name")), None),
        "country": _first_present(names, COUNTRY_COLUMNS),
        "latitude": _first_present(names, LAT_COLUMNS),
        "longitude": _first_present(names, LON_COLUMNS),
        "wiki": next((n for n in names if "wiki" in n), None),
        "kind": _first_present(names, KIND_COLUMNS),
    }


def _first_present(names, candidates):
    for candidate in candidates:
        if candidate in names:
            return candidate
    return None


def first_value(row, columns):
    for column in columns or ():
        value = str(row.get(column) or "").strip()
        if value:
            return value
    return ""


def to_float(value):
    text = str(value or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def object_type(object_id):
    prefix = (object_id or "")[:1].upper()
    return {"M": "mine", "L": "location", "G": "unit", "P": "project",
            "E": "entity"}.get(prefix, "object")


def clean_wiki(value):
    text = str(value or "").strip()
    return text if text.lower().startswith("http") else ""


def attribute_rank(name):
    """Passport attribute order: gem_* identifiers first, _edl_* bookkeeping last."""
    if name.startswith("gem_"):
        return 0
    if name.startswith("_edl_"):
        return 2
    return 1


# --- indexing --------------------------------------------------------------

def _query(sql, params=()):
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]


def latest_silver_sheets():
    """Silver CSVs of the latest successful run of every dataset."""
    return _query("""
        WITH latest AS (
            SELECT DISTINCT ON (r.dataset_id) r.run_id, r.dataset_id,
                   d.dataset_code, r.created_at
              FROM catalog.ingestion_runs r
              JOIN catalog.datasets d ON d.dataset_id = r.dataset_id
             WHERE r.status = 'succeeded'
             ORDER BY r.dataset_id, r.created_at DESC)
        SELECT l.run_id, l.dataset_code, sv.sheet_name, sv.csv_path,
               sv.row_count, f.filename
          FROM latest l
          JOIN catalog.sheet_versions sv
            ON sv.run_id = l.run_id AND sv.layer = 'silver'
          JOIN catalog.ingestion_runs r ON r.run_id = l.run_id
          JOIN catalog.source_files f ON f.source_file_id = r.source_file_id
         WHERE sv.csv_path IS NOT NULL AND sv.row_count > 0
         ORDER BY f.filename, sv.sheet_name
    """)


def _scan_sheet(path, dataset_code, sheet_name, run_id, objects, rows, sources):
    """Read one CSV and collect objects, source rows and per-object row counts."""
    found = 0
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        layout = detect_columns(reader.fieldnames or [])
        if not layout["ids"]:
            return 0
        for number, row in enumerate(reader, start=1):
            object_id = first_value(row, layout["ids"])
            if not object_id:
                continue
            object_id = object_id[:200]
            found += 1
            source_id = first_value(row, layout["ids"][1:])
            sources[(object_id, run_id, sheet_name)] += 1
            if sources[(object_id, run_id, sheet_name)] <= MAX_SOURCES_PER_OBJECT:
                rows.append((object_id, source_id[:200], run_id, dataset_code,
                             sheet_name, number))
            record = objects.get(object_id)
            if record is None:
                objects[object_id] = {
                    "object_id": object_id,
                    "object_type": object_type(object_id),
                    "name": first_value(row, [layout["name"]] if layout["name"] else [])
                    or first_value(row, [layout["name_fallback"]]
                                   if layout["name_fallback"] else []),
                    "country": first_value(row, [layout["country"]]
                                           if layout["country"] else []),
                    "latitude": to_float(row.get(layout["latitude"]))
                    if layout["latitude"] else None,
                    "longitude": to_float(row.get(layout["longitude"]))
                    if layout["longitude"] else None,
                    "wiki_url": clean_wiki(row.get(layout["wiki"]))
                    if layout["wiki"] else "",
                    "kind": first_value(row, [layout["kind"]] if layout["kind"] else []),
                    "dataset_code": dataset_code,
                    "sheet_name": sheet_name,
                }
            else:
                _fill(record, row, layout)
    return found


def _fill(record, row, layout):
    """Later rows fill the gaps of an object seen before (units share a plant)."""
    if not record["name"]:
        record["name"] = (first_value(row, [layout["name"]] if layout["name"] else [])
                          or first_value(row, [layout["name_fallback"]]
                                         if layout["name_fallback"] else []))
    if not record["country"] and layout["country"]:
        record["country"] = first_value(row, [layout["country"]])
    if record["latitude"] is None and layout["latitude"]:
        record["latitude"] = to_float(row.get(layout["latitude"]))
    if record["longitude"] is None and layout["longitude"]:
        record["longitude"] = to_float(row.get(layout["longitude"]))
    if not record["wiki_url"] and layout["wiki"]:
        record["wiki_url"] = clean_wiki(row.get(layout["wiki"]))
    if not record["kind"] and layout["kind"]:
        record["kind"] = first_value(row, [layout["kind"]])


def index_objects():
    """Rebuild the object index from the current Silver layer."""
    sheets = latest_silver_sheets()
    objects, rows, sources = {}, [], Counter()
    scanned, skipped = [], []

    for sheet in sheets:
        path = Path(str(sheet["csv_path"])).resolve()
        if not path.is_relative_to(STORAGE_ROOT.resolve()) or not path.is_file():
            skipped.append(sheet["filename"])
            continue
        scanned.append(sheet["filename"])
        _scan_sheet(path, sheet["dataset_code"], sheet["sheet_name"], sheet["run_id"],
                    objects, rows, sources)

    run_ids = sorted({sheet["run_id"] for sheet in sheets})
    values = [(record["object_id"], record["object_type"], record["name"] or None,
               record["country"] or None, record["latitude"], record["longitude"],
               record["wiki_url"] or None, record["kind"] or None,
               record["dataset_code"], record["sheet_name"])
              for record in objects.values()]

    with connection() as conn, conn.cursor() as cur:
        if run_ids:
            cur.execute("DELETE FROM catalog.object_rows WHERE run_id = ANY(%s::uuid[])",
                        (run_ids,))
        if values:
            execute_values(cur, """
                INSERT INTO catalog.objects (object_id, object_type, name, country,
                    latitude, longitude, wiki_url, kind, dataset_code, sheet_name)
                VALUES %s
                ON CONFLICT (object_id) DO UPDATE SET
                    object_type = COALESCE(EXCLUDED.object_type, catalog.objects.object_type),
                    name = COALESCE(NULLIF(EXCLUDED.name, ''), catalog.objects.name),
                    country = COALESCE(NULLIF(EXCLUDED.country, ''), catalog.objects.country),
                    latitude = COALESCE(EXCLUDED.latitude, catalog.objects.latitude),
                    longitude = COALESCE(EXCLUDED.longitude, catalog.objects.longitude),
                    wiki_url = COALESCE(NULLIF(EXCLUDED.wiki_url, ''), catalog.objects.wiki_url),
                    kind = COALESCE(NULLIF(EXCLUDED.kind, ''), catalog.objects.kind),
                    dataset_code = COALESCE(EXCLUDED.dataset_code, catalog.objects.dataset_code),
                    sheet_name = COALESCE(EXCLUDED.sheet_name, catalog.objects.sheet_name),
                    updated_at = now()
            """, values, page_size=500)
        if rows:
            execute_values(cur, """
                INSERT INTO catalog.object_rows
                    (object_id, source_id, run_id, dataset_code, sheet_name, row_number)
                VALUES %s
                ON CONFLICT DO NOTHING
            """, rows, page_size=1000)

    return {"objects": len(values), "rows": len(rows), "sheets": len(scanned),
            "skipped": sorted(set(skipped)),
            "with_coordinates": sum(1 for record in objects.values()
                                    if record["latitude"] is not None
                                    and record["longitude"] is not None),
            "with_wiki": sum(1 for record in objects.values() if record["wiki_url"])}


# --- reading ---------------------------------------------------------------

def _dataset_clause(datasets, params):
    """AND EXISTS (...) restricting objects to the selected workbooks."""
    if not datasets:
        return ""
    params["datasets"] = list(datasets)
    return """
        AND EXISTS (SELECT 1 FROM catalog.object_rows fr
                     WHERE fr.object_id = o.object_id
                       AND fr.dataset_code = ANY(%(datasets)s))"""


def _search_filter(text):
    """WHERE clause shared by search and count, so the numbers always agree."""
    like = f"%{text}%"
    return ("""upper(o.object_id) LIKE upper(%(like)s)
            OR o.name ILIKE %(like)s
            OR o.country ILIKE %(like)s
            OR EXISTS (SELECT 1 FROM catalog.object_rows sr
                        WHERE sr.object_id = o.object_id
                          AND upper(sr.source_id) LIKE upper(%(like)s))""",
            {"like": like, "text": text})


def datasets():
    """Workbooks known to the catalog, with how many objects each one contributed.

    The list comes from ``catalog.datasets``, not from the index, so a freshly
    loaded book shows up immediately — with zero objects until it is indexed.
    The seed dataset without any run is skipped.
    """
    return _query("""
        SELECT d.dataset_code, d.display_name,
               count(DISTINCT r.object_id) AS objects,
               count(r.object_id)          AS rows
          FROM catalog.datasets d
          LEFT JOIN catalog.object_rows r ON r.dataset_code = d.dataset_code
         WHERE EXISTS (SELECT 1 FROM catalog.ingestion_runs ir
                        WHERE ir.dataset_id = d.dataset_id)
         GROUP BY d.dataset_code, d.display_name
         ORDER BY objects DESC, d.display_name
    """)


def search_objects(query="", limit=30, datasets=None):
    """Objects by identifier, source identifier, name or country, in given books."""
    limit = max(1, min(int(limit or 30), 500))
    text = str(query or "").strip()
    params = {"limit": limit}
    books = _dataset_clause(datasets, params)
    if not text:
        sql = f"""SELECT o.object_id, o.object_type, o.name, o.country, o.kind,
                         (o.latitude IS NOT NULL) AS has_coordinates,
                         (o.wiki_url IS NOT NULL) AS has_wiki
                    FROM catalog.objects o
                   WHERE TRUE {books}
                  ORDER BY o.name NULLS LAST, o.object_id
                  LIMIT %(limit)s"""
        return _query(sql, params)

    where, search_params = _search_filter(text)
    params.update(search_params)
    # No JOIN here: DISTINCT plus ORDER BY on an expression that is not in the
    # select list is rejected by PostgreSQL ("for SELECT DISTINCT, ORDER BY
    # expressions must appear in select list"), and the source-id match is an
    # EXISTS inside the filter anyway.
    return _query(f"""
        SELECT o.object_id, o.object_type, o.name, o.country, o.kind,
               (o.latitude IS NOT NULL) AS has_coordinates,
               (o.wiki_url IS NOT NULL) AS has_wiki
          FROM catalog.objects o
         WHERE ({where}) {books}
         ORDER BY (upper(o.object_id) = upper(%(text)s)) DESC,
                  (o.name IS NULL), length(o.name), o.name
         LIMIT %(limit)s
    """, params)


def count_objects(query="", datasets=None):
    """How many objects match, for the "найдено N" counter and the load-more button."""
    text = str(query or "").strip()
    params = {}
    books = _dataset_clause(datasets, params)
    if not text:
        rows = _query(f"SELECT count(*) AS n FROM catalog.objects o WHERE TRUE {books}",
                      params)
        return int(rows[0]["n"])
    where, search_params = _search_filter(text)
    params.update(search_params)
    rows = _query(f"""
        SELECT count(*) AS n
          FROM catalog.objects o
         WHERE ({where}) {books}
    """, params)
    return int(rows[0]["n"])


def read_row(csv_path, row_number):
    """The original row of a Silver CSV, by its 1-based data row number."""
    path = Path(str(csv_path or "")).resolve()
    if not path.is_relative_to(STORAGE_ROOT.resolve()) or not path.is_file():
        return {}
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        reader = csv.reader(stream)
        header = next(reader, [])
        for index, values in enumerate(reader, start=1):
            if index == row_number:
                return {name: value for name, value in zip(header, values) if value}
    return {}


def object_passport(object_id, datasets=None, with_points=True):
    """Everything the card needs: identity, sources, the original row and the map."""
    object_id = str(object_id or "").strip()
    rows = _query("SELECT * FROM catalog.objects WHERE object_id = %s", (object_id,))
    if not rows:
        raise HTTPException(status_code=404, detail="Объект не найден в паспортах")
    obj = rows[0]

    sources = _query("""
        SELECT r.object_id, r.source_id, r.run_id, r.dataset_code, r.sheet_name,
               r.row_number, sv.csv_path, sv.sheet_version_id, sv.layer,
               f.filename, ing.created_at
          FROM catalog.object_rows r
          LEFT JOIN catalog.ingestion_runs ing ON ing.run_id = r.run_id
          LEFT JOIN catalog.source_files f ON f.source_file_id = ing.source_file_id
          LEFT JOIN catalog.sheet_versions sv
                 ON sv.run_id = r.run_id AND sv.sheet_name = r.sheet_name
                AND sv.layer = 'silver'
         WHERE r.object_id = %s
         ORDER BY r.sheet_name, r.row_number
         LIMIT 20
    """, (object_id,))

    attributes = {}
    if sources:
        first = sources[0]
        attributes = read_row(first.get("csv_path"), first.get("row_number"))
        ordered = sorted(attributes.items(),
                         key=lambda item: (attribute_rank(item[0]), item[0]))
        attributes = dict(ordered[:MAX_ATTRIBUTES])

    for source in sources:
        source["created_at"] = (source["created_at"].isoformat()
                                if hasattr(source["created_at"], "isoformat")
                                else str(source["created_at"] or ""))
        source["table_value"] = (f"{source['layer']}:{source['sheet_version_id']}"
                                 if source.get("sheet_version_id") else "")
        source["search_value"] = object_id

    obj["updated_at"] = (obj["updated_at"].isoformat()
                         if hasattr(obj.get("updated_at"), "isoformat")
                         else str(obj.get("updated_at") or ""))
    return {"object": obj, "sources": sources, "attributes": attributes,
            "map": map_context(object_id, datasets=datasets, with_points=with_points)}


MAP_POINTS_LIMIT = 5000


def map_context(object_id, limit=MAP_POINTS_LIMIT, datasets=None, with_points=True):
    """The object itself, the country bounding box and, optionally, its dots.

    The GUI shows only the selected marker, so it passes ``with_points=False``:
    the bounding box still centres the map without shipping thousands of points.
    """
    rows = _query("""SELECT o.object_id, o.name, o.country, o.latitude, o.longitude
                       FROM catalog.objects o WHERE o.object_id = %s""", (object_id,))
    if not rows:
        return {"points": [], "center": None, "total": 0, "bounds": None}
    obj = rows[0]
    points, total, bounds = [], 0, None
    has_coordinates = obj.get("latitude") is not None and obj.get("longitude") is not None
    if obj.get("country") and has_coordinates:
        params = {"country": obj["country"], "object_id": object_id, "limit": limit}
        books = _dataset_clause(datasets, params)
        where = f"""
            WHERE o.country = %(country)s AND o.object_id <> %(object_id)s
              AND o.latitude IS NOT NULL AND o.longitude IS NOT NULL
              {books}"""
        if with_points:
            points = _query(f"""
                SELECT o.object_id, o.name, o.country, o.latitude, o.longitude
                  FROM catalog.objects o
                  {where}
                 ORDER BY o.object_id
                 LIMIT %(limit)s
            """, params)
        stats = _query(f"""
            SELECT count(*) AS n,
                   min(o.latitude) AS min_lat, max(o.latitude) AS max_lat,
                   min(o.longitude) AS min_lon, max(o.longitude) AS max_lon
              FROM catalog.objects o
              {where}
        """, params)[0]
        total = int(stats["n"])
        lats = [stats["min_lat"], stats["max_lat"], obj["latitude"]]
        lons = [stats["min_lon"], stats["max_lon"], obj["longitude"]]
        if all(value is not None for value in lats + lons):
            bounds = [[min(lats), min(lons)], [max(lats), max(lons)]]
    return {"points": points, "center": obj, "total": total, "bounds": bounds}


# --- HTTP ------------------------------------------------------------------

def _books(value):
    """``?datasets=a,b`` -> ['a', 'b'] (empty means "all books")."""
    return [part.strip() for part in str(value or "").split(",") if part.strip()]


@router.get("")
def list_objects(q: str = "", limit: int = 30, datasets: str = ""):
    selected = _books(datasets)
    return {"objects": search_objects(q, limit, selected),
            "total": count_objects(q, selected)}


@router.get("/datasets")
def list_datasets():
    return {"datasets": datasets()}


@router.get("/{object_id}")
def get_object(object_id: str, datasets: str = ""):
    return object_passport(object_id, _books(datasets))


@router.post("/index")
def reindex():
    return index_objects()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "index":
        print(json.dumps(index_objects(), ensure_ascii=False, indent=1))
