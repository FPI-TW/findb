"""Route only private Source connections directly to the FinDB instance."""

from __future__ import annotations

import ssl
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

import httpx

from findb_fetcher.config import ConfigError, FetcherConfig, app_environment

SOURCE_HOSTS = {
    "staging": "findb-staging.tingfong.com",
    "production": "findb.tingfong.com",
}
_NETWORKS = {"staging": "172.31.0.0/16", "production": "10.20.0.0/16"}
_ORIGIN_CA = Path(__file__).with_name("cloudflare_origin_ca.pem")


class _PrivateSourceTransport(httpx.HTTPTransport):
    def __init__(self, host: str, address: IPv4Address) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=str(_ORIGIN_CA))
        super().__init__(verify=context, trust_env=False)
        self.host = host
        self.address = str(address)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (url.scheme, url.host, url.port) != ("https", self.host, 8443):
            raise ConfigError("Unexpected private Source origin")
        # HTTPX already built Host from the logical URL. Override only the socket
        # destination and explicitly keep the DNS name for SNI and verification.
        routed = httpx.Request(
            request.method,
            url.copy_with(host=self.address),
            headers=request.headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": self.host},
        )
        return super().handle_request(routed)


def source_http_client(config: FetcherConfig) -> httpx.Client:
    url = httpx.URL(config.source_api_url)
    if url.port != 8443:
        return httpx.Client(timeout=config.request_timeout_seconds)
    environment = app_environment()
    if url.scheme != "https" or url.host != SOURCE_HOSTS.get(environment):
        raise ConfigError("Private Source requires the target environment HTTPS hostname")
    try:
        address = IPv4Address(config.source_private_ip)
        if address not in IPv4Network(_NETWORKS[environment]):
            raise ValueError
    except ValueError:
        raise ConfigError("FETCHER_SOURCE_PRIVATE_IP must belong to the target VPC") from None
    return httpx.Client(
        transport=_PrivateSourceTransport(url.host, address),
        timeout=config.request_timeout_seconds,
        trust_env=False,
    )
