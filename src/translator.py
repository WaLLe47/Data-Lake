"""Background translation worker: pending strings -> Ollama -> catalog.translations."""

import json
import os
import time

import requests

from translation import TARGET_LANG, fail, pending, refresh_run_statuses, save

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://host.docker.internal:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:7b")
BATCH_SIZE = int(os.environ.get("TRANSLATION_BATCH", "8"))
INTERVAL = int(os.environ.get("TRANSLATION_INTERVAL", "10"))

PROMPT = """Ты переводчик данных по энергетике на русский язык.
Переведи каждое поле "text" на русский. Правила:
1. Это категории и характеристики, а не имена объектов: переводи по смыслу.
2. Энергетический глоссарий (используй именно эти термины):
   fossil gas = природный газ; fossil liquids = жидкое топливо; natural gas = природный газ;
   coal = уголь; oil = нефть; diesel = дизельное топливо; heavy fuel oil = мазут;
   bioenergy = биоэнергия; hydropower = гидроэнергетика; nuclear = атомная энергия;
   wind = ветроэнергетика; solar = солнечная энергия; geothermal = геотермальная энергия;
   operating = действует; announced = объявлен; construction = строится;
   pre-construction = подготовка к строительству; cancelled = отменён; retired = выведен из эксплуатации;
   mothballed = законсервирован; shelved = отложен; idled = простаивает.
3. Не переводи "fossil" как «уголь»: fossil gas — это природный газ.
4. Числа, коды и единицы (MW, GWh, ISO, GEM, 2024) оставляй как есть.
5. Ответ только по-русски, без пояснений.
Верни строго JSON: {"translations":[{"id":1,"ru":"..."}]}, по одному элементу на каждый id."""


def ask(items):
    body = {
        "model": OLLAMA_MODEL,
        "stream": False,
        "format": "json",
        "keep_alive": "30m",
        "options": {"temperature": 0, "num_ctx": 4096},
        "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": json.dumps(items, ensure_ascii=False)},
        ],
    }
    response = requests.post(f"{OLLAMA_URL}/api/chat", json=body, timeout=600)
    if response.status_code != 200:
        raise RuntimeError(f"Ollama {response.status_code}: {response.text[:200]}")
    content = response.json().get("message", {}).get("content", "")
    try:
        data = json.loads(content)
        if isinstance(data, str):          # model sometimes double-encodes the JSON
            data = json.loads(data)
    except (ValueError, TypeError):
        return {}
    rows = data.get("translations", []) if isinstance(data, dict) else []
    answers = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            answers[int(row["id"])] = str(row["ru"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
    return answers


def usable(source, translated):
    if not translated or not translated.strip():
        return False
    # A translation that just repeats the source is not worth storing.
    return translated.strip().casefold() != str(source).strip().casefold()


def build_batches(rows, max_items=25, max_chars=3000):
    """Group pending rows so a single response cannot run out of context."""
    batch, size = [], 0
    for row in rows:
        length = len(row[1] or "")
        if batch and (len(batch) >= max_items or size + length > max_chars):
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += length
    if batch:
        yield batch


def translate_batch(rows):
    """Translate one batch; returns (translated pairs, rejected rows)."""
    items = [{"id": index + 1, "text": text} for index, (_, text) in enumerate(rows)]
    answers = ask(items)
    results, rejected = [], []
    for index, (source_hash, text) in enumerate(rows, start=1):
        translated = answers.get(index)
        if translated and usable(text, translated):
            results.append((source_hash, translated))
        else:
            rejected.append((source_hash, text))
    return results, rejected


def try_translate(batch):
    """Returns (results, rejected), or None when the model is unreachable.

    A transport error is not the fault of the values themselves, so they must stay
    pending instead of being marked failed.
    """
    try:
        return translate_batch(batch)
    except Exception as exc:
        print(f"WARNING: Ollama request failed: {exc}", flush=True)
        return None


def cycle():
    rows = pending(200)
    if not rows:
        return 0
    done = 0
    for batch in build_batches(rows):
        outcome = try_translate(batch)
        if outcome is None:
            return done
        results, rejected = outcome
        # A big batch that mostly failed is usually a truncated JSON answer: retry in halves.
        if rejected and len(rejected) > len(batch) // 2 and len(batch) > 1:
            results, rejected = [], []
            half = max(1, len(batch) // 2)
            for part in (batch[:half], batch[half:]):
                part_outcome = try_translate(part)
                if part_outcome is None:
                    return done
                part_results, part_rejected = part_outcome
                results += part_results
                rejected += part_rejected
        save(results)
        for source_hash, _ in rejected:
            fail(source_hash)
        done += len(results)
    print(f"translated {done} of {len(rows)}", flush=True)
    return done


def main():
    print(f"translator started: model={OLLAMA_MODEL} url={OLLAMA_URL} target={TARGET_LANG}", flush=True)
    while True:
        try:
            done = cycle()
            refresh_run_statuses()
            if not done:
                time.sleep(INTERVAL)
        except Exception as exc:  # unattended worker: log and continue
            print(f"WARNING: translation cycle failed: {exc}", flush=True)
            time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
