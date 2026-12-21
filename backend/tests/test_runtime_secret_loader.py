"""Secret-safe tests for the Phase 2 host runtime-secret loader."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

from tests.script_env import script_env

REPO_ROOT = Path(__file__).resolve().parents[2]
LOADER_PATH = REPO_ROOT / "infra" / "deploy" / "runtime-secrets" / "load_runtime_secrets.py"
CATALOG_ROOT = LOADER_PATH.parent
RENDERER_PATH = CATALOG_ROOT / "render_serve_key.py"


def _loader() -> ModuleType:
    spec = importlib.util.spec_from_file_location("runtime_secret_loader", LOADER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _renderer() -> ModuleType:
    spec = importlib.util.spec_from_file_location("runtime_secret_renderer", RENDERER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _catalog(unit: str) -> dict[str, object]:
    loaded = json.loads((CATALOG_ROOT / f"{unit}.json").read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def test_catalogs_are_v2_and_use_target_derived_relative_names() -> None:
    expected = {
        "findb": {
            "runtime/configuration",
            "database/application",
            "database/migration",
            "api/admin-break-glass",
            "api/queue-health-admin",
            "api/lookup-serve",
            "api/static-cache-serve",
            "rabbitmq/runtime",
            "r2/canonical-publisher",
            "r2/canonical-reader",
            "r2/raw-reader",
            "tls/origin-certificate",
        },
        "fetcher": {
            "runtime/configuration",
            "api/source/twelve-data",
            "api/source/finlab",
            "api/source/taifex",
            "api/source/hkex",
            "api/source/fmp",
            "provider/fmp",
            "api/source/twse",
            "api/source/tpex",
            "api/source/factset",
            "provider/factset",
            "provider/twelve-data",
            "provider/finlab",
            "r2/raw",
        },
    }
    for unit, names in expected.items():
        catalog = _catalog(unit)
        assert catalog["schema_version"] == 2
        assert catalog["unit"] == unit
        assert "secret_prefix" not in catalog
        configured = {
            secret["name"]
            for consumer in catalog["consumers"].values()
            for secret in consumer["secrets"]
        }
        assert configured == names
        if unit == "findb":
            assert "canary" in catalog["consumers"]
        else:
            assert "canary" not in catalog["consumers"]


def test_active_staging_catalog_matches_exact_metadata_and_no_ghcr_runtime_secret() -> None:
    configured = {
        f"{unit}/{secret['name']}"
        for unit in ("findb", "fetcher")
        for consumer in _catalog(unit)["consumers"].values()
        for secret in consumer["secrets"]
        if "staging" in secret.get("targets", ["staging", "production"])
    }
    assert configured == {
        "findb/runtime/configuration",
        "findb/tls/origin-certificate",
        "fetcher/runtime/configuration",
        "findb/database/application",
        "findb/database/migration",
        "findb/api/admin-break-glass",
        "findb/api/queue-health-admin",
        "findb/api/lookup-serve",
        "findb/api/static-cache-serve",
        "findb/rabbitmq/runtime",
        "findb/r2/canonical-publisher",
        "findb/r2/canonical-reader",
        "findb/r2/raw-reader",
        "fetcher/api/source/twelve-data",
        "fetcher/api/source/finlab",
        "fetcher/api/source/taifex",
        "fetcher/api/source/hkex",
        "fetcher/api/source/fmp",
        "fetcher/provider/fmp",
        "fetcher/api/source/twse",
        "fetcher/api/source/tpex",
        "fetcher/api/source/factset",
        "fetcher/provider/factset",
        "fetcher/provider/twelve-data",
        "fetcher/provider/finlab",
        "fetcher/r2/raw",
    }
    assert "GHCR_USERNAME" not in json.dumps([_catalog("findb"), _catalog("fetcher")])
    assert "GHCR_TOKEN" not in json.dumps([_catalog("findb"), _catalog("fetcher")])
    metadata = (REPO_ROOT / "infra" / "tofu" / "staging" / "secrets.tf").read_text(encoding="utf-8")
    # Retirement reduces the managed metadata collection to the active catalog;
    # the two legacy GHCR state addresses are intentionally absent from config.
    assert 'relative_name = "registry/ghcr-pull"' not in metadata
    assert 'resource "aws_secretsmanager_secret" "active_runtime"' in metadata
    assert "prevent_destroy = true" in metadata


def test_runtime_command_uses_only_bounded_instance_role_ecr_login() -> None:
    command = (CATALOG_ROOT / "runtime_secret_command.sh").read_text(encoding="utf-8")
    assert "--ecr-registry" in command
    assert '"$aws_account_id.dkr.ecr.ap-southeast-1.amazonaws.com"' in command
    assert 'aws ecr get-login-password --region "$region"' in command
    assert 'docker login --username AWS --password-stdin "$ecr_registry"' in command
    assert 'docker logout "$ecr_registry"' in command
    assert 'rm -rf -- "$docker_config"' in command
    assert "GHCR_USERNAME" not in command
    assert "GHCR_TOKEN" not in command


def test_runtime_loader_rejects_an_unapproved_region_before_secret_access() -> None:
    loader = _loader()

    with pytest.raises(loader.LoaderError, match="region_invalid"):
        loader._aws_fetcher("us-east-1")


@pytest.mark.parametrize("target", ["staging", "production"])
def test_source_probe_reads_only_config_and_provider_key(target: str) -> None:
    loader = _loader()
    catalog = _catalog("fetcher")
    prefix = f"findb/{target}/fetcher/"
    providers = {"twelve-data", "finlab", "taifex", "factset", "hkex", "fmp", "twse", "tpex"}
    for provider in providers:
        secrets = catalog["consumers"][provider]["secrets"]
        payloads = {
            prefix + item["name"]: dict.fromkeys(item["required_keys"], "value") for item in secrets
        }
        config = prefix + "runtime/configuration"
        payloads[config]["FETCHER_SOURCE_PRIVATE_IP"] = "10.0.0.1"
        calls = []

        def fetch(name: str) -> str:
            calls.append(name)
            return json.dumps(payloads[name])

        loaded = loader.load_consumer(
            catalog, provider, fetch, deployment_target=target, source_probe=True
        )
        assert sorted(calls) == [prefix + "api/source/" + provider, config]
        assert loaded == {
            "FETCHER_SOURCE_API_URL": "value",
            "FETCHER_SOURCE_PRIVATE_IP": "10.0.0.1",
            f"FETCHER_{provider.upper().replace('-', '_')}_SOURCE_CLIENT_KEY": "value",
        }
        calls.clear()
        loader.load_consumer(catalog, provider, fetch, deployment_target=target)
        assert sorted(calls) == sorted(payloads)


@pytest.mark.parametrize(
    "fault", ["wrong-provider", "duplicate", "other-key", "images", "finlab-smoke"]
)
def test_source_probe_rejects_bad_scope_before_fetch(fault: str) -> None:
    loader = _loader()
    catalog = _catalog("fetcher")
    consumer = "finlab"
    secrets = catalog["consumers"][consumer]["secrets"]
    if fault == "wrong-provider":
        secrets[1]["name"] = "api/source/hkex"
    elif fault == "duplicate":
        secrets.append(secrets[1])
    elif fault == "other-key":
        secrets[1]["required_keys"] = ["FETCHER_TWSE_SOURCE_CLIENT_KEY"]
    else:
        consumer = fault
    with pytest.raises(loader.LoaderError, match="catalog_invalid"):
        loader.load_consumer(
            catalog, consumer, lambda _: pytest.fail("unexpected fetch"), source_probe=True
        )


def test_source_probe_requires_a_valid_source_key() -> None:
    loader = _loader()
    catalog = _catalog("fetcher")
    config = catalog["consumers"]["finlab"]["secrets"][0]

    def fetch(name: str) -> str:
        if name.endswith("/runtime/configuration"):
            return json.dumps(dict.fromkeys(config["required_keys"], "value"))
        return json.dumps({"FETCHER_FINLAB_SOURCE_CLIENT_KEY": ""})

    with pytest.raises(loader.LoaderError, match="secret_required_value_empty"):
        loader.load_consumer(catalog, "finlab", fetch, source_probe=True)


def test_fetcher_consumer_loads_only_its_exact_allowlist() -> None:
    loader = _loader()
    catalog = _catalog("fetcher")
    payloads = {
        "findb/staging/fetcher/api/source/twelve-data": {
            "FETCHER_TWELVE_DATA_SOURCE_CLIENT_KEY": "source-key"
        },
        "findb/staging/fetcher/provider/twelve-data": {"TWELVE_DATA_API_KEY": "provider-key"},
        "findb/staging/fetcher/r2/raw": {
            "CLOUDFLARE_R2_RAW_ACCESS_KEY_ID": "r2-id",
            "CLOUDFLARE_R2_RAW_SECRET_ACCESS_KEY": "r2-secret",
        },
    }

    configuration = dict.fromkeys(
        catalog["consumers"]["twelve-data"]["secrets"][0]["required_keys"], "runtime-value"
    )
    payloads["findb/staging/fetcher/runtime/configuration"] = configuration
    loaded = loader.load_consumer(catalog, "twelve-data", lambda name: json.dumps(payloads[name]))

    assert loaded == {
        **configuration,
        "FETCHER_TWELVE_DATA_SOURCE_CLIENT_KEY": "source-key",
        "TWELVE_DATA_API_KEY": "provider-key",
        "CLOUDFLARE_R2_RAW_ACCESS_KEY_ID": "r2-id",
        "CLOUDFLARE_R2_RAW_SECRET_ACCESS_KEY": "r2-secret",
    }
    assert "FINLAB_API_TOKEN" not in loaded
    assert "SHIOAJI_API_KEY" not in loaded


@pytest.mark.parametrize("target", ["staging", "production"])
def test_taifex_consumer_loads_only_its_target_scoped_allowlist(target: str) -> None:
    loader = _loader()
    catalog = _catalog("fetcher")
    prefix = f"findb/{target}/fetcher/"
    payloads = {
        prefix + "api/source/taifex": {"FETCHER_TAIFEX_SOURCE_CLIENT_KEY": "taifex-key"},
        prefix + "r2/raw": {
            "CLOUDFLARE_R2_RAW_ACCESS_KEY_ID": "r2-id",
            "CLOUDFLARE_R2_RAW_SECRET_ACCESS_KEY": "r2-secret",
        },
    }
    expected = {key: value for payload in payloads.values() for key, value in payload.items()}
    runtime = next(
        secret
        for secret in catalog["consumers"]["taifex"]["secrets"]
        if secret["name"] == "runtime/configuration"
    )
    configuration = dict.fromkeys(runtime["required_keys"], "production-config")
    payloads[prefix + "runtime/configuration"] = configuration
    expected.update(configuration)
    fetched: list[str] = []

    def fetch(name: str) -> str:
        fetched.append(name)
        return json.dumps(payloads[name])

    loaded = loader.load_consumer(catalog, "taifex", fetch, deployment_target=target)

    assert loaded == expected
    assert set(fetched) == set(payloads)
    assert len(fetched) == len(payloads)
    assert "TWELVE_DATA_API_KEY" not in loaded
    assert "FETCHER_TWELVE_DATA_SOURCE_CLIENT_KEY" not in loaded


def test_production_consumer_loads_target_scoped_runtime_configuration() -> None:
    loader = _loader()
    catalog = {
        "schema_version": 2,
        "unit": "fetcher",
        "consumers": {
            "provider": {
                "secrets": [
                    {
                        "name": "runtime/configuration",
                        "required_keys": ["SHIOAJI_SIMULATION"],
                    },
                    {"name": "provider/key", "required_keys": ["TOKEN"]},
                ]
            }
        },
    }
    payloads = {
        "findb/production/fetcher/runtime/configuration": {"SHIOAJI_SIMULATION": "true"},
        "findb/production/fetcher/provider/key": {"TOKEN": "production-token"},
    }

    loaded = loader.load_consumer(
        catalog,
        "provider",
        lambda name: json.dumps(payloads[name]),
        deployment_target="production",
    )

    assert loaded == {"SHIOAJI_SIMULATION": "true", "TOKEN": "production-token"}


@pytest.mark.parametrize("target", ["staging", "production"])
def test_findb_nginx_loads_origin_tls_in_both_environments(target) -> None:
    loader = _loader()
    catalog = _catalog("findb")
    fetched: list[str] = []

    payloads = {
        f"findb/{target}/findb/api/lookup-serve": {"FINDB_LOOKUP_SERVE_API_KEY": "lookup-key"},
        f"findb/{target}/findb/tls/origin-certificate": {
            "FINDB_ORIGIN_CERTIFICATE_PEM_B64": "certificate-base64",
            "FINDB_ORIGIN_PRIVATE_KEY_PEM_B64": "private-key-base64",
        },
    }

    def fetch(name: str) -> str:
        fetched.append(name)
        return json.dumps(payloads[name])

    loaded = loader.load_consumer(
        catalog,
        "nginx",
        fetch,
        deployment_target=target,
    )

    assert loaded == {
        "FINDB_LOOKUP_SERVE_API_KEY": "lookup-key",
        "FINDB_ORIGIN_CERTIFICATE_PEM_B64": "certificate-base64",
        "FINDB_ORIGIN_PRIVATE_KEY_PEM_B64": "private-key-base64",
    }
    assert fetched == list(payloads)


def test_findb_production_runtime_configuration_schema_is_consumer_consistent() -> None:
    catalog = _catalog("findb")
    runtime_definitions = [
        secret
        for consumer_name in ("deployment", "compose")
        for secret in catalog["consumers"][consumer_name]["secrets"]
        if secret["name"] == "runtime/configuration"
    ]
    declared = [
        set((*definition.get("required_keys", []), *definition.get("optional_keys", [])))
        for definition in runtime_definitions
    ]
    assert declared[0] == declared[1]
    assert {
        "SOURCE_ALLOWLIST_CIDRS",
        "CLOUDFLARE_R2_RAW_BUCKET",
        "FINDB_TLS_CERT_PATH",
        "FINDB_TLS_PRIVATE_KEY_PATH",
    } <= declared[0]


@pytest.mark.parametrize("target", ["staging", "production"])
def test_findb_compose_loads_environment_scoped_raw_reader(target: str) -> None:
    loader = _loader()
    catalog = _catalog("findb")
    compose = catalog["consumers"]["compose"]
    payloads: dict[str, dict[str, str]] = {}

    for secret in compose["secrets"]:
        payload = {
            key: f"{target}-{secret['name']}-{key}" for key in secret.get("required_keys", [])
        }
        for key in (
            "TWELVE_DATA_SKIP_NON_TRADING_DAYS",
            "FINLAB_SKIP_NON_TRADING_DAYS",
            "TAIFEX_SKIP_NON_TRADING_DAYS",
        ):
            if key in payload:
                payload[key] = "true"
        payloads[f"findb/{target}/findb/{secret['name']}"] = payload

    loaded = loader.load_consumer(
        catalog,
        "compose",
        lambda name: json.dumps(payloads[name]),
        deployment_target=target,
    )

    assert loaded["CLOUDFLARE_R2_RAW_BUCKET"].startswith(f"{target}-runtime/configuration-")
    assert loaded["CLOUDFLARE_R2_RAW_READER_ACCESS_KEY_ID"].startswith(f"{target}-r2/raw-reader-")
    assert loaded["CLOUDFLARE_R2_RAW_READER_SECRET_ACCESS_KEY"].startswith(
        f"{target}-r2/raw-reader-"
    )


def test_production_compose_required_inputs_are_provided_by_runtime_contract() -> None:
    catalog = _catalog("findb")
    required_secret_keys = {
        key
        for secret in catalog["consumers"]["compose"]["secrets"]
        for key in secret.get("required_keys", [])
    }
    # These inputs come from the validated deployment manifest, not Secrets Manager.
    deployment_keys = {"APP_ENVIRONMENT", "FINDB_IMAGE_REF", "DASHBOARD_IMAGE_REF"}
    compose = (REPO_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
    required_compose_keys = set(re.findall(r"\$\{([A-Z_][A-Z0-9_]*):?\?", compose))
    assert required_compose_keys <= required_secret_keys | deployment_keys, (
        "Compose requires inputs that the runtime contract cannot supply: "
        f"{sorted(required_compose_keys - required_secret_keys - deployment_keys)}"
    )


def test_fetcher_production_runtime_configuration_schema_is_consumer_consistent() -> None:
    catalog = _catalog("fetcher")
    runtime_definitions = [
        secret
        for consumer_name in ("twelve-data", "finlab", "taifex")
        for secret in catalog["consumers"][consumer_name]["secrets"]
        if secret["name"] == "runtime/configuration"
    ]
    declared = [
        set((*definition.get("required_keys", []), *definition.get("optional_keys", [])))
        for definition in runtime_definitions
    ]

    assert declared[0] == declared[1] == declared[2]
    assert {
        "TWELVE_DATA_BASE_URL",
        "TWELVE_DATA_TIMEOUT_SECONDS",
        "TWELVE_DATA_MAX_RESPONSE_BYTES",
        "CLOUDFLARE_R2_ACCOUNT_ID",
        "CLOUDFLARE_R2_RAW_BUCKET",
        "CLOUDFLARE_R2_MAX_OBJECT_BYTES",
    } <= declared[0]


def test_environment_specific_catalog_is_rejected() -> None:
    loader = _loader()
    catalog = {
        "schema_version": 2,
        "unit": "fetcher",
        "consumers": {
            "provider": {
                "secrets": [
                    {
                        "name": "runtime/configuration",
                        "targets": ["production"],
                        "required_keys": ["SHIOAJI_SIMULATION"],
                    },
                    {"name": "provider/key", "required_keys": ["TOKEN"]},
                ]
            }
        },
    }
    fetched: list[str] = []

    def fetch(name: str) -> str:
        fetched.append(name)
        return json.dumps({"TOKEN": "staging-token"})

    with pytest.raises(loader.LoaderError, match="catalog_invalid"):
        loader.load_consumer(catalog, "provider", fetch)
    assert fetched == []


def test_fetcher_finlab_smoke_consumer_is_provider_only() -> None:
    loader = _loader()
    catalog = _catalog("fetcher")
    fetched: list[str] = []

    def fetch(secret_name: str) -> str:
        fetched.append(secret_name)
        return json.dumps({"FINLAB_API_TOKEN": "finlab-token"})

    loaded = loader.load_consumer(catalog, "finlab-smoke", fetch)

    assert loaded == {"FINLAB_API_TOKEN": "finlab-token"}
    assert fetched == ["findb/staging/fetcher/provider/finlab"]
    assert not {
        "FETCHER_CALENDAR_SERVE_API_KEY",
        "FETCHER_FINLAB_SOURCE_CLIENT_KEY",
        "CLOUDFLARE_R2_RAW_ACCESS_KEY_ID",
        "CLOUDFLARE_R2_RAW_SECRET_ACCESS_KEY",
    } & set(loaded)


def test_lookup_renderer_rejects_injection_and_keeps_output_contract_bounded() -> None:
    renderer = _renderer()

    rendered = renderer._render("lookup-token", "staging.example.com")

    assert '"lookup-token"' in rendered
    assert r"staging\.example\.com/dashboard/lookup" in rendered
    assert "$http_x_api_key" in rendered
    with pytest.raises(ValueError, match="lookup_key_invalid"):
        renderer._render("lookup-token\nmalicious", "staging.example.com")
    with pytest.raises(ValueError, match="public_host_invalid"):
        renderer._render("lookup-token", "staging.example.com/evil")


@pytest.mark.parametrize("unsafe", ["line\nvalue", "line\rvalue", "nul\x00value"])
def test_loader_rejects_unsafe_values_without_exposing_them(unsafe: str) -> None:
    loader = _loader()
    catalog = {
        "schema_version": 1,
        "unit": "unit",
        "secret_prefix": "findb/staging/unit/",
        "consumers": {
            "consumer": {
                "secrets": [{"name": "one", "required_keys": ["TOKEN"]}],
            }
        },
    }
    with pytest.raises(loader.LoaderError) as error:
        loader.load_consumer(catalog, "consumer", lambda _: json.dumps({"TOKEN": unsafe}))
    assert str(error.value) == "secret_value_unsafe"
    assert unsafe not in str(error.value)


def test_loader_rejects_unexpected_keys_and_reused_credentials() -> None:
    loader = _loader()
    catalog = {
        "schema_version": 1,
        "unit": "unit",
        "secret_prefix": "findb/staging/unit/",
        "consumers": {
            "unexpected": {
                "secrets": [{"name": "one", "required_keys": ["TOKEN"]}],
            },
            "reused": {
                "secrets": [
                    {"name": "one", "required_keys": ["TOKEN_A"]},
                    {"name": "two", "required_keys": ["TOKEN_B"]},
                ],
                "distinct_keys": [["TOKEN_A", "TOKEN_B"]],
            },
        },
    }
    with pytest.raises(loader.LoaderError, match="secret_schema_invalid"):
        loader.load_consumer(
            catalog,
            "unexpected",
            lambda _: json.dumps({"TOKEN": "value", "UNEXPECTED": "never-print-this"}),
        )
    with pytest.raises(loader.LoaderError, match="distinct_constraint_failed"):
        loader.load_consumer(
            catalog,
            "reused",
            lambda name: json.dumps({"TOKEN_A" if name.endswith("one") else "TOKEN_B": "same"}),
        )


def test_catalog_rejects_unit_prefix_mismatch(tmp_path: Path) -> None:
    loader = _loader()
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "unit": "findb",
                "secret_prefix": "findb/staging/fetcher/",
                "consumers": {},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(loader.LoaderError, match="catalog_invalid"):
        loader._catalog(catalog_path)


def test_load_consumer_rejects_invalid_target_without_secret_fetch() -> None:
    loader = _loader()
    catalog = {
        "schema_version": 2,
        "unit": "findb",
        "consumers": {
            "consumer": {
                "secrets": [{"name": "api/key", "required_keys": ["TOKEN"]}],
            }
        },
    }
    fetched = False

    def fetch(_: str) -> str:
        nonlocal fetched
        fetched = True
        return '{"TOKEN":"value"}'

    with pytest.raises(loader.LoaderError, match="catalog_invalid"):
        loader.load_consumer(catalog, "consumer", fetch, deployment_target="other")
    assert not fetched


@pytest.mark.parametrize(
    "secret",
    [
        {"name": "../api/key", "required_keys": ["TOKEN"]},
        {"name": "api//key", "required_keys": ["TOKEN"]},
        {"name": "api/key", "required_keys": ["TOKEN-NAME"]},
        {"name": "api/key", "required_keys": ["TOKEN"], "targets": []},
        {"name": "api/key", "required_keys": ["TOKEN"], "targets": ["other"]},
    ],
)
def test_loader_rejects_unsafe_catalog_identifiers(secret: dict[str, object]) -> None:
    loader = _loader()
    catalog = {
        "schema_version": 1,
        "unit": "findb",
        "secret_prefix": "findb/staging/findb/",
        "consumers": {"consumer": {"secrets": [secret]}},
    }
    with pytest.raises(loader.LoaderError, match="catalog_invalid"):
        loader.load_consumer(catalog, "consumer", lambda _: '{"TOKEN":"value"}')


def test_loader_rejects_unsafe_consumer_name() -> None:
    loader = _loader()
    with pytest.raises(loader.LoaderError, match="consumer_not_allowed"):
        loader.load_consumer(_catalog("findb"), "../compose", lambda _: "{}")


def test_env_file_is_exclusive_0600_owned_and_tmpfs_gated(tmp_path: Path) -> None:
    loader = _loader()
    run_root = tmp_path / "run"
    output = run_root / "findb" / "runtime.env"
    owner = (os.getuid(), os.getgid())

    loader.write_env_file(
        output,
        {"TOKEN": "dollar$ quote' space"},
        owner=owner,
        filesystem_type=lambda _: "tmpfs",
        run_root=run_root,
        runtime_root_owner=owner,
    )

    metadata = output.stat()
    parent_metadata = output.parent.stat()
    assert stat.S_IMODE(metadata.st_mode) == 0o600
    assert (metadata.st_uid, metadata.st_gid) == owner
    assert stat.S_IMODE(parent_metadata.st_mode) == 0o700
    assert (parent_metadata.st_uid, parent_metadata.st_gid) == owner
    assert output.read_text(encoding="utf-8") == "TOKEN='dollar$ quote'\"'\"' space'\n"
    with pytest.raises(loader.LoaderError, match="output_exists"):
        loader.write_env_file(
            output,
            {"TOKEN": "replacement"},
            owner=owner,
            filesystem_type=lambda _: "tmpfs",
            run_root=run_root,
            runtime_root_owner=owner,
        )
    assert "replacement" not in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("target", ["staging", "production"])
@pytest.mark.parametrize("check_only", [False, True])
def test_images_cli_writes_empty_env_without_fetching_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
    check_only: bool,
) -> None:
    loader = _loader()
    run_root = tmp_path / "run"
    output = run_root / "images" / "runtime.env"
    owner = (os.getuid(), os.getgid())
    write_env_file = loader.write_env_file

    def write_output(path: Path, values: dict[str, str], **kwargs: object) -> None:
        write_env_file(
            path,
            values,
            **kwargs,
            filesystem_type=lambda _: "tmpfs",
            run_root=run_root,
            runtime_root_owner=owner,
        )

    def forbidden_fetch(_: str) -> str:
        pytest.fail("image preparation must not fetch secrets")

    monkeypatch.setattr(loader, "write_env_file", write_output)
    monkeypatch.setattr(loader, "_aws_fetcher", lambda _: forbidden_fetch)
    monkeypatch.setattr(
        loader.sys,
        "argv",
        [
            str(LOADER_PATH),
            "--catalog",
            str(CATALOG_ROOT / "fetcher.json"),
            "--consumer",
            "images",
            "--region",
            "ap-southeast-1",
            "--deployment-target",
            target,
            "--output",
            str(output),
            *(["--check-only"] if check_only else []),
        ],
    )

    assert loader.main() == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "unit=fetcher consumer=images" in captured.out
    if check_only:
        assert "output=removed" in captured.out
        assert not output.exists()
    else:
        assert output.read_bytes() == b""
        metadata = output.stat()
        assert stat.S_IMODE(metadata.st_mode) == 0o600
        assert (metadata.st_uid, metadata.st_gid) == owner


def test_cli_rejects_empty_values_when_consumer_declares_a_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loader = _loader()
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "unit": "fetcher",
                "consumers": {
                    "optional": {"secrets": [{"name": "api/optional", "optional_keys": ["TOKEN"]}]}
                },
            }
        )
    )
    output = tmp_path / "run" / "optional" / "runtime.env"
    monkeypatch.setattr(loader, "_aws_fetcher", lambda _: lambda _: "{}")
    monkeypatch.setattr(
        loader.sys,
        "argv",
        [
            str(LOADER_PATH),
            "--catalog",
            str(catalog),
            "--consumer",
            "optional",
            "--region",
            "ap-southeast-1",
            "--deployment-target",
            "staging",
            "--output",
            str(output),
        ],
    )

    assert loader.main() == 1
    assert "reason=secret_schema_invalid" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"TOKEN": ""}, "secret_required_value_empty"),
        ({"TOKEN": "unsafe\nvalue"}, "secret_value_unsafe"),
        ({"BAD-KEY": "value"}, "secret_schema_invalid"),
    ],
)
def test_allow_empty_does_not_relax_value_validation(tmp_path: Path, values, reason) -> None:
    loader = _loader()
    with pytest.raises(loader.LoaderError, match=reason):
        loader.write_env_file(
            tmp_path / "run" / "images" / "runtime.env",
            values,
            owner=(os.getuid(), os.getgid()),
            allow_empty=True,
        )


def test_env_file_rejects_final_symlink_without_changing_target(tmp_path: Path) -> None:
    loader = _loader()
    run_root = tmp_path / "run"
    output_directory = run_root / "findb"
    output_directory.mkdir(mode=0o700, parents=True)
    run_root.chmod(0o700)
    runtime_root_metadata = run_root.stat()
    runtime_root_owner = (runtime_root_metadata.st_uid, runtime_root_metadata.st_gid)
    target = output_directory / "target.env"
    target.write_text("ORIGINAL=value\n", encoding="utf-8")
    output = output_directory / "runtime.env"
    output.symlink_to(target)

    with pytest.raises(loader.LoaderError, match="output_exists"):
        loader.write_env_file(
            output,
            {"TOKEN": "replacement"},
            owner=(os.getuid(), os.getgid()),
            filesystem_type=lambda _: "tmpfs",
            run_root=run_root,
            runtime_root_owner=runtime_root_owner,
        )

    assert output.is_symlink()
    assert target.read_text(encoding="utf-8") == "ORIGINAL=value\n"


def test_env_file_rejects_parent_symlink_without_writing_outside(tmp_path: Path) -> None:
    loader = _loader()
    run_root = tmp_path / "run"
    outside = tmp_path / "outside"
    run_root.mkdir(mode=0o700)
    run_root.chmod(0o700)
    runtime_root_metadata = run_root.stat()
    runtime_root_owner = (runtime_root_metadata.st_uid, runtime_root_metadata.st_gid)
    outside.mkdir()
    (run_root / "findb").symlink_to(outside, target_is_directory=True)

    with pytest.raises(loader.LoaderError, match="output_write_failed"):
        loader.write_env_file(
            run_root / "findb" / "runtime.env",
            {"TOKEN": "never-write"},
            owner=(os.getuid(), os.getgid()),
            filesystem_type=lambda _: "tmpfs",
            run_root=run_root,
            runtime_root_owner=runtime_root_owner,
        )

    assert not (outside / "runtime.env").exists()


def test_env_file_rejects_parent_inserted_during_tmpfs_check(tmp_path: Path) -> None:
    loader = _loader()
    run_root = tmp_path / "run"
    outside = tmp_path / "outside"
    run_root.mkdir(mode=0o700)
    run_root.chmod(0o700)
    runtime_root_metadata = run_root.stat()
    runtime_root_owner = (runtime_root_metadata.st_uid, runtime_root_metadata.st_gid)
    outside.mkdir()

    checks = 0

    def insert_symlink(_: Path) -> str:
        nonlocal checks
        checks += 1
        if checks == 3:
            (run_root / "findb").symlink_to(outside, target_is_directory=True)
        return "tmpfs"

    with pytest.raises(loader.LoaderError, match="output_write_failed"):
        loader.write_env_file(
            run_root / "findb" / "runtime.env",
            {"TOKEN": "never-write"},
            owner=(os.getuid(), os.getgid()),
            filesystem_type=insert_symlink,
            run_root=run_root,
            runtime_root_owner=runtime_root_owner,
        )

    assert not (outside / "runtime.env").exists()


def test_check_only_removes_file_through_open_directory(tmp_path: Path) -> None:
    loader = _loader()
    run_root = tmp_path / "run"
    output = run_root / "findb" / "runtime.env"
    loader.write_env_file(
        output,
        {"TOKEN": "value"},
        owner=(os.getuid(), os.getgid()),
        filesystem_type=lambda _: "tmpfs",
        run_root=run_root,
        runtime_root_owner=(os.getuid(), os.getgid()),
        remove_after_validation=True,
    )
    assert not output.exists()


def test_env_file_rejects_nested_non_tmpfs_mount(tmp_path: Path) -> None:
    loader = _loader()
    calls = 0

    def filesystem_type(_: Path) -> str:
        nonlocal calls
        calls += 1
        return "tmpfs" if calls <= 3 else "ext4"

    output = tmp_path / "run" / "findb" / "runtime.env"
    with pytest.raises(loader.LoaderError, match="output_not_tmpfs"):
        loader.write_env_file(
            output,
            {"TOKEN": "never-write"},
            owner=(os.getuid(), os.getgid()),
            filesystem_type=filesystem_type,
            run_root=tmp_path / "run",
            runtime_root_owner=(os.getuid(), os.getgid()),
        )
    assert not output.exists()


def test_env_file_rejects_persistent_or_out_of_scope_paths(tmp_path: Path) -> None:
    loader = _loader()
    owner = (os.getuid(), os.getgid())
    run_root = tmp_path / "run"
    with pytest.raises(loader.LoaderError, match="runtime_parent_not_tmpfs"):
        loader.write_env_file(
            run_root / "unit" / "runtime.env",
            {"TOKEN": "value"},
            owner=owner,
            filesystem_type=lambda _: "ext4",
            run_root=run_root,
            runtime_root_owner=owner,
        )
    with pytest.raises(loader.LoaderError, match="output_outside_run"):
        loader.write_env_file(
            tmp_path / "persistent.env",
            {"TOKEN": "value"},
            owner=owner,
            filesystem_type=lambda _: "tmpfs",
            run_root=run_root,
        )


def test_runtime_root_bootstrap_recovers_a_missing_tmpfs_directory(tmp_path: Path) -> None:
    loader = _loader()
    run_root = tmp_path / "findb-runtime-secrets"
    owner = (os.getuid(), os.getgid())

    created = loader.ensure_runtime_root(
        run_root,
        filesystem_type=lambda _: "tmpfs",
        owner=owner,
    )

    metadata = run_root.stat()
    assert created is True
    assert stat.S_IMODE(metadata.st_mode) == 0o700
    assert (metadata.st_uid, metadata.st_gid) == owner
    assert (
        loader.ensure_runtime_root(
            run_root,
            filesystem_type=lambda _: "tmpfs",
            owner=owner,
        )
        is False
    )


@pytest.mark.parametrize("unsafe_kind", ("symlink", "non_directory", "unsafe_mode"))
def test_runtime_root_bootstrap_rejects_unsafe_existing_paths(
    tmp_path: Path, unsafe_kind: str
) -> None:
    loader = _loader()
    run_root = tmp_path / "findb-runtime-secrets"
    owner = (os.getuid(), os.getgid())
    if unsafe_kind == "symlink":
        target = tmp_path / "outside"
        target.mkdir()
        run_root.symlink_to(target, target_is_directory=True)
    elif unsafe_kind == "non_directory":
        run_root.write_text("not a directory", encoding="utf-8")
    else:
        run_root.mkdir(mode=0o755)

    expected_reason = (
        "runtime_root_metadata_invalid"
        if unsafe_kind == "unsafe_mode"
        else "runtime_root_path_invalid"
    )
    with pytest.raises(loader.LoaderError, match=expected_reason):
        loader.ensure_runtime_root(
            run_root,
            filesystem_type=lambda _: "tmpfs",
            owner=owner,
        )


def test_runtime_root_bootstrap_rejects_wrong_parent_filesystem_without_creating_path(
    tmp_path: Path,
) -> None:
    loader = _loader()
    run_root = tmp_path / "findb-runtime-secrets"

    with pytest.raises(loader.LoaderError, match="runtime_parent_not_tmpfs"):
        loader.ensure_runtime_root(run_root, filesystem_type=lambda _: "ext4")

    assert not run_root.exists()


def test_missing_aws_cli_is_a_bounded_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    loader = _loader()

    def missing(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError

    monkeypatch.setattr(loader.subprocess, "run", missing)
    with pytest.raises(loader.LoaderError) as error:
        loader._aws_fetcher("ap-southeast-1")("findb/staging/findb/database/application")
    assert str(error.value) == "aws_cli_missing"


def test_aws_cli_timeout_is_a_bounded_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    loader = _loader()

    def timeout(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd="aws", timeout=20, output="do-not-print")

    monkeypatch.setattr(loader.subprocess, "run", timeout)
    with pytest.raises(loader.LoaderError) as error:
        loader._aws_fetcher("ap-southeast-1")("findb/staging/findb/database/application")
    assert str(error.value) == "secret_fetch_failed"
    assert "do-not-print" not in str(error.value)


def test_cli_does_not_echo_invalid_consumer_input(tmp_path: Path) -> None:
    consumer_input = "bad SECRET-DO-NOT-PRINT\nINJECTED"
    completed = subprocess.run(
        [
            "python3",
            str(LOADER_PATH),
            "--catalog",
            str(CATALOG_ROOT / "findb.json"),
            "--consumer",
            consumer_input,
            "--region",
            "ap-southeast-1",
            "--deployment-target",
            "staging",
            "--output",
            str(tmp_path / "runtime.env"),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=script_env(),
    )
    assert completed.returncode == 1
    assert "consumer=invalid reason=consumer_not_allowed" in completed.stderr
    assert "SECRET-DO-NOT-PRINT" not in completed.stderr
    assert "INJECTED" not in completed.stderr


@pytest.mark.parametrize("target", ["staging", "production"])
@pytest.mark.parametrize("provider", ["TWELVE_DATA", "FINLAB", "TAIFEX", "FACTSET", "HKEX", "FMP"])
@pytest.mark.parametrize("value", ["false", "true", "yes", "1", "{}"])
def test_backend_execution_policy_uses_independent_boolean_switches(target, provider, value):
    loader = _loader()
    keys = [
        name + "_SKIP_NON_TRADING_DAYS"
        for name in ("TWELVE_DATA", "FINLAB", "TAIFEX", "FACTSET", "HKEX", "FMP")
    ]
    catalog = {
        "schema_version": 2,
        "unit": "findb",
        "consumers": {
            "compose": {
                "secrets": [
                    {
                        "name": "runtime/configuration",
                        "required_keys": keys,
                    }
                ]
            }
        },
    }
    switches = dict.fromkeys(keys, "false")
    switches[provider + "_SKIP_NON_TRADING_DAYS"] = value

    def fetch(name):
        assert name == f"findb/{target}/findb/runtime/configuration"
        return json.dumps(switches)

    if value not in {"true", "false"}:
        with pytest.raises(loader.LoaderError, match="provider_execution_policy_invalid"):
            loader.load_consumer(catalog, "compose", fetch, deployment_target=target)
    else:
        assert loader.load_consumer(catalog, "compose", fetch, deployment_target=target) == switches


def test_a_shared_secret_allows_the_same_keys_for_every_consumer() -> None:
    """One secret's payload is read by each consumer: any key it may hold is allowed by all.

    The loader rejects a payload key a consumer does not declare (secret_schema_invalid),
    so a consumer that narrows a shared secret fails to start on the real payload.
    """
    for unit in ("findb", "fetcher"):
        declared: dict[str, dict[str, set[str]]] = {}
        for consumer, spec in _catalog(unit)["consumers"].items():
            for secret in spec["secrets"]:
                keys = {*secret.get("required_keys", []), *secret.get("optional_keys", [])}
                declared.setdefault(secret["name"], {})[consumer] = keys
        for name, by_consumer in declared.items():
            allowed = {frozenset(keys) for keys in by_consumer.values()}
            assert len(allowed) == 1, (unit, name, by_consumer)
