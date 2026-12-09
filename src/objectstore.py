"""Object storage (SeaweedFS S3): one small client used by the API and the loader.

The lake keeps its local volume as the working copy; this client mirrors immutable RAW
files into S3 and reports storage health. Everything is optional: without S3 settings the
class reports itself as disabled and callers fall back to the local filesystem.
"""

import os

DEFAULTS = {
    "endpoint": "http://seaweedfs:8333",
    "bucket": "data-lake",
    "access_key": "datalake",
    "secret_key": "datalake-local-secret",
    "region": "us-east-1",
    "raw_prefix": "raw",
}


def settings():
    return {
        "endpoint": os.environ.get("S3_ENDPOINT", DEFAULTS["endpoint"]).rstrip("/"),
        "bucket": os.environ.get("S3_BUCKET", DEFAULTS["bucket"]),
        "access_key": os.environ.get("S3_ACCESS_KEY", DEFAULTS["access_key"]),
        "secret_key": os.environ.get("S3_SECRET_KEY", DEFAULTS["secret_key"]),
        "region": os.environ.get("S3_REGION", DEFAULTS["region"]),
        "raw_prefix": os.environ.get("S3_RAW_PREFIX", DEFAULTS["raw_prefix"]).strip("/"),
    }


class ObjectStore:
    """Thin wrapper around boto3 with lazy import, so a missing package never breaks the app."""

    def __init__(self, config=None, client=None):
        self.config = config or settings()
        self._client = client

    @property
    def enabled(self):
        return bool(self.config.get("endpoint") and self.config.get("bucket"))

    def client(self):
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "s3",
                endpoint_url=self.config["endpoint"],
                aws_access_key_id=self.config["access_key"],
                aws_secret_access_key=self.config["secret_key"],
                region_name=self.config["region"],
                config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                              connect_timeout=3, read_timeout=15, retries={"max_attempts": 2}),
            )
        return self._client

    def ensure_bucket(self):
        if not self.enabled:
            return False
        try:
            self.client().head_bucket(Bucket=self.config["bucket"])
        except Exception:
            try:
                self.client().create_bucket(Bucket=self.config["bucket"])
            except Exception:
                return False
        return True

    def healthy(self):
        if not self.enabled:
            return False
        try:
            self.client().head_bucket(Bucket=self.config["bucket"])
            return True
        except Exception:
            return False

    def put_file(self, path, key):
        self.client().upload_file(str(path), self.config["bucket"], key)
        return key

    def raw_key(self, dataset, digest, filename):
        return f"{self.config['raw_prefix']}/GEM/{dataset}/sha256={digest}/{filename}"

    def put_raw(self, path, dataset, digest, filename):
        return self.put_file(path, self.raw_key(dataset, digest, filename))

    def uri(self, key):
        return f"s3://{self.config['bucket']}/{key}"
