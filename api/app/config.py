"""API settings, read from environment variables (run with --env-file .env)."""

from pathlib import Path

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Connects as av_app, which is subject to row-level security.
    app_database_url: str
    mongo_url: str
    mongo_db: str
    # Local stand-in for S3. Without a signing key, a random one is used, so
    # download links stop working when the API restarts.
    media_dir: Path = Path("media")
    media_signing_key: str | None = None
    # AWS services. Each is optional: unset, the local stand-in is used.
    aws_region: str | None = None
    media_bucket: str | None = None  # S3 bucket for media files
    # Sign-in. Without a signing key a random one is used, so everyone signs in
    # again after the API restarts. With auth_required, callers must sign in:
    # the X-Tenant-Id header alone is no longer accepted.
    auth_signing_key: str | None = None
    auth_required: bool = False
