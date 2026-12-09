"""Automatic dashboard insights: which columns to slice, measure and plot for a sheet.

The dashboard does not let the user pick columns; it derives a sensible set
(category, measure, year) from the column profiles, so any loaded workbook gets charts
without a programmer writing a query.
"""

import csv
import os
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException
from psycopg2.extras import RealDictCursor

from catalog import connection
from translation import translation_map

STORAGE_ROOT = Path(os.environ.get("STORAGE_ROOT", "/opt/energy/storage"))

router = APIRouter(prefix="/api/insights", tags=["insights"])

LATEST_RUNS = """
    SELECT DISTINCT ON (r.dataset_id)
           r.run_id, r.dataset_id, r.created_at
      FROM catalog.ingestion_runs r
     WHERE r.status = 'succeeded'
     ORDER BY r.dataset_id, r.created_at DESC
"""

INSIGHT_CACHE = {}
ID_PATTERN = re.compile(r"(^|_)(id|ids|url|wiki|code|sha|latitude|longitude|lat|lon)($|_)|_edl_", re.IGNORECASE)
CATEGORY_HINTS = ("type", "status", "technology", "fuel", "category", "sector", "country", "area", "region", "owner")
MEASURE_HINTS = ("capacity", "mw", "gw", "production", "output", "emission")


def query(sql, params=()):
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]


def one(sql, params=()):
    rows = query(sql, params)
    return rows[0] if rows else {}


def quote(name):
    return '"' + str(name).replace('"', '""') + '"'


def resolve_sheet(dataset, sheet):
    row = one(f"""
        WITH latest AS ({LATEST_RUNS})
        SELECT sv.csv_path, sv.row_count, sv.run_id
          FROM catalog.sheet_versions sv
          JOIN latest l ON l.run_id = sv.run_id
          JOIN catalog.ingestion_runs r ON r.run_id = sv.run_id
          JOIN catalog.datasets d ON d.dataset_id = r.dataset_id
         WHERE d.dataset_code = %s AND sv.sheet_name = %s AND sv.layer = 'silver'
         LIMIT 1
    """, (dataset, sheet))
    if not row or not row.get("csv_path"):
        raise HTTPException(status_code=404, detail="Этот лист не найден среди загруженных данных")
    path = Path(row["csv_path"]).resolve()
    if not path.is_relative_to(STORAGE_ROOT.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="Файл листа не найден")
    return {"path": path, "row_count": row["row_count"], "run_id": row["run_id"]}


def sheet_columns(run_id, sheet):
    return query("""
        SELECT normalized_column_name AS name, column_name AS label, inferred_type AS type
          FROM catalog.column_profiles
         WHERE run_id = %s AND sheet_name = %s
         ORDER BY column_profile_id
    """, (run_id, sheet))


def csv_header(path):
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        return next(csv.reader(stream), [])


@router.get("/catalog")
def catalog():
    """Datasets, sheets and columns available for the dashboard."""
    rows = query(f"""
        WITH latest AS ({LATEST_RUNS})
        SELECT d.dataset_code,
               d.display_name                                            AS dataset,
               sv.sheet_name,
               sv.row_count,
               cp.normalized_column_name                                 AS column_name,
               cp.column_name                                            AS column_label,
               cp.inferred_type
          FROM catalog.sheet_versions sv
          JOIN latest l ON l.run_id = sv.run_id
          JOIN catalog.ingestion_runs r ON r.run_id = sv.run_id
          JOIN catalog.datasets d ON d.dataset_id = r.dataset_id
          LEFT JOIN catalog.column_profiles cp
                 ON cp.run_id = sv.run_id AND cp.sheet_name = sv.sheet_name
         WHERE sv.layer = 'silver' AND sv.row_count > 0
         ORDER BY d.display_name, sv.row_count DESC, cp.normalized_column_name
    """)
    datasets = {}
    for row in rows:
        dataset = datasets.setdefault(row["dataset_code"], {
            "code": row["dataset_code"], "name": row["dataset"], "sheets": {}})
        sheet = dataset["sheets"].setdefault(row["sheet_name"], {
            "name": row["sheet_name"], "rows": row["row_count"] or 0, "columns": []})
        if row["column_name"]:
            sheet["columns"].append({"name": row["column_name"], "label": row["column_label"],
                                     "type": row["inferred_type"]})
    result = []
    for dataset in datasets.values():
        dataset["sheets"] = sorted(dataset["sheets"].values(), key=lambda item: -item["rows"])
        result.append(dataset)
    return {"datasets": result}


def _hint_rank(name, hints):
    lower = str(name).lower()
    for index, hint in enumerate(hints):
        if hint in lower:
            return index
    return len(hints)


def _pick_columns(stats, total):
    strings = [c for c in stats if c["inferred_type"] in ("string", "boolean")
               and 2 <= c["distinct"] <= 40 and c["filled"] / max(total, 1) > 0.5
               and not ID_PATTERN.search(c["name"])]
    strings.sort(key=lambda c: (_hint_rank(c["name"], CATEGORY_HINTS), c["distinct"]))
    numbers = [c for c in stats if c["inferred_type"] in ("double", "long") and c["filled"] > 0
               and c["min_value"] is not None and c["max_value"] is not None
               and c["max_value"] - c["min_value"] > 1]
    usable = [c for c in numbers if c["filled"] / max(total, 1) >= 0.5]
    usable.sort(key=lambda c: (_hint_rank(c["name"], MEASURE_HINTS), -c["filled"]))
    years = [c for c in numbers
             if c["min_value"] is not None and c["max_value"] is not None
             and 1850 <= c["min_value"] and c["max_value"] <= 2100
             and 5 <= c["distinct"] <= 150 and c["filled"] / max(total, 1) > 0.3]
    years.sort(key=lambda c: ("start" not in c["name"].lower(), "year" not in c["name"].lower(), -c["filled"]))
    return strings, usable, years


@router.get("/insight")
def insight(dataset: str, sheet: str):
    """Everything the dashboard needs for one sheet in a single request."""
    sheet_info = resolve_sheet(dataset, sheet)
    columns = sheet_columns(sheet_info["run_id"], sheet)
    if not columns:
        columns = [{"name": name, "label": name, "type": "string"} for name in csv_header(sheet_info["path"])]
    path = str(sheet_info["path"])
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM catalog.translations WHERE status='done'")
        translated_count = cur.fetchone()[0]
    cache_key = (path, len(columns), tuple(sorted(c["name"] for c in columns)), translated_count)
    if cache_key in INSIGHT_CACHE:
        return INSIGHT_CACHE[cache_key]

    import duckdb

    con = duckdb.connect()
    safe_path = str(path).replace("'", "''")
    con.execute(f"CREATE VIEW data AS SELECT * FROM read_csv_auto('{safe_path}', header=true, "
                f"all_varchar=true, ignore_errors=true)")
    total = con.execute("SELECT count(*) FROM data").fetchone()[0]
    aggregates = []
    for column in columns:
        name = quote(column["name"])
        aggregates += [
            f"approx_count_distinct({name})",
            f"count(*) FILTER (WHERE trim({name}) <> '')",
            f"min(TRY_CAST(NULLIF(trim({name}), '') AS DOUBLE))",
            f"max(TRY_CAST(NULLIF(trim({name}), '') AS DOUBLE))",
        ]
    values = con.execute("SELECT " + ", ".join(aggregates) + " FROM data").fetchone() if total else [0] * (4 * len(columns))
    stats = []
    for index, column in enumerate(columns):
        distinct, filled, min_value, max_value = values[index * 4:index * 4 + 4]
        stats.append({
            "name": column["name"], "label": column["label"], "inferred_type": column["type"],
            "distinct": distinct or 0, "filled": filled or 0, "rows": total,
            "min_value": min_value, "max_value": max_value,
        })
    if not total:
        return {"dataset": dataset, "sheet": sheet, "rows": 0, "columns": len(columns)}

    strings, numbers, years = _pick_columns(stats, total)
    primary = strings[0] if strings else None
    secondary = strings[1] if len(strings) > 1 else primary
    measure = numbers[0] if numbers else None
    year = years[0] if years else None

    def group_by(column, limit):
        name = quote(column["name"])
        rows = con.execute(
            f"SELECT COALESCE(NULLIF(trim({name}), ''), '(пусто)') AS name, count(*) AS count "
            f"FROM data GROUP BY 1 ORDER BY count DESC LIMIT ?", [limit]).fetchall()
        items = [{"name": row[0], "count": row[1]} for row in rows]
        # Category labels on charts follow the same translation as the tables; names of
        # objects are not translated, so they stay as in the source.
        mapping = translation_map([item["name"] for item in items])
        return [{"name": mapping.get(item["name"], item["name"]), "count": item["count"]} for item in items]

    def by_year():
        if not year:
            return None
        y = quote(year["name"])
        expression = f"CAST(TRY_CAST(NULLIF(trim({y}), '') AS DOUBLE) AS BIGINT)"
        if measure:
            m = quote(measure["name"])
            rows = con.execute(
                f"SELECT {expression} AS year, count(*) AS count, "
                f"ROUND(SUM(TRY_CAST(NULLIF(trim({m}), '') AS DOUBLE)), 1) AS total "
                f"FROM data WHERE {expression} BETWEEN 1900 AND 2100 GROUP BY 1 ORDER BY 1").fetchall()
            return [{"year": int(row[0]), "count": row[1], "total": row[2] or 0} for row in rows]
        rows = con.execute(
            f"SELECT {expression} AS year, count(*) AS count FROM data "
            f"WHERE {expression} BETWEEN 1900 AND 2100 GROUP BY 1 ORDER BY 1").fetchall()
        return [{"year": int(row[0]), "count": row[1], "total": 0} for row in rows]

    def scatter():
        if not (year and measure):
            return None
        y = quote(year["name"])
        m = quote(measure["name"])
        rows = con.execute(
            f"SELECT CAST(TRY_CAST(NULLIF(trim({y}), '') AS DOUBLE) AS BIGINT) AS x, "
            f"TRY_CAST(NULLIF(trim({m}), '') AS DOUBLE) AS y FROM data "
            f"WHERE TRY_CAST(NULLIF(trim({y}), '') AS DOUBLE) BETWEEN 1900 AND 2100 "
            f"AND TRY_CAST(NULLIF(trim({m}), '') AS DOUBLE) IS NOT NULL "
            f"ORDER BY random() LIMIT 500").fetchall()
        return [{"x": row[0], "y": row[1]} for row in rows]

    measure_total = None
    if measure:
        m = quote(measure["name"])
        measure_total = con.execute(
            f"SELECT ROUND(SUM(TRY_CAST(NULLIF(trim({m}), '') AS DOUBLE)), 1) FROM data").fetchone()[0]

    result = {
        "dataset": dataset, "sheet": sheet, "rows": total, "columns": len(columns),
        "primary": {"name": primary["name"], "label": primary["label"]} if primary else None,
        "secondary": {"name": secondary["name"], "label": secondary["label"]} if secondary else None,
        "measure": ({"name": measure["name"], "label": measure["label"],
                     "total": measure_total} if measure else None),
        "year": {"name": year["name"], "label": year["label"]} if year else None,
        "kpis": {
            "rows": total,
            "columns": len(columns),
            "distinct": primary["distinct"] if primary else None,
            "distinct_label": primary["label"] if primary else None,
            "measure_total": measure_total,
            "measure_label": measure["label"] if measure else None,
        },
        "donut": {"column": primary["label"] if primary else None,
                  "items": group_by(primary, 7)} if primary else None,
        "bars": {"column": secondary["label"] if secondary else None,
                 "items": group_by(secondary, 10)} if secondary else None,
        "trend": by_year(),
        "scatter": scatter(),
    }
    con.close()
    INSIGHT_CACHE[cache_key] = result
    return result
