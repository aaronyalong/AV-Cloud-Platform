"""Media files (camera frames, audio clips) and short-lived download URLs.

Keys follow tenant/run/vehicle/type/file. S3MediaStore keeps the files in an
S3 bucket and issues presigned URLs. LocalMediaStore is the stand-in without
AWS: it signs URLs the same way (HMAC with an expiry) and the API serves the
file from a folder. open_media_store picks one from the settings.
"""

import hashlib
import hmac
import mimetypes
import time
from dataclasses import astuple, dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import quote


class MediaKeyError(ValueError):
    """The key is malformed or belongs to another tenant."""


@dataclass(frozen=True)
class MediaKey:
    tenant_id: str
    run_id: str
    vehicle_id: str
    media_type: str
    filename: str

    @classmethod
    def parse(cls, key: str) -> "MediaKey":
        parts = key.split("/")
        if len(parts) != 5 or any(p in ("", ".", "..") for p in parts):
            raise MediaKeyError("key must be tenant/run/vehicle/type/file")
        return cls(*parts)

    def __str__(self) -> str:
        return "/".join(astuple(self))


class MediaStore(Protocol):
    def download_url(self, tenant_id: str, key: str, expires_in_s: int) -> str:
        """A URL that gives read access to one file until it expires."""

    def save_bytes(self, tenant_id: str, key: str, data: bytes) -> object:
        """Store a file under its key, which must belong to the tenant."""

    def read_bytes(self, key: str) -> bytes:
        """The file's contents. OSError if it can't be read."""


def _own_key(tenant_id: str, key: str) -> MediaKey:
    media_key = MediaKey.parse(key)
    if media_key.tenant_id != tenant_id:
        raise MediaKeyError("key belongs to another tenant")
    return media_key


class LocalMediaStore:
    """Signed, expiring URLs for files in a local folder (stand-in for S3)."""

    def __init__(
        self, root: Path, signing_key: bytes, url_prefix: str = "/local-media"
    ) -> None:
        self.root = root
        self._signing_key = signing_key
        self.url_prefix = url_prefix

    def _signature(self, key: str, expires: int) -> str:
        message = f"{key}\n{expires}".encode()
        return hmac.new(self._signing_key, message, hashlib.sha256).hexdigest()

    def download_url(self, tenant_id: str, key: str, expires_in_s: int) -> str:
        media_key = MediaKey.parse(key)
        if media_key.tenant_id != tenant_id:
            raise MediaKeyError("key belongs to another tenant")
        expires = int(time.time()) + expires_in_s
        signature = self._signature(str(media_key), expires)
        return f"{self.url_prefix}/{quote(str(media_key))}?expires={expires}&signature={signature}"

    def verified_path(self, key: str, expires: int, signature: str) -> Path | None:
        """The file for a signed URL, or None if the signature or expiry is bad."""
        expected = self._signature(key, expires)
        if not hmac.compare_digest(expected, signature) or expires < time.time():
            return None
        path = (self.root / key).resolve()
        return path if path.is_relative_to(self.root.resolve()) else None

    def save_bytes(self, tenant_id: str, key: str, data: bytes) -> Path:
        """Write raw media bytes under the tenant's local folder."""
        media_key = MediaKey.parse(key)
        if media_key.tenant_id != tenant_id:
            raise MediaKeyError("key belongs to another tenant")
        root = self.root.resolve()
        path = (root / str(media_key)).resolve()
        if not path.is_relative_to(root):
            raise MediaKeyError("key escapes media directory")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def read_bytes(self, key: str) -> bytes:
        root = self.root.resolve()
        path = (root / str(MediaKey.parse(key))).resolve()
        if not path.is_relative_to(root):
            raise MediaKeyError("key escapes media directory")
        return path.read_bytes()


class S3MediaStore:
    """Files in an S3 bucket, with presigned download URLs.

    Credentials come from the environment, normally the EC2 instance's role.
    """

    def __init__(self, bucket: str, region: str | None, client=None) -> None:
        self.bucket = bucket
        if client is None:
            import boto3
            from botocore.config import Config

            # Links name the bucket's regional endpoint. A link to the global
            # endpoint is redirected for a newly created bucket, and the
            # redirect breaks its signature.
            client = boto3.client(
                "s3",
                region_name=region,
                endpoint_url=f"https://s3.{region}.amazonaws.com" if region else None,
                config=Config(
                    signature_version="s3v4", s3={"addressing_style": "virtual"}
                ),
            )
        self._client = client

    def download_url(self, tenant_id: str, key: str, expires_in_s: int) -> str:
        media_key = _own_key(tenant_id, key)
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": str(media_key)},
            ExpiresIn=expires_in_s,
        )

    def save_bytes(self, tenant_id: str, key: str, data: bytes) -> str:
        media_key = _own_key(tenant_id, key)
        content_type = mimetypes.guess_type(media_key.filename)[0]
        self._client.put_object(
            Bucket=self.bucket,
            Key=str(media_key),
            Body=data,
            ContentType=content_type or "application/octet-stream",
        )
        return str(media_key)

    def read_bytes(self, key: str) -> bytes:
        from botocore.exceptions import BotoCoreError, ClientError

        media_key = MediaKey.parse(key)
        try:
            found = self._client.get_object(Bucket=self.bucket, Key=str(media_key))
            return found["Body"].read()
        except (BotoCoreError, ClientError) as error:
            raise OSError(f"could not read {media_key} from S3: {error}") from error


def open_media_store(
    media_dir: Path,
    signing_key: bytes,
    bucket: str | None = None,
    region: str | None = None,
) -> MediaStore:
    """S3 when a bucket is configured, otherwise the local folder."""
    if bucket:
        return S3MediaStore(bucket, region)
    return LocalMediaStore(media_dir, signing_key)
