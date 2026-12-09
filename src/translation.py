"""Translation of loaded data into Russian.

Every distinct text value that needs translation is stored once in catalog.translations,
keyed by the hash of the normalised text, and linked to the sheet columns where it occurs.
The background worker (translator.py) fills in translated_text; the API renders translated
values without touching the original SILVER data.
"""

import hashlib
import re
import unicodedata
from pathlib import Path

from catalog import connection

TARGET_LANG = "ru"
PROVIDER = "ollama"

URL_PATTERN = re.compile(r"^(https?://|www\.)", re.IGNORECASE)
NUMBER_PATTERN = re.compile(r"^[\s\d.,;:/%+\-–—()]+$")
CODE_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9._/\-]{0,20}$")
URL_OR_CODE_HEADER = re.compile(
    r"(^|_)(id|ids|url|uri|wiki|code|sha|iso|lat|lon|latitude|longitude|year|date|phone|zip|postal)($|_)"
    r"|\b(ids?|url|uri|wiki|code|sha|iso|lat|lon|latitude|longitude|year|date|phone|zip|postal)\b",
    re.IGNORECASE,
)
PRIORITY_HINTS = (
    ("status", 0), ("type", 0), ("fuel", 0), ("technology", 0),
    ("country", 0), ("region", 0), ("category", 0), ("sector", 0),
    ("name", 1), ("owner", 1), ("operator", 1), ("parent", 1),
    ("city", 2), ("area", 2), ("province", 2), ("district", 2),
)

_CYRILLIC = re.compile(r"[\u0400-\u04ff]")
_LATIN = re.compile(r"[A-Za-z]")
_OTHER_SCRIPT = re.compile(
    r"[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af\u0600-\u06ff\u0e00-\u0e7f"
    r"\u0900-\u097f\u0980-\u09ff\u0370-\u03ff\u0590-\u05ff]"
)
_LETTER = re.compile(r"[^\W\d_]", re.UNICODE)


def normalize_text(text):
    return unicodedata.normalize("NFC", str(text)).strip()


def text_hash(text):
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


NULL_MARKERS = {"n/a", "na", "null", "none", "unknown", "not known", "not available", "not found", "no data", "-", "--", "n.a."}
UNIT_VALUE = re.compile(r"^[\s\d.,;:%+\-–—/()]*[A-Za-zА-Яа-я]{1,4}$")


def needs_translation(value):
    """True for human text in any language except already-Russian-only values."""
    if not isinstance(value, str):
        return False
    text = normalize_text(value)
    if len(text) < 2 or URL_PATTERN.match(text) or NUMBER_PATTERN.match(text):
        return False
    if text.lower() in NULL_MARKERS or UNIT_VALUE.match(text):
        return False
    if len(_LETTER.findall(text)) < 2:
        return False
    if not _LETTER.search(text):
        return False
    if CODE_PATTERN.match(text) and not _CYRILLIC.search(text):
        return False
    if _CYRILLIC.search(text) and not _LATIN.search(text) and not _OTHER_SCRIPT.search(text):
        return False
    return True


NAME_WORDS = ("name", "owner", "operator", "parent", "company", "entity", "location",
              "geometry", "wkt", "m49", "alias", "aka", "address", "city", "river",
              "manufacturer", "model", "notes", "description", "block",
              "province", "county", "district", "prefecture", "taluk", "subnational",
              "local_area", "major_area")


def name_like(label):
    """True for columns that hold proper names or free-form identifiers."""
    lower = re.sub(r"[^a-z0-9]+", "_", str(label or "").lower()).strip("_")
    return any(word in lower for word in NAME_WORDS)


def column_priority(header):
    lower = str(header or "").lower()
    for hint, priority in PRIORITY_HINTS:
        if hint in lower:
            return priority
    return 3


def translatable_column(column, header):
    """False for identifiers and for proper names: names stay in the source language."""
    if str(column).startswith("_edl_"):
        return False
    label = str(header or column)
    if URL_OR_CODE_HEADER.search(label) or name_like(label):
        return False
    return True


def enqueue_sheet(run_id, sheet_version_id, sheet_name, columns, headers, records):
    """Queue distinct values of one sheet; returns how many new texts were added."""
    values = {column: set() for column in columns}
    for record in records:
        for column in columns:
            value = record.get(column)
            if isinstance(value, str):
                values[column].add(value)
    return enqueue_columns(run_id, sheet_version_id, sheet_name, columns, headers, values)


def enqueue_columns(run_id, sheet_version_id, sheet_name, columns, headers, values_by_column):
    """Queue already-collected distinct values: {column: {values}}."""
    wanted = {}
    for column, header in zip(columns, headers or []):
        if not translatable_column(column, header):
            continue
        priority = column_priority(header or column)
        for value in values_by_column.get(column, ()):
            if not needs_translation(value):
                continue
            text = normalize_text(value)
            if text not in wanted or priority < wanted[text][0]:
                wanted[text] = (priority, column)
    if not wanted:
        return 0

    added = 0
    with connection() as conn, conn.cursor() as cur:
        rows = [(text_hash(text), text, len(text), priority)
                for text, (priority, _) in wanted.items()]
        for start in range(0, len(rows), 2000):
            batch = rows[start:start + 2000]
            cur.executemany("""
                INSERT INTO catalog.translations(source_hash, source_text, char_count, priority)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (source_hash) DO UPDATE
                  SET priority = LEAST(catalog.translations.priority, EXCLUDED.priority),
                      updated_at = now()
                  WHERE catalog.translations.status = 'failed'
            """, batch)
            added += cur.rowcount if cur.rowcount > 0 else 0
        items = [(run_id, sheet_version_id, sheet_name, column, text_hash(text))
                 for text, (_, column) in wanted.items()]
        for start in range(0, len(items), 5000):
            cur.executemany("""
                INSERT INTO catalog.translation_items(run_id, sheet_version_id, sheet_name, column_name, source_hash)
                VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING
            """, items[start:start + 5000])
    return len(wanted)


def mark_run_queued(run_id):
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE catalog.ingestion_runs
                          SET translation_status='queued', translation_count=0
                        WHERE run_id=%s""", (run_id,))


def pending(limit=10):
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""SELECT source_hash, source_text
                         FROM catalog.translations
                        WHERE status='pending'
                        ORDER BY priority, char_count, source_hash
                        LIMIT %s""", (limit,))
        return cur.fetchall()


def save(results, provider=PROVIDER):
    """`results` is [(source_hash, translated_text)]."""
    if not results:
        return
    with connection() as conn, conn.cursor() as cur:
        cur.executemany("""UPDATE catalog.translations
                              SET translated_text=%s, provider=%s, status='done',
                                  updated_at=now(), attempts=attempts+1
                            WHERE source_hash=%s""",
                        [(text, provider, source_hash) for source_hash, text in results])


def fail(source_hash):
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE catalog.translations
                          SET attempts=attempts+1,
                              status=CASE WHEN attempts >= 2 THEN 'failed' ELSE 'pending' END,
                              updated_at=now()
                        WHERE source_hash=%s""", (source_hash,))


def refresh_run_statuses():
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""
            UPDATE catalog.ingestion_runs r
               SET translation_status = CASE
                     WHEN x.total = 0 THEN 'not_requested'
                     WHEN x.pending > 0 THEN 'running'
                     WHEN x.failed > 0 AND x.done > 0 THEN 'partial'
                     WHEN x.failed > 0 THEN 'failed'
                     ELSE 'succeeded' END,
                   translation_count = x.done
              FROM (SELECT ti.run_id,
                           count(*) AS total,
                           count(*) FILTER (WHERE t.status='pending') AS pending,
                           count(*) FILTER (WHERE t.status='done') AS done,
                           count(*) FILTER (WHERE t.status='failed') AS failed
                      FROM catalog.translation_items ti
                      JOIN catalog.translations t USING (source_hash)
                     GROUP BY ti.run_id) x
             WHERE r.run_id = x.run_id
        """)


def translation_map(values):
    """{original value: russian text} for the values that already have a translation."""
    texts = {normalize_text(v) for v in values if isinstance(v, str) and v}
    if not texts:
        return {}
    hashes = {text_hash(text): text for text in texts}
    found = {}
    with connection() as conn, conn.cursor() as cur:
        cur.execute("""SELECT source_hash, translated_text
                         FROM catalog.translations
                        WHERE source_hash = ANY(%s) AND status='done'
                          AND translated_text IS NOT NULL""", (list(hashes),))
        for source_hash, translated in cur.fetchall():
            original = hashes.get(source_hash.strip())
            if original and translated:
                found[original] = translated
    return found


def translate_rows(rows, columns):
    """Replace cell values with Russian where a translation exists; returns rows and count.

    Columns that hold names or identifiers are left untouched: the original naming is part
    of the data and Russian transliteration only confuses charts.
    """
    translatable = [column for column in columns if translatable_column(column, column)]
    if not translatable:
        return rows, 0
    values = [row.get(column) for row in rows for column in translatable]
    mapping = translation_map(values)
    if not mapping:
        return rows, 0
    translated = 0
    result = []
    for row in rows:
        copy = dict(row)
        for column in translatable:
            value = copy.get(column)
            if isinstance(value, str) and value in mapping:
                copy[column] = mapping[value]
                translated += 1
        result.append(copy)
    return result, translated


def write_translated_csv(source_path, destination_path, columns):
    """Copy a SILVER CSV, replacing cell values with Russian where available.

    Two passes: first collect distinct values (so memory stays proportional to the
    dictionary, not to the file), then stream the copy. Name columns are left as is.
    """
    import csv as csv_module

    with source_path.open("r", newline="", encoding="utf-8-sig") as stream:
        reader = csv_module.DictReader(stream)
        source_columns = reader.fieldnames or columns
    translatable = [column for column in source_columns if translatable_column(column, column)]
    values = set()
    with source_path.open("r", newline="", encoding="utf-8-sig") as stream:
        for row in csv_module.DictReader(stream):
            values.update(value for column in translatable
                          for value in (row.get(column),) if isinstance(value, str) and value)
    mapping = translation_map(values)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    with source_path.open("r", newline="", encoding="utf-8-sig") as stream, \
            destination_path.open("w", newline="", encoding="utf-8-sig") as out:
        reader = csv_module.DictReader(stream)
        writer = csv_module.DictWriter(out, fieldnames=source_columns)
        writer.writeheader()
        for row in reader:
            for column in translatable:
                value = row.get(column)
                if isinstance(value, str) and value in mapping:
                    row[column] = mapping[value]
            writer.writerow(row)
    return len(mapping)


def backfill_run(run_id):
    """Queue texts of a run that was loaded before the translator existed."""
    import csv as csv_module

    with connection() as conn, conn.cursor() as cur:
        cur.execute("""SELECT sheet_version_id, sheet_name, csv_path
                         FROM catalog.sheet_versions
                        WHERE run_id=%s AND layer='silver' AND csv_path IS NOT NULL
                        ORDER BY sheet_version_id""", (run_id,))
        sheets = cur.fetchall()
        cur.execute("""SELECT normalized_column_name, column_name
                         FROM catalog.column_profiles WHERE run_id=%s""", (run_id,))
        labels = {name: label for name, label in cur.fetchall()}
    total = 0
    for sheet_version_id, sheet_name, csv_path in sheets:
        path = Path(csv_path)
        if not path.is_file():
            continue
        with path.open("r", newline="", encoding="utf-8-sig") as stream:
            reader = csv_module.DictReader(stream)
            columns = reader.fieldnames or []
            values = {column: set() for column in columns}
            for row in reader:
                for column in columns:
                    value = row.get(column)
                    if isinstance(value, str) and value:
                        values[column].add(value)
        headers = [labels.get(column, column) for column in columns]
        total += enqueue_columns(run_id, sheet_version_id, sheet_name, columns, headers, values)
    mark_run_queued(run_id)
    return total


if __name__ == "__main__":
    import sys

    if len(sys.argv) == 3 and sys.argv[1] == "backfill":
        print(f"queued: {backfill_run(sys.argv[2])}")
    else:
        print("usage: python translation.py backfill <run_id>")
