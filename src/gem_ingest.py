"""Generic Excel workbook ingestion into immutable RAW and Delta layers."""

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
from datetime import date, datetime, timezone
from pathlib import Path

from pyspark.sql import SparkSession, functions as F
from pyspark.sql.types import (
    BooleanType, DateType, DoubleType, LongType, StringType,
    StructField, StructType, TimestampType,
)
from psycopg2.extras import Json

from catalog import connection

STORAGE = Path("/opt/energy/storage")
META_COLUMNS = [
    "_edl_source_system", "_edl_source_filename", "_edl_source_sha256",
    "_edl_raw_uri", "_edl_source_sheet", "_edl_source_row_number",
    "_edl_ingestion_run_id", "_edl_ingested_at_utc",
]
NULL_MARKERS = {"", "n/a", "na", "null", "none"}
TYPE_INFERENCE_NULL_MARKERS = {"unknown", "not known", "not available"}
PIPELINE_VERSION = "v4"


def safe_name(value, fallback):
    name = re.sub(r"[^A-Za-z0-9_]+", "_", str(value or "").strip()).strip("_").lower()
    return name[:100] or fallback


def cell_text(value):
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def parse_date_value(value):
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ].+", text):
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    for pattern in ("%d %b %Y", "%b %d, %Y", "%d %B %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            pass
    return None


def normalize_silver(records, columns, original_headers):
    boolean_values = {"true": True, "false": False, "yes": True, "no": False, "y": True, "n": False}
    identifier_name = re.compile(r"(?:^|_)(?:id|code|identifier|iso|zip|postal|phone)(?:_|$)", re.IGNORECASE)
    normalized = [dict(record) for record in records]
    inferred_types = {}
    column_profiles = []

    for index, column in enumerate(columns):
        original_name = original_headers[index] if index < len(original_headers) else column
        values = []
        for record in normalized:
            value = record.get(column)
            cleaned = value.strip() if isinstance(value, str) else value
            if cleaned is None or (isinstance(cleaned, str) and cleaned.lower() in NULL_MARKERS):
                cleaned = None
            values.append(cleaned)

        non_null = [value for value in values if value is not None]
        type_candidates = [value for value in non_null
                           if str(value).strip().lower() not in TYPE_INFERENCE_NULL_MARKERS]
        kind = "string"
        converted = values
        protected_identifier = bool(identifier_name.search(column))

        if type_candidates and not protected_identifier:
            lowered = [str(value).strip().lower() for value in type_candidates]
            if all(value in boolean_values for value in lowered):
                kind = "boolean"
                iterator = iter(boolean_values[value] for value in lowered)
                converted = [None if value is None or str(value).strip().lower() in TYPE_INFERENCE_NULL_MARKERS
                             else next(iterator) for value in values]
            elif all(re.fullmatch(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", str(value).strip())
                     for value in type_candidates):
                texts = [str(value).strip() for value in type_candidates]
                has_leading_zero = any(re.fullmatch(r"[+-]?0\d+", value) for value in texts)
                if not has_leading_zero:
                    without_commas = [value.replace(",", "") for value in texts]
                    is_integer = all(re.fullmatch(r"[+-]?\d+", value) for value in without_commas)
                    if is_integer:
                        parsed = [int(value) for value in without_commas]
                        if all(-(2**63) <= value < 2**63 for value in parsed):
                            kind = "long"
                            iterator = iter(parsed)
                            converted = [None if value is None or str(value).strip().lower() in TYPE_INFERENCE_NULL_MARKERS
                                         else next(iterator) for value in values]
                        else:
                            kind = "string"
                    else:
                        kind = "double"
                        iterator = iter(float(value) for value in without_commas)
                        converted = [None if value is None or str(value).strip().lower() in TYPE_INFERENCE_NULL_MARKERS
                                     else next(iterator) for value in values]
            else:
                dates = [parse_date_value(str(value)) for value in type_candidates]
                if dates and all(value is not None for value in dates):
                    kind = "timestamp" if any(isinstance(value, datetime) for value in dates) else "date"
                    if kind == "timestamp":
                        dates = [datetime.combine(value, datetime.min.time()) if isinstance(value, date) and not isinstance(value, datetime)
                                 else value for value in dates]
                    iterator = iter(dates)
                    converted = [None if value is None or str(value).strip().lower() in TYPE_INFERENCE_NULL_MARKERS
                                 else next(iterator) for value in values]

        inferred_types[column] = {
            "string": StringType(), "long": LongType(), "double": DoubleType(),
            "boolean": BooleanType(), "date": DateType(), "timestamp": TimestampType(),
        }[kind]
        for record, value in zip(normalized, converted):
            record[column] = value

        silver_non_null = [value for value in converted if value is not None]
        samples = []
        for value in silver_non_null:
            sample = str(value)
            if sample not in samples:
                samples.append(sample)
            if len(samples) == 5:
                break
        column_profiles.append({
            "column_name": original_name,
            "normalized_column_name": column,
            "inferred_type": kind,
            "row_count": str(len(records)),
            "non_null_count": str(len(silver_non_null)),
            "null_count": str(len(records) - len(silver_non_null)),
            "sample_values_json": json.dumps(samples, ensure_ascii=False),
        })

    for meta_column in META_COLUMNS:
        inferred_types.setdefault(meta_column, StringType())
    return normalized, inferred_types, column_profiles


def record_quality(run_id, name, status, observed, details=None):
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO catalog.quality_results(run_id,check_name,status,observed,details)
               VALUES (%s,%s,%s,%s,%s)""",
            (run_id, name, status, str(observed), Json(details or {})),
        )


def record_layer(run_id, layer, path, rows, table_name):
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO catalog.table_versions(run_id,layer,table_name,delta_path,row_count)
               VALUES (%s,%s,%s,%s,%s) ON CONFLICT(run_id,layer) DO UPDATE
               SET table_name=EXCLUDED.table_name,delta_path=EXCLUDED.delta_path,row_count=EXCLUDED.row_count""",
            (run_id, layer, table_name, str(path), rows),
        )


def record_sheet(run_id, sheet_name, layer, table_name, path, csv_path, rows, header_row, columns):
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO catalog.sheet_versions
               (run_id,sheet_name,layer,table_name,delta_path,csv_path,row_count,header_row,columns)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT(run_id,sheet_name,layer) DO UPDATE SET
                 table_name=EXCLUDED.table_name,delta_path=EXCLUDED.delta_path,csv_path=EXCLUDED.csv_path,
                 row_count=EXCLUDED.row_count,header_row=EXCLUDED.header_row,columns=EXCLUDED.columns
               RETURNING sheet_version_id""",
            (run_id, sheet_name, layer, table_name, str(path), str(csv_path), rows, header_row, Json(columns)),
        )
        return cur.fetchone()[0]


def record_profiles(run_id, profiles):
    with connection() as conn, conn.cursor() as cur:
        for profile in profiles:
            cur.execute(
                """INSERT INTO catalog.column_profiles
                   (run_id,sheet_name,column_name,normalized_column_name,inferred_type,row_count,
                    non_null_count,null_count,sample_values)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT(run_id,sheet_name,normalized_column_name) DO UPDATE SET
                     column_name=EXCLUDED.column_name,inferred_type=EXCLUDED.inferred_type,
                     row_count=EXCLUDED.row_count,non_null_count=EXCLUDED.non_null_count,
                     null_count=EXCLUDED.null_count,sample_values=EXCLUDED.sample_values""",
                (run_id, profile["sheet_name"], profile.get("column_name", ""),
                 profile.get("normalized_column_name", ""), profile.get("inferred_type", "n/a"),
                 int(profile.get("row_count") or 0), int(profile.get("non_null_count") or 0),
                 int(profile.get("null_count") or 0), Json(json.loads(profile.get("sample_values_json") or "[]"))),
            )


def record_gold_product(run_id, product_code, display_name, table_name, delta_path, csv_path, row_count, columns):
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO catalog.gold_products
               (run_id,product_code,display_name,table_name,delta_path,csv_path,row_count,columns)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT(run_id,product_code) DO UPDATE SET
                 display_name=EXCLUDED.display_name,table_name=EXCLUDED.table_name,
                 delta_path=EXCLUDED.delta_path,csv_path=EXCLUDED.csv_path,
                 row_count=EXCLUDED.row_count,columns=EXCLUDED.columns""",
            (run_id, product_code, display_name, table_name, str(delta_path), str(csv_path),
             row_count, Json(columns)),
        )


def previous_snapshot(run_id, slug):
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""SELECT s.snapshot FROM catalog.schema_snapshots s
                       JOIN catalog.ingestion_runs r USING(run_id)
                       WHERE s.tracker_slug=%s AND r.status='succeeded' AND s.run_id<>%s
                       ORDER BY r.finished_at DESC NULLS LAST LIMIT 1""", (slug, run_id))
        row = cur.fetchone()
    return row[0] if row else None


def record_workbook_metadata(run_id, model):
    """Store what the workbook says about itself and check it against the previous release."""
    from gem_workbook import schema_drift, schema_snapshot

    snapshot = schema_snapshot(model)
    previous = previous_snapshot(run_id, model.tracker_slug)
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO catalog.workbook_info(run_id,tracker_slug,release_hint,title,citation,license,contact)
                       VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(run_id) DO NOTHING""",
                    (run_id, model.tracker_slug, model.release_hint, model.info.get("title"),
                     model.info.get("citation"), model.info.get("license"), model.info.get("contact")))
        cur.execute("""INSERT INTO catalog.schema_snapshots(run_id,tracker_slug,snapshot) VALUES (%s,%s,%s)
                       ON CONFLICT(run_id) DO UPDATE SET snapshot=EXCLUDED.snapshot""",
                    (run_id, model.tracker_slug, Json(snapshot)))
        for entry in model.entries:
            if entry.entry_type == "field":
                cur.execute("""INSERT INTO catalog.field_definitions
                               (run_id,sheet_name,column_name,definition,units,notes,inherited_from,source_sheet,source_row)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                               ON CONFLICT(run_id,sheet_name,column_name) DO NOTHING""",
                            (run_id, entry.data_sheet, entry.name, entry.definition, entry.units, entry.notes,
                             entry.inherited_from or None, entry.source_sheet, entry.source_row))
            elif entry.entry_type == "value":
                cur.execute("""INSERT INTO catalog.value_definitions
                               (run_id,parent_field,value,definition,source_sheet,source_row)
                               VALUES (%s,%s,%s,%s,%s,%s)""",
                            (run_id, entry.parent_field, entry.name, entry.definition,
                             entry.source_sheet, entry.source_row))

    coverage = model.coverage()
    columns = sum(v["columns"] for v in coverage.values())
    defined = sum(v["defined"] for v in coverage.values())
    missing = {sheet: v["missing"][:50] for sheet, v in coverage.items() if v["missing"]}
    # A column the workbook's own documentation does not describe is a finding about the source, not an error.
    record_quality(run_id, "dictionary_coverage", "passed" if defined == columns else "warning",
                   f"{defined}/{columns}", {"undefined_columns": missing})
    if previous is None:
        record_quality(run_id, "schema_drift", "passed", "first release seen for this tracker",
                       {"tracker": model.tracker_slug})
    else:
        findings = schema_drift(snapshot, previous)
        record_quality(run_id, "schema_drift", "warning" if findings else "passed",
                       f"{len(findings)} change(s) against the previous release",
                       {"tracker": model.tracker_slug, "findings": findings})


DELTA_ROOT = os.environ.get("DELTA_ROOT", "").strip().rstrip("/")
OBJECT_STORE_PREFIXES = ("s3a://", "s3://", "gs://", "abfs://")


def delta_root():
    """Where Delta tables live: an object-store URI (SeaweedFS S3) or the local volume."""
    return DELTA_ROOT or str(STORAGE / "delta")


def delta_location(layer, digest, dataset_slug, sheet_slug):
    return (f"{delta_root()}/{PIPELINE_VERSION}/{layer}/gem/{dataset_slug}"
            f"/sha256-{digest}/{sheet_slug}")


def _remote_delta_committed(spark, uri):
    jvm = spark._jvm
    path = jvm.org.apache.hadoop.fs.Path(f"{uri}/_delta_log")
    filesystem = path.getFileSystem(spark._jsc.hadoopConfiguration())
    if not filesystem.exists(path):
        return False
    for status in filesystem.listStatus(path):
        name = status.getPath().getName()
        if name.endswith(".json") or ".checkpoint." in name:
            return True
    return False


def delta_layer(spark, frame, layer, digest, dataset_slug, sheet_slug):
    location = delta_location(layer, digest, dataset_slug, sheet_slug)
    if location.startswith(OBJECT_STORE_PREFIXES):
        # Object storage has no directories and no chmod: Delta writes straight into the URI.
        if _remote_delta_committed(spark, location):
            saved = spark.read.format("delta").load(location)
            return saved, location, saved.count()
        frame.write.format("delta").mode("overwrite").save(location)
        return frame, location, frame.count()

    path = Path(location)
    path.parent.mkdir(parents=True, exist_ok=True)
    parent = path.parent
    while parent == STORAGE or STORAGE in parent.parents:
        try:
            parent.chmod(0o2775)
        except PermissionError:
            if parent.stat().st_mode & 0o222 == 0:
                raise
        if parent == STORAGE:
            break
        parent = parent.parent
    uri = path.as_uri()
    committed_log = (path / "_delta_log").is_dir() and any((path / "_delta_log").glob("*.json"))
    if committed_log:
        saved = spark.read.format("delta").load(uri)
        return saved, uri, saved.count()
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o2775)
    frame.write.format("delta").mode("overwrite").save(uri)
    return frame, uri, frame.count()


def export_csv(frame, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(frame.columns)
        for row in frame.toLocalIterator():
            writer.writerow(["" if value is None else value for value in row])


def read_sheet(worksheet, header_row=None):
    """Rows of one data sheet. `header_row` comes from gem_workbook; without it the header is guessed."""
    if header_row:
        header = next(worksheet.iter_rows(min_row=header_row, max_row=header_row, values_only=True), ())
        nonempty = sum(value is not None and str(value).strip() != "" for value in header)
    else:
        # Fallback: the densest row among the first 25 rows.
        preview = list(worksheet.iter_rows(min_row=1, max_row=min(25, worksheet.max_row or 1), values_only=True))
        candidates = [(sum(value is not None and str(value).strip() != "" for value in row), idx, row)
                      for idx, row in enumerate(preview, start=1)]
        nonempty, header_row, header = max(candidates, key=lambda item: (item[0], -item[1]), default=(0, 1, ()))
    if nonempty == 0:
        return None

    width = max(len(header), worksheet.max_column or 0)
    raw_headers = list(header) + [None] * max(0, width - len(header))
    columns, seen = [], {}
    for index, value in enumerate(raw_headers, start=1):
        original = str(value).strip() if value is not None and str(value).strip() else f"column_{index}"
        base = safe_name(original, f"column_{index}")
        seen[base] = seen.get(base, 0) + 1
        columns.append(base if seen[base] == 1 else f"{base}_{seen[base]}")

    records = []
    null_counts = {column: 0 for column in columns}
    for row_number, values in enumerate(worksheet.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1):
        if not values or all(value is None or str(value).strip() == "" for value in values):
            continue
        record = {}
        for index, column in enumerate(columns):
            value = cell_text(values[index] if index < len(values) else None)
            record[column] = value
            if value is None or value.strip().lower() in NULL_MARKERS:
                null_counts[column] += 1
        record["_edl_source_row_number"] = str(row_number)
        records.append(record)
    return {
        "header_row": header_row,
        "columns": columns,
        "original_headers": [str(value).strip() if value is not None else "" for value in raw_headers],
        "records": records,
        "null_counts": null_counts,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    source = Path(args.source)
    spark = None
    try:
        with connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE catalog.ingestion_runs SET status='running',started_at=now(),error=NULL WHERE run_id=%s", (args.run_id,))
            cur.execute("UPDATE catalog.source_files SET status='processing' WHERE source_file_id=(SELECT source_file_id FROM catalog.ingestion_runs WHERE run_id=%s)", (args.run_id,))
            cur.execute("""SELECT f.sha256,d.dataset_code FROM catalog.source_files f
                           JOIN catalog.ingestion_runs r USING(source_file_id)
                           JOIN catalog.datasets d ON d.dataset_id=r.dataset_id WHERE r.run_id=%s""", (args.run_id,))
            registered = cur.fetchone()

        if not source.is_file():
            raise FileNotFoundError(f"Workbook not found: {source}")
        payload = source.read_bytes()
        if not payload:
            raise ValueError("Workbook is empty")
        digest = hashlib.sha256(payload).hexdigest()
        if not registered or registered[0].strip() != digest:
            raise ValueError("Landing workbook checksum differs from the registered source file")

        safe_dataset = safe_name(registered[1], "gem_workbook")
        raw_dir = STORAGE / "raw" / "GEM" / safe_dataset / f"sha256={digest}"
        raw_dir.mkdir(parents=True, exist_ok=True)
        raw_file = raw_dir / source.name
        if raw_file.exists():
            if hashlib.sha256(raw_file.read_bytes()).hexdigest() != digest:
                raise RuntimeError("Existing RAW object checksum mismatch; refusing to overwrite")
        else:
            tmp = raw_file.with_suffix(raw_file.suffix + ".partial")
            tmp.write_bytes(payload)
            if hashlib.sha256(tmp.read_bytes()).hexdigest() != digest:
                raise RuntimeError("RAW copy checksum verification failed")
            tmp.replace(raw_file)
        raw_uri = raw_file.as_uri()
        # The local volume stays the working copy; an S3 mirror (SeaweedFS) is an addition:
        # if object storage is down the load continues and the RAW copy remains on disk.
        try:
            from objectstore import ObjectStore

            store = ObjectStore()
            if store.enabled:
                key = store.put_raw(raw_file, safe_dataset, digest, raw_file.name)
                print(f"RAW mirrored to object storage: {store.uri(key)}")
        except Exception as exc:
            print(f"WARNING: RAW was not mirrored to object storage: {exc}")
        with connection() as conn, conn.cursor() as cur:
            cur.execute("""UPDATE catalog.source_files SET raw_path=%s,status='archived'
                           WHERE source_file_id=(SELECT source_file_id FROM catalog.ingestion_runs WHERE run_id=%s)""",
                        (raw_uri, args.run_id))

        from openpyxl import load_workbook
        from gem_workbook import ACRONYMS, CHANGELOG, DATA, analyze_workbook

        model = analyze_workbook(raw_file)
        # About / README / Metadata / Data dictionary / Copyright describe the data; they are parsed into the
        # catalog (record_workbook_metadata) instead of being loaded as if they were rows of data.
        loadable = {sheet.name: sheet for sheet in model.sheets if sheet.role in (DATA, CHANGELOG, ACRONYMS)}
        workbook = load_workbook(raw_file, read_only=True, data_only=True)
        now = datetime.now(timezone.utc).isoformat()
        sheets, profile_rows = [], []
        workbook_sheet_count = len(workbook.sheetnames)
        try:
            if not workbook.sheetnames:
                raise ValueError("Workbook has no worksheets")
            for sheet_index, sheet_name in enumerate(workbook.sheetnames, start=1):
                info = loadable.get(sheet_name)
                if info is None:
                    profile_rows.append({"sheet_name": sheet_name, "header_row": "", "column_name": "",
                                         "normalized_column_name": "", "inferred_type": "n/a", "row_count": "0",
                                         "non_null_count": "0", "null_count": "0", "sample_values_json": "[]",
                                         "sheet_status": "metadata"})
                    continue
                parsed = read_sheet(workbook[sheet_name], info.header_row)
                if parsed is None:
                    profile_rows.append({"sheet_name": sheet_name, "header_row": "", "column_name": "",
                                         "normalized_column_name": "", "inferred_type": "n/a", "row_count": "0",
                                         "non_null_count": "0", "null_count": "0", "sample_values_json": "[]",
                                         "sheet_status": "empty"})
                    continue
                if parsed["records"]:
                    sheet_slug = f"{sheet_index:03d}_{safe_name(sheet_name, 'sheet')}"
                    for record in parsed["records"]:
                        record.update({"_edl_source_system": "GEM", "_edl_source_filename": source.name,
                                       "_edl_source_sha256": digest, "_edl_raw_uri": raw_uri,
                                       "_edl_source_sheet": sheet_name, "_edl_ingestion_run_id": args.run_id,
                                       "_edl_ingested_at_utc": now})
                    sheets.append({**parsed, "sheet_name": sheet_name, "sheet_slug": sheet_slug})
                else:
                    for index, column in enumerate(parsed["columns"]):
                        original = parsed["original_headers"][index] if index < len(parsed["original_headers"]) else column
                        profile_rows.append({"sheet_name": sheet_name, "header_row": str(parsed["header_row"]),
                                             "column_name": original, "normalized_column_name": column,
                                             "inferred_type": "string", "row_count": "0", "non_null_count": "0",
                                             "null_count": "0", "sample_values_json": "[]", "sheet_status": "header_only"})
        finally:
            workbook.close()

        if not sheets:
            raise ValueError("Workbook contains no non-empty tabular sheets with data rows")

        spark = (SparkSession.builder.appName("energy-data-lake-generic-excel")
                 .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
                 .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog")
                 .config("spark.hadoop.fs.permissions.umask-mode", "002")
                 .getOrCreate())
        export_root = STORAGE / "exports" / args.run_id
        total_rows = 0
        silver_frames = {}
        for sheet in sheets:
            columns = sheet["columns"]
            data_columns = columns + [name for name in META_COLUMNS if name not in columns]
            schema = StructType([StructField(name, StringType(), True) for name in data_columns])
            bronze = spark.createDataFrame(sheet["records"], schema=schema)
            bronze_count = bronze.count()
            total_rows += bronze_count
            table_base = f"{safe_dataset}_{sheet['sheet_slug']}"

            bronze_saved, bronze_uri, _ = delta_layer(spark, bronze, "bronze", digest, safe_dataset, sheet["sheet_slug"])
            bronze_csv = export_root / "bronze" / f"{sheet['sheet_slug']}.csv"
            export_csv(bronze_saved, bronze_csv)
            record_sheet(args.run_id, sheet["sheet_name"], "bronze", f"{table_base}_bronze", bronze_uri,
                         bronze_csv, bronze_count, sheet["header_row"], sheet["original_headers"])

            silver_records, inferred_types, column_profiles = normalize_silver(
                sheet["records"], columns, sheet["original_headers"])
            silver_schema = StructType([StructField(name, inferred_types[name], True) for name in data_columns])
            silver = spark.createDataFrame(silver_records, schema=silver_schema)
            for column_profile in column_profiles:
                profile_rows.append({"sheet_name": sheet["sheet_name"], "header_row": str(sheet["header_row"]),
                                     **column_profile, "sheet_status": "loaded"})
            silver_saved, silver_uri, _ = delta_layer(spark, silver, "silver", digest, safe_dataset, sheet["sheet_slug"])
            silver_frames[sheet["sheet_name"]] = silver_saved
            silver_csv = export_root / "silver" / f"{sheet['sheet_slug']}.csv"
            export_csv(silver_saved, silver_csv)
            silver_version = record_sheet(args.run_id, sheet["sheet_name"], "silver", f"{table_base}_silver",
                                          silver_uri, silver_csv, bronze_count, sheet["header_row"],
                                          sheet["original_headers"])
            # Translation is an addition to the load, not a condition of it.
            try:
                from translation import enqueue_sheet

                enqueue_sheet(args.run_id, silver_version, sheet["sheet_name"], columns,
                              sheet["original_headers"], silver_records)
            except Exception as exc:
                print(f"WARNING: translation queue was not updated for {sheet['sheet_name']}: {exc}")

        profile_schema = StructType([StructField(name, StringType(), True) for name in (
            "sheet_name", "header_row", "column_name", "normalized_column_name", "inferred_type",
            "row_count", "non_null_count", "null_count", "sample_values_json", "sheet_status")])
        profile = spark.createDataFrame(profile_rows, schema=profile_schema)
        profile_csv = export_root / "profile.csv"
        export_csv(profile, profile_csv)
        record_profiles(args.run_id, profile_rows)
        try:
            from translation import mark_run_queued

            mark_run_queued(args.run_id)
        except Exception as exc:
            print(f"WARNING: translation status was not updated: {exc}")

        from gold_models import build_coal_mine_products
        products = build_coal_mine_products(spark, silver_frames)
        exports = {"profile": str(profile_csv)}
        primary_gold_path = None
        primary_gold_rows = 0
        for product_code, product in products.items():
            frame = product["frame"]
            table_slug = safe_name(product_code, "gold_product")
            saved, delta_uri, row_count = delta_layer(
                spark, frame, "gold", digest, safe_dataset, table_slug)
            csv_path = export_root / "gold" / f"{table_slug}.csv"
            export_csv(saved, csv_path)
            columns = list(saved.columns)
            record_gold_product(args.run_id, product_code, product["display_name"], product["table_name"],
                                delta_uri, csv_path, row_count, columns)
            if primary_gold_path is None:
                primary_gold_path, primary_gold_rows = delta_uri, row_count
            exports[f"gold_{product_code}"] = str(csv_path)
        if products and primary_gold_path:
            record_layer(args.run_id, "gold", primary_gold_path, primary_gold_rows,
                         f"{safe_dataset}_coal_mine_register_gold")

        record_layer(args.run_id, "bronze", f"{delta_root()}/{PIPELINE_VERSION}/bronze/gem/{safe_dataset}",
                     total_rows, f"{safe_dataset}_all_sheets_bronze")
        record_layer(args.run_id, "silver", f"{delta_root()}/{PIPELINE_VERSION}/silver/gem/{safe_dataset}",
                     total_rows, f"{safe_dataset}_all_sheets_silver")
        record_quality(args.run_id, "worksheets_discovered", "passed", workbook_sheet_count,
                       {"loaded_sheets": len(sheets), "empty_or_header_only": workbook_sheet_count - len(sheets)})
        record_quality(args.run_id, "rows_loaded", "passed", total_rows)
        record_workbook_metadata(args.run_id, model)
        if products:
            mine_records = products["coal_mine_register"]["frame"]
            mine_rows = mine_records.count()
            unique_ids = mine_records.filter(F.col("gem_mine_id").isNotNull()).select("gem_mine_id").distinct().count()
            record_quality(args.run_id, "coal_mine_id_uniqueness", "warning" if unique_ids < mine_rows else "passed",
                           unique_ids, {"records": mine_rows, "unique_ids": unique_ids,
                                        "duplicate_records": mine_rows - unique_ids,
                                        "policy": "preserve source records; do not silently deduplicate"})

        with connection() as conn, conn.cursor() as cur:
            cur.execute("""UPDATE catalog.ingestion_runs SET status='succeeded',finished_at=now(),
                           row_count=%s,output_paths=%s,sheet_name=%s WHERE run_id=%s""",
                        (total_rows, Json(exports), "*", args.run_id))
            cur.execute("UPDATE catalog.source_files SET status='processed' WHERE source_file_id=(SELECT source_file_id FROM catalog.ingestion_runs WHERE run_id=%s)", (args.run_id,))
        layers = "bronze,silver" + (",gold" if products else "")
        print(f"Completed run={args.run_id} rows={total_rows}; sheets={len(sheets)}; layers={layers}")
    except Exception as exc:
        with connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE catalog.ingestion_runs SET status='failed',finished_at=now(),error=%s WHERE run_id=%s", (str(exc)[:4000], args.run_id))
            cur.execute("UPDATE catalog.source_files SET status='failed' WHERE source_file_id=(SELECT source_file_id FROM catalog.ingestion_runs WHERE run_id=%s)", (args.run_id,))
        raise
    finally:
        if spark is not None:
            spark.stop()


if __name__ == "__main__":
    main()
