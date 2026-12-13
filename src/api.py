"""Local catalog, file-upload, and ingestion API for the Energy Data Lake MVP."""

import hashlib
import csv
import os
import re
import tempfile
import uuid
from pathlib import Path

import psycopg2
import requests
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from starlette.background import BackgroundTask
from openpyxl import load_workbook
from psycopg2.extras import RealDictCursor, Json

from catalog import connection, get_dataset_id, init_catalog
from dashboards import router as dashboards_router
from insights import router as insights_router
from objects import router as objects_router
from objectstore import ObjectStore

ROOT = Path("/opt/energy/data/landing/gem")
DATA_DIR = ROOT / "gem-data"
UPLOAD_DIR = ROOT / "uploads"
STORAGE_ROOT = Path("/opt/energy/storage")
DATASET_FILE = os.getenv("GEM_DATASET_FILE", "Global Coal Mine Tracker, August 2026.xlsx")
AIRFLOW_URL = os.getenv("AIRFLOW_API_URL", "http://airflow-webserver:8080").rstrip("/")
MAX_UPLOAD_BYTES = 100 * 1024 * 1024


def airflow_auth():
    """Airflow credentials, read on use so importing this module needs no environment."""
    return (os.environ.get("AIRFLOW_ADMIN_USERNAME", "airflow"),
            os.environ.get("AIRFLOW_ADMIN_PASSWORD", "airflow"))


app = FastAPI(title="Energy Data Lake", version="0.1.0")
app.include_router(dashboards_router)
app.include_router(insights_router)
app.include_router(objects_router)

# The Dash front end lives in the same process and on the same port: its routes are
# registered on this app under /dash, so the JSON API stays the only source of numbers.
try:
    from gui.app import create_app as create_dash_app

    dash_app = create_dash_app(server=app, requests_pathname_prefix="/dash/",
                               routes_pathname_prefix="/dash/")
except Exception as exc:  # the API must start even when the optional GUI is missing
    dash_app = None
    print(f"WARNING: Dash GUI is disabled: {exc}")


@app.on_event("startup")
def startup():
    init_catalog()
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    try:
        ObjectStore().ensure_bucket()
    except Exception as exc:  # object storage is an addition, not a condition of start-up
        print(f"WARNING: object storage bucket is not ready: {exc}")


@app.get("/")
def home():
    return _page("index.html")


def _page(name: str) -> HTMLResponse:
    return HTMLResponse((Path(__file__).parent / "static" / name).read_text(encoding="utf-8"))


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return _page("index.html")


@app.get("/api/health")
def health():
    try:
        with connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
        airflow = requests.get(f"{AIRFLOW_URL}/health", timeout=3).ok
        storage = ObjectStore().healthy()
        return {"status": "ok", "catalog": "ok", "airflow": "ok" if airflow else "unavailable",
                "storage": "ok" if storage else "unavailable"}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/datasets")
def datasets():
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("""SELECT d.dataset_code, d.display_name, d.description, s.display_name AS source
                       FROM catalog.datasets d JOIN catalog.sources s USING(source_id)
                       ORDER BY d.display_name""")
        return cur.fetchall()


@app.get("/api/files")
def files():
    available = {}
    for folder in (DATA_DIR, UPLOAD_DIR):
        if folder.exists():
            for path in folder.glob("*.xlsx"):
                if path.is_file():
                    available[path.name.lower()] = path
    return [
        {"filename": path.name, "size_bytes": path.stat().st_size,
         "is_default": path.name == DATASET_FILE}
        for path in sorted(available.values(), key=lambda item: (item.name != DATASET_FILE, item.name.lower()))
    ]


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    name = Path(file.filename or "").name
    if not name.lower().endswith(".xlsx") or not re.fullmatch(r"[\w .()\-]+\.xlsx", name, re.IGNORECASE):
        raise HTTPException(status_code=400, detail="Загрузите файл .xlsx с простым именем")
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    destination = UPLOAD_DIR / name
    # Each request stages into its own file: two people uploading the same name at the
    # same time must not overwrite or delete each other's upload.
    temp = UPLOAD_DIR / f".{uuid.uuid4().hex}-{name}.uploading"
    size = 0
    try:
        with temp.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Максимальный размер файла — 100 МБ")
                out.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="Файл пустой")
        temp.replace(destination)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    finally:
        await file.close()
    # Upload means "ingest": start the run immediately, but do not fail the upload
    # if Airflow is temporarily unavailable — the file is already on disk.
    result = {"filename": name, "size_bytes": size}
    try:
        result.update(start_run({"filename": name}))
        result["auto_started"] = True
    except HTTPException as exc:
        result["auto_started"] = False
        result["warning"] = exc.detail
    return result


def find_landing_file(filename: str) -> Path:
    if Path(filename).name != filename:
        raise HTTPException(status_code=400, detail="Некорректное имя файла")
    for folder in (UPLOAD_DIR, DATA_DIR):
        path = folder / filename
        if path.is_file() and path.suffix.lower() == ".xlsx":
            return path
    raise HTTPException(status_code=404, detail="Файл не найден в landing")


def validate_workbook(path: Path) -> None:
    workbook = None
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
        if not workbook.sheetnames:
            raise HTTPException(status_code=400, detail="В Excel-книге нет листов")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Не удалось прочитать Excel-книгу: {exc}") from exc
    finally:
        if workbook is not None:
            workbook.close()


@app.post("/api/runs")
def start_run(payload: dict):
    filename = str(payload.get("filename", ""))
    path = find_landing_file(filename)
    validate_workbook(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    run_id = str(uuid.uuid4())
    with connection() as conn, conn.cursor() as cur:
        dataset_id = get_dataset_id(cur, filename)
        cur.execute(
            """INSERT INTO catalog.source_files(dataset_id, filename, sha256, size_bytes, landing_path)
               VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT(dataset_id, sha256) DO UPDATE
                 SET filename=EXCLUDED.filename,size_bytes=EXCLUDED.size_bytes,landing_path=EXCLUDED.landing_path
               RETURNING source_file_id""",
            (dataset_id, filename, digest, path.stat().st_size, str(path)),
        )
        source_file_id = cur.fetchone()[0]
        cur.execute(
            """INSERT INTO catalog.ingestion_runs(run_id, dataset_id, source_file_id, sheet_name)
               VALUES (%s,%s,%s,%s)""",
            (run_id, dataset_id, source_file_id, "*"),
        )
    airflow_run_id = f"manual__{run_id}"
    try:
        response = requests.post(
            f"{AIRFLOW_URL}/api/v1/dags/gem_ingestion/dagRuns",
            auth=airflow_auth(),
            json={"dag_run_id": airflow_run_id,
                  "conf": {"run_id": run_id, "filename": filename, "source_path": str(path)}},
            timeout=15,
        )
        response.raise_for_status()
    except Exception as exc:
        with connection() as conn, conn.cursor() as cur:
            cur.execute("""UPDATE catalog.ingestion_runs SET status='failed', finished_at=now(), error=%s
                           WHERE run_id=%s""", (str(exc)[:2000], run_id))
        raise HTTPException(status_code=502, detail=f"Не удалось передать запуск в Airflow: {exc}") from exc
    with connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE catalog.ingestion_runs SET airflow_run_id=%s WHERE run_id=%s",
                    (airflow_run_id, run_id))
    return {"run_id": run_id, "airflow_run_id": airflow_run_id, "status": "queued"}


@app.get("/api/runs")
def runs(limit: int = 100):
    limit = max(1, min(limit, 500))
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("""SELECT r.run_id, r.airflow_run_id, r.status, r.sheet_name, r.started_at,
                              r.finished_at, r.row_count, r.output_paths, r.error, r.created_at,
                              f.filename, f.sha256, f.size_bytes,
                              COALESCE((SELECT jsonb_agg(jsonb_build_object(
                                  'sheet_version_id',sv.sheet_version_id,'sheet_name',sv.sheet_name,
                                  'layer',sv.layer,'row_count',sv.row_count,'csv_path',sv.csv_path)
                                  ORDER BY sv.sheet_name,sv.layer)
                                  FROM catalog.sheet_versions sv WHERE sv.run_id=r.run_id), '[]'::jsonb) AS sheets,
                              COALESCE((SELECT jsonb_agg(jsonb_build_object(
                                  'gold_product_id',gp.gold_product_id,'product_code',gp.product_code,
                                  'display_name',gp.display_name,'row_count',gp.row_count,'csv_path',gp.csv_path)
                                  ORDER BY gp.product_code)
                                  FROM catalog.gold_products gp WHERE gp.run_id=r.run_id), '[]'::jsonb) AS gold_products
                       FROM catalog.ingestion_runs r JOIN catalog.source_files f USING(source_file_id)
                       ORDER BY r.created_at DESC LIMIT %s""", (limit,))
        return cur.fetchall()


@app.get("/api/runs/{run_id}")
def run_detail(run_id: str):
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("""SELECT r.*, f.filename, f.sha256, f.size_bytes, f.raw_path
                       FROM catalog.ingestion_runs r JOIN catalog.source_files f USING(source_file_id)
                       WHERE r.run_id=%s""", (run_id,))
        run = cur.fetchone()
        if not run:
            raise HTTPException(status_code=404, detail="Запуск не найден")
        cur.execute("""SELECT check_name,status,observed,details,created_at FROM catalog.quality_results
                     WHERE run_id=%s ORDER BY quality_result_id""", (run_id,))
        run["quality"] = cur.fetchall()
        cur.execute("""SELECT layer,table_name,delta_path,row_count FROM catalog.table_versions
                     WHERE run_id=%s ORDER BY table_version_id""", (run_id,))
        run["tables"] = cur.fetchall()
        cur.execute("""SELECT sheet_version_id,sheet_name,layer,table_name,delta_path,csv_path,row_count,header_row,columns
                     FROM catalog.sheet_versions WHERE run_id=%s ORDER BY sheet_name,layer""", (run_id,))
        run["sheets"] = cur.fetchall()
        cur.execute("""SELECT gold_product_id,product_code,display_name,table_name,delta_path,csv_path,row_count,columns
                     FROM catalog.gold_products WHERE run_id=%s ORDER BY product_code""", (run_id,))
        run["gold_products"] = cur.fetchall()
        cur.execute("""SELECT sheet_name,column_name,normalized_column_name,inferred_type,row_count,
                            non_null_count,null_count,sample_values
                     FROM catalog.column_profiles WHERE run_id=%s ORDER BY sheet_name,normalized_column_name""", (run_id,))
        run["profiles"] = cur.fetchall()
        return run


@app.get("/api/runs/{run_id}/profile")
def download_profile(run_id: str):
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT output_paths FROM catalog.ingestion_runs WHERE run_id=%s", (run_id,))
        row = cur.fetchone()
    if not row or not row[0].get("profile"):
        raise HTTPException(status_code=404, detail="Профиль для этого запуска не найден")
    path = Path(row[0]["profile"]).resolve()
    if not path.is_relative_to(STORAGE_ROOT.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="Файл профиля не найден")
    return FileResponse(path, filename=f"profile_{run_id}.csv", media_type="text/csv")


@app.get("/api/runs/{run_id}/gold-products/{gold_product_id}/data")
def download_gold_product(run_id: str, gold_product_id: int):
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""SELECT product_code,csv_path FROM catalog.gold_products
                       WHERE run_id=%s AND gold_product_id=%s""", (run_id, gold_product_id))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Gold-таблица не найдена")
    path = Path(row[1]).resolve()
    if not path.is_relative_to(STORAGE_ROOT.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="CSV Gold-таблицы не найден")
    return FileResponse(path, filename=f"{row[0]}_{run_id}.csv", media_type="text/csv")


@app.get("/api/data-tables")
def data_tables():
    with connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("""WITH latest_runs AS (
                         SELECT DISTINCT ON (r.dataset_id) r.run_id,r.dataset_id,r.created_at,f.filename
                         FROM catalog.ingestion_runs r
                         JOIN catalog.source_files f USING(source_file_id)
                         WHERE r.status='succeeded'
                         ORDER BY r.dataset_id,r.created_at DESC)
                       SELECT sv.sheet_version_id AS table_id,sv.layer,sv.table_name,
                              sv.sheet_name AS display_name,sv.row_count,sv.csv_path,
                              lr.run_id,lr.filename,lr.created_at
                       FROM latest_runs lr JOIN catalog.sheet_versions sv USING(run_id)
                       UNION ALL
                       SELECT gp.gold_product_id AS table_id,'gold' AS layer,gp.table_name,
                              gp.display_name,gp.row_count,gp.csv_path,lr.run_id,lr.filename,lr.created_at
                       FROM latest_runs lr JOIN catalog.gold_products gp USING(run_id)
                       ORDER BY filename,layer,display_name""")
        return cur.fetchall()


def get_table_csv(layer: str, table_id: int):
    if layer in {"bronze", "silver"}:
        query = "SELECT table_name,sheet_name,csv_path,row_count FROM catalog.sheet_versions WHERE layer=%s AND sheet_version_id=%s"
    elif layer == "gold":
        query = "SELECT table_name,display_name,csv_path,row_count FROM catalog.gold_products WHERE gold_product_id=%s"
    else:
        raise HTTPException(status_code=404, detail="Неизвестный слой")
    with connection() as conn, conn.cursor() as cur:
        if layer in {"bronze", "silver"}:
            cur.execute(query, (layer, table_id))
        else:
            cur.execute(query, (table_id,))
        row = cur.fetchone()
    if not row or not row[2]:
        raise HTTPException(status_code=404, detail="Таблица не найдена или CSV ещё не создан")
    path = Path(row[2]).resolve()
    if not path.is_relative_to(STORAGE_ROOT.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="Файл таблицы не найден")
    return row[0], row[1], path, row[3]


@app.get("/api/data-tables/{layer}/{table_id}/preview")
def data_table_preview(layer: str, table_id: int, offset: int = 0, limit: int = 50,
                       search: str = "", column: str = "", value: str = "", lang: str = "ru"):
    table_name, display_name, path, stored_rows = get_table_csv(layer, table_id)
    offset = max(0, offset)
    limit = max(1, min(limit, 200))
    search = search.casefold().strip()
    value = value.casefold().strip()
    filtering = bool(search or (value and column))
    page, total, truncated = [], 0, False
    try:
        with path.open("r", newline="", encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream)
            columns = reader.fieldnames or []
            if column and column not in columns:
                raise HTTPException(status_code=400, detail="Столбец для фильтра не найден")
            for index, row in enumerate(reader):
                if filtering:
                    if search and not any(search in str(cell or "").casefold() for cell in row.values()):
                        continue
                    if value and column and value not in str(row.get(column) or "").casefold():
                        continue
                    if offset <= total < offset + limit:
                        page.append(row)
                    total += 1
                else:
                    # No filter: the catalog already knows the row count, so read only this page
                    # instead of walking the whole file for every request.
                    if index < offset:
                        continue
                    if index >= offset + limit:
                        break
                    page.append(row)
            total = total if filtering else (stored_rows if stored_rows is not None else offset + len(page))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Не удалось прочитать таблицу: {exc}") from exc
    translated_cells = 0
    if lang == "ru" and page:
        from translation import translate_rows

        page, translated_cells = translate_rows(page, columns)
    return {"table_name": table_name, "display_name": display_name, "layer": layer,
            "columns": columns, "rows": page, "total": total, "offset": offset, "limit": limit,
            "truncated": truncated, "lang": lang, "translated_cells": translated_cells}


@app.get("/api/translations/status")
def translation_status():
    """How much of the loaded data is already translated."""
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""SELECT status, count(*) FROM catalog.translations GROUP BY status""")
        totals = {status: count for status, count in cur.fetchall()}
        cur.execute("""
            SELECT r.run_id, f.filename, r.translation_status, r.translation_count,
                   count(ti.source_hash) AS total,
                   count(*) FILTER (WHERE t.status='done') AS done
              FROM catalog.ingestion_runs r
              JOIN catalog.source_files f USING (source_file_id)
              LEFT JOIN catalog.translation_items ti USING (run_id)
              LEFT JOIN catalog.translations t USING (source_hash)
             WHERE r.status='succeeded'
             GROUP BY r.run_id, f.filename, r.translation_status, r.translation_count
             ORDER BY r.created_at DESC
             LIMIT 20
        """)
        runs = [{"run_id": str(row[0]), "filename": row[1], "status": row[2],
                 "done": row[5], "total": row[4]} for row in cur.fetchall()]
    pending_count = totals.get("pending", 0)
    done_count = totals.get("done", 0)
    return {"pending": pending_count, "done": done_count, "failed": totals.get("failed", 0),
            "total": pending_count + done_count + totals.get("failed", 0), "runs": runs}


@app.get("/api/runs/{run_id}/sheets/{sheet_version_id}/data")
def download_sheet_data(run_id: str, sheet_version_id: int, lang: str = "source"):
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""SELECT sheet_name,layer,csv_path FROM catalog.sheet_versions
                       WHERE run_id=%s AND sheet_version_id=%s""", (run_id, sheet_version_id))
        row = cur.fetchone()
    if not row or not row[2]:
        raise HTTPException(status_code=404, detail="CSV этого листа недоступен; перезапустите обработку книги")
    sheet_name, layer, csv_path = row
    path = Path(csv_path).resolve()
    if not path.is_relative_to(STORAGE_ROOT.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="CSV-файл не найден")
    safe_sheet_name = re.sub(r"[^A-Za-z0-9_-]+", "_", sheet_name).strip("_") or "sheet"
    if lang == "ru":
        from translation import write_translated_csv

        # The API mounts the data volume read-only, so the translated copy is built in a
        # temporary file and removed as soon as the response has been sent.
        handle, temporary = tempfile.mkstemp(prefix="translated_", suffix=".csv")
        os.close(handle)
        destination = Path(temporary)
        write_translated_csv(path, destination, [])
        return FileResponse(destination, filename=f"{layer}_{safe_sheet_name}_ru.csv",
                            media_type="text/csv",
                            background=BackgroundTask(destination.unlink, missing_ok=True))
    return FileResponse(path, filename=f"{layer}_{safe_sheet_name}.csv", media_type="text/csv")


@app.get("/api/runs/{run_id}/data/{layer}")
def download_data(run_id: str, layer: str):
    if layer not in {"bronze", "silver", "gold"}:
        raise HTTPException(status_code=400, detail="Слой должен быть bronze, silver или gold")
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT output_paths FROM catalog.ingestion_runs WHERE run_id=%s", (run_id,))
        row = cur.fetchone()
    if not row or not row[0].get(layer):
        raise HTTPException(status_code=404, detail="Выгрузка этого слоя ещё не готова")
    path = Path(row[0][layer]).resolve()
    if not path.is_relative_to(STORAGE_ROOT.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="Файл выгрузки не найден")
    is_archive = path.suffix.lower() == ".zip"
    return FileResponse(path, filename=f"{layer}_{run_id}{path.suffix}",
                        media_type="application/zip" if is_archive else "text/csv")
