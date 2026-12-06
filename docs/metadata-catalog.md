# Metadata Catalog: ER-модель и PostgreSQL DDL

**Статус:** целевая проектная модель для foundation; DDL не применялся. PostgreSQL в текущем Compose используется только Airflow. Рекомендуемая граница — отдельная БД `energy_catalog` (или отдельный управляемый экземпляр) и роли `catalog_owner`, `catalog_writer`, `catalog_reader`; каталоговые миграции запускаются отдельным контролируемым шагом.

## Принципы модели

- Каталог хранит описание и операционные метаданные, а не сами наборы GEM.
- UUID — внутренние идентификаторы; уникальность бизнес-объекта определяется namespace + стабильным кодом.
- Схема набора версионируется неизменяемыми версиями: изменения создают новую версию и approval record. `columns` — заявленные поля конкретной версии; фактические заголовки источника могут связываться с ними через `source_column_name`.
- Поля GEM в DDL не перечисляются: их надо извлечь из настоящей книги и утвердить. Таблица `columns` хранит описания полей любого набора данных.
- Время — `timestamptz` UTC; статусы — ограниченные `text`/CHECK, чтобы расширение workflow не требовало enum migration. События аудита append-only.
- DDL использует PostgreSQL 16-синтаксис. Перед внедрением определить миграционный механизм и политику хранения PII/логов.

## ER diagram

```mermaid
erDiagram
  SOURCES ||--o{ DATASETS : publishes
  DATASETS ||--o{ DATASET_VERSIONS : versions
  DATASET_VERSIONS ||--o{ TABLE_SCHEMAS : defines
  TABLE_SCHEMAS ||--o{ COLUMNS : contains
  DATASETS ||--o{ SOURCE_FILES : receives
  SOURCES ||--o{ SOURCE_FILES : provides
  DATASETS ||--o{ INGESTION_RUNS : processes
  SOURCE_FILES ||--o{ INGESTION_RUNS : processed_by
  INGESTION_RUNS ||--o{ QUALITY_RESULTS : evaluates
  INGESTION_RUNS ||--o{ DATA_LINEAGE : creates
  DATASETS ||--o{ DATA_LINEAGE : input_or_output
  DATASET_VERSIONS ||--o{ ONTOLOGY_MAPPING : annotated_by
  COLUMNS ||--o{ ONTOLOGY_MAPPING : maps
  INGESTION_RUNS ||--o{ AUDIT_EVENTS : emits
  SOURCES ||--o{ AUDIT_EVENTS : subject
  DATASETS ||--o{ AUDIT_EVENTS : subject
  DATASET_VERSIONS ||--o{ AUDIT_EVENTS : subject
```

## Статусы и переходы

- `sources.status`: `active`, `paused`, `retired`.
- `datasets.status`: `draft`, `active`, `paused`, `retired`.
- `dataset_versions.status`: `draft`, `in_review`, `approved`, `rejected`, `superseded`.
- `source_files.status`: `discovered`, `archived`, `processing`, `processed`, `duplicate`, `quarantined`, `failed`.
- `ingestion_runs.status`: `queued`, `running`, `schema_review`, `quality_failed`, `reconciling`, `succeeded`, `failed`, `cancelled`.
- `quality_results.status`: `passed`, `warning`, `failed`, `skipped`.
- `data_lineage.operation`: `ingest`, `snapshot`, `merge`, `scd2`, `derive`, `publish`, `reconcile`.

Состояния run меняются в транзакциях каталога с указанием времени и инициатора; допустимые переходы проверяет сервисный слой, а текущий status дополнен append-only `audit_events`. Нельзя выставлять `succeeded`, пока заявленные outputs не подтверждены их Delta commits.

## PostgreSQL DDL

DDL — базовая миграция, которую нужно адаптировать и проверить в отдельной review. Для больших таблиц результаты качества и аудит позднее можно партиционировать по времени; сначала нужны оценки объёмов.

```sql
CREATE SCHEMA IF NOT EXISTS catalog;

CREATE TABLE catalog.sources (
  source_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_code text NOT NULL UNIQUE,
  display_name text NOT NULL,
  publisher text,
  source_uri text,
  access_method text NOT NULL DEFAULT 'manual',
  status text NOT NULL DEFAULT 'active'
    CHECK (status IN ('active','paused','retired')),
  config jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  created_by text,
  CHECK (source_code <> '')
);

CREATE TABLE catalog.datasets (
  dataset_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_id uuid NOT NULL REFERENCES catalog.sources(source_id),
  dataset_code text NOT NULL,
  display_name text NOT NULL,
  description text,
  subject_area text,
  grain_description text,
  update_mode text NOT NULL DEFAULT 'snapshot'
    CHECK (update_mode IN ('snapshot','delta','event','unknown')),
  status text NOT NULL DEFAULT 'draft'
    CHECK (status IN ('draft','active','paused','retired')),
  current_version_id uuid,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  created_by text,
  UNIQUE (source_id, dataset_code),
  CHECK (dataset_code <> '')
);

CREATE TABLE catalog.dataset_versions (
  dataset_version_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  dataset_id uuid NOT NULL REFERENCES catalog.datasets(dataset_id),
  version_no integer NOT NULL CHECK (version_no > 0),
  version_label text,
  status text NOT NULL DEFAULT 'draft'
    CHECK (status IN ('draft','in_review','approved','rejected','superseded')),
  compatibility text CHECK (compatibility IN ('initial','backward','forward','full','breaking')),
  schema_fingerprint text,
  source_release text,
  effective_from timestamptz,
  approved_at timestamptz,
  approved_by text,
  approval_ref text,
  change_summary text,
  created_at timestamptz NOT NULL DEFAULT now(),
  created_by text,
  UNIQUE (dataset_id, version_no),
  UNIQUE (dataset_id, dataset_version_id)
);

ALTER TABLE catalog.datasets
  ADD CONSTRAINT datasets_current_version_fk
  FOREIGN KEY (dataset_id, current_version_id)
  REFERENCES catalog.dataset_versions(dataset_id, dataset_version_id)
  DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE catalog.table_schemas (
  table_schema_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  dataset_version_id uuid NOT NULL REFERENCES catalog.dataset_versions(dataset_version_id),
  layer text NOT NULL CHECK (layer IN ('raw','bronze','silver_current','silver_history','gold')),
  table_name text NOT NULL,
  storage_format text NOT NULL DEFAULT 'delta',
  storage_uri text,
  schema_fingerprint text NOT NULL,
  schema_json jsonb NOT NULL,
  is_active boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (dataset_version_id, layer, table_name),
  CHECK (jsonb_typeof(schema_json) = 'object')
);

CREATE TABLE catalog.columns (
  column_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  table_schema_id uuid NOT NULL REFERENCES catalog.table_schemas(table_schema_id),
  ordinal_position integer NOT NULL CHECK (ordinal_position > 0),
  column_name text NOT NULL,
  source_column_name text,
  logical_type text NOT NULL,
  physical_type text NOT NULL,
  nullable boolean NOT NULL DEFAULT true,
  is_business_key boolean NOT NULL DEFAULT false,
  is_partition_key boolean NOT NULL DEFAULT false,
  classification text NOT NULL DEFAULT 'unclassified'
    CHECK (classification IN ('identifier','attribute','measure','date_time','technical','unclassified')),
  description text,
  semantic_type text,
  constraints_json jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (table_schema_id, column_name),
  UNIQUE (table_schema_id, ordinal_position)
);

CREATE TABLE catalog.source_files (
  source_file_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_id uuid NOT NULL REFERENCES catalog.sources(source_id),
  dataset_id uuid NOT NULL REFERENCES catalog.datasets(dataset_id),
  original_filename text NOT NULL,
  source_release text,
  source_uri text,
  raw_object_uri text,
  sha256 char(64) NOT NULL,
  size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
  media_type text,
  status text NOT NULL DEFAULT 'discovered'
    CHECK (status IN ('discovered','archived','processing','processed','duplicate','quarantined','failed')),
  first_seen_at timestamptz NOT NULL DEFAULT now(),
  published_at timestamptz,
  archived_at timestamptz,
  duplicate_of uuid REFERENCES catalog.source_files(source_file_id),
  metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
  UNIQUE (source_id, sha256),
  CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  CHECK (duplicate_of IS NULL OR duplicate_of <> source_file_id)
);

CREATE TABLE catalog.ingestion_runs (
  ingestion_run_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  dataset_id uuid NOT NULL REFERENCES catalog.datasets(dataset_id),
  dataset_version_id uuid REFERENCES catalog.dataset_versions(dataset_version_id),
  source_file_id uuid REFERENCES catalog.source_files(source_file_id),
  airflow_dag_id text,
  airflow_run_id text,
  attempt_no integer NOT NULL DEFAULT 1 CHECK (attempt_no > 0),
  status text NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued','running','schema_review','quality_failed','reconciling','succeeded','failed','cancelled')),
  trigger_type text NOT NULL DEFAULT 'manual' CHECK (trigger_type IN ('manual','scheduled','api','replay')),
  started_at timestamptz,
  finished_at timestamptz,
  rows_read bigint CHECK (rows_read >= 0),
  rows_written bigint CHECK (rows_written >= 0),
  rows_rejected bigint CHECK (rows_rejected >= 0),
  error_code text,
  error_message text,
  parameters jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  created_by text,
  CHECK (finished_at IS NULL OR started_at IS NULL OR finished_at >= started_at),
  UNIQUE (airflow_dag_id, airflow_run_id, attempt_no)
);

CREATE TABLE catalog.quality_results (
  quality_result_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  ingestion_run_id uuid NOT NULL REFERENCES catalog.ingestion_runs(ingestion_run_id),
  dataset_version_id uuid REFERENCES catalog.dataset_versions(dataset_version_id),
  rule_code text NOT NULL,
  rule_version text NOT NULL DEFAULT '1',
  severity text NOT NULL CHECK (severity IN ('info','warning','error','critical')),
  status text NOT NULL CHECK (status IN ('passed','warning','failed','skipped')),
  evaluated_at timestamptz NOT NULL DEFAULT now(),
  observed_count bigint CHECK (observed_count >= 0),
  failed_count bigint CHECK (failed_count >= 0),
  threshold jsonb NOT NULL DEFAULT '{}'::jsonb,
  sample_reference text,
  details jsonb NOT NULL DEFAULT '{}'::jsonb,
  UNIQUE (ingestion_run_id, rule_code, rule_version)
);

CREATE TABLE catalog.data_lineage (
  lineage_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  ingestion_run_id uuid NOT NULL REFERENCES catalog.ingestion_runs(ingestion_run_id),
  input_dataset_id uuid REFERENCES catalog.datasets(dataset_id),
  output_dataset_id uuid REFERENCES catalog.datasets(dataset_id),
  input_table_schema_id uuid REFERENCES catalog.table_schemas(table_schema_id),
  output_table_schema_id uuid REFERENCES catalog.table_schemas(table_schema_id),
  input_uri text,
  output_uri text,
  input_delta_version bigint,
  output_delta_version bigint,
  operation text NOT NULL CHECK (operation IN ('ingest','snapshot','merge','scd2','derive','publish','reconcile')),
  transformation_id text,
  code_version text,
  recorded_at timestamptz NOT NULL DEFAULT now(),
  details jsonb NOT NULL DEFAULT '{}'::jsonb,
  CHECK (input_delta_version IS NULL OR input_delta_version >= 0),
  CHECK (output_delta_version IS NULL OR output_delta_version >= 0),
  CHECK (input_dataset_id IS NOT NULL OR input_uri IS NOT NULL),
  CHECK (output_dataset_id IS NOT NULL OR output_uri IS NOT NULL)
);

CREATE TABLE catalog.ontology_mapping (
  ontology_mapping_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  dataset_version_id uuid NOT NULL REFERENCES catalog.dataset_versions(dataset_version_id),
  column_id uuid REFERENCES catalog.columns(column_id),
  mapping_scope text NOT NULL CHECK (mapping_scope IN ('dataset','column','value')),
  ontology_name text NOT NULL,
  ontology_version text,
  concept_uri text NOT NULL,
  mapping_relation text NOT NULL DEFAULT 'exact'
    CHECK (mapping_relation IN ('exact','close','broad','narrow','related')),
  confidence numeric(5,4) CHECK (confidence >= 0 AND confidence <= 1),
  status text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','approved','rejected','deprecated')),
  approved_by text,
  approved_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  details jsonb NOT NULL DEFAULT '{}'::jsonb,
  CHECK ((mapping_scope = 'dataset' AND column_id IS NULL) OR mapping_scope <> 'dataset')
);

CREATE TABLE catalog.audit_events (
  audit_event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  event_time timestamptz NOT NULL DEFAULT now(),
  actor text NOT NULL,
  action text NOT NULL,
  entity_type text NOT NULL,
  entity_id text NOT NULL,
  ingestion_run_id uuid REFERENCES catalog.ingestion_runs(ingestion_run_id),
  request_id text,
  before_state jsonb,
  after_state jsonb,
  details jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX datasets_source_status_idx ON catalog.datasets(source_id, status);
CREATE INDEX dataset_versions_review_idx ON catalog.dataset_versions(status, created_at DESC);
CREATE INDEX table_schemas_active_idx ON catalog.table_schemas(layer, table_name) WHERE is_active;
CREATE INDEX columns_key_idx ON catalog.columns(table_schema_id, ordinal_position) WHERE is_business_key;
CREATE INDEX source_files_dataset_seen_idx ON catalog.source_files(dataset_id, first_seen_at DESC);
CREATE INDEX source_files_status_idx ON catalog.source_files(status, first_seen_at);
CREATE INDEX ingestion_runs_dataset_started_idx ON catalog.ingestion_runs(dataset_id, started_at DESC);
CREATE INDEX ingestion_runs_status_idx ON catalog.ingestion_runs(status, created_at);
CREATE INDEX quality_results_run_status_idx ON catalog.quality_results(ingestion_run_id, status);
CREATE INDEX lineage_run_idx ON catalog.data_lineage(ingestion_run_id, recorded_at);
CREATE INDEX lineage_input_dataset_idx ON catalog.data_lineage(input_dataset_id, recorded_at DESC);
CREATE INDEX lineage_output_dataset_idx ON catalog.data_lineage(output_dataset_id, recorded_at DESC);
CREATE INDEX ontology_concept_idx ON catalog.ontology_mapping(ontology_name, concept_uri);
CREATE INDEX ontology_status_idx ON catalog.ontology_mapping(status, dataset_version_id);
CREATE INDEX audit_entity_idx ON catalog.audit_events(entity_type, entity_id, event_time DESC);
CREATE INDEX audit_run_idx ON catalog.audit_events(ingestion_run_id, event_time DESC);
CREATE INDEX audit_time_idx ON catalog.audit_events(event_time DESC);
```

### Практические заметки к DDL

- `gen_random_uuid()` доступен в современных PostgreSQL; подтвердить наличие функции в целевом образе/версии при применении миграции.
- Ограничение `UNIQUE(source_id, sha256)` задаёт идентичность контента в рамках источника. Повторная доставка оформляется ссылкой на исходную запись или результатом существующего run; уникальная запись не должна терять audit факта повторной доставки.
- Для независимого повторного запуска того же файла хранить отдельную попытку/run; уникальный `airflow_run_id` различает оркестрационные запуски. Требуется согласовать, допускается ли намеренный replay уже успешного файла.
- `source_files.status` и `ingestion_runs.status` — текущие снимки статуса; полный переходный журнал фиксируется audit events. Сервисный слой проверяет переходы и атомарно меняет статус + событие.
- В `table_schemas.schema_json` хранится каноническая спецификация Spark/Delta типа, nullability, mapping и порядок. Таблица `columns` удобна для поиска/связей, JSON остаётся сериализованным контрактом; транзакционно обновлять оба представления.
- Для production добавить ownership, grants, append-only запрет UPDATE/DELETE на audit, retention и миграции. Не включать в `details` секреты, персональные данные или неограниченные sample rows.
