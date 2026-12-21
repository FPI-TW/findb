"""Exercise runner decisions and crash recovery with a stateful Docker boundary."""

import copy
import importlib.util
import json
import re
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest
from script_env import script_env

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infra/deploy"
sys.path.insert(0, str(DEPLOY))
import deployment_receipt as receipt  # noqa: E402
import deployment_timing as timing  # noqa: E402
import deployment_transaction as transaction  # noqa: E402
import release_manifest as manifest_tool  # noqa: E402

SHA = "a" * 64
TX = SHA + "-12-1"
COMMAND = "11111111-1111-1111-1111-111111111111"


def manifest(unit="fetcher", target="staging"):
    account = "439622209937" if target == "staging" else "289112218471"
    return {
        "schema_version": 4,
        "deployment_protocol": "single-pass-v1",
        "unit": unit,
        "deployment_target": target,
        "commit_sha": "b" * 40,
        "images": {
            name: repository + "@sha256:" + "c" * 64
            for name, repository in manifest_tool.image_repositories(
                target, unit, f"{account}.dkr.ecr.ap-southeast-1.amazonaws.com"
            ).items()
        },
        "migration_revision": "none" if unit == "fetcher" else "d" * 12,
        "release_tag": "" if target == "staging" else f"{unit}-v1.0.0",
        "runtime_profile": "unified",
    }


def decision(m=None, tx=TX):
    m = m or manifest()
    prefix = m["unit"] + ("/production" if m["deployment_target"] == "production" else "")
    return {
        **m,
        "state": "accepted",
        "phase": "healthy",
        "transaction_id": tx,
        "bundle_sha256": SHA,
        "bundle_key": f"{prefix}/accepted/{m['commit_sha']}/{SHA}.tar",
        "workflow_run_id": "12",
        "workflow_run_attempt": tx.rsplit("-", 1)[-1],
        "ssm_command_id": COMMAND,
    }


@pytest.mark.parametrize("unit", ["findb", "fetcher"])
@pytest.mark.parametrize("target", ["staging", "production"])
def test_exact_decision_binds_all_release_fields(unit, target):
    m = manifest(unit, target)
    record = decision(m)
    receipt.validate(record, m, bundle_sha=SHA, transaction_id=TX)
    for key in (
        "unit",
        "deployment_target",
        "commit_sha",
        "images",
        "migration_revision",
        "release_tag",
        "bundle_key",
        "bundle_sha256",
        "phase",
        "deployment_protocol",
        "ssm_command_id",
        "workflow_run_id",
    ):
        invalid = {**record, key: "wrong"}
        with pytest.raises(ValueError):
            receipt.validate(invalid, m, bundle_sha=SHA, transaction_id=TX)


@pytest.mark.parametrize("unit", ["findb", "fetcher"])
def test_schema_3_evidence_is_no_longer_accepted(unit):
    # The two-phase schema-3 protocol is retired (#744): neither a schema-3
    # release nor a schema-3 acceptance record is a valid decision any more.
    m = manifest(unit)
    record = decision(m)
    with pytest.raises(ValueError, match="schema mismatch"):
        receipt.validate({**record, "schema_version": 3}, m, bundle_sha=SHA)
    legacy = {key: value for key, value in m.items() if key != "deployment_protocol"}
    with pytest.raises(ValueError, match="schema mismatch"):
        receipt.validate(
            {**record, "schema_version": 3},
            {**legacy, "schema_version": 3},
            bundle_sha=SHA,
        )
    with pytest.raises(ValueError, match="schema mismatch"):
        receipt.validate(record, legacy, bundle_sha=SHA)


@pytest.mark.parametrize("unit", ["findb", "fetcher"])
def test_deploy_workflow_runs_only_the_single_pass_transaction(unit):
    text = (ROOT / f".github/workflows/{unit}-deploy.yml").read_text()
    # No schema-3 acceptance, no separate activation, no host-level mode export:
    # the transaction itself runs the deploy script in apply mode.
    assert "schema_version == 3" not in text
    assert "_activate_marker" not in text
    assert f"{unit.upper()}_DEPLOY_MODE" not in text
    assert 'deployment_transaction.py\\" apply --root' in text
    for workflow in ("production-release.yml", "production-promote.yml"):
        assert "3" not in "".join(
            line
            for line in (ROOT / ".github/workflows" / workflow).read_text().splitlines()
            if "schema_version" in line
        )


def test_previous_acceptance_is_not_a_decision_for_replay():
    previous = decision(tx=SHA + "-12-2")
    receipt.validate(previous, manifest(), bundle_sha=SHA)
    with pytest.raises(ValueError, match="another attempt"):
        receipt.validate(previous, manifest(), bundle_sha=SHA, transaction_id=TX)


def row(name, *, original=False):
    return {
        "Id": ("old-" if original else "new-") + name,
        "Name": "/" + name,
        "Config": {
            "Image": "old-image" if original else "new-image",
            "Labels": {} if original else {transaction.LABEL: TX},
            "Env": ["SECRET=must-not-be-journaled"],
        },
        "State": {
            "Running": True,
            "Status": "running",
            "ExitCode": 0,
            "OOMKilled": False,
            "Error": "",
        },
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped" if original else "no"}},
        "RestartCount": 0,
    }


@pytest.fixture
def host(tmp_path, monkeypatch):
    tx = object.__new__(transaction.Transaction)
    tx.root = tmp_path / "releases" / TX
    tx.root.mkdir(parents=True)
    tx.base = tmp_path
    tx.unit, tx.tx = "fetcher", TX
    tx.names = transaction.FETCHER_NAMES
    tx.manifest = manifest()
    tx.directory = tmp_path / "transactions" / TX
    tx.directory.mkdir(parents=True)
    tx.path = tx.directory / "journal.json"
    tx.timer = "findb-deployment-recovery-fetcher"
    old_root = tmp_path / "releases" / "previous"
    old_root.mkdir()
    (tmp_path / "current").symlink_to(old_root)
    originals = [row(name, original=True) for name in tx.names]
    state = {"rows": copy.deepcopy(originals), "calls": [], "decision": decision()}
    journal = {
        "phase": "healthy",
        "unit": tx.unit,
        "transaction_id": TX,
        "previous_root": str(old_root),
        "originals": [transaction.summary(r) for r in originals],
        "healthy": [],
        "bucket": "test-bucket",
        "deadline": 0,
        "boot_id": "original-boot",
    }
    for r in state["rows"]:
        r["State"].update(Running=False, Status="exited")
        r["Name"] += "-previous"
    state["rows"].extend(row(n) for n in tx.names)
    journal["healthy"] = transaction.healthy(state["rows"], tx.names, TX)
    tx.save(journal)
    monkeypatch.setattr(tx, "load", lambda: json.loads(tx.path.read_text()))
    monkeypatch.setattr(tx, "lock", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(transaction, "inventory", lambda: copy.deepcopy(state["rows"]))
    monkeypatch.setattr(transaction, "boot_id", lambda: "original-boot")

    def command(*args, **kwargs):
        state["calls"].append(args)
        if args[0] == "aws":
            if isinstance(state["decision"], Exception):
                raise state["decision"]
            return json.dumps(state["decision"])
        assert args[0] == "docker"
        op = args[1]
        if op == "update":
            for r in state["rows"]:
                if r["Id"] in args[4:]:
                    r["HostConfig"]["RestartPolicy"]["Name"] = args[3]
            return ""
        r = next((r for r in state["rows"] if r["Id"] == args[-1]), None)
        if op == "rename":
            r = next(r for r in state["rows"] if r["Id"] == args[2])
            r["Name"] = "/" + args[3]
        elif op == "inspect":
            return json.dumps([r])
        elif op in ("stop", "start"):
            r["State"].update(
                Running=op == "start", Status="running" if op == "start" else "exited"
            )
        elif op == "rm":
            assert not r["State"]["Running"]
            state["rows"].remove(r)
        else:
            raise AssertionError(args)
        return ""

    monkeypatch.setattr(transaction, "run", command)
    return tx, journal, state


def test_finalize_never_restarts_or_recreates_healthy_consumers(host):
    tx, journal, state = host
    tx.finalize_locked(journal)
    assert tx.load()["phase"] == "committed"
    assert (tx.base / "current").readlink() == tx.root
    assert len(state["rows"]) == len(transaction.FETCHER_NAMES)
    assert all(r["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped" for r in state["rows"])
    assert not any(
        c[0:2] in (("docker", "start"), ("docker", "run"), ("docker", "stop"))
        for c in state["calls"]
    )
    assert "must-not-be-journaled" not in tx.path.read_text()
    tx.finalize_locked(tx.load())  # idempotent


@pytest.mark.parametrize("change", ["missing", "restarted", "replaced", "wrong_image", "oom"])
def test_changed_healthy_identity_cannot_be_committed(host, change):
    tx, journal, state = host
    target = state["rows"][-1]
    if change == "missing":
        state["rows"].pop()
    if change == "restarted":
        target["RestartCount"] = 1
    if change == "replaced":
        target["Id"] = "impostor"
    if change == "wrong_image":
        target["Config"]["Image"] = "impostor"
    if change == "oom":
        target["State"]["OOMKilled"] = True
    with pytest.raises(ValueError):
        tx.finalize_locked(journal)
    assert tx.load()["phase"] == "healthy"
    assert not any(c[:2] == ("docker", "rm") for c in state["calls"])


@pytest.mark.parametrize(
    "failure", [RuntimeError("network unavailable"), decision(tx=SHA + "-12-2")]
)
def test_missing_or_old_decision_restores_all_twelve_originals(host, failure):
    tx, journal, state = host
    state["decision"] = failure
    tx.recover()
    assert tx.load()["phase"] == "aborted"
    assert {(r["Id"], r["Name"]) for r in state["rows"]} == {
        (r["id"], "/" + r["name"]) for r in journal["originals"]
    }
    assert all(r["State"]["Running"] for r in state["rows"])
    assert (tx.base / "current").readlink() == Path(journal["previous_root"])


def test_watchdog_finishes_durable_acceptance_without_second_activation(host):
    tx, _, state = host
    tx.recover()
    assert tx.load()["phase"] == "committed"
    assert not any(c[:2] == ("docker", "run") for c in state["calls"])


def test_watchdog_waits_for_live_lease_but_recovers_after_reboot(host, monkeypatch):
    tx, journal, state = host
    journal["deadline"] = transaction.time.time() + 120
    tx.save(journal)
    tx.recover()
    assert not state["calls"]
    state["decision"] = RuntimeError("offline")
    monkeypatch.setattr(transaction, "boot_id", lambda: "new-boot")
    tx.recover()
    assert tx.load()["phase"] == "aborted"


def test_partial_apply_rollback_does_not_touch_unrelated_container(host):
    tx, journal, state = host
    unrelated = row("unrelated", original=True)
    state["rows"].append(unrelated)
    journal["phase"] = "applying"
    tx.abort_locked(journal)
    assert unrelated in state["rows"]
    assert not any("old-unrelated" in c for c in state["calls"])


def test_journal_is_atomic_private_and_does_not_reuse_stale_temp(tmp_path):
    path = tmp_path / "journal.json"
    path.with_suffix(".tmp").write_text("interrupted")
    transaction.atomic_json(path, {"phase": "healthy"})
    transaction.atomic_json(path, {"phase": "committed"})
    assert json.loads(path.read_text()) == {"phase": "committed"}
    assert path.stat().st_mode & 0o777 == 0o600


LOOKUP_HTML = '<h1 class="title">金融商品查詢</h1>'.encode()
LOOKUP_URL = "https://example.test/dashboard/lookup"


@pytest.mark.parametrize(
    "status, body, healthy",
    [
        (200, LOOKUP_HTML, True),
        (200, b"<h1>Login</h1>", False),
        (521, b"", False),
        (307, b"", False),
    ],
)
def test_lookup_redirect_verifies_final_page(monkeypatch, status, body, healthy):
    calls = []

    def curl(args, **kwargs):
        calls.append(args[-1])
        assert "--globoff" in args and "-L" not in args
        if len(calls) == 1:
            data = f"\n307\ntext/html\n{LOOKUP_URL}?p=1".encode()
        else:
            data = body + f"\n{status}\ntext/html; charset=utf-8\n".encode()
        return subprocess.CompletedProcess(args, 0, data)

    monkeypatch.setattr(timing.subprocess, "run", curl)
    assert timing.lookup_sample("example.test") == ([307, status], healthy)
    assert calls == [LOOKUP_URL, LOOKUP_URL + "?p=1"]


@pytest.mark.parametrize(
    "target",
    [
        "http://example.test/dashboard/lookup?p=1",
        "https://example.test/login?p=1",
        "https://example.test@other.test/dashboard/lookup?p=1",
        "https://example.test:444/dashboard/lookup?p=1",
        LOOKUP_URL,
        "",
    ],
)
def test_lookup_rejects_unexpected_redirect(monkeypatch, target):
    def curl(args, **kwargs):
        assert args[-1] == LOOKUP_URL
        return subprocess.CompletedProcess(args, 0, f"\n307\ntext/html\n{target}".encode())

    monkeypatch.setattr(timing.subprocess, "run", curl)
    assert timing.lookup_sample("example.test") == ([307], False)


@pytest.mark.parametrize(
    "code, content_type, healthy",
    [
        (200, "text/html", True),
        (200, "application/json", False),
        (521, "text/html", False),
    ],
)
def test_lookup_direct_response(monkeypatch, code, content_type, healthy):
    def curl(args, **kwargs):
        data = LOOKUP_HTML + f"\n{code}\n{content_type}\n".encode()
        return subprocess.CompletedProcess(args, 0, data)

    monkeypatch.setattr(timing.subprocess, "run", curl)
    assert timing.lookup_sample("example.test") == ([code], healthy)


def test_lookup_deadline_and_invalid_page(monkeypatch):
    times = iter([0, 0, 3.1])
    monkeypatch.setattr(timing.time, "monotonic", lambda: next(times))

    def curl(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, f"\n307\ntext/html\n{LOOKUP_URL}?p=1".encode())

    monkeypatch.setattr(timing.subprocess, "run", curl)
    assert timing.lookup_sample("example.test") == ([307, 0], False)
    samples = [("a", 200, True), ("b", 521, False), ("c", 200, False), ("d", 200, True)]
    assert timing.availability(samples)["windows"] == [
        {"last_success": "a", "first_failure": "b", "status": 521, "recovered": "d"}
    ]


def test_public_probe_preserves_open_windows_and_request_errors():
    result = timing.availability(
        [("a", 503, False), ("b", 200, True), ("c", 0, False), ("d", 502, False)]
    )
    assert result["windows"] == [
        {"last_success": None, "first_failure": "a", "status": 503, "recovered": "b"},
        {"last_success": "b", "first_failure": "c", "status": 0, "recovered": None},
    ]


def test_timing_subtracts_only_exclusive_wait_and_verify():
    def iso(second):
        return f"2026-11-09T00:{second // 60:02}:{second % 60:02}Z"

    def job(name, start, end, steps=()):
        return {
            "name": name,
            "started_at": iso(start),
            "completed_at": iso(end),
            "conclusion": "success",
            "steps": list(steps),
        }

    wait = {
        "name": "Wait for same-revision FinDB staging rollout",
        "started_at": iso(100),
        "completed_at": iso(180),
        "conclusion": "success",
    }
    jobs = [
        job("verify / backend", 0, 100),
        job("verify / migrations", 0, 60),
        job("publish", 40, 80),
        job("deploy / deploy", 100, 250, [wait]),
    ]
    result = timing.report(jobs, "2026-11-08T23:59:53Z")
    assert result["queue_seconds"] == 7
    assert result["trigger_to_completion_seconds"] == 257
    assert result["stages"][-1]["steps"][0]["started_at"] == iso(100)
    assert result["wall_seconds"] == 250
    assert result["verify_seconds"] == 60
    assert result["dependency_wait_seconds"] == 80
    assert result["deployment_seconds"] == 110
    jobs[-1]["conclusion"] = "failure"
    assert timing.report(jobs)["status"] == "failed"


def test_new_manifest_bundles_protocol_tools_and_rejects_v3():
    # Schema 3 (the two-phase protocol) is retired (#744); every bundle carries the
    # transaction tools.
    for unit in ("findb", "fetcher"):
        with pytest.raises(manifest_tool.ManifestError, match="schema_version"):
            manifest_tool.bundle_paths(unit, 3)
        assert "infra/deploy/deployment_transaction.py" in manifest_tool.bundle_paths(unit)
    contracts = manifest_tool.load_contract_manifest(ROOT / "contracts/manifest.json")
    m = manifest()
    m.update(
        account_id="439622209937",
        registry=manifest_tool.REGISTRY,
        fetcher_bundle_version=manifest_tool.FETCHER_BUNDLE_VERSION,
        created_by_run_id="12",
        contract_versions=list(contracts.versions),
        contract_manifest_sha256=contracts.canonical_sha256,
    )
    with manifest_tool.SourceBundleReader(ROOT) as source:
        m["deployment_source_bundle_sha256"] = source.deployment_source_bundle_sha256("fetcher", 4)
        manifest_tool.validate_manifest(m, contracts, source)
    m["deployment_protocol"] = "unknown"
    with pytest.raises(manifest_tool.ManifestError):
        manifest_tool.validate_manifest(m, contracts)


def test_normal_post_findb_recovery_has_no_fixed_wait():
    spec = importlib.util.spec_from_file_location(
        "recovery_for_single_pass", DEPLOY / "check_fetcher_runtime_recovery.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    snapshot = (("name", "id", "image", 0, "start", True),)
    assert (
        module.wait_until_recovered(
            lambda: snapshot,
            stable_seconds=0,
            timeout_seconds=180,
            poll_seconds=5,
            sleep=calls.append,
        )
        == snapshot
    )
    assert calls == []


@pytest.mark.parametrize("failed_put", [1, 2, 3])
def test_runner_does_not_publish_decision_after_storage_failure(tmp_path, monkeypatch, failed_put):
    m = manifest()
    mp = tmp_path / "manifest.json"
    mp.write_text(json.dumps(m))
    bundle = tmp_path / "bundle.tar"
    bundle.write_bytes(b"bundle")
    calls = []

    def aws(args, **kwargs):
        calls.append(args)
        if len(calls) == failed_put:
            return subprocess.CompletedProcess(args, 1, "", '{"Code":"AccessDenied"}')
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subprocess, "run", aws)
    with pytest.raises(RuntimeError):
        receipt.publish(
            manifest_path=mp,
            bundle_path=bundle,
            bucket="bucket",
            kms_key="kms",
            command_id=COMMAND,
            validator_sha="e" * 64,
            run_id="12",
            attempt="1",
        )
    assert len(calls) == failed_put
    if failed_put < 3:
        assert all("/transactions/" not in call[call.index("--key") + 1] for call in calls)


@pytest.mark.parametrize("change", ["id", "image", "started_at"])
def test_common_observation_rejects_replacement_during_window(host, monkeypatch, change):
    tx, _, state = host
    clock = [0.0]
    monkeypatch.setattr(transaction.time, "monotonic", lambda: clock[0])

    def sleep(seconds):
        clock[0] += seconds
        target = state["rows"][-1]
        if change == "id":
            target["Id"] = "replacement"
        elif change == "image":
            target["Config"]["Image"] = "replacement"
        else:
            target["State"]["StartedAt"] = "replacement"

    monkeypatch.setattr(transaction.time, "sleep", sleep)
    with pytest.raises(ValueError, match="identity changed"):
        transaction.observe(tx.names, tx.tx, 25)


@pytest.mark.parametrize("compatible", [True, False])
def test_findb_recovery_uses_previous_exact_revision_without_downgrade(
    host, monkeypatch, compatible
):
    tx, journal, state = host
    tx.unit = "findb"
    journal["unit"] = "findb"
    journal["environment"] = {"APP_ENVIRONMENT": "staging"}
    previous = manifest("findb")
    (Path(journal["previous_root"]) / "release-manifest.json").write_text(json.dumps(previous))
    restore_environments = []

    def execute(command, env, journal):
        assert command.name == "deploy_findb_aws.sh"
        assert journal["phase"] == "restoring"
        restore_environments.append(env)
        if not compatible:
            raise RuntimeError("database revision incompatible")

    monkeypatch.setattr(tx, "execute_host", execute)
    tx.abort_locked(journal)
    assert tx.load()["phase"] == ("aborted" if compatible else "recovery_required")
    assert not any(transaction.owned(r, TX) for r in state["rows"])
    assert len(restore_environments) == 1
    env = restore_environments[0]
    assert env["FINDB_DEPLOY_MODE"] == "activate"
    assert env["PREDEPLOY_EXPECTED_ALEMBIC_REVISION"] == previous["migration_revision"]
    assert "FINDB_TRANSACTION_COMPOSE_FILE" not in env
    assert env["FINDB_IMAGE_REF"] == previous["images"]["backend"]


FINDB_HOST_SCRIPT = ROOT / "infra/deploy/runtime-secrets/deploy_findb_aws.sh"
FINDB_SCRIPT_INPUTS = (
    "AWS_REGION",
    "AWS_ACCOUNT_ID",
    "APP_ENVIRONMENT",
    "ECR_REGISTRY",
    "FINDB_PUBLIC_HOST",
    "FINDB_IMAGE_REF",
    "DASHBOARD_IMAGE_REF",
    "PREDEPLOY_EXPECTED_ALEMBIC_REVISION",
    "PREDEPLOY_EXPECTED_RDS_ENDPOINT",
    "FINDB_RELEASE_ROOT",
)


def run_findb_host_script(tmp_path, inputs, deploy_mode):
    """Run the real host script with logging Docker/AWS/sudo/install boundaries.

    A non-live nginx directory makes an accepted mode stop at the first host
    guard after the mode gate, before any Docker, AWS, sudo or file mutation.
    """
    fake_bin = tmp_path / "host-bin"
    fake_bin.mkdir(exist_ok=True)
    calls = tmp_path / "host-calls"
    for name in ("docker", "aws", "sudo", "install", "curl"):
        (fake_bin / name).write_text(f'#!/bin/sh\nprintf "{name} %s\\n" "$*" >> "{calls}"\n')
        (fake_bin / name).chmod(0o755)
    env = {
        **script_env(),
        **inputs,
        "PATH": f"{fake_bin}:{script_env()['PATH']}",
        "FINDB_NGINX_CONFIG_DIR": str(tmp_path / "not-the-live-nginx-dir"),
    }
    if deploy_mode is not None:
        env["FINDB_DEPLOY_MODE"] = deploy_mode
    completed = subprocess.run(
        ["bash", str(FINDB_HOST_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return completed, calls.read_text().splitlines() if calls.exists() else []


def findb_restore_environment(host, monkeypatch):
    """The environment the real FinDB abort hands to the previous release."""
    tx, journal, _ = host
    tx.unit = "findb"
    journal["unit"] = "findb"
    journal["environment"] = {
        "AWS_REGION": "ap-southeast-1",
        "AWS_ACCOUNT_ID": "439622209937",
        "APP_ENVIRONMENT": "staging",
        "ECR_REGISTRY": "439622209937.dkr.ecr.ap-southeast-1.amazonaws.com",
        "FINDB_PUBLIC_HOST": "findb.example.test",
        "PREDEPLOY_EXPECTED_RDS_ENDPOINT": "db.example.test",
    }
    previous_root = Path(journal["previous_root"])
    (previous_root / "release-manifest.json").write_text(json.dumps(manifest("findb")))
    (previous_root / "docker-compose.prod.yml").write_text("services: {}\n")
    restore_environments = []
    monkeypatch.setattr(
        tx,
        "execute_host",
        lambda command, env, journal: restore_environments.append(env),
    )
    tx.abort_locked(journal)
    assert len(restore_environments) == 1
    return restore_environments[0]


def test_findb_host_script_accepts_the_transaction_apply_and_restore_activate_modes(
    host, monkeypatch, tmp_path
):
    # A FinDB abort runs the previous release's own copy of this script, so
    # every release must keep accepting the exact mode the restore path sends.
    restore = findb_restore_environment(host, monkeypatch)
    inputs = {name: restore[name] for name in FINDB_SCRIPT_INPUTS}
    source = (DEPLOY / "deployment_transaction.py").read_text()
    assert '"FINDB_DEPLOY_MODE": "activate",' in source
    assert 'f"{self.unit.upper()}_DEPLOY_MODE": "apply",' in source
    for mode in (restore["FINDB_DEPLOY_MODE"], "apply"):
        completed, calls = run_findb_host_script(tmp_path, inputs, mode)
        assert completed.returncode == 1
        assert "reason=deploy_mode_invalid" not in completed.stderr
        assert "reason=staging_nginx_config_path_invalid" in completed.stderr, completed.stderr
        assert calls == []
    assert restore["FINDB_DEPLOY_MODE"] == "activate"


@pytest.mark.parametrize("deploy_mode", ["candidate", "", None, "APPLY", "replay", "activate "])
def test_findb_host_script_rejects_retired_or_unknown_modes_before_any_host_action(
    host, monkeypatch, tmp_path, deploy_mode
):
    restore = findb_restore_environment(host, monkeypatch)
    inputs = {name: restore[name] for name in FINDB_SCRIPT_INPUTS}
    completed, calls = run_findb_host_script(tmp_path, inputs, deploy_mode)
    assert completed.returncode == 1
    assert "findb_aws_deploy=failed reason=deploy_mode_invalid" in completed.stderr
    assert "staging_nginx_config_path_invalid" not in completed.stderr
    assert calls == []


@pytest.mark.parametrize(
    ("mode", "replay", "unchanged"),
    [
        ("activate", "", False),
        ("apply", "true", False),
        ("apply", "false", False),
        ("apply", "false", True),
    ],
)
def test_findb_restore_activation_never_upgrades_the_schema(tmp_path, mode, replay, unchanged):
    # Run both database blocks of the real script with Docker forwarding the
    # container command to logging python/alembic fakes.
    helper = FINDB_HOST_SCRIPT.read_text()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "calls"
    (fake_bin / "docker").write_text(
        '#!/usr/bin/env bash\nset -euo pipefail\nwhile [ "$1" != ingest ]; do shift; done\n'
        'shift\nexec "$@"\n'
    )
    for name in ("python", "alembic"):
        (fake_bin / name).write_text(f'#!/bin/sh\nprintf "{name} %s\\n" "$*" >> "{calls}"\n')
    for command in fake_bin.iterdir():
        command.chmod(0o755)
    env = {
        **script_env(),
        "PATH": f"{fake_bin}:{script_env()['PATH']}",
        "APP_ENVIRONMENT": "staging",
        "FINDB_DEPLOY_MODE": mode,
        "PREDEPLOY_EXPECTED_ALEMBIC_REVISION": "previous-revision",
        "PREDEPLOY_EXPECTED_RDS_ENDPOINT": "db.example.test",
    }
    env["FINDB_SCHEMA_UNCHANGED"] = str(unchanged).lower()
    if replay:
        env["DEPLOYMENT_REPLAY"] = replay
    for block in ("MIGRATION_CHECK_SCRIPT", "MIGRATION_SCRIPT"):
        script = helper.split(f"<<'{block}'\n", 1)[1].split(f"\n{block}", 1)[0]
        completed = subprocess.run(
            ["bash", "-s", "--", "/compose.yml"],
            input=script,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        assert completed.returncode == 0, completed.stderr
    logged = calls.read_text().splitlines()
    if unchanged:
        assert not any(line.startswith("alembic") for line in logged)
        assert sum("--require-exact-alembic-revision" in line for line in logged) == 2
        for script in (
            "reconcile_database_privileges.py",
            "reconcile_deployment_credentials.py",
            "provision_registry.py",
        ):
            assert any(script in line and "--check-only" not in line for line in logged)
        return
    if mode == "apply" and replay == "false":
        # Control: the same harness observes the schema upgrade of a new release.
        assert "alembic upgrade head" in logged
        return
    assert not any(line.startswith("alembic") for line in logged)
    assert len(logged) == 3
    for check in (logged[0], logged[2]):
        assert "predeploy_db_check.py" in check
        assert "--expected-alembic-revision previous-revision" in check
        assert "--require-exact-alembic-revision" in check
        assert "--allow-empty-database-bootstrap" not in check
    assert (
        "reconcile_deployment_credentials.py --deployment-target staging --check-only"
        in (logged[1])
    )
    assert not any(
        script in line
        for line in logged
        for script in (
            "preflight_catalog_schedule.py",
            "reconcile_database_privileges.py",
            "provision_registry.py",
        )
    )


def test_findb_host_script_requires_a_mode_inside_the_database_blocks(tmp_path):
    helper = FINDB_HOST_SCRIPT.read_text()
    # No default mode anywhere: the gate and both database blocks need a value.
    assert re.search(r"FINDB_DEPLOY_MODE:-[^}]", helper) is None
    (tmp_path / "docker").write_text("#!/bin/sh\nexit 99\n")
    (tmp_path / "docker").chmod(0o755)
    for block in ("MIGRATION_CHECK_SCRIPT", "MIGRATION_SCRIPT"):
        script = helper.split(f"<<'{block}'\n", 1)[1].split(f"\n{block}", 1)[0]
        completed = subprocess.run(
            ["bash", "-s", "--", "/compose.yml"],
            input=script,
            env={
                **script_env(),
                "PATH": f"{tmp_path}:{script_env()['PATH']}",
                "PREDEPLOY_EXPECTED_ALEMBIC_REVISION": "revision",
                "PREDEPLOY_EXPECTED_RDS_ENDPOINT": "db.example.test",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        assert completed.returncode != 0
        assert "deployment mode is required" in completed.stderr


@pytest.mark.parametrize(
    "module_name",
    ["deployment_receipt", "check_fetcher_host", "check_fetcher_runtime_recovery"],
)
def test_v4_host_evidence_requires_committed_receipt_and_exact_container(
    tmp_path, monkeypatch, module_name
):
    import importlib
    from types import SimpleNamespace

    module = importlib.import_module(module_name)
    directory = tmp_path / "transactions" / TX
    directory.mkdir(parents=True, mode=0o700)
    target = row("consumer")
    journal = {"phase": "healthy", "healthy": [transaction.summary(target)]}
    transaction.atomic_json(directory / "journal.json", journal)
    transaction.atomic_json(directory / "receipt.json", decision())
    original_lstat = Path.lstat

    def root_owned(path):
        info = original_lstat(path)
        return SimpleNamespace(st_mode=info.st_mode, st_uid=0)

    monkeypatch.setattr(Path, "lstat", root_owned)
    assert not module.committed_runtime(target, tmp_path)
    journal["phase"] = "committed"
    transaction.atomic_json(directory / "journal.json", journal)
    assert module.committed_runtime(target, tmp_path)
    target["Id"] = "unknown"
    assert not module.committed_runtime(target, tmp_path)
    target["Id"] = journal["healthy"][0]["id"]
    transaction.atomic_json(directory / "receipt.json", {**decision(), "transaction_id": "other"})
    assert not module.committed_runtime(target, tmp_path)


@pytest.mark.parametrize("fail_backend", [False, True])
def test_parallel_publication_waits_for_both_images_before_exposing_outputs(tmp_path, fail_backend):
    import os

    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/findb-cd.yml").read_text())
    step = next(s for s in workflow["jobs"]["publish"]["steps"] if s.get("id") == "images")
    helper = tmp_path / "infra/deploy/runtime-secrets/build_ecr_image_if_missing.sh"
    helper.parent.mkdir(parents=True)
    helper.write_text("""#!/bin/bash
set -euo pipefail
name="${1##*/}"
touch "$RUNNER_TEMP/$name-started"
# Neither helper can finish until both have started: serial execution fails.
for attempt in {1..200}; do
  if [ -f "$RUNNER_TEMP/backend-started" ] && [ -f "$RUNNER_TEMP/dashboard-started" ]; then break; fi
  sleep 0.01
done
[ -f "$RUNNER_TEMP/backend-started" ] && [ -f "$RUNNER_TEMP/dashboard-started" ]
if [ "$name" = backend ] && [ "$FAIL_BACKEND" = true ]; then exit 7; fi
printf 'image_ref=%s@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\\n' "$1" >> "$GITHUB_OUTPUT"
""")
    helper.chmod(0o755)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, script in (
        ("aws", '#!/bin/sh\necho "$ACCOUNT"\n'),
        ("docker", "#!/bin/sh\ncat >/dev/null\n"),
    ):
        executable = bindir / name
        executable.write_text(script)
        executable.chmod(0o755)
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=tmp_path,
        env={
            "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(output),
            "ACCOUNT": "439622209937",
            "AWS_REGION": "ap-southeast-1",
            "REGISTRY": "registry",
            "BACKEND": "registry/backend",
            "DASHBOARD": "registry/dashboard",
            "FAIL_BACKEND": str(fail_backend).lower(),
        },
        capture_output=True,
        timeout=10,
    )
    assert (result.returncode != 0) == fail_backend, result.stderr
    assert (tmp_path / "backend-started").exists()
    assert (tmp_path / "dashboard-started").exists()
    if fail_backend:
        assert not output.exists()
    else:
        assert len(output.read_text().splitlines()) == 2


@pytest.mark.parametrize("original", [True, False])
def test_unclean_shutdown_blocks_automatic_restart_and_requires_recovery(host, original):
    tx, journal, state = host
    target = state["rows"][0 if original else -1]
    target["State"]["ExitCode"] = 137
    with pytest.raises(ValueError, match="shutdown not graceful"):
        tx.abort_locked(journal)
    assert tx.load()["phase"] == "recovery_required"
    assert not any(call[:2] == ("docker", "start") for call in state["calls"])


@pytest.mark.parametrize(
    "change",
    [
        {"Config": {"Image": "impostor"}},
        {"State": {"Running": True, "Status": "running"}},
        {"State": {"ExitCode": 137}},
        {"State": {"OOMKilled": True}},
    ],
)
def test_committed_cleanup_never_deletes_an_original_whose_identity_changed(host, change):
    """The script leaves originals to finalize; a changed one is never removed."""
    tx, journal, state = host
    original = state["rows"][0]
    for section, values in change.items():
        original[section].update(values)

    with pytest.raises(ValueError, match="original cleanup identity unsafe"):
        tx.finalize_locked(journal)

    # The commit stands: the new release is current and is not rolled back.
    assert tx.load()["phase"] == "committed"
    assert not tx.load().get("cleanup_completed")
    assert (tx.base / "current").readlink() == tx.root
    assert not any(call[:2] == ("docker", "rm") for call in state["calls"])
    assert {r["id"] for r in journal["originals"]} <= {r["Id"] for r in state["rows"]}


@pytest.mark.parametrize(
    "ending",
    [
        {"ExitCode": 137},
        {"ExitCode": 1},
        {"OOMKilled": True},
        {"Error": "private-error"},
    ],
)
def test_abort_never_restarts_an_original_that_did_not_stop_gracefully(host, ending):
    tx, journal, state = host
    state["rows"][0]["State"].update(ending)

    with pytest.raises(ValueError, match="^original runtime shutdown not graceful$"):
        tx.abort_locked(journal)

    assert tx.load()["phase"] == "recovery_required"
    assert not any(
        call[:2] in (("docker", "start"), ("docker", "rename")) for call in state["calls"]
    )
    assert {r["id"] for r in journal["originals"]} <= {r["Id"] for r in state["rows"]}
    assert (tx.base / "current").readlink() == Path(journal["previous_root"])


@pytest.mark.parametrize("exit_code", [2, 1])
def test_a_provisional_consumer_that_returned_by_itself_does_not_block_the_restore(host, exit_code):
    """A start the Source rejected ends the new consumer with its own exit code."""
    tx, journal, state = host
    state["rows"][-1]["State"].update(Running=False, Status="exited", ExitCode=exit_code)

    tx.abort_locked(journal)

    assert tx.load()["phase"] == "aborted"
    assert {(r["Id"], r["Name"]) for r in state["rows"]} == {
        (r["id"], "/" + r["name"]) for r in journal["originals"]
    }
    assert all(r["State"]["Running"] for r in state["rows"])


@pytest.mark.parametrize(
    "ending",
    [
        # Killed rather than returned.
        {"Running": False, "Status": "exited", "ExitCode": 137},
        {"Running": False, "Status": "exited", "ExitCode": 2, "OOMKilled": True},
        {"Running": False, "Status": "exited", "ExitCode": 2, "Error": "private-error"},
        # Still running: the abort stops it, so it must drain like any other.
        {"ExitCode": 2},
    ],
)
def test_a_killed_or_undrained_provisional_consumer_still_requires_recovery(host, ending):
    tx, journal, state = host
    state["rows"][-1]["State"].update(ending)

    with pytest.raises(ValueError, match="shutdown not graceful"):
        tx.abort_locked(journal)

    assert tx.load()["phase"] == "recovery_required"
    assert not any(call[:2] == ("docker", "start") for call in state["calls"])


def test_transaction_owns_only_full_market_and_historical_consumers():
    # A Full and a historical consumer per provider lane: FinLab adds its intraday lane
    # and FMP its equity lane.
    assert len(transaction.FETCHER_NAMES) == 2 * len(transaction.PROVIDERS) + 4
    for lane in ("intraday-finlab", "equity-fmp"):
        assert f"findb-full-market-{lane}" in transaction.FETCHER_NAMES
        assert f"findb-historical-{lane}" in transaction.FETCHER_NAMES
    assert not any("pilot" in name for name in transaction.FETCHER_NAMES)
    assert {name.split("-")[1] for name in transaction.FETCHER_NAMES} == {
        "full",
        "historical",
    }
    # The retired flag is never journaled or replayed into an older release.
    assert "FULL_MARKET_ENABLED" not in transaction.ENV_NAMES
    assert "PROVIDER_WORK_REQUIRED" in transaction.ENV_NAMES


def test_finalized_proof_binds_attempt_and_decision():
    accepted = decision()
    proof = {
        "decision": accepted,
        "phase": "committed",
        "finalize_command_id": COMMAND.replace("1", "2"),
    }
    receipt.verify_proof(proof, accepted)
    assert receipt.proof_key(accepted).endswith(".12-1.committed.json")
    for invalid in (
        dict(proof, phase="healthy"),
        dict(proof, finalize_command_id=COMMAND),
        dict(proof, decision=decision(tx=SHA + "-12-2")),
        dict(proof, decision=dict(accepted, release_tag="changed")),
    ):
        with pytest.raises(ValueError):
            receipt.verify_proof(invalid, accepted)


def test_database_preflight_failure_does_not_restart_previous_release(host):
    tx, journal, state = host
    tx.unit = "findb"
    state["rows"] = [row(name, original=True) for name in tx.names]
    journal.update(phase="applying", host_stage="preflight")
    tx.save(journal)
    tx.abort_locked(journal)
    assert tx.load()["phase"] == "aborted"
    assert not state["calls"]


def test_ssm_log_discovery_does_not_grant_global_writes():
    tf = (ROOT / "infra/tofu/production/compute.tf").read_text()
    discovery = tf.split('sid       = "DescribeSsmLogGroups"', 1)[1].split("}", 1)[0]
    assert (
        'actions   = ["logs:DescribeLogGroups"]' in discovery and 'resources = ["*"]' in discovery
    )
    write = tf.split('sid       = "WriteOwnLogs"', 1)[1].split("\n  }", 1)[0]
    assert "aws_cloudwatch_log_group.ssm[each.key].arn" in write
    assert 'resources = ["*"]' not in write


def test_host_stage_cannot_skip_or_change_process_group(host, monkeypatch):
    tx, journal, _ = host
    tx.unit = "findb"
    journal.update(host_stage="preflight", child_pid=10, child_start="abc", phase="applying")
    tx.save(journal)
    monkeypatch.setattr(transaction, "process_identity", lambda pid: "abc")
    monkeypatch.setattr(transaction.os, "getpgrp", lambda: 11)
    with pytest.raises(ValueError):
        tx.record_stage("rendering")
    monkeypatch.setattr(transaction.os, "getpgrp", lambda: 10)
    with pytest.raises(ValueError):
        tx.record_stage("stopped")
    for stage in ("rendering", "stopping", "stopped", "database", "schema_verified", "starting"):
        tx.record_stage(stage)
        assert tx.load()["host_stage"] == stage
    with pytest.raises(ValueError):
        tx.record_stage("preflight")


def test_publish_commit_is_idempotent_and_rejects_mismatched_proof(monkeypatch):
    record = dict(decision(), commit_proof="finalize-v1")
    objects = {f"fetcher/transactions/{TX}.json": json.dumps(record)}

    def aws(args, **kwargs):
        key = args[args.index("--key") + 1]
        if args[2] == "get-object":
            Path(args[-1]).write_text(objects[key])
        else:
            assert args[2] == "put-object" and args[args.index("--if-none-match") + 1] == "*"
            if key in objects:
                return subprocess.CompletedProcess(args, 1, "", '{"Code":"PreconditionFailed"}')
            objects[key] = Path(args[args.index("--body") + 1]).read_text()
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subprocess, "run", aws)
    for k, v in {
        "DEPLOY_BUNDLE_BUCKET": "bucket",
        "DEPLOY_BUNDLE_KMS_KEY_ARN": "kms",
        "GITHUB_RUN_ID": "12",
        "GITHUB_RUN_ATTEMPT": "1",
    }.items():
        monkeypatch.setenv(k, v)
    for _ in range(2):
        receipt.publish_commit(manifest(), SHA, COMMAND.replace("1", "2"))
        receipt.require_commit(record, "bucket")
    with pytest.raises(ValueError, match="collision"):
        receipt.publish_commit(manifest(), SHA, COMMAND.replace("1", "3"))
    assert len(objects) == 2
