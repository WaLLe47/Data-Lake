"""Delta location logic: local volume by default, object storage when DELTA_ROOT is set."""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("CATALOG_DATABASE_URL", "postgresql://postgres:postgres@localhost/postgres")

pytest.importorskip("pyspark", reason="gem_ingest imports pyspark at module level")

import gem_ingest  # noqa: E402


def test_local_path_when_delta_root_is_empty(monkeypatch):
    monkeypatch.setattr(gem_ingest, "DELTA_ROOT", "")
    location = gem_ingest.delta_location("silver", "abc", "dataset", "001_sheet")
    assert location.endswith("/v4/silver/gem/dataset/sha256-abc/001_sheet")
    assert location.startswith(str(gem_ingest.STORAGE))
    assert not location.startswith("s3")


def test_object_store_path_when_delta_root_is_set(monkeypatch):
    monkeypatch.setattr(gem_ingest, "DELTA_ROOT", "s3a://data-lake/delta")
    assert gem_ingest.delta_location("bronze", "abc", "dataset", "001_sheet") == (
        "s3a://data-lake/delta/v4/bronze/gem/dataset/sha256-abc/001_sheet")


def test_delta_root_strips_trailing_slash(monkeypatch):
    monkeypatch.setattr(gem_ingest, "DELTA_ROOT", "s3a://data-lake/delta/")
    assert gem_ingest.delta_location("gold", "abc", "dataset", "sheet").startswith(
        "s3a://data-lake/delta/v4/gold/")
