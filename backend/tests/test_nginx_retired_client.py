"""Nginx refuses the retired tw-updater client before it reaches the Admin API."""

import re
from pathlib import Path

NGINX_CONFIG = Path(__file__).resolve().parents[2] / "infra" / "nginx" / "nginx.conf"
REFRESH_LOCATION = "location = /api/v1/admin/instrument-cache/refresh"


def _block(config: str, header: str) -> str:
    """Return the body of the brace block that follows ``header``."""
    start = config.index(header + " {") + len(header) + 2
    depth = 1
    for index in range(start, len(config)):
        if config[index] == "{":
            depth += 1
        elif config[index] == "}":
            depth -= 1
            if depth == 0:
                return config[start:index]
    raise AssertionError(f"unterminated block: {header}")


def _retired_pattern(config: str) -> re.Pattern[str]:
    body = _block(config, "map $http_user_agent $findb_retired_client")
    entries = re.findall(r'^\s*"~([^"]+)"\s+1;', body, flags=re.MULTILINE)
    assert re.search(r"^\s*default 0;", body, flags=re.MULTILINE)
    assert len(entries) == 1
    return re.compile(entries[0])


def test_only_tw_updater_user_agents_are_retired():
    pattern = _retired_pattern(NGINX_CONFIG.read_text(encoding="utf-8"))

    assert pattern.search("tw-updater/1.0 (+finlab-ohlcv-ingest)")
    for user_agent in ("curl/8.7.1", "Mozilla/5.0", "python-httpx/0.28", "my-tw-updater/1.0", ""):
        assert not pattern.search(user_agent)


def test_refresh_route_refuses_retired_client_and_otherwise_proxies_to_ingest():
    config = NGINX_CONFIG.read_text(encoding="utf-8")
    refresh = _block(config, REFRESH_LOCATION)

    assert config.count(REFRESH_LOCATION) == 1
    guard = _block(refresh, "if ($findb_retired_client)")
    assert guard.strip() == "return 403;"
    # The exact route replaces the Admin prefix for this path, so it must proxy the same way.
    admin = _block(config, "location ^~ /api/v1/admin/")
    for directive in admin.strip().splitlines():
        assert directive.strip() in refresh


def test_other_admin_routes_do_not_check_the_user_agent():
    config = NGINX_CONFIG.read_text(encoding="utf-8")

    assert config.count("$findb_retired_client") == 2
    assert "$findb_retired_client" not in _block(config, "location ^~ /api/v1/admin/")
