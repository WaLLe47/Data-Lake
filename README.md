# Energy Data Lake

Локальный прототип озера данных по энергетике: загрузка Excel-книг GEM, обработка на Apache Spark,
хранение слоёв RAW/BRONZE/SILVER/GOLD в Delta Lake, каталог в PostgreSQL, дашборд с графиками и
автоматический перевод категориальных значений на русский.

## Что умеет

- **Загрузка книг.** Через админку загружается `.xlsx`; обработка запускается автоматически.
- **Обработка.** Spark разбирает листы, определяет заголовки и типы, пишет Delta-слои и CSV-выгрузки.
- **Каталог.** В PostgreSQL хранятся наборы, запуски, листы, профили колонок и проверки качества.
- **Дашборд.** По выбранному набору и листу автоматически строятся KPI, доли, динамика по годам,
  распределение и диаграмма «год × мощность».
- **Таблицы.** Просмотр SILVER/Bronze/GOLD с поиском, фильтрами и постраничным выводом.
- **Перевод.** Категориальные значения (статусы, типы, топливо, технологии, страны) переводятся
  на русский локальной моделью через Ollama. Названия объектов, владельцев и географические названия
  не переводятся — остаются как в источнике.
- **Объектное хранилище.** Исходные файлы (RAW) зеркалируются в SeaweedFS (S3-совместимое хранилище).

## Требования

- Docker Desktop (Windows/macOS) или Docker Engine + Compose v2 (Linux);
- ~8 ГБ свободной оперативной памяти;
- интернет при первом запуске (скачивание образов и Python-пакетов);
- для перевода — [Ollama](https://ollama.com) на том же компьютере и модель `qwen2.5:7b`.

## Быстрый старт

```powershell
git clone https://github.com/WaLLe47/Data-Lake.git
cd Data-Lake
Copy-Item .env.example .env
```

В `.env` обязательно замените секреты:

- `POSTGRES_PASSWORD` — пароль базы;
- `AIRFLOW_FERNET_KEY` — сгенерировать:
  `docker run --rm apache/airflow:2.10.5-python3.10 python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
- `AIRFLOW_WEBSERVER_SECRET_KEY` — любая длинная случайная строка;
- `AIRFLOW_ADMIN_USERNAME` / `AIRFLOW_ADMIN_PASSWORD` — учётка Airflow.

Запуск:

```powershell
docker compose up -d --build
```

Первый запуск собирает образы Airflow и API (несколько минут), затем создаёт схемы базы, учётку
Airflow и бакет `data-lake` в SeaweedFS.

Проверить, что всё поднялось:

```powershell
docker compose ps
```

Все сервисы должны быть `Up`, `airflow-webserver` — `healthy`, `api` — `healthy`.

## Адреса

| Что | Адрес |
|---|---|
| Дашборд | http://localhost:8000 |
| Админка (загрузка, таблицы) | http://localhost:8000/admin |
| API и health | http://localhost:8000/api/health |
| Airflow | http://localhost:8080 |
| Spark Master UI | http://localhost:8081 |
| SeaweedFS S3 API | http://localhost:18333 |
| SeaweedFS консоль | http://localhost:18888 |

## Как пользоваться

1. Откройте `/admin`, загрузите `.xlsx` — запуск начнётся сам.
2. Дождитесь статуса «Готово» в списке запусков (для больших книг 1–3 минуты).
3. Откройте дашборд `/` — выберите набор и лист, графики построятся автоматически.
4. В админке на вкладке «Таблицы» смотрите строки; переключатель «Переводить на русский» показывает
   переведённые категории, рядом — прогресс перевода и кнопки скачивания CSV.

## Перевод

Контейнер `translator` берёт значения из очереди `catalog.translations` и отправляет их в Ollama.
Настройки в `.env`:

```dotenv
OLLAMA_URL=http://host.docker.internal:11434
OLLAMA_MODEL=qwen2.5:7b
TRANSLATION_BATCH=25
TRANSLATION_INTERVAL=10
```

Подготовка Ollama на хосте:

```powershell
ollama pull qwen2.5:7b
```

Скорость: около одного значения в секунду на CPU. Категориальных значений в двух книгах ~1,5 тыс.
(это ~20–30 минут), поэтому на больших книгах перевод идёт фоном и подхватывается интерфейсом по мере
готовности. Названия объектов намеренно не переводятся.

Если книга была загружена до появления переводчика, поставьте её в очередь вручную:

```powershell
docker compose exec api python /opt/energy/src/translation.py backfill <run_id>
```

## Архитектура

```
Админка (/admin)                      Дашборд (/)
   ├─ загрузка .xlsx                      ├─ каталог: набор → лист → колонки
   ├─ запись в catalog                    ├─ инсайты: доли, динамика, распределение
   └─ запуск DAG gem_ingestion            └─ DuckDB читает CSV-выгрузки SILVER
        └─ Spark читает книгу
             ├─ RAW      → файлы + зеркало в SeaweedFS
             ├─ BRONZE   → все значения текстом + происхождение
             ├─ SILVER   → очистка и типы
             └─ GOLD     → предметные витрины (если есть модель)
```

Сервисы Docker Compose: `postgres`, `airflow-init`, `airflow-webserver`, `airflow-scheduler`,
`spark-master`, `spark-worker`, `seaweedfs`, `api`, `translator`, плюс разовые `storage-init`.

Данные хранятся в Docker-томах `postgres-data`, `storage-data`, `seaweed-data`. Обычный
`docker compose down` их сохраняет; `down -v` — удаляет.

### Delta в SeaweedFS (опционально)

По умолчанию таблицы Delta лежат на локальном томе. Чтобы хранить их в S3-совместимом хранилище,
добавьте в `.env`:

```dotenv
DELTA_ROOT=s3a://data-lake/delta
```

и перезапустите `airflow-scheduler` и `api`. Ограничение режима — один писатель: не запускайте две
обработки одной книги одновременно.

## Проверки

```powershell
python -m pytest -q tests
```

Интеграционные проверки требуют запущенного PostgreSQL: см. `tests/integration_*.py`.


## Перенос на другую машину

1. Установите Docker Desktop (Windows/macOS) или Docker Engine + Compose v2 (Linux).
2. Склонируйте репозиторий и создайте `.env`:

```powershell
git clone https://github.com/WaLLe47/Data-Lake.git
cd Data-Lake
Copy-Item .env.example .env
```

3. В `.env` замените **все** заглушки:
   - `POSTGRES_PASSWORD` — только буквы и цифры, без `@ : / # ?`;
   - `AIRFLOW_FERNET_KEY` — сгенерировать:
     `docker run --rm apache/airflow:2.10.5-python3.10 python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
     (строка из 44 символов, заканчивается на `=`);
   - `AIRFLOW_WEBSERVER_SECRET_KEY` — любая длинная случайная строка;
   - `AIRFLOW_ADMIN_USERNAME`, `AIRFLOW_ADMIN_PASSWORD`.
4. Запустите:

```powershell
docker compose up -d --build
```

Первый запуск собирает образы (3–5 минут) и создаёт схему базы.

5. Для перевода установите Ollama и модель:

```powershell
ollama pull qwen2.5:7b
```

Если данные с прошлой машины не нужны — всё, система пустая.

### Если нужно перенести данные

```powershell
# на старой машине
docker compose exec -T postgres pg_dump -U airflow -d airflow -Fc > backup.dump

# на новой (после первого успешного запуска)
docker compose cp backup.dump postgres:/tmp/backup.dump
docker compose exec -T postgres pg_restore -U airflow -d airflow --clean --if-exists /tmp/backup.dump
docker compose restart api airflow-scheduler
```

Файлы RAW/Delta переносятся отдельно: их проще загрузить заново из исходных книг.

## Если `airflow-init` завершился с ошибкой

Сначала посмотрите причину:

```powershell
docker compose logs airflow-init --tail 100
```

Типичные случаи:

| В логе | Причина | Что делать |
|---|---|---|
| `Fernet key must be 32 url-safe base64-encoded bytes` | в `.env` осталась заглушка `AIRFLOW_FERNET_KEY` | сгенерировать ключ командой выше и перезапустить `docker compose up -d` |
| `password authentication failed` | том PostgreSQL уже создан с другим паролем | либо вернуть прежний `POSTGRES_PASSWORD`, либо `docker compose down -v` (удалит данные) |
| `invalid DSN` / ошибка подключения | в пароле есть `@`, `:`, `/`, `#` | заменить пароль на буквы и цифры |
| `catalog init failed` | ошибка SQL в каталоге | смотреть текст ошибки выше; обычно несовместимая версия PostgreSQL |

После исправления `.env`:

```powershell
docker compose down
docker compose up -d
```

## Ограничения прототипа

- Одна машина, без резервирования и резервного копирования.
- Входа в интерфейс нет: не публикуйте порт 8000 в недоверенную сеть.
- Поддерживаются обычные табличные листы `.xlsx`; сложные многоуровневые шапки и несколько
  несвязанных таблиц на листе требуют доработки.
- Автоматическое определение бизнес-смысла и единиц измерения не выполняется.
- Перевод — вспомогательный слой: качество зависит от модели, крупные книги переводятся часами.
- SeaweedFS в одном узле без репликации: подходит для RAW и локальной проверки, но не как
  отказоустойчивый кластер.
