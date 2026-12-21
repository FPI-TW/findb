"""Target-aware dataset registry provisioning checks."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.models.registry import DatasetRegistry, SchedulerControl
from scripts import provision_registry as provisioning
from scripts.seed_data import seed_datasets

BACKEND_ROOT = Path(__file__).parents[1]
DEPLOY_HELPER_PATH = (
    BACKEND_ROOT.parent / "infra" / "deploy" / "runtime-secrets" / "deploy_findb_aws.sh"
)


def test_dashboard_names_match_the_registry_including_retired_datasets():
    path = BACKEND_ROOT.parent / "dashboard/src/lib/generated/dataset-names.json"
    names = json.loads(path.read_text(encoding="utf-8"))
    assert names == {row["dataset_key"]: row["name"] for row in provisioning.DATASETS}
    assert set(names) == set(provisioning.SUPPORTED_DATASETS)
    assert all(name.strip() == name and 0 < len(name) <= 100 for name in names.values())


def _config() -> dict:
    return {
        "operator_note": "preserve",
        "delivery_expectation": {
            "record_count": {"minimum_record_count": 2100},
            "source_overrides": {"finlab": {"record_count": {"minimum_record_count": 99}}},
        },
    }


def _seed_configs() -> dict[str, dict]:
    return {
        dataset["dataset_key"]: deepcopy(dataset["config"]) for dataset in provisioning.DATASETS
    }


@pytest.mark.parametrize("target", ["staging", "production"])
def test_reconciliation_preserves_operator_overrides_and_is_idempotent(target):
    existing = _seed_configs()
    override = {
        "finlab": {"baseline": {"enabled": True}, "record_count": {"minimum_record_count": 99}}
    }
    existing["tw_equity_eod"]["delivery_expectation"]["source_overrides"] = override
    existing["tw_equity_eod"]["operator_note"] = "preserve"

    first, report = provisioning.reconcile_supported_dataset_configs(
        existing, deployment_target=target
    )
    assert first["tw_equity_eod"]["delivery_expectation"]["source_overrides"] == override
    assert first["tw_equity_eod"]["operator_note"] == "preserve"
    second, second_report = provisioning.reconcile_supported_dataset_configs(
        first, deployment_target=target
    )
    assert second == first
    assert not second_report.changed
    assert second_report.action == "operator_policy_preserved"
    assert report.as_dict()["deployment_target"] == target


@pytest.mark.parametrize("target", ("qa", "", "STAGING "))
def test_noncanonical_target_is_rejected(target: str) -> None:
    with pytest.raises(provisioning.RegistryProvisioningError):
        provisioning.reconcile_supported_dataset_configs(_seed_configs(), deployment_target=target)


def test_malformed_policy_fails_closed() -> None:
    existing = _seed_configs()
    existing["tw_equity_eod"] = []
    with pytest.raises(provisioning.RegistryProvisioningError, match="tw_equity_eod"):
        provisioning.reconcile_supported_dataset_configs(existing, deployment_target="staging")


def test_supported_registry_reconciliation_restores_missing_us_policy() -> None:
    existing = {
        dataset["dataset_key"]: deepcopy(dataset["config"]) for dataset in provisioning.DATASETS
    }
    existing["us_equity_eod"]["delivery_expectation"] = {
        "missing_delivery": {
            "action": "warn",
            "expected_sources": ["twelve_data"],
            "deadline_local_time": "09:15:00",
        },
        "schedule": {
            "enabled": True,
            "slot_id": "western_markets_window",
            "local_time": "08:15:00",
            "timezone": "Asia/Taipei",
            "target_date_lag_days": 1,
            "expected_sources": ["twelve_data"],
        },
    }
    existing["us_equity_eod"]["operator_note"] = "preserve"

    reconciled, report = provisioning.reconcile_supported_dataset_configs(
        existing,
        deployment_target="production",
    )

    us_policy = reconciled["us_equity_eod"]["delivery_expectation"]
    assert us_policy["latest_date"]["calendar_market"] == "US"
    assert us_policy["baseline"]["strategy"] == "rolling_median"
    assert us_policy["record_count"]["minimum_record_count"] == 1
    assert us_policy["schedule"]["local_time"] == "17:00:00"
    assert reconciled["us_equity_eod"]["operator_note"] == "preserve"
    assert report.changed is True
    assert report.action == "production_registry_reconciled"
    assert report.reconciled_dataset_keys == provisioning.SUPPORTED_DATASETS
    assert report.changed_dataset_keys == ("us_equity_eod",)


def test_supported_registry_reconciliation_requires_all_four_rows() -> None:
    existing = {
        dataset["dataset_key"]: deepcopy(dataset["config"])
        for dataset in provisioning.DATASETS
        if dataset["dataset_key"] != "tw_etf_minute"
    }

    with pytest.raises(provisioning.RegistryProvisioningError, match="tw_etf_minute"):
        provisioning.reconcile_supported_dataset_configs(
            existing,
            deployment_target="production",
        )


@pytest.mark.parametrize(
    ("target", "old_name"), [("staging", "美股日K"), ("production", "US equity EOD")]
)
@pytest.mark.asyncio
async def test_deployment_syncs_registry_metadata_once(test_engine, test_session, target, old_name):
    await seed_datasets(test_session)
    url = test_engine.url.render_as_string(hide_password=False)
    await provisioning.provision_registry(url, deployment_target=target)
    test_session.expire_all()
    twelve = await test_session.get(DatasetRegistry, "us_equity_eod")
    fmp = await test_session.get(DatasetRegistry, "us_equity_fmp_eod")
    retired = await test_session.get(DatasetRegistry, "tw_equity_minute")
    twelve.name = old_name
    twelve.config = {**twelve.config, "operator_note": "preserve"}
    twelve.is_active = False
    fmp.name = "美股日K（FMP 互補）"
    fmp.description = "old description"
    retired.description = None
    await test_session.commit()

    async def snapshot():
        result = await test_session.execute(
            select(
                DatasetRegistry.dataset_key,
                DatasetRegistry.name,
                DatasetRegistry.description,
                DatasetRegistry.config,
                DatasetRegistry.is_active,
                DatasetRegistry.updated_at,
            )
        )
        return {row.dataset_key: row for row in result}

    controls = select(
        SchedulerControl.scheduler_key, SchedulerControl.desired_state, SchedulerControl.revision
    ).order_by(SchedulerControl.scheduler_key)
    before = await snapshot()
    original_controls = (await test_session.execute(controls)).all()
    report = await provisioning.provision_registry(url, deployment_target=target)
    assert report.changed and report.action == f"{target}_registry_reconciled"
    assert report.changed_dataset_keys == ("us_equity_eod", "tw_equity_minute", "us_equity_fmp_eod")
    after = await snapshot()
    assert after["us_equity_eod"].name == "美股日K（Twelve Data 補缺）"
    assert after["us_equity_fmp_eod"].name == "美股日K（FMP）"
    for seed in provisioning.DATASETS:
        key = seed["dataset_key"]
        assert after[key].name == seed["name"]
        assert after[key].description == seed["description"]
        assert after[key].config == before[key].config
        assert after[key].is_active == before[key].is_active
        if key not in report.changed_dataset_keys:
            assert after[key].updated_at == before[key].updated_at

    again = await provisioning.provision_registry(url, deployment_target=target)
    assert not again.changed and not again.changed_dataset_keys
    assert await snapshot() == after
    assert (await test_session.execute(controls)).all() == original_controls


@pytest.mark.asyncio
async def test_config_and_metadata_roll_back_and_report_together(
    test_engine, test_session, monkeypatch
):
    await seed_datasets(test_session)
    url = test_engine.url.render_as_string(hide_password=False)
    await provisioning.provision_registry(url, deployment_target="production")
    test_session.expire_all()
    twelve = await test_session.get(DatasetRegistry, "us_equity_eod")
    fmp = await test_session.get(DatasetRegistry, "us_equity_fmp_eod")
    twelve.config = {**twelve.config, "allowed_sources": []}
    twelve.name = "old name"
    fmp.description = None
    await test_session.commit()

    # The second metadata update fails after a contract correction and a rename.
    seed = next(d for d in provisioning.DATASETS if d["dataset_key"] == fmp.dataset_key)
    with monkeypatch.context() as patch:
        patch.setitem(seed, "name", "X" * 101)
        with pytest.raises(DBAPIError, match="value too long"):
            await provisioning.provision_registry(url, deployment_target="production")
    await test_session.refresh(twelve)
    assert twelve.config["allowed_sources"] == []
    assert twelve.name == "old name"

    report = await provisioning.provision_registry(url, deployment_target="production")
    assert report.changed_dataset_keys == ("us_equity_eod", "us_equity_fmp_eod")
    await test_session.refresh(twelve)
    assert twelve.config["allowed_sources"] == ["twelve_data"]
    assert twelve.name == "美股日K（Twelve Data 補缺）"


class _FakeResult:
    def __init__(self, configs: dict[str, dict]):
        self.configs = configs

    def mappings(self):
        return self

    def all(self):
        return [
            {**seed, "config": self.configs[seed["dataset_key"]]} for seed in provisioning.DATASETS
        ]


class _FakeConnection:
    def __init__(self, config: dict, *, fail_update: bool = False):
        self.configs = {
            dataset["dataset_key"]: deepcopy(dataset["config"]) for dataset in provisioning.DATASETS
        }
        self.configs["tw_equity_eod"] = config
        self.fail_update = fail_update
        self.updated = False

    async def execute(self, statement, params=None):
        sql = str(statement)
        if "SELECT dataset_key, config" in sql:
            return _FakeResult(self.configs)
        if "UPDATE dataset_registry" in sql:
            self.updated = True
            if self.fail_update:
                raise RuntimeError("simulated update failure")
        return _FakeResult(self.configs)


class _FakeTransaction:
    def __init__(self, connection: _FakeConnection):
        self.connection = connection
        self.rolled_back = False

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, _exc, _tb):
        self.rolled_back = exc_type is not None
        return False


class _FakeEngine:
    def __init__(self, transaction: _FakeTransaction):
        self.transaction = transaction
        self.disposed = False

    def begin(self):
        return self.transaction

    async def dispose(self):
        self.disposed = True


@pytest.mark.asyncio
async def test_update_failure_rolls_back_and_disposes_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakeConnection(_config(), fail_update=True)
    transaction = _FakeTransaction(connection)
    engine = _FakeEngine(transaction)
    monkeypatch.setattr(provisioning, "create_async_engine", lambda *args, **kwargs: engine)

    with pytest.raises(RuntimeError, match="simulated update failure"):
        await provisioning.provision_registry("postgresql://unused", deployment_target="staging")

    assert connection.updated is True
    assert transaction.rolled_back is True
    assert engine.disposed is True


def test_cd_passes_target_explicitly_after_migration() -> None:
    workflow = DEPLOY_HELPER_PATH.read_text(encoding="utf-8")
    migration_marker = "alembic upgrade head"
    provisioning_marker = '--deployment-target "$APP_ENVIRONMENT"'
    assert migration_marker in workflow
    assert provisioning_marker in workflow
    assert "python /app/scripts/provision_registry.py" in workflow
    provisioning_index = workflow.index("python /app/scripts/provision_registry.py")
    assert workflow.index(migration_marker) < provisioning_index
    assert workflow.index(provisioning_marker, provisioning_index) > provisioning_index
