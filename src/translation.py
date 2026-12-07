"""Translation of GEM text into Russian (NLLB-200 offline by default, DeepL optional), built around a cache.

How it works
- During ingestion every translatable string (local-language names, owners, definitions) is put into
  catalog.translations as 'pending'. A string is stored once, whatever number of releases contain it.
- `python translation.py` translates pending strings, definitions first. With NLLB (offline, no limits)
  it works through the whole queue; with DeepL it stops before the monthly limit is exhausted. The next
  run continues where this one stopped. The provider is chosen with --provider or TRANSLATION_PROVIDER.
- Originals are never replaced: the translation lives next to them, keyed by the hash of the source text.

NLLB runs through CTranslate2 and needs the packages from Dockerfile.translate; DeepL uses `requests`.
Everything except PgStore and the real NLLB model works without a database or a network (testable).
"""

import argparse
import hashlib
import os
import re
import time
import unicodedata

TARGET_LANG = "ru"
PRIORITY_DEFINITION, PRIORITY_NAME = 0, 1

# Columns whose values are names or text in the local language of the asset.
TRANSLATABLE_HEADER = re.compile(
    r"non-eng|other lang|in local|\(local|name \(other\)|name\(s\) in local|local language|local script|"
    r"name local|local-language", re.IGNORECASE)

_LETTER = re.compile(r"[^\W\d_]", re.UNICODE)
_CYRILLIC = re.compile(r"[\u0400-\u04ff]")
_LATIN = re.compile(r"[A-Za-z]")


def normalize_text(text):
    return unicodedata.normalize("NFC", str(text)).strip()


def text_hash(text):
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def needs_translation(text):
    """False for empty values, links, codes without letters, and text that is already Russian."""
    value = normalize_text(text or "")
    if len(value) < 2 or value.lower().startswith(("http://", "https://", "www.")):
        return False
    if not _LETTER.search(value):
        return False
    if _CYRILLIC.search(value) and not _LATIN.search(value):
        return False
    return True


def collect_translatable(columns, original_headers, records):
    """Distinct values of the local-language columns of one loaded sheet."""
    wanted = [column for column, header in zip(columns, original_headers) if TRANSLATABLE_HEADER.search(header or "")]
    found = set()
    for record in records:
        for column in wanted:
            value = record.get(column)
            if value and needs_translation(value):
                found.add(normalize_text(value))
    return found


def make_batches(texts, max_items=50, max_chars=20000):
    """Groups texts for DeepL (at most 50 texts per request; a request body is limited to 128 KiB)."""
    batch, size = [], 0
    for text in texts:
        if batch and (len(batch) >= max_items or size + len(text) > max_chars):
            yield batch
            batch, size = [], 0
        batch.append(text)
        size += len(text)
    if batch:
        yield batch


class QuotaExceeded(Exception):
    pass


class DeepLClient:
    """Minimal client for the DeepL REST API (Free keys end with ':fx' and use api-free.deepl.com)."""

    def __init__(self, api_key, session=None, sleep=time.sleep):
        if not api_key:
            raise ValueError("DEEPL_API_KEY is empty")
        import requests

        self.session = session or requests.Session()
        self.sleep = sleep
        self.base = "https://api-free.deepl.com" if api_key.endswith(":fx") else "https://api.deepl.com"
        self.headers = {"Authorization": f"DeepL-Auth-Key {api_key}"}

    def _request(self, method, path, **kwargs):
        for attempt in range(4):
            response = getattr(self.session, method)(self.base + path, headers=self.headers, timeout=60, **kwargs)
            status = response.status_code
            if status in (429, 500, 502, 503, 504):
                self.sleep(2 ** attempt)
                continue
            if status == 456:
                raise QuotaExceeded("DeepL monthly character limit reached")
            if status in (401, 403):
                raise PermissionError("DeepL rejected the API key")
            if status >= 400:
                raise RuntimeError(f"DeepL error {status}: {response.text[:200]}")
            return response.json()
        raise RuntimeError("DeepL is not responding (repeated 429/5xx)")

    def usage(self):
        data = self._request("get", "/v2/usage")
        return int(data["character_count"]), int(data["character_limit"])

    def translate(self, texts):
        data = self._request("post", "/v2/translate", json={"text": list(texts), "target_lang": TARGET_LANG.upper()})
        return [(item["text"], item.get("detected_source_language", "").lower()) for item in data["translations"]]


# ---------------------------------------------------------------------------------------------
# NLLB-200 (offline) through CTranslate2
# ---------------------------------------------------------------------------------------------

NLLB_TARGET = "rus_Cyrl"

# Script -> NLLB language code. A script does not identify a language (Arabic script is also Persian
# or Urdu, Han is also Traditional Chinese), so this is a best guess that is right for most names.
_SCRIPTS = (
    (re.compile(r"[\u3040-\u30ff]"), "jpn_Jpan"),      # kana first: Japanese also contains Han
    (re.compile(r"[\uac00-\ud7af]"), "kor_Hang"),
    (re.compile(r"[\u4e00-\u9fff]"), "zho_Hans"),
    (re.compile(r"[\u0600-\u06ff]"), "arb_Arab"),
    (re.compile(r"[\u0e00-\u0e7f]"), "tha_Thai"),
    (re.compile(r"[\u0900-\u097f]"), "hin_Deva"),
    (re.compile(r"[\u0980-\u09ff]"), "ben_Beng"),
    (re.compile(r"[\u0370-\u03ff]"), "ell_Grek"),
    (re.compile(r"[\u0590-\u05ff]"), "heb_Hebr"),
    (re.compile(r"[\u10a0-\u10ff]"), "kat_Geor"),
    (re.compile(r"[\u0530-\u058f]"), "hye_Armn"),
)
# Latin script: letters that point to one language; everything else is treated as English.
_LATIN_HINTS = (
    # No re.IGNORECASE: it would make the dotless Turkish 'ı' match every 'i'.
    (re.compile(r"[ăđơưạảấầẩẫậếềểễệốồổỗộớờởỡợứừửữựỳỷỹỵĂĐƠƯ]"), "vie_Latn"),
    (re.compile(r"[ñÑ¿¡]"), "spa_Latn"),
    (re.compile(r"[ãõÃÕ]"), "por_Latn"),
    (re.compile(r"[şğıŞĞİ]"), "tur_Latn"),
    (re.compile(r"[łąęśźżćńŁĄĘŚŹŻĆŃ]"), "pol_Latn"),
    (re.compile(r"[ßäöüÄÖÜ]"), "deu_Latn"),
    (re.compile(r"[èêàœÈÊÀŒ]"), "fra_Latn"),
)


def detect_source_lang(text):
    """NLLB source language code guessed from the script (and a few telltale Latin letters)."""
    value = normalize_text(text)
    for pattern, code in _SCRIPTS:
        if pattern.search(value):
            return code
    for pattern, code in _LATIN_HINTS:
        if pattern.search(value):
            return code
    return "eng_Latn"


class NllbClient:
    """Offline translator: NLLB-200 converted for CTranslate2 (see Dockerfile.translate for the conversion).

    `translator` and `tokenizer_for` can be injected for tests; otherwise they are created from the
    model directory on first use, so importing this module needs neither ctranslate2 nor transformers.
    """

    provider = "nllb"

    def __init__(self, model_dir=None, translator=None, tokenizer_for=None, beam_size=4, max_chars=300):
        self.model_dir = model_dir or os.environ.get("NLLB_MODEL_DIR", "/opt/energy/models/nllb-200-distilled-600M-ct2")
        self.beam_size, self.max_chars = beam_size, max_chars
        self._translator, self._tokenizer_for, self._tokenizers = translator, tokenizer_for, {}

    def _load(self):
        if self._translator is None:
            import ctranslate2

            self._translator = ctranslate2.Translator(
                self.model_dir, device="cpu", compute_type="int8",
                inter_threads=1, intra_threads=int(os.environ.get("NLLB_THREADS", "4")))
        if self._tokenizer_for is None:
            from transformers import AutoTokenizer

            self._tokenizer_for = lambda lang: AutoTokenizer.from_pretrained(self.model_dir, src_lang=lang)

    def _tokenizer(self, lang):
        if lang not in self._tokenizers:
            self._tokenizers[lang] = self._tokenizer_for(lang)
        return self._tokenizers[lang]

    def translate(self, texts):
        """[(russian text, detected NLLB source language)] in the order of `texts`."""
        self._load()
        results = [None] * len(texts)
        by_lang = {}
        for index, text in enumerate(texts):
            by_lang.setdefault(detect_source_lang(text), []).append(index)
        for lang, indexes in by_lang.items():
            tokenizer = self._tokenizer(lang)
            sources = [tokenizer.convert_ids_to_tokens(tokenizer.encode(texts[i][:self.max_chars])) for i in indexes]
            outputs = self._translator.translate_batch(
                sources, target_prefix=[[NLLB_TARGET]] * len(sources), beam_size=self.beam_size,
                max_decoding_length=256)
            for i, output in zip(indexes, outputs):
                tokens = output.hypotheses[0][1:]           # the first token is the target language code
                results[i] = (tokenizer.decode(tokenizer.convert_tokens_to_ids(tokens)).strip(), lang)
        return results


# ---------------------------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------------------------

class PgStore:
    """catalog.translations in PostgreSQL."""

    def enqueue(self, texts, priority):
        from psycopg2.extras import execute_values

        from catalog import connection

        rows = [(text_hash(t), TARGET_LANG, normalize_text(t), priority, len(normalize_text(t))) for t in texts]
        with connection() as conn, conn.cursor() as cur:
            for start in range(0, len(rows), 2000):
                execute_values(cur, """INSERT INTO catalog.translations
                                       (source_hash, target_lang, source_text, priority, char_count)
                                       VALUES %s ON CONFLICT (source_hash, target_lang) DO NOTHING""",
                               rows[start:start + 2000])
        return len(rows)

    def pending(self, limit):
        from catalog import connection

        with connection() as conn, conn.cursor() as cur:
            cur.execute("""SELECT source_hash, source_text FROM catalog.translations
                           WHERE status = 'pending' AND target_lang = %s
                           ORDER BY priority, char_count, source_hash LIMIT %s""", (TARGET_LANG, limit))
            return cur.fetchall()

    def stats(self):
        from catalog import connection

        with connection() as conn, conn.cursor() as cur:
            cur.execute("""SELECT status, count(*), coalesce(sum(char_count), 0) FROM catalog.translations
                           WHERE target_lang = %s GROUP BY status""", (TARGET_LANG,))
            return {status: (count, chars) for status, count, chars in cur.fetchall()}

    def save(self, results, provider="deepl"):
        from catalog import connection

        with connection() as conn, conn.cursor() as cur:
            for source_hash, translated, language in results:
                cur.execute("""UPDATE catalog.translations
                               SET translated_text=%s, detected_lang=%s, provider=%s, status='done', translated_at=now()
                               WHERE source_hash=%s AND target_lang=%s""",
                            (translated, language, provider, source_hash, TARGET_LANG))


def enqueue_for_translation(store, definitions=(), names=()):
    """Queue texts for translation. Definitions go first because they are few and most useful."""
    queued = 0
    queued += store.enqueue([t for t in {normalize_text(d) for d in definitions if d} if needs_translation(t)],
                            PRIORITY_DEFINITION)
    queued += store.enqueue([t for t in names if needs_translation(t)], PRIORITY_NAME)
    return queued


def translate_pending(store, client, max_chars=None, margin=2000, batch_size=50, fetch=500):
    """Translate pending strings; with DeepL stop before its monthly limit, with NLLB only max_chars applies.

    Returns (strings translated, characters translated, why it stopped).
    """
    if hasattr(client, "usage"):
        used, limit = client.usage()
        budget = max(0, limit - used - margin)
    else:                                   # offline translator: no provider quota
        budget = float("inf")
    if max_chars is not None:
        budget = min(budget, max_chars)
    provider = getattr(client, "provider", "deepl")
    done = chars = 0
    while True:
        rows = store.pending(fetch)
        if not rows:
            return done, chars, "queue is empty"
        sendable, skipped_for_budget = [], False
        for source_hash, text in rows:
            if chars + sum(len(t) for _, t in sendable) + len(text) > budget:
                skipped_for_budget = True
                break
            sendable.append((source_hash, text))
        if not sendable:
            return done, chars, "character budget exhausted"
        order = {t: h for h, t in sendable}
        for batch in make_batches([t for _, t in sendable], max_items=batch_size):
            hashes = [order[t] for t in batch]
            try:
                translated = client.translate(batch)
            except QuotaExceeded:
                return done, chars, "DeepL limit reached"
            if len(translated) != len(batch):
                raise RuntimeError(f"DeepL returned {len(translated)} translations for {len(batch)} texts")
            store.save([(h, out, lang) for h, (out, lang) in zip(hashes, translated)], provider=provider)
            done += len(batch)
            chars += sum(len(t) for t in batch)
        if skipped_for_budget:
            return done, chars, "character budget exhausted"


def main():
    parser = argparse.ArgumentParser(description="Translate queued GEM text into Russian")
    parser.add_argument("--provider", choices=("nllb", "deepl"),
                        default=os.environ.get("TRANSLATION_PROVIDER", "nllb"))
    parser.add_argument("--max-chars", type=int, help="cap on characters sent in this run")
    parser.add_argument("--dry-run", action="store_true", help="only show what is queued, do not call DeepL")
    args = parser.parse_args()

    store = PgStore()
    stats = store.stats()
    for status, (count, chars) in sorted(stats.items()):
        print(f"{status:8} {count:8} strings {chars:10} characters")
    if args.dry_run:
        return
    if args.provider == "nllb":
        client = NllbClient()
    else:
        client = DeepLClient(os.environ.get("DEEPL_API_KEY", ""))
        used, limit = client.usage()
        print(f"DeepL usage this period: {used}/{limit} characters")
    done, chars, reason = translate_pending(store, client, max_chars=args.max_chars)
    print(f"Translated {done} strings ({chars} characters). Stopped: {reason}")


if __name__ == "__main__":
    main()
