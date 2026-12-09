"""Tests for the object-storage helper that need neither S3 nor a database."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from objectstore import ObjectStore, settings  # noqa: E402


def test_defaults_point_at_the_seaweedfs_service(monkeypatch):
    for name in ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY", "S3_REGION", "S3_RAW_PREFIX"):
        monkeypatch.delenv(name, raising=False)
    config = settings()
    assert config["endpoint"] == "http://seaweedfs:8333"
    assert config["bucket"] == "data-lake"
    assert config["raw_prefix"] == "raw"


def test_raw_key_keeps_dataset_and_checksum():
    store = ObjectStore(config={"endpoint": "http://x", "bucket": "b", "raw_prefix": "raw"})
    key = store.raw_key("gem_navn", "abc123", "file.xlsx")
    assert key == "raw/GEM/gem_navn/sha256=abc123/file.xlsx"
    assert store.uri(key) == "s3://b/raw/GEM/gem_navn/sha256=abc123/file.xlsx"


def test_disabled_without_endpoint():
    assert ObjectStore(config={"endpoint": "", "bucket": "b"}).enabled is False
    assert ObjectStore(config={"endpoint": "http://x", "bucket": ""}).enabled is False
