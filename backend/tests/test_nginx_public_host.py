from pathlib import Path

import pytest

from scripts.render_nginx_public_host import (
    PUBLIC_HOST_PLACEHOLDER,
    render_private_source,
    render_public_host,
)


def test_render_public_host_replaces_each_server_name() -> None:
    rendered = render_public_host(
        f"server_name {PUBLIC_HOST_PLACEHOLDER};\nserver_name {PUBLIC_HOST_PLACEHOLDER};\n",
        "findb-staging.tingfong.com",
    )

    assert rendered.count("server_name findb-staging.tingfong.com;") == 2


@pytest.mark.parametrize("host", ["https://findb.example.com", "host; return 200", "localhost"])
def test_render_public_host_rejects_non_dns_hostname(host: str) -> None:
    with pytest.raises(ValueError, match="valid DNS hostname"):
        render_public_host(PUBLIC_HOST_PLACEHOLDER * 2, host)


def _private_config(fetcher_ip: str, host: str = "findb-staging.tingfong.com") -> tuple[str, str]:
    template = (Path(__file__).resolve().parents[2] / "infra/nginx/nginx.conf").read_text()
    rendered = render_private_source(render_public_host(template, host), host, fetcher_ip)
    public, private = rendered.split("listen 8443 ssl;")
    return public, private


@pytest.mark.parametrize(
    ("host", "peer"),
    [("findb-staging.tingfong.com", "172.31.2.5"), ("findb.tingfong.com", "10.20.1.8")],
)
def test_private_listener_only_accepts_source_from_fetcher(host: str, peer: str) -> None:
    public, private = _private_config(peer, host)
    assert public.count("include /etc/nginx/source-allowlist.conf;") == 3
    assert "cloudflare-real-ip.conf" in public and peer not in public
    assert "include " not in private and "real_ip_header" not in private
    assert private.count(f"allow {peer}/32; deny all;") == 3
    assert private.count("client_max_body_size 16m;") == 2
    assert private.count("client_max_body_size 1m;") == 1
    assert private.count("proxy_set_header X-Forwarded-For $remote_addr;") == 3
    assert private.count('proxy_set_header CF-Connecting-IP "";') == 3
    assert private.count("set $findb_upstream ingest:8080;") == 3
    assert private.count("proxy_pass http://$findb_upstream;") == 3
    assert "location / { return 403; }" in private
    assert not any(route in private for route in ("/api/v1/admin", "/api/v1/serve", "/dashboard"))


def test_unconfigured_private_listener_denies_all() -> None:
    _, private = _private_config("")
    assert "allow " not in private and private.count("deny all;") == 3


@pytest.mark.parametrize("peer", ["10.20.1.4", "172.31.0.0/16", "8.8.8.8", "172.31.0.1; allow all"])
def test_private_listener_rejects_invalid_or_wrong_environment_peer(peer: str) -> None:
    with pytest.raises(ValueError):
        _private_config(peer)
