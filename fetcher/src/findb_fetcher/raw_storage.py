"""Fetcher-owned Cloudflare R2 persistence for immutable provider response bytes."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import re
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    NoCredentialsError,
    NoRegionError,
    PartialCredentialsError,
)

_ACCOUNT_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_BUCKET_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_DATASET_PATTERN = re.compile(r"^[a-z0-9_]{1,50}$")
_PROVIDER_PATTERN = re.compile(r"^[a-z0-9_]{1,50}$")
# A leading caret is an index symbol as its provider spells it, e.g. ``^GSPC``.
_SYMBOL_PATTERN = re.compile(r"^\^?[A-Za-z0-9_.:-]{1,100}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_MAX_OBJECT_BYTES_HARD = 16 * 1024 * 1024
# The object size limit when ``CLOUDFLARE_R2_MAX_OBJECT_BYTES`` is not set.
DEFAULT_MAX_OBJECT_BYTES = 8 * 1024 * 1024
_MAX_REF_LENGTH = 2048
RawPayloadFormat = Literal[
    "json",
    "csv_cp950",
    "csv_gzip",
    "parquet",
    "feather",
    "feather_part",
    "html_gzip",
    "pdf_gzip",
    "xlsx_gzip",
    "jsonl_gzip",
]


class RawStorageError(RuntimeError):
    """Base error for raw object persistence."""


class RawStorageConfigError(RawStorageError):
    """Raw object storage configuration is absent or unsafe."""


class RawStorageUploadError(RawStorageError):
    """Raw bytes could not be persisted safely."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        self.retryable = retryable
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class RawStorageConfig:
    account_id: str
    bucket: str
    access_key_id: str = field(repr=False)
    secret_access_key: str = field(repr=False)
    session_token: str | None = field(default=None, repr=False)
    max_object_bytes: int = DEFAULT_MAX_OBJECT_BYTES

    def __post_init__(self) -> None:
        account_id = self.account_id.strip().lower()
        bucket = self.bucket.strip()
        access_key_id = self.access_key_id.strip()
        secret_access_key = self.secret_access_key.strip()
        session_token = self.session_token.strip() if self.session_token else None
        if _ACCOUNT_ID_PATTERN.fullmatch(account_id) is None:
            raise RawStorageConfigError(
                "CLOUDFLARE_R2_ACCOUNT_ID must be a 32-character hexadecimal account ID"
            )
        if not _valid_bucket_name(bucket):
            raise RawStorageConfigError("configured R2 raw bucket is not a safe R2 bucket name")
        if not access_key_id:
            raise RawStorageConfigError("CLOUDFLARE_R2_RAW_ACCESS_KEY_ID is required")
        if not secret_access_key:
            raise RawStorageConfigError("CLOUDFLARE_R2_RAW_SECRET_ACCESS_KEY is required")
        if not 1 <= self.max_object_bytes <= _MAX_OBJECT_BYTES_HARD:
            raise RawStorageConfigError(
                f"CLOUDFLARE_R2_MAX_OBJECT_BYTES must be between 1 and {_MAX_OBJECT_BYTES_HARD}"
            )

        object.__setattr__(self, "account_id", account_id)
        object.__setattr__(self, "bucket", bucket)
        object.__setattr__(self, "access_key_id", access_key_id)
        object.__setattr__(self, "secret_access_key", secret_access_key)
        object.__setattr__(self, "session_token", session_token)

    @classmethod
    def from_env(cls) -> "RawStorageConfig":
        account_id = os.getenv("CLOUDFLARE_R2_ACCOUNT_ID", "")
        bucket = os.getenv("CLOUDFLARE_R2_RAW_BUCKET", "")
        access_key_id = os.getenv("CLOUDFLARE_R2_RAW_ACCESS_KEY_ID", "")
        secret_access_key = os.getenv("CLOUDFLARE_R2_RAW_SECRET_ACCESS_KEY", "")
        if not bucket.strip():
            raise RawStorageConfigError(
                "an R2 raw bucket is required for Source delivery and scheduled execution"
            )
        return cls(
            account_id=account_id,
            bucket=bucket,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            session_token=os.getenv("CLOUDFLARE_R2_RAW_SESSION_TOKEN"),
            max_object_bytes=_positive_int_env(
                "CLOUDFLARE_R2_MAX_OBJECT_BYTES", DEFAULT_MAX_OBJECT_BYTES
            ),
        )


@dataclass(frozen=True, slots=True)
class RawObject:
    ref: str
    sha256: str
    size_bytes: int


class RawPayloadStore(Protocol):
    def persist(
        self,
        raw_bytes: bytes,
        *,
        dataset_key: str,
        source_symbol: str,
        provider: str = "twelve_data",
        payload_format: RawPayloadFormat = "json",
    ) -> RawObject: ...


class R2RawPayloadStore:
    """Upload exact bytes with deterministic content-addressed R2 keys."""

    def __init__(
        self, config: RawStorageConfig, *, client: Any | None = None, total_max_attempts: int = 4
    ) -> None:
        if type(total_max_attempts) is not int or total_max_attempts < 1:
            raise RawStorageConfigError("R2 total attempts must be positive")
        self._config = config
        if client is None:
            import boto3
            from botocore.config import Config as BotoConfig

            try:
                client = boto3.client(
                    "s3",
                    endpoint_url=(f"https://{config.account_id}.r2.cloudflarestorage.com"),
                    aws_access_key_id=config.access_key_id,
                    aws_secret_access_key=config.secret_access_key,
                    aws_session_token=config.session_token,
                    region_name="auto",
                    config=BotoConfig(
                        signature_version="s3v4",
                        connect_timeout=5,
                        read_timeout=30,
                        retries={"mode": "standard", "total_max_attempts": total_max_attempts},
                    ),
                )
            except Exception as exc:
                raise RawStorageConfigError("R2 raw storage client initialization failed") from exc
        self._client = client

    @property
    def max_object_bytes(self) -> int:
        """Largest object this store accepts."""
        return self._config.max_object_bytes

    def persist(
        self,
        raw_bytes: bytes,
        *,
        dataset_key: str,
        source_symbol: str,
        provider: str = "twelve_data",
        payload_format: RawPayloadFormat = "json",
    ) -> RawObject:
        if not isinstance(raw_bytes, bytes):
            raise RawStorageUploadError("raw provider payload must be bytes")
        if not raw_bytes:
            raise RawStorageUploadError("raw provider payload must not be empty")
        if len(raw_bytes) > self._config.max_object_bytes:
            raise RawStorageUploadError("raw provider payload exceeds object size limit")
        if _DATASET_PATTERN.fullmatch(dataset_key) is None:
            raise RawStorageUploadError("dataset_key is not safe for raw object metadata")
        if _PROVIDER_PATTERN.fullmatch(provider) is None:
            raise RawStorageUploadError("provider is not safe for raw object metadata")
        normalized_symbol = source_symbol.strip()
        if _SYMBOL_PATTERN.fullmatch(normalized_symbol) is None:
            raise RawStorageUploadError("source_symbol is not safe for raw object metadata")
        if payload_format == "json":
            extension, content_type = "json", "application/json"
        elif payload_format == "csv_cp950":
            extension, content_type = "csv", "text/csv; charset=big5"
        elif payload_format == "csv_gzip":
            # A provider's UTF-8 CSV file, gzip compressed by the producer (FMP's
            # whole-market end-of-day file).
            extension, content_type = "csv.gz", "application/gzip"
        elif payload_format == "parquet":
            extension, content_type = "parquet", "application/vnd.apache.parquet"
        elif payload_format == "feather":
            # A provider's own Arrow IPC file, kept exactly as served.
            extension, content_type = "feather", "application/vnd.apache.arrow.file"
        elif payload_format == "feather_part":
            # A consecutive byte range of a provider's Arrow IPC file larger than one
            # object; only the parts joined in order are that file.
            extension, content_type = "feather.part", "application/octet-stream"
        elif payload_format == "html_gzip":
            # The exchange's HTML file, gzip compressed by the producer; not a
            # Content-Encoding, so the object's bytes are the gzip itself.
            extension, content_type = "htm.gz", "application/gzip"
        elif payload_format == "pdf_gzip":
            # A publisher's PDF or workbook, gzip compressed by the producer the same way.
            extension, content_type = "pdf.gz", "application/gzip"
        elif payload_format == "xlsx_gzip":
            extension, content_type = "xlsx.gz", "application/gzip"
        elif payload_format == "jsonl_gzip":
            # Fetcher's own archive of a closed provider-work journal (JSON lines).
            extension, content_type = "jsonl.gz", "application/gzip"
        else:
            raise RawStorageUploadError("raw provider payload format is unsupported")

        digest_bytes = hashlib.sha256(raw_bytes).digest()
        digest = digest_bytes.hex()
        symbol_digest = hashlib.sha256(normalized_symbol.encode("utf-8")).hexdigest()[:16]
        key = f"{provider}/{dataset_key}/{symbol_digest}/{digest}.{extension}"
        ref = f"r2://{self._config.account_id}/{self._config.bucket}/{key}"
        if len(ref) > _MAX_REF_LENGTH:
            raise RawStorageUploadError("raw object reference exceeds ingress contract limit")

        arguments: dict[str, Any] = {
            "Bucket": self._config.bucket,
            "Key": key,
            "Body": raw_bytes,
            "ContentLength": len(raw_bytes),
            "ContentType": content_type,
            "IfNoneMatch": "*",
            "ChecksumSHA256": base64.b64encode(digest_bytes).decode("ascii"),
            "Metadata": {
                "sha256": digest,
                "provider": provider,
                "dataset": dataset_key,
                "source-symbol": normalized_symbol,
            },
        }
        try:
            try:
                self._client.put_object(**arguments)
            except ClientError as exc:
                status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if status not in {409, 412}:
                    raise
                # A locked or concurrently created object is reusable only after
                # verifying its actual bytes. A conflict alone is not evidence.
                self._verify_existing(arguments)
        except RawStorageUploadError:
            raise
        except ClientError as exc:
            error = exc.response.get("Error", {})
            code = str(error.get("Code", ""))
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            retryable = (
                status == 429
                or (isinstance(status, int) and status >= 500)
                or code
                in {
                    "InternalError",
                    "RequestTimeout",
                    "ServiceUnavailable",
                    "SlowDown",
                    "Throttling",
                    "ThrottlingException",
                }
            )
            raise RawStorageUploadError(
                "raw provider payload upload failed",
                retryable=retryable,
            ) from exc
        except (NoCredentialsError, NoRegionError, PartialCredentialsError) as exc:
            raise RawStorageUploadError(
                "raw provider payload upload failed",
                retryable=False,
            ) from exc
        except BotoCoreError as exc:
            raise RawStorageUploadError(
                "raw provider payload upload failed",
                retryable=True,
            ) from exc
        except Exception as exc:
            raise RawStorageUploadError("raw provider payload upload failed") from exc
        return RawObject(ref=ref, sha256=digest, size_bytes=len(raw_bytes))

    def _verify_existing(self, expected: dict[str, Any]) -> None:
        try:
            response = self._client.get_object(Bucket=expected["Bucket"], Key=expected["Key"])
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "NotFound", "404"}:
                raise RawStorageUploadError(
                    "raw object disappeared after conditional upload", retryable=True
                ) from exc
            raise
        body = response["Body"]
        try:
            if (
                response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200
                or response.get("ContentLength") != expected["ContentLength"]
                or response.get("ContentType") != expected["ContentType"]
                or response.get("ContentEncoding") not in {None, "identity"}
                or response.get("Metadata") != expected["Metadata"]
            ):
                raise RawStorageUploadError("existing raw object metadata differs")
            actual = body.read(expected["ContentLength"] + 1)
            if actual != expected["Body"]:
                raise RawStorageUploadError("existing raw object bytes differ")
        finally:
            body.close()


def attach_raw_object(
    request: dict[str, Any],
    raw_object: RawObject,
    *,
    preserve_identity: bool = False,
) -> None:
    """Attach the credential-free immutable reference to an ingress batch."""
    attach_raw_provenance(
        request,
        source_raw_ref=raw_object.ref,
        source_raw_sha256=raw_object.sha256,
        preserve_identity=preserve_identity,
    )


def attach_raw_provenance(
    request: dict[str, Any],
    *,
    source_raw_ref: str | None,
    source_raw_sha256: str | None,
    preserve_identity: bool = False,
) -> None:
    """Attach an all-or-none provenance pair and derive a collision-safe identity."""
    if (source_raw_ref is None) != (source_raw_sha256 is None):
        raise RawStorageUploadError("raw object reference and checksum must be supplied together")
    if source_raw_ref is None or source_raw_sha256 is None:
        raise RawStorageUploadError("raw object provenance must not be empty")
    if _SHA256_PATTERN.fullmatch(source_raw_sha256) is None:
        raise RawStorageUploadError("raw object checksum must be lowercase SHA-256")
    if not _valid_r2_ref(source_raw_ref):
        raise RawStorageUploadError("raw object reference must be a bounded R2 URI")
    payload = request.get("payload")
    batch = payload.get("batch") if isinstance(payload, dict) else None
    if not isinstance(batch, dict):
        raise RawStorageUploadError("validated request is missing batch metadata")
    base_idempotency_key = request.get("idempotency_key")
    if not isinstance(base_idempotency_key, str) or not base_idempotency_key:
        raise RawStorageUploadError("validated request is missing idempotency identity")
    dataset_key = request.get("dataset_key")
    if not isinstance(dataset_key, str):
        raise RawStorageUploadError("validated request is missing dataset identity")
    provider = request.get("source", "twelve_data")
    if not isinstance(provider, str) or _PROVIDER_PATTERN.fullmatch(provider) is None:
        raise RawStorageUploadError("validated request is missing provider identity")
    if preserve_identity and (
        request.get("schema_id") != "market_minute"
        or request.get("schema_version") != 1
        or dataset_key not in {"tw_equity_minute", "tw_etf_minute"}
    ):
        raise RawStorageUploadError("identity preservation is restricted to market_minute.v1")
    batch["source_raw_ref"] = source_raw_ref
    batch["source_raw_sha256"] = source_raw_sha256
    if not preserve_identity:
        identity = hashlib.sha256(
            (base_idempotency_key + "\n" + source_raw_ref + "\n" + source_raw_sha256).encode(
                "utf-8"
            )
        ).hexdigest()
        request["request_key"] = f"{provider}:{dataset_key}:{identity[:32]}"
        request["idempotency_key"] = f"{provider}:{identity}"


def require_raw_provenance(request: dict[str, Any]) -> None:
    """Reject persisted delivery state without a complete immutable raw pair."""
    payload = request.get("payload")
    batch = payload.get("batch") if isinstance(payload, dict) else None
    if not isinstance(batch, dict):
        raise RawStorageUploadError("validated request is missing batch metadata")
    ref = batch.get("source_raw_ref")
    sha256 = batch.get("source_raw_sha256")
    if not isinstance(ref, str) or not isinstance(sha256, str):
        raise RawStorageUploadError("prepared request is missing raw provenance")
    if not _valid_r2_ref(ref):
        raise RawStorageUploadError("prepared request raw reference is invalid")
    if _SHA256_PATTERN.fullmatch(sha256) is None:
        raise RawStorageUploadError("prepared request raw checksum is invalid")


def _positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    if not raw.isascii() or not raw.isdigit():
        raise RawStorageConfigError(f"{name} must be a positive integer")
    value = int(raw)
    if value <= 0:
        raise RawStorageConfigError(f"{name} must be a positive integer")
    return value


def _valid_r2_ref(value: str) -> bool:
    if len(value) > _MAX_REF_LENGTH:
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme != "r2"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.query
        or parsed.fragment
        or parsed.hostname != parsed.netloc
        or _ACCOUNT_ID_PATTERN.fullmatch(parsed.netloc) is None
    ):
        return False
    path = parsed.path.removeprefix("/")
    bucket, separator, key = path.partition("/")
    return (
        bool(separator)
        and _valid_bucket_name(bucket)
        and bool(key)
        and "%" not in key
        and "\\" not in key
        and "//" not in key
        and all(segment not in {"", ".", ".."} for segment in key.split("/"))
    )


def _valid_bucket_name(value: str) -> bool:
    if _BUCKET_PATTERN.fullmatch(value) is None or ".." in value or ".-" in value or "-." in value:
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return True
    return False
