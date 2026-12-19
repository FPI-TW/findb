import hashlib
import ssl
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from findb_fetcher import measure_source
from findb_fetcher.client import SourceAPIClient
from findb_fetcher.config import ConfigError, FetcherConfig
from findb_fetcher.contracts import ContractRegistry
from findb_fetcher.full_market_client import (
    FullMarketProtocolError,
    FullMarketSourceClient,
    check_private_source,
)
from findb_fetcher.historical_backfill import HistoricalControlClient
from findb_fetcher.scheduler_control import SchedulerControlClient
from findb_fetcher.source_http import source_http_client

PUBLIC = "https://findb-staging.tingfong.com"
PRIVATE = PUBLIC + ":8443"
CONFIG = FetcherConfig(PRIVATE, "test-key", source_private_ip="172.31.1.8")


@pytest.fixture(autouse=True)
def staging(monkeypatch):
    monkeypatch.delenv("DEPLOYMENT_TARGET", raising=False)
    monkeypatch.setenv("APP_ENVIRONMENT", "staging")


@pytest.mark.parametrize("ip", ["", "172.31.1.1/32", "127.0.0.1", "10.20.0.1", "8.8.8.8"])
def test_all_source_clients_require_private_target(ip):
    config = replace(CONFIG, source_private_ip=ip)
    registry = ContractRegistry(Path(__file__).resolve().parents[2] / "contracts")
    for create in (
        lambda: SourceAPIClient(config, registry),
        lambda: FullMarketSourceClient(config),
        lambda: SchedulerControlClient(config, "fmp"),
        lambda: HistoricalControlClient(config),
    ):
        with pytest.raises(ConfigError, match="FETCHER_SOURCE_PRIVATE_IP"):
            create()


def test_private_tls_only_trusts_origin_roots(monkeypatch):
    contexts = []
    original = httpx.HTTPTransport.__init__

    def capture(self, **kwargs):
        contexts.append(kwargs["verify"])
        original(self, **kwargs)

    monkeypatch.setattr(httpx.HTTPTransport, "__init__", capture)
    with source_http_client(CONFIG):
        pass
    (context,) = contexts
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert {hashlib.sha256(cert).hexdigest() for cert in context.get_ca_certs(True)} == {
        "d3c7e85c91707fc0a12abc5d88266747aa4fa8e7b162f633ffb3c9d989947620",
        "aa63697a22764b67b2134ce14cb5690ea336940b93986113f49545917832d80d",
    }


@pytest.mark.parametrize(
    ("environment", "host", "ip"),
    [
        ("staging", "findb-staging.tingfong.com", "172.31.0.7"),
        ("production", "findb.tingfong.com", "10.20.0.9"),
    ],
)
def test_private_transport_keeps_logical_origin_and_public_rollback(
    monkeypatch, environment, host, ip
):
    monkeypatch.setenv("APP_ENVIRONMENT", environment)
    monkeypatch.setenv("HTTPS_PROXY", "http://localhost:1")
    requests = []

    def handle(self, request):
        requests.append(request)
        return httpx.Response(200)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    url = f"https://{host}:8443"
    config = replace(CONFIG, source_api_url=url, source_private_ip=ip)
    with source_http_client(config) as client:
        response = client.post(
            url + "/api/v1/source/ingest", content=b"payload", headers={"X-API-Key": "test-key"}
        )
        assert response.request.url.host == host
        with pytest.raises(ConfigError):
            client.get("https://other.test:8443")
    (request,) = requests
    assert request.read() == b"payload"
    assert request.headers["X-API-Key"] == "test-key"
    assert request.url.host == ip and request.url.port == 8443
    assert request.headers["Host"] == host + ":8443"
    assert request.extensions["sni_hostname"] == host
    with source_http_client(replace(config, source_api_url=f"https://{host}")) as client:
        client.get(f"https://{host}/api/v1/source/ingest")
    assert requests[1].url.host == host and "sni_hostname" not in requests[1].extensions


def test_preflight_rejects_wrong_origin_or_scope(monkeypatch):
    with pytest.raises(ConfigError):
        source_http_client(replace(CONFIG, source_api_url="https://findb.tingfong.com:8443"))
    monkeypatch.setattr(
        FullMarketSourceClient,
        "execution_config",
        lambda self: {"provider": "fmp", "environment": "production"},
    )
    with pytest.raises(FullMarketProtocolError):
        check_private_source(CONFIG, "fmp")
    check_private_source(replace(CONFIG, source_api_url=PUBLIC), "fmp")


def test_measurement_reuses_clients_and_excludes_warmup(monkeypatch):
    calls = []
    now = 0.0

    def get(client):
        nonlocal now
        calls.append(client)
        now += (
            1 if len(calls) <= 10 else (0.015 if client.config.source_api_url == PUBLIC else 0.003)
        )
        return {"provider": "fmp", "environment": "staging", "schedule_digest": "a" * 64}

    monkeypatch.setattr(FullMarketSourceClient, "execution_config", get)
    monkeypatch.setattr(measure_source.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(measure_source.time, "perf_counter", lambda: now)
    result = measure_source.measure(CONFIG)
    assert len(set(calls)) == 2 and len(calls) == 210
    assert result["p50_saved_ms"] == pytest.approx(12)
    assert result["met_threshold"]
    assert result["private"]["p99_ms"] == pytest.approx(3)
    monkeypatch.setenv("APP_ENVIRONMENT", "production")
    with pytest.raises(ConfigError):
        measure_source.measure(CONFIG)


def test_measurement_aborts_without_leaking_errors(monkeypatch, capsys):
    def fail(self):
        raise FullMarketProtocolError(self.config.source_client_key)

    monkeypatch.setattr(FullMarketSourceClient, "execution_config", fail)
    monkeypatch.setattr(measure_source.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(FetcherConfig, "from_env", lambda: CONFIG)
    assert measure_source.main() == 1
    assert CONFIG.source_client_key not in capsys.readouterr().out


def test_measurement_refuses_different_schedules(monkeypatch):
    def snapshot(client):
        digest = "a" if client.config.source_api_url == PUBLIC else "b"
        return {"provider": "fmp", "environment": "staging", "schedule_digest": digest * 64}

    monkeypatch.setattr(FullMarketSourceClient, "execution_config", snapshot)
    monkeypatch.setattr(measure_source.time, "sleep", lambda seconds: None)
    with pytest.raises(FullMarketProtocolError):
        measure_source.measure(CONFIG)


def test_env_configuration_uses_private_ip_only_on_8443(monkeypatch):
    monkeypatch.setenv("SOURCE_CLIENT_KEY", "test-key")
    monkeypatch.setenv("SOURCE_API_URL", PRIVATE)
    monkeypatch.delenv("FETCHER_SOURCE_PRIVATE_IP", raising=False)
    with pytest.raises(ConfigError):
        source_http_client(FetcherConfig.from_env())
    monkeypatch.setenv("FETCHER_SOURCE_PRIVATE_IP", "172.31.0.7")
    with source_http_client(FetcherConfig.from_env()) as client:
        assert not client.trust_env
    monkeypatch.setenv("SOURCE_API_URL", PUBLIC)
    with source_http_client(FetcherConfig.from_env()) as client:
        assert client.trust_env


@pytest.mark.parametrize(
    ("environment", "provider", "blockers", "valid"),
    [
        ("staging", "twelve_data", ["full_market_baseline_missing"], True),
        ("production", "twelve_data", [], False),
        ("staging", "fmp", [], False),
        ("staging", "twelve_data", ["full_market_source_binding_invalid"], False),
    ],
)
def test_historical_only_preflight_checks_identity_without_a_daily_schedule(
    monkeypatch, environment, provider, blockers, valid
):
    def handle(self, request):
        assert request.method == "GET"
        assert (
            request.url.raw_path == b"/api/v1/source/full-market/authorization?consumer=full_market"
        )
        assert request.url.host == CONFIG.source_private_ip
        assert request.headers["X-API-Key"] == CONFIG.source_client_key
        return httpx.Response(
            200,
            json={
                "environment": environment,
                "provider": provider,
                "acquisition_allowed": False,
                "acquisition_blockers": blockers,
            },
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    if valid:
        check_private_source(CONFIG, "twelve_data")
    else:
        with pytest.raises(FullMarketProtocolError):
            check_private_source(CONFIG, "twelve_data")


def test_private_authorization_preserves_header_trace_and_provider_boundary(monkeypatch):
    from datetime import datetime, timezone

    from findb_fetcher.full_market_state import QuotaBlockedError
    from findb_fetcher.http_boundary import prepare_transport

    def handle(self, request):
        checked_at = datetime.now(timezone.utc).isoformat()
        headers = httpx.Headers({"X-FinDB-Acquisition-Checked-At": checked_at})
        request.extensions["trace"](
            "http11.receive_response_headers.complete",
            {"return_value": (b"HTTP/1.1", 200, b"OK", headers.raw)},
        )
        return httpx.Response(
            200,
            headers=headers,
            json={
                "provider": "fmp",
                "acquisition_allowed": True,
                "checked_at": checked_at,
                "max_age_seconds": 5,
            },
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    with FullMarketSourceClient(CONFIG) as source:
        with pytest.raises(QuotaBlockedError):
            prepare_transport(source.client, PRIVATE)
        result = source.authorization(
            "GET", "full-market/authorization", expected={"provider": "fmp"}
        )
        assert result.provider == "fmp"

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *_: httpx.Response(200))
        with pytest.raises(FullMarketProtocolError, match="header origin evidence"):
            source.authorization("GET", "full-market/authorization")
