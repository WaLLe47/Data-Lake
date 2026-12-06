# Delta data model: GEM

**Статус:** целевая модель для foundation. Физические поля данных и business key не финализированы, так как реальной книги GEM в `data/landing/gem` нет. В таблицах ниже точно заданы контракты технических колонок; `payload` означает набор исходных полей, который будет утверждён после извлечения и профилирования листа `Units`.

## Базовые соглашения

- Delta tables хранятся в bucket `lakehouse` (текущий Compose); пути — относительные от bucket. RAW — bucket `raw`.
- Время в payload и системных полях нормализовать в UTC. Оригинальные исходные значения сохраняются в BRONZE; SILVER typed payload строится только по утверждённой версии schema.
- В качестве хэша источника использовать lowercase SHA-256 от точных исходных байтов файла. Схема хэшируется отдельно по каноническому JSON с упорядоченными полями/типами/nullability.
- Delta transaction log обеспечивает атомарность одной таблицы и версии для Time Travel. Он не создаёт уникальных ограничений, межтабличной транзакции или гарантии идемпотентности сам по себе.
- Ни `row_number`, ни позиция строки, ни предполагаемое поле GEM не объявляются business key до подтверждения стабильности и уникальности на реальных выпусках.

## RAW: immutable source files

RAW — не Delta-таблица: это оригинальные объекты XLSX и side metadata, регистрируемые в `catalog.source_files`.

**Объектный ключ:** `gem/global-coal-plant-tracker/sha256=<64-char-lowercase-hash>/<original-filename>`; имя нормализуется для безопасного object key, исходное имя хранится в каталоге. Не включать дату загрузки в ключ идентичности, чтобы одинаковые байты не копировались при повторе. При конфликте существующего ключа сверить checksum и размер; несовпадение — integrity incident, перезапись запрещена.

**Метаданные каталога:** `source_file_id`, `source_id`, `dataset_id`, `sha256`, `size_bytes`, `media_type`, `original_filename`, `source_release`, `published_at` (если надёжно известно), `first_seen_at`, `raw_object_uri`, статус. Набор данных и URI объекта — из каталога; секреты в metadata не помещать.

Хранить исходный XLSX целиком. Иммутабельность enforced условной записью/политикой bucket/правами, а не только соглашением приложения. MinIO versioning/object lock включить после проверки режима развертывания и требований хранения.

## BRONZE: snapshot history

**Путь:** `s3a://lakehouse/bronze/gem/global_coal_plant_tracker` — текущий путь; при переходе на целевую модель закрепить без неявного переименования.

BRONZE append-only: строки всех принятых версий остаются доступны. Повтор одного `source_file_id` не добавляет строк второй раз. Два разных файла с тем же содержимым не создают повторный снимок. Повтор сущности в разных версиях сохраняется, так как это история наблюдений.

**Payload:** схема полей выбирается по утверждённой `dataset_version_id`. Для foundation предпочтительно типизировать после profiling; исходные значения с нулевыми/пустыми/placeholder значениями не превращать в NULL без явного mapping. Если типизацию ещё нельзя безопасно задать, допускается временная исходная строковая форма с исходным порядком/значениями, отмеченная как временный контракт, а не финальная схема GEM.

**Обязательные технические поля:**

| Колонка | Delta тип | Правило |
|---|---|---|
| `_source_id` | STRING | UUID источника из каталога |
| `_dataset_id` | STRING | UUID набора данных |
| `_dataset_version_id` | STRING | утверждённая версия контракта |
| `_source_file_id` | STRING | UUID конкретного содержимого файла |
| `_ingestion_run_id` | STRING | UUID запуска, который создал snapshot |
| `_source_system` | STRING | код источника (`GEM`) |
| `_source_file` | STRING | исходное имя файла |
| `_source_sha256` | STRING | SHA-256 исходных байтов, 64 lowercase hex |
| `_source_object_uri` | STRING | URI immutable RAW-объекта |
| `_source_sheet` | STRING | фактически прочитанный лист |
| `_source_row_number` | BIGINT | порядковый номер строки источника, включая однозначно описанную конвенцию заголовка |
| `_ingested_at_utc` | TIMESTAMP | время приёма UTC; одно значение на run |
| `_ingest_date` | DATE | дата `_ingested_at_utc` UTC, вычисляется, не передаётся вручную |
| `_schema_fingerprint` | STRING | hash фактически применённого schema contract |

Идентификатор snapshot — `source_file_id`/checksum, а не дата. Delta commit также сохраняет `userMetadata` с JSON `ingestion_run_id`, `source_file_id`, `source_sha256`, `dataset_version_id`, `schema_fingerprint`, кодовой версией и operation. Ограничить параллельные коммиты одного набора данных, например Airflow `max_active_runs=1` плюс lease/lock в каталоге.

**Партиционирование:** начальная рекомендация — `(_ingest_date)` только при достаточном объёме; для небольшого GEM набора начать без партиционирования, чтобы не создавать мелкие файлы. Не партиционировать по высококардинальным source hash/run ID. Решение подтвердить планом запросов и объёмом.

## SILVER current: latest accepted entity state

**Путь:** `s3a://lakehouse/silver/gem/global_coal_plant_tracker_current`.

Целевое зерно — одна строка на одну GEM сущность по утверждённому `business key`. До подтверждения ключа таблица не должна объявляться current или выполнять destructive MERGE. Можно развернуть ingestion и BRONZE, пока ключ проходит профиль уникальности.

Схема: утверждённые, типизированные GEM payload поля + следующие служебные поля:

| Колонка | Тип | Правило |
|---|---|---|
| `_business_key` | STRING | каноническое представление утверждённого ключа; состав исходных полей зафиксирован в schema version |
| `_business_key_hash` | STRING | SHA-256 канонической сериализации ключа с разделителями/типами |
| `_record_hash` | STRING | hash нормализованных отслеживаемых бизнес-атрибутов; не включает ingestion metadata |
| `_source_file_id` | STRING | файл, задающий текущую версию |
| `_ingestion_run_id` | STRING | run, задавший текущую версию |
| `_source_sha256` | STRING | hash исходного файла |
| `_dataset_version_id` | STRING | версия применённого контракта |
| `_schema_fingerprint` | STRING | hash схемы |
| `_first_seen_at_utc` | TIMESTAMP | первый приём сущности |
| `_last_seen_at_utc` | TIMESTAMP | последний принятый выпуск, где сущность наблюдалась |
| `_updated_at_utc` | TIMESTAMP | время последнего изменения бизнес-атрибутов |
| `_is_deleted` | BOOLEAN | tombstone только после подтверждённой семантики полного снимка |

`_business_key`/`_business_key_hash` являются контрактными placeholder names; определение и состав ключа **не утверждены**. Если GEM не даёт устойчивого ID, проект должен согласовать составной ключ/реестр идентичности и поведение при переименовании/слиянии до публикации.

**Партиционирование:** первоначально без partition; протестировать запросы и объём, не использовать ключ сущности как partition. MERGE условие сравнивает `_business_key_hash` и защищается сравнением канонического `_business_key` от hash collision.

## SILVER history: SCD Type 2

**Путь:** `s3a://lakehouse/silver/gem/global_coal_plant_tracker_history`.

Зерно — одна версия бизнес-состояния сущности. Включает typed payload и поля current плюс:

| Колонка | Тип | Правило |
|---|---|---|
| `_valid_from_utc` | TIMESTAMP | начало включительно; при первой версии — время наблюдения |
| `_valid_to_utc` | TIMESTAMP nullable | конец исключительно; NULL для текущей версии |
| `_is_current` | BOOLEAN | одна текущая версия на ключ |
| `_is_deleted` | BOOLEAN | tombstone, если разрешён утверждённой политикой |
| `_change_type` | STRING | `insert`, `update`, `delete`, `reactivate` |
| `_record_hash` | STRING | hash отслеживаемых бизнес-полей для сравнения |
| `_source_file_id` | STRING | выпуск, установивший данную версию |
| `_ingestion_run_id` | STRING | run, установивший версию |
| `_dataset_version_id` | STRING | контракт данных при записи версии |

Инварианты: `valid_from < valid_to` когда `valid_to` не NULL; на сущность не более одной `_is_current=true`; соседние интервалы не пересекаются; незначащие поля ingestion не запускают новую версию. В Delta нет unique/check constraints, поэтому валидировать инварианты до commit/после MERGE и сохранять результаты в quality catalog.

## GOLD: later

Отдельные Delta tables `gold/...` создаются только после согласования потребительских сценариев, зерна, терминов, измерений, метрик и SLA. Для foundation фиксируются только provenance: ссылка на исходные таблицы/версии, трансформация, кодовая версия, run ID. Конкретные GEM аналитические колонки/агрегаты пока не определять.

## Алгоритм идемпотентности и обработки

1. Считать точные байты и SHA-256; зарегистрировать уникальный `(source_id, sha256)` и conditional-put RAW. На повторе брать существующий `source_file_id` и URI.
2. Найти успешный run/commit для сочетания `source_file_id + dataset_version_id + transformation code version`. При наличии — вернуть ссылку на результат, не append повторно. Явный replay создаёт отдельный run, но не дублирует логический snapshot без утверждённой причины.
3. Записать Delta BRONZE в транзакции, где `userMetadata` содержит `ingestion_run_id`; перед повтором сверить Delta log/catalog. Поскольку Delta не обеспечивает уникальность по произвольным колонкам, сериализовать writer и выполнять reconciliation при неопределённом результате commit.
4. На подтверждённом snapshot дедуплицировать дубликаты business key внутри файла по утверждённому правилу; до его утверждения неоднозначный ключ означает schema/data review, не произвольный выбор строки.
5. Сравнить текущую версию `_record_hash` и применить MERGE. Непоменявшиеся ключи только обновляют `_last_seen_at_utc`; изменённые закрывают текущую history row (`valid_to = effective_at`, `is_current=false`) и добавляют новую; новые ключи создают current и history. `effective_at` берётся из согласованной семантики выпуска или времени приёма, не угадывается.
6. Отсутствующие ключи переводить в delete только когда источник подтвердил полный snapshot и политика удаления утверждена. Для delta feed отсутствие строки никогда автоматически не означает удаление.
7. Сохранить версии Delta каждого commit. При частичном multi-table commit run перейти в `reconciling`; повторяемо восстановить пропущенную проекцию, не применять бизнес-изменение второй раз.

Для защиты конкурентных MERGE foundation ограничивает одного writer на dataset. Обнаружение конфликта Delta optimistic concurrency вызывает перечитывание latest state и повтор MERGE с тем же run ID только после идемпотентной проверки.

## Time Travel и retention

- При каждом commit фиксировать таблицу, Delta version, run ID и fingerprint в catalog `data_lineage`; audit/change record сохраняет кто и какая схема утвердил.
- Runbook чтения: `spark.read.format("delta").option("versionAsOf", N).load(path)`; сначала взять `N` из каталога, проверить доступность файлов и schema. Timestamp-based чтение менее надёжно как идентификатор, хранить именно version.
- Проверочный сценарий при внедрении: принять два разных выпуска; получить `version N` после первого, `version N+1` после второго; прочитать `versionAsOf=N` и сверить с первым snapshot. Повтор первого файла не должен создавать новую логическую версию.
- Retention для Delta log/data files согласовать с требуемым окном rollback/воспроизводимости; `VACUUM` не запускать автоматически до политики и оценки. После удаления старых файлов Time Travel к ним невозможен.
- Time Travel — временная история транзакций таблицы, не полная резервная копия и не замена immutable RAW/backup. Для исторического состояния сущности использовать SILVER SCD2; для состояния таблицы — Delta version.

## Нерешённое до окончательного DDL/ключей GEM

Получить книгу и установить: точное имя/версию выпуска; лист и строку заголовка; исходные заголовки, дубликаты/пустые заголовки и скрытые колонки; число строк и пустые строки; типы, форматы дат, локали, единицы, placeholder/null conventions; значения и стабильность идентификаторов между двумя выпусками; дубли ключа; семантику полного snapshot vs delta; удаления, переименования и слияния; какие поля меняют SCD version; правила quality и ожидаемые диапазоны. Только после профилирования утвердить `business key`, таблицу соответствий полей, typed payload, schema fingerprint и финальный versioned DDL.
