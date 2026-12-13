"""Small PostgreSQL catalog used by the local Energy Data Lake MVP."""

import os
from contextlib import contextmanager

import psycopg2
from psycopg2.extras import Json

DATABASE_URL = os.environ["CATALOG_DATABASE_URL"]

DDL = """
CREATE SCHEMA IF NOT EXISTS catalog;
CREATE TABLE IF NOT EXISTS catalog.sources (
    source_id BIGSERIAL PRIMARY KEY,
    source_code TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    publisher TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS catalog.datasets (
    dataset_id BIGSERIAL PRIMARY KEY,
    source_id BIGINT NOT NULL REFERENCES catalog.sources(source_id),
    dataset_code TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    description TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS catalog.source_files (
    source_file_id BIGSERIAL PRIMARY KEY,
    dataset_id BIGINT NOT NULL REFERENCES catalog.datasets(dataset_id),
    filename TEXT NOT NULL,
    sha256 CHAR(64) NOT NULL,
    size_bytes BIGINT NOT NULL,
    landing_path TEXT NOT NULL,
    raw_path TEXT,
    status TEXT NOT NULL DEFAULT 'discovered'
      CHECK (status IN ('discovered','archived','processing','processed','duplicate','failed')),
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(dataset_id, sha256)
);
CREATE TABLE IF NOT EXISTS catalog.ingestion_runs (
    run_id UUID PRIMARY KEY,
    dataset_id BIGINT NOT NULL REFERENCES catalog.datasets(dataset_id),
    source_file_id BIGINT NOT NULL REFERENCES catalog.source_files(source_file_id),
    airflow_run_id TEXT,
    status TEXT NOT NULL DEFAULT 'queued'
      CHECK (status IN ('queued','running','succeeded','failed')),
    sheet_name TEXT NOT NULL,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    row_count BIGINT,
    output_paths JSONB NOT NULL DEFAULT '{}'::jsonb,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS catalog.quality_results (
    quality_result_id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES catalog.ingestion_runs(run_id) ON DELETE CASCADE,
    check_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('passed','warning','failed')),
    observed TEXT,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS catalog.table_versions (
    table_version_id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES catalog.ingestion_runs(run_id) ON DELETE CASCADE,
    layer TEXT NOT NULL CHECK (layer IN ('bronze','silver','gold')),
    table_name TEXT NOT NULL,
    delta_path TEXT NOT NULL,
    row_count BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(run_id, layer)
);
CREATE TABLE IF NOT EXISTS catalog.sheet_versions (
    sheet_version_id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES catalog.ingestion_runs(run_id) ON DELETE CASCADE,
    sheet_name TEXT NOT NULL,
    layer TEXT NOT NULL CHECK (layer IN ('bronze','silver')),
    table_name TEXT NOT NULL,
    delta_path TEXT NOT NULL,
    csv_path TEXT,
    row_count BIGINT NOT NULL,
    header_row INTEGER NOT NULL,
    columns JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(run_id, sheet_name, layer)
);
ALTER TABLE catalog.sheet_versions ADD COLUMN IF NOT EXISTS csv_path TEXT;
CREATE TABLE IF NOT EXISTS catalog.column_profiles (
    column_profile_id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES catalog.ingestion_runs(run_id) ON DELETE CASCADE,
    sheet_name TEXT NOT NULL,
    column_name TEXT NOT NULL,
    normalized_column_name TEXT NOT NULL,
    inferred_type TEXT NOT NULL,
    row_count BIGINT NOT NULL,
    non_null_count BIGINT NOT NULL,
    null_count BIGINT NOT NULL,
    sample_values JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(run_id,sheet_name,normalized_column_name)
);
CREATE TABLE IF NOT EXISTS catalog.gold_products (
    gold_product_id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES catalog.ingestion_runs(run_id) ON DELETE CASCADE,
    product_code TEXT NOT NULL,
    display_name TEXT NOT NULL,
    table_name TEXT NOT NULL,
    delta_path TEXT NOT NULL,
    csv_path TEXT NOT NULL,
    row_count BIGINT NOT NULL,
    columns JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(run_id,product_code)
);
CREATE TABLE IF NOT EXISTS catalog.workbook_info (
    run_id UUID PRIMARY KEY REFERENCES catalog.ingestion_runs(run_id) ON DELETE CASCADE,
    tracker_slug TEXT NOT NULL,
    release_hint TEXT,
    title TEXT,
    citation TEXT,
    license TEXT,
    contact TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS catalog.field_definitions (
    field_definition_id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES catalog.ingestion_runs(run_id) ON DELETE CASCADE,
    sheet_name TEXT NOT NULL,
    column_name TEXT NOT NULL,
    definition TEXT,
    units TEXT,
    notes TEXT,
    inherited_from TEXT,
    source_sheet TEXT,
    source_row INTEGER,
    UNIQUE(run_id, sheet_name, column_name)
);
CREATE TABLE IF NOT EXISTS catalog.value_definitions (
    value_definition_id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES catalog.ingestion_runs(run_id) ON DELETE CASCADE,
    parent_field TEXT,
    value TEXT NOT NULL,
    definition TEXT,
    source_sheet TEXT,
    source_row INTEGER
);
CREATE TABLE IF NOT EXISTS catalog.schema_snapshots (
    run_id UUID PRIMARY KEY REFERENCES catalog.ingestion_runs(run_id) ON DELETE CASCADE,
    tracker_slug TEXT NOT NULL,
    snapshot JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS field_definitions_run_idx ON catalog.field_definitions(run_id,sheet_name);
CREATE INDEX IF NOT EXISTS schema_snapshots_slug_idx ON catalog.schema_snapshots(tracker_slug);
CREATE INDEX IF NOT EXISTS column_profiles_run_idx ON catalog.column_profiles(run_id,sheet_name);
CREATE INDEX IF NOT EXISTS gold_products_run_idx ON catalog.gold_products(run_id,product_code);
CREATE INDEX IF NOT EXISTS ingestion_runs_created_idx ON catalog.ingestion_runs(created_at DESC);
CREATE INDEX IF NOT EXISTS source_files_sha_idx ON catalog.source_files(sha256);
CREATE TABLE IF NOT EXISTS catalog.translations (
    source_hash CHAR(64) PRIMARY KEY,
    source_text TEXT NOT NULL,
    translated_text TEXT,
    provider TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
      CHECK (status IN ('pending','done','failed')),
    attempts SMALLINT NOT NULL DEFAULT 0,
    priority SMALLINT NOT NULL DEFAULT 1,
    char_count INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS translations_pending_idx
    ON catalog.translations(status, priority, char_count);
CREATE TABLE IF NOT EXISTS catalog.translation_items (
    run_id UUID NOT NULL REFERENCES catalog.ingestion_runs(run_id) ON DELETE CASCADE,
    sheet_version_id BIGINT NOT NULL REFERENCES catalog.sheet_versions(sheet_version_id) ON DELETE CASCADE,
    sheet_name TEXT NOT NULL,
    column_name TEXT NOT NULL,
    source_hash CHAR(64) NOT NULL REFERENCES catalog.translations(source_hash) ON DELETE CASCADE,
    PRIMARY KEY (run_id, sheet_version_id, column_name, source_hash)
);
CREATE INDEX IF NOT EXISTS translation_items_hash_idx ON catalog.translation_items(source_hash);
CREATE INDEX IF NOT EXISTS translation_items_run_idx ON catalog.translation_items(run_id);
ALTER TABLE catalog.ingestion_runs ADD COLUMN IF NOT EXISTS translation_status TEXT NOT NULL DEFAULT 'not_requested';
ALTER TABLE catalog.ingestion_runs ADD COLUMN IF NOT EXISTS translation_count BIGINT NOT NULL DEFAULT 0;
ALTER TABLE catalog.ingestion_runs DROP CONSTRAINT IF EXISTS ingestion_runs_translation_status_check;
ALTER TABLE catalog.ingestion_runs ADD CONSTRAINT ingestion_runs_translation_status_check
    CHECK (translation_status IN ('not_requested','queued','running','succeeded','partial','failed')) NOT VALID;
ALTER TABLE catalog.ingestion_runs VALIDATE CONSTRAINT ingestion_runs_translation_status_check;
CREATE TABLE IF NOT EXISTS catalog.objects (
    object_id TEXT PRIMARY KEY,
    object_type TEXT,
    name TEXT,
    country TEXT,
    latitude DOUBLE PRECISION,
    longitude DOUBLE PRECISION,
    wiki_url TEXT,
    kind TEXT,
    dataset_code TEXT,
    sheet_name TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS objects_name_idx ON catalog.objects (lower(name));
CREATE INDEX IF NOT EXISTS objects_country_idx ON catalog.objects (country);
CREATE TABLE IF NOT EXISTS catalog.object_rows (
    object_id TEXT NOT NULL,
    source_id TEXT,
    run_id UUID NOT NULL REFERENCES catalog.ingestion_runs(run_id) ON DELETE CASCADE,
    dataset_code TEXT,
    sheet_name TEXT,
    row_number INTEGER NOT NULL,
    PRIMARY KEY (object_id, run_id, sheet_name, row_number)
);
CREATE INDEX IF NOT EXISTS object_rows_object_idx ON catalog.object_rows (object_id);
CREATE INDEX IF NOT EXISTS object_rows_source_idx ON catalog.object_rows (upper(source_id));
CREATE INDEX IF NOT EXISTS object_rows_dataset_idx ON catalog.object_rows (dataset_code, object_id);
CREATE INDEX IF NOT EXISTS objects_country_id_idx ON catalog.objects (country, object_id);
"""


@contextmanager
def connection():
    conn = psycopg2.connect(DATABASE_URL)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_catalog():
    with connection() as conn, conn.cursor() as cur:
        for statement in DDL.split(";"):
            if statement.strip():
                cur.execute(statement)
        cur.execute(
            """INSERT INTO catalog.sources(source_code, display_name, publisher)
               VALUES ('gem', 'Global Energy Monitor', 'Global Energy Monitor')
               ON CONFLICT (source_code) DO NOTHING"""
        )
        cur.execute(
            """INSERT INTO catalog.datasets(source_id, dataset_code, display_name, description)
               SELECT source_id, 'gem_coal_plant_tracker', 'Global Coal Plant Tracker',
                      'Legacy GEM dataset; new workbooks are cataloged individually.'
               FROM catalog.sources WHERE source_code = 'gem'
               ON CONFLICT (dataset_code) DO UPDATE
                 SET description=EXCLUDED.description"""
        )


def get_dataset_id(cur, filename=None):
    if filename:
        from pathlib import Path

        from gem_workbook import tracker_slug

        # One dataset per tracker, not per release: the date and version are not part of the identity,
        # so successive releases of a tracker can be compared with each other.
        dataset_code = f"gem_{tracker_slug(filename)}"[:90]
        cur.execute(
            """INSERT INTO catalog.datasets(source_id,dataset_code,display_name,description)
               SELECT source_id,%s,%s,%s FROM catalog.sources WHERE source_code='gem'
               ON CONFLICT(dataset_code) DO UPDATE SET display_name=EXCLUDED.display_name
               RETURNING dataset_id""",
            (dataset_code, Path(filename).stem, f"GEM workbook: {Path(filename).name}"),
        )
        row = cur.fetchone()
        if row:
            return row[0]
    cur.execute("SELECT dataset_id FROM catalog.datasets WHERE dataset_code = 'gem_coal_plant_tracker'")
    row = cur.fetchone()
    if not row:
        raise RuntimeError("Catalog seed is missing; run catalog.py init")
    return row[0]


if __name__ == "__main__":
    if len(os.sys.argv) > 1 and os.sys.argv[1] == "init":
        init_catalog()
