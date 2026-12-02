"""Media keys and signed download links."""

import io
import time
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from avdata.media import (
    LocalMediaStore,
    MediaKey,
    MediaKeyError,
    S3MediaStore,
    open_media_store,
)

KEY = "t-acme/r1/veh-07/camera/frame-0001.jpg"


@pytest.fixture
def store(tmp_path):
    return LocalMediaStore(tmp_path, b"test-signing-key")


def link_parts(url: str) -> tuple[str, int, str]:
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    key = unquote(parts.path.removeprefix("/local-media/"))
    return key, int(query["expires"][0]), query["signature"][0]


@pytest.mark.parametrize(
    "key",
    [
        "t-acme/r1/veh-07/camera",
        "t-acme/r1/veh-07/camera/a/b.jpg",
        "t-acme/r1/../camera/f.jpg",
        "t-acme//veh-07/camera/f.jpg",
    ],
    ids=["too-short", "too-long", "dot-dot", "empty-part"],
)
def test_malformed_keys_are_rejected(key):
    with pytest.raises(MediaKeyError):
        MediaKey.parse(key)


def test_key_parts():
    key = MediaKey.parse(KEY)
    assert (key.tenant_id, key.vehicle_id, key.media_type) == (
        "t-acme",
        "veh-07",
        "camera",
    )
    assert str(key) == KEY


def test_signed_link_resolves_to_the_file(store, tmp_path):
    key, expires, signature = link_parts(store.download_url("t-acme", KEY, 300))
    assert key == KEY
    assert expires > time.time()
    assert store.verified_path(key, expires, signature) == (tmp_path / KEY).resolve()


def test_store_refuses_other_tenants_key(store):
    with pytest.raises(MediaKeyError):
        store.download_url("t-beta", KEY, 300)


def test_tampered_link_is_refused(store):
    key, expires, signature = link_parts(store.download_url("t-acme", KEY, 300))
    other = "t-beta/r1/veh-01/camera/frame-0001.jpg"
    assert store.verified_path(other, expires, signature) is None
    assert store.verified_path(key, expires + 3600, signature) is None
    assert store.verified_path(key, expires, "0" * 64) is None


def test_expired_link_is_refused(store):
    key, expires, signature = link_parts(store.download_url("t-acme", KEY, -1))
    assert store.verified_path(key, expires, signature) is None


def test_save_bytes_writes_tenant_media_and_blocks_cross_tenant(store, tmp_path):
    audio_key = "t-acme/r1/veh-07/audio/clip.wav"
    saved = store.save_bytes("t-acme", audio_key, b"RIFFtest")
    assert saved == (tmp_path / audio_key).resolve()
    assert saved.read_bytes() == b"RIFFtest"
    with pytest.raises(MediaKeyError):
        store.save_bytes("t-beta", audio_key, b"nope")


# ---- S3


class FakeS3:
    """An in-memory stand-in for the S3 client calls S3MediaStore makes."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[(Bucket, Key)] = (Body, ContentType)

    def get_object(self, Bucket, Key):
        from botocore.exceptions import ClientError

        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)][0])}


def test_s3_store_saves_and_reads_files_with_their_content_type():
    client = FakeS3()
    s3 = S3MediaStore("av-media", "us-east-2", client=client)
    s3.save_bytes("t-acme", "t-acme/r1/veh-07/audio/clip.wav", b"RIFF")
    s3.save_bytes("t-acme", "t-acme/r1/veh-07/camera/frame.svg", b"<svg/>")

    assert s3.read_bytes("t-acme/r1/veh-07/audio/clip.wav") == b"RIFF"
    types = {
        key: content_type for (_, key), (_, content_type) in client.objects.items()
    }
    assert types["t-acme/r1/veh-07/audio/clip.wav"].startswith("audio/")
    assert types["t-acme/r1/veh-07/camera/frame.svg"] == "image/svg+xml"


def test_s3_store_refuses_another_tenants_key_and_reports_missing_files():
    s3 = S3MediaStore("av-media", "us-east-2", client=FakeS3())
    with pytest.raises(MediaKeyError):
        s3.save_bytes("t-beta", "t-acme/r1/veh-07/audio/clip.wav", b"RIFF")
    with pytest.raises(MediaKeyError):
        s3.download_url("t-beta", "t-acme/r1/veh-07/audio/clip.wav", 300)
    with pytest.raises(OSError):
        s3.read_bytes("t-acme/r1/veh-07/audio/missing.wav")


def test_s3_download_link_is_presigned_for_the_buckets_region(monkeypatch):
    """Signing needs no network, so this uses the real AWS client with made-up keys."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    s3 = S3MediaStore("av-media", "us-east-2")
    url = s3.download_url("t-acme", "t-acme/r1/veh-07/audio/clip.wav", 300)
    assert url.startswith(
        "https://av-media.s3.us-east-2.amazonaws.com/t-acme/r1/veh-07/audio/clip.wav?"
    )
    assert "X-Amz-Expires=300" in url and "X-Amz-Signature=" in url


def test_media_store_is_local_unless_a_bucket_is_configured(tmp_path):
    assert isinstance(open_media_store(tmp_path, b"key"), LocalMediaStore)
    local = open_media_store(tmp_path, b"key")
    local.save_bytes("t-acme", "t-acme/r1/veh-07/audio/clip.wav", b"RIFF")
    assert local.read_bytes("t-acme/r1/veh-07/audio/clip.wav") == b"RIFF"
    with pytest.raises(OSError):
        local.read_bytes("t-acme/r1/veh-07/audio/missing.wav")
