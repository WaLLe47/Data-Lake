# План изменений D:\DataLake2

> Архивный план, созданный до локального MVP. Исходное состояние в документе и решения с MinIO устарели; актуальная реализация описана в [README.md](../README.md) и [architecture.md](architecture.md).

**Основа плана:** осмотрены текущие `README.md`, `docs/architecture.md`, `compose.yaml`, `.env.example`, `dags/gem_ingestion.py`, `src/gem_ingest.py`, Dockerfiles и структура каталогов. Существующая реализация не изменялась. Книга GEM в landing отсутствует. План разделяет готовую основу, необходимые изменения foundation и более поздний MVP.

## Исходное состояние

- Docker Compose: PostgreSQL 16.6 для Airflow, MinIO, Spark 3.5.6 standalone, Airflow 2.10.5 LocalExecutor; одиночный локальный профиль.
- `gem_coal_tracker_ingestion` — ручной DAG с одной Spark submit задачей, concurrency одного DAG run.
- `src/gem_ingest.py` архивирует книгу под ключом, содержащим дату/время/hash, затем извлекает настроенный лист, нормализует заголовки и записывает строки как `StringType` в `bronze/gem/global_coal_plant_tracker`. SHA-256 обеспечивает повторный skip только относительно текущей Delta bronze таблицы.
- PostgreSQL — только Airflow metadata; нет каталога данных, реестра запусков/файлов, data quality, SILVER, SCD2, GOLD, бизнес-ключа и контролируемого schema workflow.
- `data/landing/gem` не содержит книги, поэтому все GEM business columns и ключевые решения остаются открыты.

## Предлагаемый порядок работ

### Этап 0 — Discovery и фиксация контракта GEM

1. Получить точную книгу GEM, сохранить исходник неизменным и зарегистрировать источник, URL/способ получения, дату публикации/получения, имя, размер и SHA-256.
2. Профилировать листы/строки/заголовки/форматы, дубликаты, пустые/placeholder значения и типы. Сравнить минимум два выпуска, чтобы проверить стабильность идентификаторов и поведение добавлений, переименований и исчезновений.
3. Согласовать зерно сущности, business key, дедупликацию, полный snapshot или delta, удаление/слияние/переименование, effective time, SCD поля, типы, единицы и quality thresholds.
4. Оформить schema contract и sample fixtures; записать подтверждения и нерешённые вопросы. Без результата пункта 3 не запускать SILVER current/SCD2 с business merge.

**Приёмка:** воспроизводимый profile report; утверждённая исходная схема v1; проверенный ключ уникален/стабилен на доступной истории либо явно выбран альтернативный механизм identity; приняты бизнес-правила и тестовые примеры.

### Этап 1 — Metadata Catalog и миграции

1. Выбрать отдельную БД/роль `energy_catalog` и пользователя `catalog_writer`; не выдавать приложению роль Airflow owner и не смешивать DDL каталога с миграциями Airflow.
2. Добавить versioned migrations для DDL из `metadata-catalog.md`, seed источника GEM, dataset и approved schema v1. Настроить least privilege, append-only audit и секреты вне DDL/logs.
3. Добавить библиотеку каталога/DAO с транзакционными функциями регистрации source file, создания run, transition status, записи quality, table version и lineage. Зафиксировать уникальность checksum и retry/replay semantics.
4. Определить transactional outbox/reconciliation подход на случай, когда Delta commit произошёл, а запись каталога нет.

**Приёмка:** чистая установка и повторный запуск миграций безопасны; constraints/indexes применяются; запрещённые переходы статуса отвергаются сервисным слоем; audit отражает actor/action; дубликат checksum не создаёт вторую идентичность файла.

### Этап 2 — RAW и реестр запусков

1. Изменить RAW key на content-addressed layout, условную запись, проверку checksum/size и архивирование перед парсингом; обеспечить отсутствие перезаписи существующих объектов.
2. Создавать catalog run до обработки, связывать Airflow `dag_id/run_id/try_number`, source file, source release и schema candidate.
3. Поддержать continuation после сбоя: если RAW уже подтверждён, читать его по URI, не зависеть от того, остался ли landing файл.
4. Добавить структурированные логи по IDs и чистое завершение со статусом/ошибкой; не писать секреты или необработанные строки GEM в логи.

**Приёмка:** повтор идентичного XLSX переиспользует RAW; повреждённый/несовпадающий объект не перезаписывается; ошибка после RAW восстанавливается из RAW; все попытки связаны в каталоге с одним `source_file_id`.

### Этап 3 — Контрактная BRONZE и quality/schema gates

1. Реализовать canonical schema fingerprint и сравнение candidate schema с approved catalog version по правилам `schema-evolution.md`.
2. Добавить технические поля из `delta-data-model.md`, source row provenance, Delta `userMetadata`, snapshot identity и регистрацию Delta version.
3. Утвердить GEM quality checks после discovery: структурные, дубликат ключа, обязательность, типы/диапазоны и сверка row counts. Реализовать quarantine/review без потери RAW.
4. Обеспечить повторное выполнение BRONZE без дублирования даже если commit outcome неизвестен; сериализовать writers и добавить reconciliation.

**Приёмка:** принятый файл создаёт один логический snapshot и version; отклонённая схема/quality не меняет опубликованную таблицу; набор результатов содержит rule, status, counts и ссылку на диагностику; повтор после сбоя безопасен.

### Этап 4 — SILVER current и SCD2

1. Реализовать типизированный GEM payload по approved contract и стабильному business key из этапа 0.
2. Утвердить canonical key serialization и `_record_hash` список полей; протестировать collision guard и дубли внутри выпуска.
3. Реализовать атомарный на уровне каждой таблицы MERGE для current и SCD2; `effective_at`, полнота snapshot и tombstones должны соответствовать подтверждённому источнику.
4. Добавить проверки одной current версии на ключ, непересечения интервалов, корректности valid_from/to, изменений/повторов/исчезновений.
5. Сохранить Delta versions обоих outputs, lineage, run status. Реализовать reconciler partial commits: успешный commit одной таблицы не означает успешный общий run.

**Приёмка:** контрольный сценарий с новым, изменённым, неизменным и исчезнувшим объектом соответствует согласованным правилам; current содержит одну актуальную запись на ключ; SCD2 интервалы согласованы; повтор не добавляет версию; ошибка между таблицами восстанавливается.

### Этап 5 — эксплуатационная основа foundation

1. Добавить metrics/alerts, retry/backoff, timeout, limits, понятные failed reasons и reconciliation DAG/команду.
2. Установить backup/restore для PostgreSQL и MinIO, Delta retention/VACUUM policy, encryption/access boundaries, secret store и сроки хранения.
3. Добавить контролируемый runbook Time Travel, schema approval, replay, backup restore, partial failure и ручного review.
4. Проверить конкуренцию, частичный сбой, остановку Spark/MinIO/PostgreSQL, потерю каталожного update, повторную обработку и восстановление из копии.

**Приёмка:** восстановление проверено на резервной копии; определены измеримые RPO/RTO и retention; alert доставляется назначенному оператору; runbook позволяет восстановить источник/таблицу и определить Delta версии каждого run.

## Foundation vs later MVP

| Foundation (этот контур) | Later MVP / расширение |
|---|---|
| Один источник GEM, ручная загрузка книги допустима | Автоматическое обнаружение/получение GEM release |
| RAW immutable, Delta BRONZE snapshot history | Историческая загрузка и мониторинг частоты обновлений |
| SILVER current + SCD2 после подтверждения ключа | GOLD facts/dimensions/analytics по согласованным use cases |
| PostgreSQL full catalog: схемы, источники, файлы, run, quality, lineage, ontology, audit | UI поиска/обзора каталога и управление для пользователей |
| Controlled schema review/migration | Подключение Росстат, СО ЕЭС, Минэнерго и общих source adapters |
| Idempotency, Time Travel, reconciliation и базовые backup/monitoring | API/SQL serving для ИАС/МВС, авторизация и SLA |
| Локальная/одиночная топология с задокументированными границами | Production HA, масштабирование, внутренние интеграции и production security |

Количественный критерий исходного ТЗ «не менее 10 000 объектов GEM» необходимо уточнить как объектный grain и способ подсчёта; один XLSX/одна строка не считать автоматически объектом без определения. Доступ для ИАС/МВС, ещё три источника, API/SQL и интерфейс относятся к later MVP и требуют отдельных критериев/контрактов.

## Файлы, которые потребуют изменений на этапах реализации

Сейчас меняются только новые проектные документы. В будущем по согласованным PR/этапам затрагиваются:

- `compose.yaml`, `.env.example`, возможно `Dockerfile.airflow` — подключение отдельной каталожной БД/переменных/миграционного шага и секретов;
- `dags/gem_ingestion.py` — стадии/run context/reconciliation;
- `src/gem_ingest.py` и новые модули в `src/` — RAW, schema gates, catalog client, bronze, silver, SCD2, quality;
- новые `migrations/`, тесты контрактов/интеграции и runbooks;
- `README.md` и `docs/architecture.md` — актуализация после реализации, не на стадии подготовки этих документов.

Текущий запрос не включает эти изменения. Перед началом foundation кодовой реализации зафиксировать путь миграции текущей bronze таблицы, сохранение данных и правила cutover.

## Открытые архитектурные решения

1. Где запускать catalog DB: отдельная база в локальном PostgreSQL на foundation либо отдельный PostgreSQL; при каких условиях перенос на HA экземпляр.
2. Фактические поля GEM, grain, устойчивый business key, типы, нулевые значения, semantics полного снимка и удаления.
3. Источник effective time для SCD2 и перечень полей, формирующих `_record_hash`.
4. Нужны ли versioning/object lock MinIO, какой retention RAW/Delta и какой RPO/RTO.
5. Schema approval: роли, кто утверждает обычное и breaking изменение, где хранится ссылка на решение.
6. Как определить «10 000 объектов», критерии готовности API/SQL/UI и допустимый объём MVP.
7. Стратегия переноса текущей bronze таблицы и обратной совместимости читателей.
