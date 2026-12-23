from __future__ import annotations

import base64
import gzip
import hashlib
import io
from copy import deepcopy
from typing import Any

import pytest
from botocore.exceptions import ClientError, NoCredentialsError, ReadTimeoutError

from findb_fetcher.raw_storage import (
    R2RawPayloadStore,
    RawObject,
    RawStorageConfig,
    RawStorageConfigError,
    RawStorageUploadError,
    attach_raw_object,
    attach_raw_provenance,
)

RAW_BYTES = b'{\n  "status": "ok", "values": []\n}\n'
ACCOUNT_ID = "a" * 32
ACCESS_KEY_ID = "r2-access-key"
SECRET_ACCESS_KEY = "r2-secret-key"


class FakeR2:
    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure
        self.calls: list[dict[str, Any]] = []

    def put_object(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        if self.failure:
            raise self.failure


def _config(**overrides: Any) -> RawStorageConfig:
    values: dict[str, Any] = {
        "account_id": ACCOUNT_ID,
        "bucket": "findb-fetcher-raw-prod",
        "access_key_id": ACCESS_KEY_ID,
        "secret_access_key": SECRET_ACCESS_KEY,
    }
    values.update(overrides)
    return RawStorageConfig(**values)


def _request() -> dict[str, Any]:
    return {
        "dataset_key": "us_equity_eod",
        "request_key": "twelve_data:us_equity_eod:" + "a" * 32,
        "idempotency_key": "twelve_data:" + "a" * 64,
        "payload": {"batch": {}, "data": []},
    }


def test_r2_store_uploads_exact_bytes_with_deterministic_metadata() -> None:
    client = FakeR2()
    store = R2RawPayloadStore(
        _config(),
        client=client,
    )

    first = store.persist(RAW_BYTES, dataset_key="us_equity_eod", source_symbol="AAPL")
    second = store.persist(RAW_BYTES, dataset_key="us_equity_eod", source_symbol="AAPL")

    digest_bytes = hashlib.sha256(RAW_BYTES).digest()
    digest = digest_bytes.hex()
    assert first == second
    assert first.sha256 == digest
    assert first.size_bytes == len(RAW_BYTES)
    assert first.ref.startswith(
        f"r2://{ACCOUNT_ID}/findb-fetcher-raw-prod/twelve_data/us_equity_eod/"
    )
    assert all(token not in first.ref for token in ("?", "#", "@"))
    assert client.calls[0]["Body"] == RAW_BYTES
    assert client.calls[0]["IfNoneMatch"] == "*"
    assert client.calls[0]["ContentLength"] == len(RAW_BYTES)
    assert client.calls[0]["ContentType"] == "application/json"
    assert client.calls[0]["ChecksumSHA256"] == base64.b64encode(digest_bytes).decode("ascii")
    assert client.calls[0]["Metadata"] == {
        "sha256": digest,
        "provider": "twelve_data",
        "dataset": "us_equity_eod",
        "source-symbol": "AAPL",
    }
    assert "ServerSideEncryption" not in client.calls[0]
    assert "SSEKMSKeyId" not in client.calls[0]
    assert client.calls[0]["Key"] == client.calls[1]["Key"]
    assert client.calls[0]["Key"].endswith(".json")


def test_r2_store_labels_cp950_csv_without_changing_exact_bytes() -> None:
    raw = "交易日期,契約\n2026/10/01,TX\n".encode("cp950")
    client = FakeR2()

    stored = R2RawPayloadStore(_config(), client=client).persist(
        raw,
        dataset_key="tw_futures_eod",
        source_symbol="TX",
        provider="taifex",
        payload_format="csv_cp950",
    )

    assert client.calls[0]["Body"] == raw
    assert client.calls[0]["ContentType"] == "text/csv; charset=big5"
    assert client.calls[0]["Key"].endswith(".csv")
    assert stored.sha256 == hashlib.sha256(raw).hexdigest()


def test_r2_store_keeps_a_gzip_report_as_an_object_not_a_content_encoding() -> None:
    raw = gzip.compress(b"<html><pre>DAILY QUOTATIONS</pre></html>", mtime=0)
    client = FakeR2()

    stored = R2RawPayloadStore(_config(), client=client).persist(
        raw,
        dataset_key="hk_equity_official_eod",
        source_symbol="daily_quotation_main",
        provider="hkex",
        payload_format="html_gzip",
    )

    assert client.calls[0]["Body"] == raw
    assert client.calls[0]["ContentType"] == "application/gzip"
    assert "ContentEncoding" not in client.calls[0]
    assert client.calls[0]["Key"].endswith(f"/{hashlib.sha256(raw).hexdigest()}.htm.gz")
    assert stored.sha256 == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize(
    ("payload_format", "extension"),
    [("pdf_gzip", "pdf.gz"), ("xlsx_gzip", "xlsx.gz"), ("jsonl_gzip", "jsonl.gz")],
)
def test_r2_store_keeps_a_gzip_publisher_document_by_its_kind(payload_format, extension) -> None:
    raw = gzip.compress(b"%PDF-1.4 document", mtime=0)
    client = FakeR2()

    R2RawPayloadStore(_config(), client=client).persist(
        raw,
        dataset_key="hk_index_constituents",
        source_symbol="constituent_report_hsci",
        provider="hkex",
        payload_format=payload_format,
    )

    assert client.calls[0]["ContentType"] == "application/gzip"
    assert "ContentEncoding" not in client.calls[0]
    assert client.calls[0]["Key"].endswith(f"/{hashlib.sha256(raw).hexdigest()}.{extension}")


def test_r2_store_keeps_a_part_of_a_provider_file_as_opaque_bytes() -> None:
    raw = b"ARROW1 first bytes of a larger file"
    client = FakeR2()

    stored = R2RawPayloadStore(_config(), client=client).persist(
        raw,
        dataset_key="tw_market_panel_early",
        source_symbol="broker_transactions",
        provider="finlab",
        payload_format="feather_part",
    )

    # A part alone is not an Arrow file, so it is not labelled as one.
    assert client.calls[0]["ContentType"] == "application/octet-stream"
    assert client.calls[0]["Key"].endswith(f"/{hashlib.sha256(raw).hexdigest()}.feather.part")
    assert stored.size_bytes == len(raw)


@pytest.mark.parametrize(("symbol", "accepted"), [("^GSPC", True), ("GS^PC", False), ("^", False)])
def test_r2_store_accepts_only_a_leading_index_caret(symbol: str, accepted: bool) -> None:
    client = FakeR2()
    store = R2RawPayloadStore(_config(), client=client)
    if not accepted:
        with pytest.raises(RawStorageUploadError, match="source_symbol is not safe"):
            store.persist(RAW_BYTES, dataset_key="us_index_eod", source_symbol=symbol)
        return
    store.persist(RAW_BYTES, dataset_key="us_index_eod", source_symbol=symbol, provider="fmp")
    # The key carries a digest of the symbol; only the metadata spells it.
    assert "^" not in client.calls[0]["Key"]
    assert client.calls[0]["Metadata"]["source-symbol"] == symbol


def test_r2_store_rejects_unknown_payload_format() -> None:
    with pytest.raises(RawStorageUploadError, match="format is unsupported"):
        R2RawPayloadStore(_config(), client=FakeR2()).persist(
            RAW_BYTES,
            dataset_key="us_equity_eod",
            source_symbol="AAPL",
            payload_format="xml",  # type: ignore[arg-type]
        )


class ExistingR2(FakeR2):
    def __init__(self, status: int, **overrides: Any) -> None:
        super().__init__(ClientError({"ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject"))
        self.body = io.BytesIO(RAW_BYTES)
        self.overrides = overrides
        self.reads: list[dict[str, Any]] = []

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        self.reads.append(kwargs)
        return {
            "Body": self.body,
            "ResponseMetadata": {"HTTPStatusCode": 200},
            "ContentLength": len(RAW_BYTES),
            "ContentType": self.calls[0]["ContentType"],
            "Metadata": self.calls[0]["Metadata"],
            **self.overrides,
        }


@pytest.mark.parametrize("status", [409, 412])
def test_locked_or_concurrent_object_requires_exact_readback(status: int) -> None:
    client = ExistingR2(status)
    stored = R2RawPayloadStore(_config(), client=client).persist(
        RAW_BYTES, dataset_key="us_equity_eod", source_symbol="AAPL"
    )
    assert stored.sha256 == hashlib.sha256(RAW_BYTES).hexdigest()
    assert client.reads == [{"Bucket": client.calls[0]["Bucket"], "Key": client.calls[0]["Key"]}]
    assert client.body.closed
    assert len(client.calls) == 1


def test_existing_csv_object_with_wrong_content_type_fails_closed() -> None:
    client = ExistingR2(412, ContentType="application/json")

    with pytest.raises(RawStorageUploadError, match="metadata differs"):
        R2RawPayloadStore(_config(), client=client).persist(
            RAW_BYTES,
            dataset_key="tw_futures_eod",
            source_symbol="TX",
            provider="taifex",
            payload_format="csv_cp950",
        )


@pytest.mark.parametrize(
    "override",
    [
        {"ContentLength": len(RAW_BYTES) + 1},
        {"ContentType": "text/plain"},
        {"ContentEncoding": "gzip"},
        {"Metadata": {"provider": "finlab"}},
        {"ResponseMetadata": {"HTTPStatusCode": 206}},
    ],
)
def test_conflict_metadata_mismatch_fails_closed_and_closes_body(override: dict[str, Any]) -> None:
    client = ExistingR2(412, **override)
    with pytest.raises(RawStorageUploadError, match="metadata differs") as error:
        R2RawPayloadStore(_config(), client=client).persist(
            RAW_BYTES, dataset_key="us_equity_eod", source_symbol="AAPL"
        )
    assert not error.value.retryable
    assert client.body.closed


@pytest.mark.parametrize("actual", [b"different", RAW_BYTES[:-1], RAW_BYTES + b"extra"])
def test_conflict_body_must_match_even_with_matching_metadata(actual: bytes) -> None:
    client = ExistingR2(409)
    client.body = io.BytesIO(actual)
    with pytest.raises(RawStorageUploadError, match="bytes differ"):
        R2RawPayloadStore(_config(), client=client).persist(
            RAW_BYTES, dataset_key="us_equity_eod", source_symbol="AAPL"
        )
    assert client.body.closed


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [(404, "NoSuchKey", True), (403, "AccessDenied", False), (503, "SlowDown", True)],
)
def test_conflict_read_failure_is_not_success(status: int, code: str, retryable: bool) -> None:
    class FailedRead(ExistingR2):
        def get_object(self, **kwargs: Any) -> dict[str, Any]:
            raise ClientError(
                {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}},
                "GetObject",
            )

    with pytest.raises(RawStorageUploadError) as error:
        R2RawPayloadStore(_config(), client=FailedRead(412)).persist(
            RAW_BYTES, dataset_key="us_equity_eod", source_symbol="AAPL"
        )
    assert error.value.retryable is retryable


def test_conflict_stream_read_is_bounded_and_closed_on_timeout() -> None:
    class TimedOutBody(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            assert size == len(RAW_BYTES) + 1
            raise ReadTimeoutError(endpoint_url="https://example.invalid")

    client = ExistingR2(412)
    client.body = TimedOutBody()
    with pytest.raises(RawStorageUploadError) as error:
        R2RawPayloadStore(_config(), client=client).persist(
            RAW_BYTES, dataset_key="us_equity_eod", source_symbol="AAPL"
        )
    assert error.value.retryable
    assert client.body.closed


def test_r2_store_builds_only_the_account_scoped_cloudflare_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_client(service_name: str, **kwargs: Any) -> FakeR2:
        captured["service_name"] = service_name
        captured.update(kwargs)
        return FakeR2()

    monkeypatch.setattr("boto3.client", fake_client)
    config = _config(session_token="short-lived-token")

    R2RawPayloadStore(config)

    assert captured["service_name"] == "s3"
    assert captured["endpoint_url"] == (f"https://{ACCOUNT_ID}.r2.cloudflarestorage.com")
    assert captured["aws_access_key_id"] == ACCESS_KEY_ID
    assert captured["aws_secret_access_key"] == SECRET_ACCESS_KEY
    assert captured["aws_session_token"] == "short-lived-token"
    assert captured["region_name"] == "auto"
    assert ACCESS_KEY_ID not in repr(config)
    assert SECRET_ACCESS_KEY not in repr(config)


def test_r2_store_key_is_collision_safe_for_content_and_symbol() -> None:
    client = FakeR2()
    store = R2RawPayloadStore(_config(), client=client)

    first = store.persist(RAW_BYTES, dataset_key="us_equity_eod", source_symbol="AAPL")
    changed_content = store.persist(
        RAW_BYTES + b" ", dataset_key="us_equity_eod", source_symbol="AAPL"
    )
    changed_symbol = store.persist(RAW_BYTES, dataset_key="us_equity_eod", source_symbol="MSFT")

    assert len({first.ref, changed_content.ref, changed_symbol.ref}) == 3


def test_r2_store_uses_explicit_provider_for_key_and_metadata() -> None:
    client = FakeR2()
    store = R2RawPayloadStore(_config(), client=client)

    raw_object = store.persist(
        RAW_BYTES,
        dataset_key="tw_equity_eod",
        source_symbol="dataset_bundle",
        provider="finlab",
    )

    assert "/finlab/tw_equity_eod/" in raw_object.ref
    assert client.calls[0]["Metadata"]["provider"] == "finlab"
    assert client.calls[0]["Metadata"]["dataset"] == "tw_equity_eod"


def test_r2_store_enforces_object_bound_and_wraps_client_failures() -> None:
    bounded = R2RawPayloadStore(
        _config(max_object_bytes=4),
        client=FakeR2(),
    )
    with pytest.raises(RawStorageUploadError, match="size limit"):
        bounded.persist(b"12345", dataset_key="us_equity_eod", source_symbol="AAPL")

    failed = R2RawPayloadStore(
        _config(),
        client=FakeR2(RuntimeError("secret provider detail")),
    )
    with pytest.raises(RawStorageUploadError, match="upload failed"):
        failed.persist(RAW_BYTES, dataset_key="us_equity_eod", source_symbol="AAPL")


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (503, "ServiceUnavailable", True),
        (429, "SlowDown", True),
        (403, "AccessDenied", False),
        (404, "NoSuchBucket", False),
    ],
)
def test_r2_store_classifies_retryable_failures_safely(
    status: int,
    code: str,
    retryable: bool,
) -> None:
    failure = ClientError(
        {
            "Error": {"Code": code, "Message": "provider-secret-detail"},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "PutObject",
    )
    store = R2RawPayloadStore(
        _config(),
        client=FakeR2(failure),
    )

    with pytest.raises(RawStorageUploadError) as error:
        store.persist(RAW_BYTES, dataset_key="us_equity_eod", source_symbol="AAPL")

    assert error.value.retryable is retryable
    assert "provider-secret-detail" not in str(error.value)


def test_r2_store_treats_missing_runtime_credentials_as_terminal() -> None:
    store = R2RawPayloadStore(
        _config(),
        client=FakeR2(NoCredentialsError()),
    )

    with pytest.raises(RawStorageUploadError) as error:
        store.persist(RAW_BYTES, dataset_key="us_equity_eod", source_symbol="AAPL")

    assert not error.value.retryable


@pytest.mark.parametrize(
    "kwargs",
    [
        {"account_id": "not-an-account"},
        {"bucket": "192.168.1.1"},
        {"bucket": "Invalid_Bucket"},
        {"access_key_id": ""},
        {"secret_access_key": ""},
    ],
)
def test_raw_storage_config_rejects_unsafe_values(kwargs: dict[str, Any]) -> None:
    with pytest.raises(RawStorageConfigError):
        _config(**kwargs)


def test_raw_storage_config_reads_r2_credentials_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLOUDFLARE_R2_ACCOUNT_ID", ACCOUNT_ID)
    monkeypatch.setenv("CLOUDFLARE_R2_RAW_BUCKET", "findb-fetcher-raw-prod")
    monkeypatch.setenv("CLOUDFLARE_R2_RAW_ACCESS_KEY_ID", ACCESS_KEY_ID)
    monkeypatch.setenv("CLOUDFLARE_R2_RAW_SECRET_ACCESS_KEY", SECRET_ACCESS_KEY)
    monkeypatch.setenv("CLOUDFLARE_R2_RAW_SESSION_TOKEN", "short-lived-token")
    monkeypatch.delenv("CLOUDFLARE_R2_BUCKET", raising=False)

    config = RawStorageConfig.from_env()

    assert config.account_id == ACCOUNT_ID
    assert config.bucket == "findb-fetcher-raw-prod"
    assert config.access_key_id == ACCESS_KEY_ID
    assert config.secret_access_key == SECRET_ACCESS_KEY
    assert config.session_token == "short-lived-token"


def test_raw_storage_config_does_not_accept_legacy_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLOUDFLARE_R2_ACCOUNT_ID", ACCOUNT_ID)
    monkeypatch.setenv("CLOUDFLARE_R2_BUCKET", "findb-fetcher-raw")
    monkeypatch.setenv("CLOUDFLARE_R2_RAW_ACCESS_KEY_ID", ACCESS_KEY_ID)
    monkeypatch.setenv("CLOUDFLARE_R2_RAW_SECRET_ACCESS_KEY", SECRET_ACCESS_KEY)
    monkeypatch.delenv("CLOUDFLARE_R2_RAW_BUCKET", raising=False)

    with pytest.raises(RawStorageConfigError, match="R2 raw bucket"):
        RawStorageConfig.from_env()


def test_attach_provenance_is_all_or_none_and_changes_request_identity() -> None:
    digest = hashlib.sha256(RAW_BYTES).hexdigest()
    raw_object = RawObject(
        ref=f"r2://{ACCOUNT_ID}/findb-fetcher-raw/{digest}.json",
        sha256=digest,
        size_bytes=len(RAW_BYTES),
    )
    first = _request()
    same = deepcopy(first)
    changed = deepcopy(first)

    attach_raw_object(first, raw_object)
    attach_raw_object(same, raw_object)
    attach_raw_object(
        changed,
        RawObject(
            ref=f"r2://{ACCOUNT_ID}/findb-fetcher-raw/{'b' * 64}.json",
            sha256="b" * 64,
            size_bytes=1,
        ),
    )

    assert first["payload"]["batch"] == {
        "source_raw_ref": raw_object.ref,
        "source_raw_sha256": digest,
    }
    assert first["idempotency_key"] == same["idempotency_key"]
    assert first["request_key"] == same["request_key"]
    assert first["idempotency_key"] != changed["idempotency_key"]
    preserved = _request()
    preserved.update(
        dataset_key="tw_equity_minute",
        schema_id="market_minute",
        schema_version=1,
        request_key="mmr:" + "c" * 64,
        idempotency_key="mms:" + "c" * 64,
    )
    original_identity = (preserved["request_key"], preserved["idempotency_key"])
    attach_raw_object(preserved, raw_object, preserve_identity=True)
    assert (preserved["request_key"], preserved["idempotency_key"]) == original_identity
    assert preserved["payload"]["batch"]["source_raw_ref"] == raw_object.ref
    with pytest.raises(RawStorageUploadError, match="supplied together"):
        attach_raw_provenance(_request(), source_raw_ref=raw_object.ref, source_raw_sha256=None)
    with pytest.raises(RawStorageUploadError, match="supplied together"):
        attach_raw_provenance(_request(), source_raw_ref=None, source_raw_sha256=digest)


def test_attach_provenance_uses_request_source_without_partial_mutation() -> None:
    digest = hashlib.sha256(RAW_BYTES).hexdigest()
    request = _request()
    request["source"] = "finlab"

    attach_raw_provenance(
        request,
        source_raw_ref=f"r2://{ACCOUNT_ID}/findb-fetcher-raw/{digest}.json",
        source_raw_sha256=digest,
    )

    assert request["request_key"].startswith("finlab:us_equity_eod:")
    assert request["idempotency_key"].startswith("finlab:")

    invalid = _request()
    invalid["source"] = "FinLab"
    with pytest.raises(RawStorageUploadError, match="provider identity"):
        attach_raw_provenance(
            invalid,
            source_raw_ref=f"r2://{ACCOUNT_ID}/findb-fetcher-raw/{digest}.json",
            source_raw_sha256=digest,
        )
    assert invalid["payload"]["batch"] == {}


@pytest.mark.parametrize(
    "ref",
    [
        f"r2://user@{ACCOUNT_ID}/findb-fetcher-raw/a.json",
        f"r2://{ACCOUNT_ID}",
        f"r2://{ACCOUNT_ID}/findb-fetcher-raw/../private.json",
        f"r2://{ACCOUNT_ID}/findb-fetcher-raw/a.json?credential=secret",
        "r2://not-an-account/findb-fetcher-raw/a.json",
        "https://findb-fetcher-raw/a.json",
    ],
)
def test_attach_provenance_rejects_unsafe_r2_references(ref: str) -> None:
    with pytest.raises(RawStorageUploadError, match="bounded R2 URI"):
        attach_raw_provenance(
            _request(),
            source_raw_ref=ref,
            source_raw_sha256="a" * 64,
        )


def test_single_dispatch_store_disables_hidden_sdk_retries(monkeypatch):
    from botocore.awsrequest import AWSResponse

    class ResponseBody(io.BytesIO):
        def stream(self, amt=None, decode_content=False):
            yield self.read()

    store = R2RawPayloadStore(_config(), total_max_attempts=1)
    assert store._client.meta.config.retries["total_max_attempts"] == 1
    calls = []

    def respond(request):
        calls.append(request)
        raw = b"<Error><Code>ServiceUnavailable</Code><Message>temporary</Message></Error>"
        return AWSResponse(request.url, 503, {"Content-Length": str(len(raw))}, ResponseBody(raw))

    monkeypatch.setattr(store._client._endpoint.http_session, "send", respond)
    with pytest.raises(RawStorageUploadError) as failure:
        store.persist(
            RAW_BYTES, dataset_key="tw_futures_eod", source_symbol="TX", provider="taifex"
        )
    assert failure.value.retryable and len(calls) == 1
    store._client.close()


def test_r2_store_keeps_a_parquet_object_under_its_own_type_and_extension() -> None:
    client = FakeR2()
    raw = b"PAR1 provider partition PAR1"

    stored = R2RawPayloadStore(_config(), client=client).persist(
        raw,
        dataset_key="tw_equity_bar_1m",
        source_symbol="2330",
        provider="finlab",
        payload_format="parquet",
    )

    assert client.calls[0]["Body"] == raw
    assert client.calls[0]["ContentType"] == "application/vnd.apache.parquet"
    assert client.calls[0]["Key"].startswith("finlab/tw_equity_bar_1m/")
    assert client.calls[0]["Key"].endswith(f"/{hashlib.sha256(raw).hexdigest()}.parquet")
    assert stored.sha256 == hashlib.sha256(raw).hexdigest()


def test_r2_store_keeps_a_provider_arrow_file_exactly_as_served() -> None:
    client = FakeR2()
    raw = b"ARROW1 provider differential ARROW1"

    stored = R2RawPayloadStore(_config(), client=client).persist(
        raw,
        dataset_key="tw_market_panel_late",
        source_symbol="margin_transactions",
        provider="finlab",
        payload_format="feather",
    )

    assert client.calls[0]["Body"] == raw
    assert client.calls[0]["ContentType"] == "application/vnd.apache.arrow.file"
    assert client.calls[0]["Key"].startswith("finlab/tw_market_panel_late/")
    assert client.calls[0]["Key"].endswith(f"/{hashlib.sha256(raw).hexdigest()}.feather")
    assert stored.sha256 == hashlib.sha256(raw).hexdigest()


def test_r2_store_reports_its_object_size_limit() -> None:
    assert R2RawPayloadStore(_config(), client=FakeR2()).max_object_bytes == (
        _config().max_object_bytes
    )
