"""Analyst dashboards built from the catalog.

Every endpoint here looks at *all* loaded workbooks (the latest successful run of each
dataset), not at a single file. The API layer stays thin; the queries live next to each
other so the numbers on different cards always mean the same thing.
"""

import csv
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException
from psycopg2.extras import RealDictCursor

from catalog import connection

router = APIRouter(prefix="/api/dashboards", tags=["dashboards"])

STORAGE_ROOT = Path(os.environ.get("STORAGE_ROOT", "/opt/energy/storage"))

# Latest successful run of every dataset: the statistics of one workbook are not added to
# the statistics of the next release of the same workbook.
LATEST_RUNS = """
    SELECT DISTINCT ON (r.dataset_id)
           r.run_id, r.dataset_id, r.created_at, r.row_count, r.source_file_id
      FROM catalog.ingestion_runs r
     WHERE r.status = 'succeeded'
     ORDER BY r.dataset_id, r.created_at DESC
"""


def query(sql, params=()):
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]


def one(sql, params=()):
    rows = query(sql, params)
    return rows[0] if rows else {}


@router.get("/overview")
def overview():
    """Headline numbers for the whole lake."""
    totals = one(f"""
        WITH latest AS ({LATEST_RUNS})
        SELECT
          (SELECT count(*) FROM catalog.datasets)                        AS datasets,
          (SELECT count(*) FROM catalog.source_files)                    AS workbooks,
          (SELECT count(*) FROM catalog.ingestion_runs)                  AS runs,
          (SELECT count(*) FROM catalog.ingestion_runs
            WHERE status = 'succeeded')                                  AS succeeded,
          (SELECT count(*) FROM catalog.ingestion_runs
            WHERE status = 'failed')                                     AS failed,
          (SELECT count(*) FROM catalog.ingestion_runs
            WHERE status IN ('queued','running'))                        AS active,
          (SELECT count(*) FROM latest)                                  AS loaded_datasets,
          (SELECT COALESCE(sum(row_count), 0) FROM latest)               AS rows,
          (SELECT COALESCE(sum(sv.row_count), 0)
             FROM catalog.sheet_versions sv JOIN latest l USING (run_id)
            WHERE sv.layer = 'silver')                                   AS sheet_rows,
          (SELECT count(*) FROM catalog.sheet_versions sv
             JOIN latest l USING (run_id) WHERE sv.layer = 'silver')     AS sheets,
          (SELECT count(*) FROM catalog.column_profiles cp
             JOIN latest l USING (run_id))                               AS columns,
          (SELECT count(*) FROM catalog.gold_products gp
             JOIN latest l USING (run_id))                               AS gold_products,
          (SELECT count(*) FROM catalog.quality_results q
             WHERE q.status = 'warning')                                 AS warnings,
          (SELECT count(*) FROM catalog.quality_results q
             WHERE q.status = 'failed')                                  AS failed_checks,
          (SELECT max(created_at) FROM catalog.ingestion_runs)           AS last_run_at
    """)
    latest = query(f"""
        WITH latest AS ({LATEST_RUNS})
        SELECT f.filename, r.created_at, r.row_count
          FROM latest l
          JOIN catalog.ingestion_runs r ON r.run_id = l.run_id
          JOIN catalog.source_files f ON f.source_file_id = r.source_file_id
         ORDER BY r.created_at DESC
         LIMIT 8
    """)
    return {
        "totals": totals,
        "recent": latest,
        "dataset_names": query("SELECT dataset_code, display_name FROM catalog.datasets ORDER BY display_name"),
    }


@router.get("/datasets")
def datasets():
    """One row per dataset: what is loaded, how fresh it is, how clean it is."""
    return query(f"""
        WITH latest AS ({LATEST_RUNS}),
        last_any AS (
            SELECT DISTINCT ON (r.dataset_id) r.*
              FROM catalog.ingestion_runs r
             ORDER BY r.dataset_id, r.created_at DESC)
        SELECT d.dataset_code,
               d.display_name,
               count(r.run_id)                                              AS runs,
               la.status                                                    AS last_status,
               la.created_at                                                AS last_run_at,
               la.error                                                     AS last_error,
               f.filename                                                   AS last_filename,
               l.row_count                                                  AS rows,
               (SELECT count(*) FROM catalog.sheet_versions sv
                 WHERE sv.run_id = l.run_id AND sv.layer = 'silver')        AS sheets,
               (SELECT count(*) FROM catalog.column_profiles cp
                 WHERE cp.run_id = l.run_id)                                AS columns,
               (SELECT count(*) FROM catalog.gold_products gp
                 WHERE gp.run_id = l.run_id)                                AS gold_products,
               (SELECT count(*) FROM catalog.quality_results q
                 WHERE q.run_id = l.run_id AND q.status <> 'passed')        AS issues
          FROM catalog.datasets d
          LEFT JOIN catalog.ingestion_runs r  ON r.dataset_id = d.dataset_id
          LEFT JOIN last_any la               ON la.dataset_id = d.dataset_id
          LEFT JOIN catalog.source_files f    ON f.source_file_id = la.source_file_id
          LEFT JOIN latest l                  ON l.dataset_id = d.dataset_id
         GROUP BY d.dataset_id, d.dataset_code, d.display_name,
                  la.status, la.created_at, la.error, f.filename, l.row_count, l.run_id
         ORDER BY l.row_count DESC NULLS LAST, d.display_name
    """)


@router.get("/sheets")
def sheets():
    """Sheet-level view across every dataset: size, columns and how empty they are."""
    rows = query(f"""
        WITH latest AS ({LATEST_RUNS})
        SELECT f.filename,
               d.display_name                                            AS dataset,
               sv.sheet_name,
               sv.row_count,
               (SELECT count(*) FROM catalog.column_profiles cp
                 WHERE cp.run_id = sv.run_id AND cp.sheet_name = sv.sheet_name)          AS columns,
               (SELECT count(*) FROM catalog.column_profiles cp
                 WHERE cp.run_id = sv.run_id AND cp.sheet_name = sv.sheet_name
                   AND cp.non_null_count = 0)                                            AS empty_columns
          FROM catalog.sheet_versions sv
          JOIN latest l ON l.run_id = sv.run_id
          JOIN catalog.ingestion_runs r ON r.run_id = sv.run_id
          JOIN catalog.source_files f ON f.source_file_id = r.source_file_id
          JOIN catalog.datasets d ON d.dataset_id = r.dataset_id
         WHERE sv.layer = 'silver'
         ORDER BY sv.row_count DESC
         LIMIT 200
    """)
    with_rows = [row for row in rows if (row["row_count"] or 0) > 0]
    return {
        "rows": rows,
        "empty_sheets": len(rows) - len(with_rows),
        "largest": max((row["row_count"] or 0 for row in rows), default=0),
    }


@router.get("/quality")
def quality():
    """Every quality check of every run, plus the findings behind the warnings."""
    summary = query("""
        SELECT check_name, status, count(*) AS count
          FROM catalog.quality_results
         GROUP BY check_name, status
         ORDER BY check_name, status
    """)
    issues = query("""
        SELECT q.check_name, q.status, q.observed, q.details,
               q.created_at, f.filename, r.run_id
          FROM catalog.quality_results q
          JOIN catalog.ingestion_runs r USING (run_id)
          JOIN catalog.source_files f USING (source_file_id)
         WHERE q.status <> 'passed'
         ORDER BY r.created_at DESC, q.check_name
         LIMIT 60
    """)
    unknown_columns = 0
    drift_count = 0
    for issue in issues:
        details = issue.get("details") or {}
        if issue["check_name"] == "dictionary_coverage":
            unknown_columns += sum(len(value) for value in (details.get("undefined_columns") or {}).values())
        if issue["check_name"] == "schema_drift":
            drift_count += len(details.get("findings") or [])
    totals = one("""
        SELECT count(*) FILTER (WHERE status = 'passed')  AS passed,
               count(*) FILTER (WHERE status = 'warning') AS warnings,
               count(*) FILTER (WHERE status = 'failed')  AS failed
          FROM catalog.quality_results
    """)
    return {"summary": summary, "issues": issues, "totals": totals,
            "unknown_columns": unknown_columns, "drift_findings": drift_count}


@router.get("/activity")
def activity(days: int = 30):
    """Loads per day: how much data arrived and whether it arrived cleanly."""
    days = max(1, min(days, 180))
    rows = query("""
        SELECT r.created_at::date                          AS day,
               count(*) FILTER (WHERE r.status = 'succeeded') AS succeeded,
               count(*) FILTER (WHERE r.status = 'failed')    AS failed,
               COALESCE(sum(r.row_count) FILTER (WHERE r.status = 'succeeded'), 0) AS rows
          FROM catalog.ingestion_runs r
         GROUP BY 1
         ORDER BY 1 DESC
         LIMIT %s
    """, (days,))
    rows.reverse()
    return {"days": [dict(row, day=row["day"].isoformat()) for row in rows]}


@router.get("/columns")
def columns():
    """Column profile across files: what types dominate and which columns are badly filled."""
    types = query(f"""
        WITH latest AS ({LATEST_RUNS})
        SELECT cp.inferred_type                                     AS name,
               count(*)                                             AS count
          FROM catalog.column_profiles cp
          JOIN latest l USING (run_id)
         GROUP BY 1
         ORDER BY 2 DESC
    """)
    emptiest = query(f"""
        WITH latest AS ({LATEST_RUNS})
        SELECT cp.column_name,
               cp.sheet_name,
               cp.inferred_type,
               cp.row_count,
               cp.null_count,
               round(100.0 * cp.null_count / GREATEST(cp.row_count, 1), 1) AS null_percent,
               f.filename
          FROM catalog.column_profiles cp
          JOIN latest l ON l.run_id = cp.run_id
          JOIN catalog.ingestion_runs r ON r.run_id = cp.run_id
          JOIN catalog.source_files f ON f.source_file_id = r.source_file_id
         WHERE cp.row_count > 0
         ORDER BY null_percent DESC, cp.row_count DESC
         LIMIT 15
    """)
    shared = query(f"""
        WITH latest AS ({LATEST_RUNS})
        SELECT cp.normalized_column_name                            AS name,
               count(DISTINCT cp.run_id)                            AS datasets,
               count(*)                                             AS occurrences
          FROM catalog.column_profiles cp
          JOIN latest l USING (run_id)
         GROUP BY 1
         HAVING count(DISTINCT cp.run_id) > 1
         ORDER BY datasets DESC, occurrences DESC
         LIMIT 15
    """)
    totals = one(f"""
        WITH latest AS ({LATEST_RUNS})
        SELECT count(*)                                            AS columns,
               count(*) FILTER (WHERE cp.non_null_count = 0)       AS empty_columns,
               COALESCE(sum(cp.null_count), 0)                     AS empty_cells,
               COALESCE(sum(cp.row_count), 0)                      AS cells
          FROM catalog.column_profiles cp
          JOIN latest l USING (run_id)
    """)
    return {"types": types, "emptiest": emptiest, "shared": shared, "totals": totals}


def _read_register(path):
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def _first(row, names):
    for name in names:
        value = row.get(name)
        if value not in (None, ""):
            return value
    return ""


def _production(row):
    """Annual production in Mt from whichever year column the sheet happens to have."""
    for name in sorted(row, reverse=True):
        if name.startswith("coal_output_annual_mt_") and not name.endswith("mst"):
            value = row.get(name)
            if value:
                return value
    return row.get("production_mtpa") or ""


def _mine_register_from_silver():
    """Fallback for coal-mine workbooks without a Gold register (historical-production supplements)."""
    sheets = query(f"""
        WITH latest AS ({LATEST_RUNS})
        SELECT f.filename, sv.csv_path, sv.sheet_name
          FROM catalog.sheet_versions sv
          JOIN latest l ON l.run_id = sv.run_id
          JOIN catalog.ingestion_runs r ON r.run_id = sv.run_id
          JOIN catalog.source_files f ON f.source_file_id = r.source_file_id
         WHERE sv.layer = 'silver'
           AND EXISTS (SELECT 1 FROM catalog.column_profiles cp
                        WHERE cp.run_id = sv.run_id AND cp.sheet_name = sv.sheet_name
                          AND cp.normalized_column_name = 'gem_mine_id')
           AND EXISTS (SELECT 1 FROM catalog.column_profiles cp
                        WHERE cp.run_id = sv.run_id AND cp.sheet_name = sv.sheet_name
                          AND cp.normalized_column_name = 'mine_name')
         ORDER BY f.filename, sv.sheet_name
    """)
    rows, used = [], []
    for sheet in sheets:
        path = Path(sheet["csv_path"]).resolve()
        if not path.is_relative_to(STORAGE_ROOT.resolve()) or not path.is_file():
            continue
        used.append(sheet["filename"])
        for row in _read_register(path):
            rows.append({
                "gem_mine_id": row.get("gem_mine_id") or "",
                "country": _first(row, ("country", "country_area")),
                "mine_name": row.get("mine_name") or "",
                "lifecycle_status": _first(row, ("lifecycle_status", "status")),
                "mine_site_status": row.get("mine_site_status") or "",
                "production_mtpa": _production(row),
                "_source": sheet["filename"],
            })
    ids = [row["gem_mine_id"] for row in rows if row["gem_mine_id"]]
    duplicates = {value for value in ids if ids.count(value) > 1}
    for row in rows:
        row["has_duplicate_mine_id"] = "true" if row["gem_mine_id"] in duplicates else "false"
    return rows, sorted(set(used))


@router.get("/explore")
def explore():
    """Datasets, their sheets and columns — the source list for the breakdown card."""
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
         WHERE sv.layer = 'silver'
         ORDER BY d.display_name, sv.sheet_name, cp.normalized_column_name
    """)
    datasets = {}
    for row in rows:
        dataset = datasets.setdefault(row["dataset_code"], {
            "dataset_code": row["dataset_code"], "dataset": row["dataset"], "sheets": {}})
        sheet = dataset["sheets"].setdefault(row["sheet_name"], {
            "sheet_name": row["sheet_name"], "row_count": row["row_count"] or 0, "columns": []})
        if row["column_name"]:
            sheet["columns"].append({"name": row["column_name"], "label": row["column_label"],
                                     "type": row["inferred_type"]})
    result = []
    for dataset in datasets.values():
        dataset["sheets"] = list(dataset["sheets"].values())
        result.append(dataset)
    return {"datasets": result}


@router.get("/breakdown")
def breakdown(dataset: str, sheet: str, column: str, metric: str = "", limit: int = 15):
    """Group one column of one sheet and count rows (and sum a numeric column, if asked).

    Works for any loaded workbook, so the same card answers questions about coal plants,
    hydropower, steel or ownership data without a dedicated model per tracker.
    """
    limit = max(1, min(limit, 50))
    location = one(f"""
        WITH latest AS ({LATEST_RUNS})
        SELECT sv.csv_path, sv.sheet_name
          FROM catalog.sheet_versions sv
          JOIN latest l ON l.run_id = sv.run_id
          JOIN catalog.ingestion_runs r ON r.run_id = sv.run_id
          JOIN catalog.datasets d ON d.dataset_id = r.dataset_id
         WHERE d.dataset_code = %s AND sv.sheet_name = %s AND sv.layer = 'silver'
         LIMIT 1
    """, (dataset, sheet))
    if not location or not location["csv_path"]:
        raise HTTPException(status_code=404, detail="Лист не найден среди последних загрузок")
    path = Path(location["csv_path"]).resolve()
    if not path.is_relative_to(STORAGE_ROOT.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="CSV листа не найден")
    try:
        groups = _aggregate(path, column, metric, limit)
    except KeyError:
        raise HTTPException(status_code=400, detail="Столбец не найден в этом листе")
    total = sum(count for _, count in groups["all"])
    return {"dataset": dataset, "sheet": sheet, "column": column, "metric": metric,
            "groups": groups["top"], "by_metric": groups["by_metric"], "total": total,
            "distinct": len(groups["all"])}


def _aggregate(path, column, metric, limit):
    counts, sums, seen_columns = {}, {}, None
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        seen_columns = reader.fieldnames or []
        if column not in seen_columns:
            raise KeyError(column)
        use_metric = bool(metric) and metric in seen_columns
        for row in reader:
            key = (row.get(column) or "").strip() or "(пусто)"
            counts[key] = counts.get(key, 0) + 1
            if use_metric:
                try:
                    sums[key] = sums.get(key, 0.0) + float(str(row.get(metric) or "0").replace(",", "."))
                except ValueError:
                    sums[key] = sums.get(key, 0.0)
    ranked = sorted(counts.items(), key=lambda item: -item[1])
    top = [{"name": name, "count": count} for name, count in ranked[:limit]]
    by_metric = []
    if use_metric:
        ranked_sum = sorted(sums.items(), key=lambda item: -item[1])
        by_metric = [{"name": name, "count": round(value, 3)} for name, value in ranked_sum[:limit]]
    return {"top": top, "by_metric": by_metric, "all": ranked}


@router.get("/coal-mines")
def coal_mines(country: str = "", status: str = ""):
    """Coal-mine register of every coal-mine workbook, combined."""
    sources = query("""
        SELECT DISTINCT ON (r.dataset_id)
               gp.csv_path, f.filename, r.dataset_id, r.created_at
          FROM catalog.gold_products gp
          JOIN catalog.ingestion_runs r USING (run_id)
          JOIN catalog.source_files f USING (source_file_id)
         WHERE r.status = 'succeeded' AND gp.product_code = 'coal_mine_register'
         ORDER BY r.dataset_id, r.created_at DESC
    """)
    if not sources:
        # No Gold register (for example, historical-production supplements): build the same
        # picture straight from the SILVER sheets that carry mine identifiers.
        rows, used = _mine_register_from_silver()
        if not rows:
            return {"available": False,
                    "message": "Пока нет книг с данными по шахтам. Загрузите Global Coal Mine Tracker."}
        return _mine_dashboard(rows, used, skipped=[], mode="silver", country=country, status=status)
    rows, used, skipped = [], [], []
    for source in sources:
        path = Path(source["csv_path"]).resolve()
        if not path.is_relative_to(STORAGE_ROOT.resolve()) or not path.is_file():
            skipped.append(source["filename"])
            continue
        used.append(source["filename"])
        for row in _read_register(path):
            row["_source"] = source["filename"]
            rows.append(row)
    if not rows:
        raise HTTPException(status_code=404, detail="Gold-таблица шахт не найдена")
    return _mine_dashboard(rows, used, skipped, mode="gold", country=country, status=status)


def _mine_dashboard(rows, used, skipped, mode, country="", status=""):
    countries = sorted({row["country"] for row in rows if row.get("country")})
    statuses = sorted({row["lifecycle_status"] for row in rows if row.get("lifecycle_status")})
    filtered = [row for row in rows
                if (not country or row.get("country") == country)
                and (not status or row.get("lifecycle_status") == status)]
    unique_ids = {row["gem_mine_id"] for row in filtered if row.get("gem_mine_id")}
    duplicate_records = sum(1 for row in filtered
                            if row.get("has_duplicate_mine_id", "").lower() == "true")
    production_ids = {row["gem_mine_id"] for row in filtered
                      if row.get("gem_mine_id") and row.get("production_mtpa")}
    status_counts, country_ids, site_counts, source_counts = {}, {}, {}, {}
    for row in filtered:
        row_status = row.get("lifecycle_status") or "Не указан"
        status_counts[row_status] = status_counts.get(row_status, 0) + 1
        row_country = row.get("country") or "Не указана"
        country_ids.setdefault(row_country, set())
        if row.get("gem_mine_id"):
            country_ids[row_country].add(row["gem_mine_id"])
        if row.get("mine_site_status"):
            site_counts[row["mine_site_status"]] = site_counts.get(row["mine_site_status"], 0) + 1
        source_counts[row["_source"]] = source_counts.get(row["_source"], 0) + 1
    return {
        "available": True,
        "mode": mode,
        "sources": used,
        "skipped_sources": skipped,
        "filters": {"countries": countries, "statuses": statuses},
        "metrics": {"records": len(filtered), "unique_mines": len(unique_ids),
                    "duplicate_records": duplicate_records,
                    "mines_with_production": len(production_ids),
                    "workbooks": len(used)},
        "status_counts": [{"name": name, "count": count}
                          for name, count in sorted(status_counts.items(), key=lambda x: -x[1])],
        "country_counts": [{"name": name, "count": len(ids)} for name, ids in
                           sorted(country_ids.items(), key=lambda x: -len(x[1]))[:12]],
        "site_status_counts": [{"name": name, "count": count} for name, count in
                               sorted(site_counts.items(), key=lambda x: -x[1])[:10]],
        "source_counts": [{"name": name, "count": count}
                          for name, count in sorted(source_counts.items(), key=lambda x: -x[1])],
    }
