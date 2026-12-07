import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from translation import (DeepLClient, QuotaExceeded, collect_translatable, make_batches,  # noqa: E402
                         needs_translation, text_hash, translate_pending)


@pytest.mark.parametrize("text,expected", [
    ("微山金源煤矿", True), ("Central Térmica 9 de Julio", True), ("مصنع الشركة", True),
    ("Угольная шахта", False), ("Шахта Mine 1", True), ("", False), (None, False), ("--", False),
    ("123", False), ("https://www.gem.wiki/A", False), ("A", False),
])
def test_needs_translation(text, expected):
    assert needs_translation(text) is expected


def test_hash_ignores_spacing_and_unicode_form():
    assert text_hash("Café ") == text_hash("Cafe\u0301")


def test_collect_only_local_language_columns():
    columns = ["mine_name", "mine_name_non_eng", "owners_non_eng"]
    headers = ["Mine Name", "Mine Name (Non-ENG)", "Owners (Non-ENG)"]
    records = [{"mine_name": "Weishan", "mine_name_non_eng": "微山金源煤矿", "owners_non_eng": "Шахта"},
               {"mine_name": "X", "mine_name_non_eng": "微山金源煤矿", "owners_non_eng": ""}]
    assert collect_translatable(columns, headers, records) == {"微山金源煤矿"}


def test_batches_respect_item_and_size_limits():
    texts = [f"t{i}" for i in range(120)]
    batches = list(make_batches(texts, max_items=50))
    assert [len(b) for b in batches] == [50, 50, 20]
    assert len(list(make_batches(["a" * 10] * 5, max_items=50, max_chars=25))) == 3


class Response:
    def __init__(self, status, payload=None):
        self.status_code, self._payload, self.text = status, payload or {}, ""

    def json(self):
        return self._payload


class Session:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def _next(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)

    get = post = _next


def test_client_picks_free_endpoint_and_retries_throttling():
    session = Session(Response(429), Response(200, {"translations": [{"text": "привет", "detected_source_language": "EN"}]}))
    client = DeepLClient("abc:fx", session=session, sleep=lambda s: None)
    assert client.base == "https://api-free.deepl.com"
    assert client.translate(["hello"]) == [("привет", "en")]
    assert session.calls[0][1]["json"] == {"text": ["hello"], "target_lang": "RU"}
    assert DeepLClient("abc", session=Session()).base == "https://api.deepl.com"


def test_client_reports_quota_and_bad_key():
    with pytest.raises(QuotaExceeded):
        DeepLClient("k:fx", session=Session(Response(456)), sleep=lambda s: None).translate(["x"])
    with pytest.raises(PermissionError):
        DeepLClient("k:fx", session=Session(Response(403)), sleep=lambda s: None).usage()


class MemoryStore:
    def __init__(self, texts):
        self.rows = {text_hash(t): [t, None] for t in texts}

    def pending(self, limit):
        return [(h, v[0]) for h, v in sorted(self.rows.items(), key=lambda kv: (len(kv[1][0]), kv[0])) if v[1] is None][:limit]

    def save(self, results, provider="deepl"):
        for h, text, lang in results:
            self.rows[h][1] = text


class FakeClient:
    def __init__(self, used, limit, fail_after=None):
        self._usage, self.sent, self.fail_after = (used, limit), [], fail_after

    def usage(self):
        return self._usage

    def translate(self, texts):
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise QuotaExceeded()
        self.sent.extend(texts)
        return [(f"ru:{t}", "zh") for t in texts]


def test_translates_everything_when_budget_allows():
    store = MemoryStore(["微山", "矿业公司"])
    done, chars, reason = translate_pending(store, FakeClient(0, 100000))
    assert (done, chars, reason) == (2, 6, "queue is empty")
    assert all(v[1] for v in store.rows.values())


def test_stops_before_monthly_limit_and_leaves_rest_pending():
    store = MemoryStore(["a" * 10, "b" * 10, "c" * 10])
    client = FakeClient(used=499_970, limit=500_000)               # 30 left, margin 2000 disabled below
    done, chars, reason = translate_pending(store, client, margin=0)
    assert chars <= 30 and reason in ("character budget exhausted", "queue is empty")
    client = FakeClient(used=499_000, limit=500_000)
    store = MemoryStore(["x" * 10] * 1 + ["y" * 10, "z" * 10])
    done, chars, reason = translate_pending(store, client, margin=2000)
    assert done == 0 and reason == "character budget exhausted"       # margin larger than what is left


def test_run_cap_and_quota_error_are_graceful():
    store = MemoryStore(["a" * 10, "b" * 10, "c" * 10])
    done, chars, reason = translate_pending(store, FakeClient(0, 10**6), max_chars=20)
    assert chars == 20 and reason == "character budget exhausted"
    store = MemoryStore(["a", "bb"])
    done, chars, reason = translate_pending(store, FakeClient(0, 10**6, fail_after=0))
    assert done == 0 and reason == "DeepL limit reached"


# --- NLLB (offline) ---------------------------------------------------------------------------

from translation import NllbClient, detect_source_lang  # noqa: E402


@pytest.mark.parametrize("text,code", [
    ("微山金源煤矿", "zho_Hans"), ("مصنع الشركة", "arb_Arab"), ("いわき発電所", "jpn_Jpan"),
    ("화력발전소", "kor_Hang"), ("Central Térmica Ñuble", "spa_Latn"), ("Usina São João", "por_Latn"),
    ("Santrali Şişecam", "tur_Latn"), ("Kraftwerk Weißenborn", "deu_Latn"), ("Baghlan power station", "eng_Latn"),
])
def test_source_language_from_script(text, code):
    assert detect_source_lang(text) == code


class FakeTokenizer:
    def __init__(self, lang):
        self.lang = lang

    def encode(self, text):
        return [text]

    def convert_ids_to_tokens(self, ids):
        return [f"{self.lang}:{i}" for i in ids]

    def convert_tokens_to_ids(self, tokens):
        return list(tokens)

    def decode(self, ids):
        return " ".join(ids)


class FakeOutput:
    def __init__(self, tokens):
        self.hypotheses = [tokens]


class FakeCt2:
    def __init__(self):
        self.calls = []

    def translate_batch(self, sources, target_prefix, **kwargs):
        self.calls.append((sources, target_prefix, kwargs))
        # echo the source tokens behind the language code NLLB puts first
        return [FakeOutput(["rus_Cyrl"] + [f"RU({t})" for t in source]) for source in sources]


def test_nllb_groups_by_language_keeps_order_and_forces_russian():
    ct2 = FakeCt2()
    client = NllbClient(translator=ct2, tokenizer_for=FakeTokenizer)
    out = client.translate(["微山", "Planta Ñuble", "汉字", "Baghlan"])
    assert [lang for _, lang in out] == ["zho_Hans", "spa_Latn", "zho_Hans", "eng_Latn"]
    assert out[0][0] == "RU(zho_Hans:微山)" and out[3][0] == "RU(eng_Latn:Baghlan)"
    assert all(prefix == [["rus_Cyrl"]] * len(prefix) for _, prefix, _ in ct2.calls)
    assert len(ct2.calls) == 3                       # one batch per source language


class OfflineStore:
    def __init__(self, rows):
        self.rows, self.saved, self.provider = list(rows), [], None

    def pending(self, limit):
        return self.rows[:limit]

    def save(self, results, provider="deepl"):
        self.saved += results
        self.provider = provider
        done = {h for h, _, _ in results}
        self.rows = [r for r in self.rows if r[0] not in done]


def test_translate_pending_with_offline_client_has_no_quota_and_records_provider():
    store = OfflineStore([("h1", "微山"), ("h2", "Baghlan")])
    client = NllbClient(translator=FakeCt2(), tokenizer_for=FakeTokenizer)
    done, chars, reason = translate_pending(store, client)
    assert (done, reason) == (2, "queue is empty")
    assert store.provider == "nllb" and len(store.saved) == 2


def test_translate_pending_respects_max_chars_for_offline_client():
    store = OfflineStore([("h1", "微山金源"), ("h2", "汉字汉字汉字")])
    client = NllbClient(translator=FakeCt2(), tokenizer_for=FakeTokenizer)
    done, chars, reason = translate_pending(store, client, max_chars=5)
    assert done == 1 and reason == "character budget exhausted"
