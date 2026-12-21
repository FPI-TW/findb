"""Execute the deployment coordinator against a stateful fake Docker daemon.

Only /opt/fetcher paths are relocated into a temporary directory. The actual
validation, ERR trap, retirement, per-provider install and rollback shell paths
execute in apply mode, the only mode deployment_transaction.py runs.
"""

import hashlib
import json
import os
import signal
import subprocess
import tempfile
from pathlib import Path

import fake_daemon
import pytest
from script_env import script_env

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infra/deploy/runtime-secrets/deploy_fetcher_aws.sh"
REGISTRY = "439622209937.dkr.ecr.ap-southeast-1.amazonaws.com"
# The installed consumers come from the generated inventory, as in the deploy script.
INVENTORY = json.loads((ROOT / "infra/deploy/generated/provider_inventory.v1.json").read_text())
PROVIDERS = tuple(
    (
        consumer["name"],
        consumer["image_key"].replace("_", "-"),
        consumer["provider"],
        consumer["role"],
        consumer["lane"],
    )
    for role in ("full_market", "historical")
    for consumer in INVENTORY["consumers"]
    if consumer["role"] == role
)
# How a consumer started by the transaction can be found ended during activation.
NEW_RUNTIME_ENDINGS = {
    "new-exit-2": {"exit": 2},
    "new-exit-1": {"exit": 1},
    "new-exit-137": {"exit": 137},
    "new-oom": {"exit": 137, "oom": True},
    "new-error": {"exit": 1, "error": "private-error"},
}


def release_provider(state, helper_args, environ):
    """One release_fetcher_provider.sh call for one consumer; return its exit status."""
    rows = state["rows"]
    provider, image, state_dir, state_path, stable, candidate, previous = helper_args[:7]
    state.setdefault("provider_images", []).append([stable, image])
    state.setdefault("provider_layouts", {})[stable] = [
        image,
        state_dir,
        helper_args[8],
    ]
    runtime_command = helper_args[9:]
    if state.get("fault") == "provider_before":
        return 7
    status = 0
    row = rows.get(stable)
    if row and row.get("accepted") == "false":
        rows.pop(stable)
        row = None
    if row is None and previous in rows:
        rows[stable] = rows.pop(previous)
        row = rows[stable]
        row["running"] = True
    if row:
        row["running"] = False
        row["exit"] = row.get("stop_exit", 0)
        if row["exit"] != 0 or row["oom"] or row["error"]:
            # release_fetcher_provider=failed reason=graceful_stop
            status = 8
        elif state.get("fault") == "rename_once":
            state["fault"] = "used"
            status = 5
        else:
            rows[previous] = rows.pop(stable)
    if not status:
        rows[stable] = dict(
            id="new-" + stable,
            image=image,
            running=True,
            exit=0,
            oom=False,
            error="",
            accepted="true",
            cmd=runtime_command,
        )
        if (
            environ["APP_ENVIRONMENT"] == "production"
            and environ.get("FETCHER_RUNTIME_PROFILE", "bounded") == "bounded"
        ):
            rows[stable + "-historical"] = dict(
                id="new-" + stable + "-historical",
                running=True,
                exit=0,
                oom=False,
                error="",
                accepted="true",
                marker="date-boundary-v1",
                cmd=[
                    "findb-fetch-historical-backfill",
                    "--provider",
                    provider.replace("-", "_"),
                    "--run-forever",
                ],
            )
    fault = state.get("fault", "")
    if not status and fault.startswith("new-"):
        # The new consumer ends, or will not stop cleanly, after it was started.
        if stable == PROVIDERS[0][0]:
            rows[stable].update(running=False, **NEW_RUNTIME_ENDINGS[fault.split("+")[0]])
        elif stable == PROVIDERS[1][0] and fault.endswith("+unclean-stop"):
            rows[stable]["stop_exit"] = 137
    if not status and fault == "provider_after":
        status = 9
    if not status and fault == "provider_signal":
        # Delivered while the coordinator still waits on this command.
        os.kill(state["coordinator"], signal.SIGTERM)
    return status


def fake_call(state, command, args, parent, environ):
    """Apply one fake command to the shared state; return (status, stdout)."""
    rows = state["rows"]
    state["log"].append([command, *args])
    output = []
    status = 0
    if command == "sleep":
        pass
    elif command == "stat":
        output.append("root:root:700")
    elif command == "mv":
        os.replace(args[-2], args[-1])
    elif command == "sudo":
        # Runtime secret wrapper itself is not under test. No credentials are used.
        if args[0] == "test":
            path = Path(args[-1])
            probe = {
                "-f": path.is_file,
                "-d": path.is_dir,
                "-e": path.exists,
                "-L": path.is_symlink,
            }[args[1]]
            return (0 if probe() else 1), ""
        if args[0] == "python3":
            return "local", ""
        if args[args.index("--consumer") + 1] == "images":
            state["images_prepared"] = True
            state["prepared_images"] = sorted(a for a in args if "@sha256:" in a)
            return 0, ""
        if ("--source-probe" in args) != ("findb_fetcher.deployment_check" in args):
            return 99, ""
        if "findb_fetcher.deployment_check" in args:
            state.setdefault("probes", []).append(args[-1])
            return (1 if state.get("fault") == "blocked-" + args[-1] else 0), ""
        if state.get("fault") == "credential-" + args[args.index("--consumer") + 1]:
            state["credential_failure"] = True
            return 1, ""
        # The coordinator waits on this wrapper; a signal for it goes here.
        state["coordinator"] = parent
        separator = args.index("--")
        # Run the real per-provider heredoc. It calls the helper (a fake client)
        # once per consumer of the provider.
        if args[separator + 1 : separator + 3] != ["bash", "-s"]:
            return 99, ""
        return f"exec:{separator + 1}", ""
    elif command == "release_fetcher_provider.sh":
        status = release_provider(state, args, environ)
    elif command == "transaction-health":
        # deployment_transaction.py health: every transaction consumer is the new,
        # running, unrestarted one throughout the observation.
        state["health_calls"] = state.get("health_calls", 0) + 1
        healthy = state.get("fault") != "activation-restarts" and all(
            name in rows
            and rows[name]["id"] == "new-" + name
            and rows[name]["running"]
            and not rows[name]["oom"]
            and not rows[name]["error"]
            for name, *_ in PROVIDERS
        )
        if not healthy:
            status = 1
            output.append("deployment_transaction=failed reason=transaction_incomplete")
    elif command == "docker":
        if args[:2] == ["image", "prune"]:
            pass
        elif args[:2] == ["container", "ls"]:
            if state.get("fault", "").startswith("inventory-list-"):
                status = int(state["fault"].rsplit("-", 1)[1])
            else:
                output.append("\n".join(rows))
        elif args[0] == "container":
            if (
                state.get("fault", "").startswith("inventory-inspect:")
                and args[-1] == state["fault"].split(":")[1]
            ):
                status = int(state["fault"].split(":")[2])
            else:
                status = 0 if args[-1] in rows else 1
        elif args[0] == "inspect" and args[2].startswith('{"name":'):
            # One immutable snapshot of every listed container.
            fault = state.get("fault", "").split(":")
            for name in args[3:]:
                row = rows[name]
                if fault[0] == "inventory-inspect" and name == fault[1]:
                    status = int(fault[2])
                if fault[0] == "snapshot-missing" and name == fault[1]:
                    continue
                cmd = row["cmd"] if isinstance(row["cmd"], list) else row["cmd"].split()
                line = json.dumps(
                    {
                        "name": "/" + name,
                        "id": row["id"],
                        "image": row.get("image", "new"),
                        "running": row["running"],
                        "exit_code": row["exit"],
                        "oom": row["oom"],
                        "error": row["error"],
                        "accepted": row["accepted"],
                        "command": cmd,
                    }
                )
                output.append(line)
                if fault[0] == "snapshot-duplicate" and name == fault[1]:
                    output.append(line)
        elif args[0] == "inspect":
            row = rows.get(args[-1])
            if row is None:
                row = next((row for row in rows.values() if row["id"] == args[-1]), None)
            if row is None:
                status = 1
            else:
                template = args[2]
                if ".State.Running" in template:
                    output.append(str(row["running"]).lower())
                elif ".State.Restarting" in template:
                    output.append(str(row.get("restarting", False)).lower())
                elif ".RestartCount" in template:
                    output.append("1" if state.get("fault") == "activation-restarts" else "0")
                elif ".State.ExitCode" in template:
                    output.append(str(row["exit"]))
                elif ".State.OOMKilled" in template:
                    output.append(str(row["oom"]).lower())
                elif ".State.Error" in template:
                    output.append(row["error"])
                elif ".Id" in template:
                    output.append(row["id"])
                elif ".Config.Image" in template:
                    output.append(row.get("image", "new"))
                elif ".Config.Cmd" in template:
                    cmd = (
                        row["cmd"]
                        if isinstance(row.get("cmd"), list)
                        else row.get("cmd", "").split()
                    )
                    output.append(
                        json.dumps(cmd, separators=(",", ":"))
                        if template == "{{json .Config.Cmd}}"
                        else " ".join(cmd)
                    )
                elif ".Path" in template:
                    output.append(row.get("path", "findb-fetch-historical-backfill"))
                elif ".Args" in template:
                    output.append(
                        json.dumps(
                            row.get("args", row.get("cmd", "").split()[1:]),
                            separators=(",", ":"),
                        )
                    )
                elif "historical-shutdown" in template:
                    output.append("present" if "marker" in row else "")
                elif "accepted" in template:
                    output.append(row["accepted"])
                else:
                    status = 99
        elif args[0] == "exec":
            if rows[args[1]].get("control") == "running":
                output.append(
                    "fetcher_deployment_blocked reason=scheduler_not_stopped "
                    "execution_profile=full_market provider=shioaji"
                )
                status = 2
        elif args[0] == "stop":
            row = rows[args[-1]]
            if row.get("stop_error"):
                status = 6
            else:
                row["running"] = False
                row["exit"] = row.get("stop_exit", 0)
        elif args[0] == "start":
            state.setdefault("started_ids", []).append(rows[args[-1]]["id"])
            rows[args[-1]]["running"] = True
        elif args[0] == "rm":
            name = args[-1]
            if name not in rows:
                name = next(n for n, r in rows.items() if r["id"] == name)
            if rows[name]["running"]:
                status = 81
            else:
                rows.pop(name)
        elif args[0] == "rename":
            if state.get("fault") == "rename_once":
                state["fault"] = "used"
                status = 5
            else:
                rows[args[2]] = rows.pop(args[1])
        else:
            status = 99
    else:
        status = 99
    return status, "".join(line + "\n" for line in output)


# Placeholder for the Full checkpoint directory; execute() binds it to the harness root.
FULL_STATE = "@full-state@"


def _state_name(provider, lane):
    # Each Full consumer runs on its own lane's checkpoint (#691).
    return f"state-{provider}{'' if lane == 'default' else '-' + lane}.sqlite3"


def original_rows():
    return {
        stable: dict(
            id="old-" + stable,
            running=True,
            exit=0,
            oom=False,
            error="",
            accepted="true",
            cmd=(
                f"findb-fetch-historical-backfill --provider {provider} --run-forever"
                if profile == "historical"
                else f"findb-fetch-runtime --execution-profile {profile} "
                f"--state-path {FULL_STATE}/{_state_name(provider, lane)} --provider {provider}"
                + ("" if lane == "default" else f" --lane {lane}")
                + " --run-forever"
            ),
        )
        for stable, repository, provider, profile, lane in PROVIDERS
    }


def execute(
    rows,
    *,
    mode="apply",
    fault="",
    profile="unified",
    target="staging",
    source=None,
    full_checkpoint=True,
    accepted_replay=False,
    checkpoint_kind="valid",
    inventory_change=None,
    absent_checkpoints=(),
):
    # The fake daemon mutates its own copy: callers keep the initial rows to
    # compare against.
    rows = json.loads(json.dumps(rows))
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        host = root / "fetcher"
        release = host / "releases" / ("a" * 64 + "-123-1")
        old_release = host / "releases" / ("b" * 64 + "-122-1")
        old_release.mkdir(parents=True)
        runtime = release / "infra/deploy/runtime-secrets"
        runtime.mkdir(parents=True)
        inventory = release / "infra/deploy/generated/provider_inventory.v1.json"
        inventory.parent.mkdir(parents=True)
        inventory.write_bytes(
            (ROOT / "infra/deploy/generated/provider_inventory.v1.json").read_bytes()
        )
        if inventory_change is not None:
            value = json.loads(inventory.read_text())
            value.pop("projection_sha256")
            inventory_change(value)
            value["projection_sha256"] = hashlib.sha256(
                json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            inventory.write_text(json.dumps(value))
        for name in ("fetcher.json", "runtime_secret_command.sh"):
            (runtime / name).write_text("{}")
        # The provider helper is a fake client: apply mode's heredoc executes it.
        (runtime / "release_fetcher_provider.sh").write_text(fake_daemon.CLIENT)
        (runtime / "release_fetcher_provider.sh").chmod(0o700)
        # Apply mode's shared observation runs the release's transaction tool.
        (release / "infra/deploy/deployment_transaction.py").write_text(
            "import os, sys\n"
            'os.execvp("transaction-health", ["transaction-health", *sys.argv[1:]])\n'
        )
        (release / "release-manifest.json").write_text(json.dumps({"runtime_profile": profile}))
        (host / "current").symlink_to(old_release)
        script = root / "deploy.sh"
        script_source = source or DEPLOY.read_text()
        checkpoint = root / "checkpoint"
        if full_checkpoint:
            import sqlite3

            state_dir = checkpoint / "staging" if target == "staging" else checkpoint
            state_dir.mkdir(parents=True)
            # Each Full consumer runs on its own checkpoint (#691).
            files = [
                state_dir / _state_name(provider, lane)
                for _, _, provider, profile, lane in PROVIDERS
                if profile == "full_market"
                and _state_name(provider, lane) not in absent_checkpoints
            ]
            for path in files:
                with sqlite3.connect(path) as db:
                    db.executescript(
                        (ROOT / "fetcher/tests/fixtures/full_market_legacy_core.sql").read_text()
                    )
                if checkpoint_kind == "corrupt":
                    with sqlite3.connect(path) as db:
                        page = db.execute(
                            "SELECT rootpage FROM sqlite_master WHERE name='full_work'"
                        ).fetchone()[0]
                        size = db.execute("PRAGMA page_size").fetchone()[0]
                    with path.open("r+b") as raw:
                        raw.seek((page - 1) * size)
                        raw.write(b"\0")
                elif checkpoint_kind == "unusable":
                    with sqlite3.connect(path) as db:
                        db.executescript(
                            "DROP TABLE full_work; CREATE TABLE full_work(unusable TEXT);"
                        )
            script_source = script_source.replace("/var/lib/findb-full-market", str(checkpoint))
            for row in rows.values():
                if isinstance(row.get("cmd"), str):
                    row["cmd"] = row["cmd"].replace(FULL_STATE, str(state_dir))
        checkpoint_bytes = [path.read_bytes() for path in files] if full_checkpoint else None
        script.write_text(script_source.replace("/opt/fetcher", str(host)))
        state = {
            "rows": rows,
            "log": [],
            "fault": fault,
        }
        binaries = root / "bin"
        fake_daemon.install(
            binaries,
            ("docker", "sudo", "stat", "mv", "sleep", "transaction-health"),
        )
        account = "439622209937" if target == "staging" else "289112218471"
        registry = f"{account}.dkr.ecr.ap-southeast-1.amazonaws.com"
        environment = {
            **script_env(),
            "PATH": f"{binaries}:{os.environ['PATH']}",
            "AWS_REGION": "ap-southeast-1",
            "AWS_ACCOUNT_ID": account,
            "APP_ENVIRONMENT": target,
            "ECR_REGISTRY": registry,
            "FETCHER_RELEASE_ROOT": str(release),
            "FETCHER_DEPLOY_MODE": mode,
            "DEPLOYMENT_TRANSACTION_ID": "a" * 64 + "-123-1",
            "FETCHER_RUNTIME_PROFILE": profile,
            "FETCHER_ACCEPTED_REPLAY": str(accepted_replay).lower(),
            "TWELVE_IMAGE_REF": f"{registry}/findb/{target}/fetcher/twelve-data@sha256:{'c' * 64}",
            "FINLAB_IMAGE_REF": f"{registry}/findb/{target}/fetcher/finlab@sha256:{'c' * 64}",
            "FACTSET_IMAGE_REF": f"{registry}/findb/{target}/fetcher/factset@sha256:{'c' * 64}",
        }
        with fake_daemon.serve(
            state,
            lambda *call: fake_call(state, *call),
            ("FETCHER_DEPLOY_MODE", "APP_ENVIRONMENT", "FETCHER_RUNTIME_PROFILE"),
        ) as daemon:
            completed = subprocess.run(
                ["bash", str(script)],
                env={**environment, **daemon},
                capture_output=True,
                text=True,
                # Bound the harness without imposing a host-speed SLA; real
                # activation sleeps are faked and their exact count is asserted.
                timeout=90,
            )
        actual = json.loads(json.dumps(state))
        if full_checkpoint:
            actual["checkpoint_preserved"] = [
                path.read_bytes() for path in files
            ] == checkpoint_bytes
        return (
            completed,
            actual,
            (host / "current").readlink().name,
        )


def assert_restored(before, state):
    assert set(state["rows"]) == set(before)
    for name, original in before.items():
        assert state["rows"][name]["id"] == original["id"]
        assert state["rows"][name]["running"] == original["running"]
    assert state["checkpoint_preserved"]


@pytest.mark.parametrize(
    "fault", ["provider_before", "provider_after", "provider_signal", "rename_once"]
)
def test_failed_provider_transaction_preserves_originals_and_pointer(fault):
    before = original_rows()
    completed, state, pointer = execute(before, fault=fault)
    assert completed.returncode != 0
    assert "transaction_aborted" in completed.stderr
    assert_restored(before, state)
    assert pointer == "b" * 64 + "-122-1"
    # The failure precedes the shared observation, which never runs.
    assert "health_calls" not in state


@pytest.mark.parametrize(
    "boundary,signum,code",
    # INT/TERM/HUP share one trap; the full matrix runs once, the others pin exit codes.
    [
        ("before", "TERM", 143),
        ("after", "TERM", 143),
        ("after", "INT", 130),
        ("before", "HUP", 129),
    ],
)
def test_signal_at_registration_preserves_originals(boundary, signum, code):
    source = DEPLOY.read_text()
    registration = '  processed+=("${stable}:${previous}:${old_available}:${original_id}")'
    second = PROVIDERS[1][0]
    injection = f'  if [ "$stable" = {second} ]; then kill -{signum} "$$"; fi'
    replacement = (
        injection + "\n" + registration if boundary == "before" else registration + "\n" + injection
    )
    before = original_rows()
    completed, state, pointer = execute(before, source=source.replace(registration, replacement))
    assert completed.returncode == code, completed.stderr
    assert_restored(before, state)
    assert pointer == "b" * 64 + "-122-1"


@pytest.mark.parametrize("kind", ["corrupt", "unusable"])
def test_invalid_checkpoint_has_no_runtime_effects(kind):
    completed, state, _ = execute(original_rows(), checkpoint_kind=kind)
    assert completed.returncode != 0
    assert "checkpoint_invalid" in completed.stderr
    assert not state.get("provider_images")
    assert not any(
        call[:2] in (["docker", "stop"], ["docker", "rename"], ["docker", "rm"])
        for call in state["log"]
    )


def test_missing_installed_checkpoint_does_not_bootstrap():
    name = next(name for name, _, _, item, _ in PROVIDERS if item == "full_market")
    completed, state, _ = execute({name: original_rows()[name]}, full_checkpoint=False)
    assert completed.returncode != 0
    assert "checkpoint_missing" in completed.stderr
    assert not state.get("provider_images")


@pytest.mark.parametrize(
    "fault",
    [
        "inventory-list-1",
        "inventory-list-81",
        # Apply mode reads one snapshot: a failed, missing or duplicate row is unknown.
        "inventory-inspect:findb-full-market-finlab:1",
        "snapshot-missing:findb-full-market-finlab",
        "snapshot-duplicate:findb-historical-finlab",
    ],
)
def test_unknown_inventory_is_not_absence(fault):
    completed, state, _ = execute(original_rows(), fault=fault)
    assert completed.returncode != 0
    assert "query_unknown" in completed.stderr
    assert not state.get("provider_images")


@pytest.mark.parametrize("mode", ["candidate", "activate", "", "APPLY"])
def test_retired_or_unknown_deploy_mode_fails_closed_before_docker(mode):
    # The v3 candidate/activate host modes are retired (#744): only apply runs.
    before = original_rows()
    completed, state, pointer = execute(before, mode=mode)
    assert completed.returncode != 0
    assert (
        "FETCHER_DEPLOY_MODE is required" in completed.stderr
        if mode == ""
        else "reason=deploy_mode_invalid" in completed.stderr
    )
    assert state["log"] == []
    assert_restored(before, state)
    assert pointer == "b" * 64 + "-122-1"


def test_every_bundle_topology_marker_stays_in_the_deploy_script():
    # release_manifest.py binds the Fetcher bundle version to these markers in the
    # real deploy script; they sit beside the one apply install loop.
    source = DEPLOY.read_text()
    loop = source.index("replace_provider() {")
    assert loop < source.index('provider_batches replace_provider "$parallelism"')
    for marker in (
        "historical-taifex-v1",
        "factset-consumers-v1",
        "backend-schedules-v1",
        "shioaji-retired-v1",
        "pilot-retired-v1",
        "hkex-consumers-v1",
        "fmp-consumers-v1",
        "finlab-intraday-lane-v1",
        "twse-tpex-consumers-v1",
        "historical-lanes-v1",
        "fmp-equity-lane-v1",
    ):
        assert source.count(f"\n# {marker}:") == 1, marker
        assert source.index(f"\n# {marker}:") < loop


def test_apply_leaves_originals_and_pointer_for_the_runner_decision():
    before = original_rows()
    completed, state, pointer = execute(original_rows())
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.rstrip().endswith("fetcher_aws_deploy=healthy_pending_acceptance")
    assert {name for name, _ in state["provider_images"]} == set(before)
    # deployment_transaction.py finalize switches the pointer and retires originals.
    assert pointer == "b" * 64 + "-122-1"
    assert set(state["rows"]) == set(before) | {name + "-previous" for name in before}
    for name, original in before.items():
        assert state["rows"][name]["id"] == "new-" + name
        assert state["rows"][name]["running"]
        assert state["rows"][name + "-previous"]["id"] == original["id"]
        assert not state["rows"][name + "-previous"]["running"]
    assert not any(call[:2] == ["docker", "rm"] for call in state["log"])
    assert state["checkpoint_preserved"]


# Independent expectation: existing durable host directories never move with metadata.
HOST_LAYOUT = {
    "twelve_data": ("/var/lib/findb-fetcher/historical", "-"),
    "finlab": (
        "/var/lib/findb-finlab-fetcher/historical",
        "/var/lib/findb-finlab-fetcher/cache",
    ),
    "taifex": ("/var/lib/findb-taifex-fetcher/historical", "-"),
    "factset": ("/var/lib/findb-factset-fetcher/historical", "-"),
    "hkex": ("/var/lib/findb-hkex-fetcher/historical", "-"),
    "fmp": ("/var/lib/findb-fmp-fetcher/historical", "-"),
    "twse": ("/var/lib/findb-twse-fetcher/historical", "-"),
    "tpex": ("/var/lib/findb-tpex-fetcher/historical", "-"),
}


def test_inventory_derived_images_and_host_layout_are_unchanged():
    completed, state, _ = execute(original_rows())
    assert completed.returncode == 0, completed.stderr
    layouts = state["provider_layouts"]
    assert set(layouts) == {stable for stable, *_ in PROVIDERS}
    for stable, repository, provider, profile, _ in PROVIDERS:
        image, state_dir, cache = layouts[stable]
        assert image == f"{REGISTRY}/findb/staging/fetcher/{repository}@sha256:{'c' * 64}"
        history, expected_cache = HOST_LAYOUT[provider]
        assert cache == expected_cache
        if profile == "historical":
            assert state_dir == history
    assert state["prepared_images"] == sorted(
        f"{REGISTRY}/findb/staging/fetcher/{name}@sha256:{'c' * 64}"
        for name in ("twelve-data", "finlab", "factset")
    )


def _add_example_provider(value):
    value["providers"].append("example")
    for role in ("full_market", "historical"):
        value["consumers"].append(
            {
                "name": f"findb-{role.replace('_', '-')}-example",
                "provider": "example",
                "role": role,
                "lane": "default",
                "image_key": "twelve_data",
            }
        )


def _unpublished_image_key(value):
    value["images"].append("taifex")
    for consumer in value["consumers"]:
        if consumer["provider"] == "taifex":
            consumer["image_key"] = "taifex"


@pytest.mark.parametrize("change", [_add_example_provider, _unpublished_image_key])
def test_inventory_without_host_adapter_fails_before_docker(change):
    # A digest-valid generated inventory still cannot invent host state paths or
    # image references that the workflow does not pass.
    completed, state, pointer = execute(original_rows(), inventory_change=change)
    assert completed.returncode != 0
    assert "reason=provider_inventory_invalid" in completed.stderr
    assert not any(call[0] == "docker" for call in state["log"])
    assert not state.get("provider_images")
    assert pointer == "b" * 64 + "-122-1"


@pytest.mark.parametrize(
    "change",
    [{"stop_exit": 137}, {"stop_exit": 1}, {"oom": True}, {"error": "private-error"}],
)
def test_unclean_stop_fails_without_deleting_the_original(change):
    before = original_rows()
    name = PROVIDERS[0][0]
    before[name].update(change)
    completed, state, pointer = execute(before)
    assert completed.returncode != 0
    assert "transaction_aborted" in completed.stderr
    assert "private-error" not in completed.stderr
    assert {n: row["id"] for n, row in state["rows"].items()} == {
        n: row["id"] for n, row in original_rows().items()
    }
    assert "health_calls" not in state
    assert pointer == "b" * 64 + "-122-1"


def test_shared_observation_runs_once_after_every_provider_and_keeps_originals():
    result, state, _ = execute(original_rows())
    assert result.returncode == 0, result.stderr
    log = state["log"]
    # One deployment_transaction.py health observation for all new consumers,
    # after the last one is installed; no per-consumer polling by the script.
    (observation,) = [i for i, entry in enumerate(log) if entry[0] == "transaction-health"]
    assert log[observation][1:3] == ["health", "--root"]
    assert log[observation][3].endswith("/releases/" + "a" * 64 + "-123-1")
    assert log[observation][4:] == ["--observe-seconds", "25"]
    helpers = [i for i, entry in enumerate(log) if entry[0] == "release_fetcher_provider.sh"]
    assert len(helpers) == len(PROVIDERS)
    assert max(helpers) < observation
    assert not any(entry[0] == "sleep" for entry in log)
    assert not any(entry[0] == "docker" and ".RestartCount" in " ".join(entry) for entry in log)
    assert state["images_prepared"] is True
    wrappers = [entry for entry in log if entry[0] == "sudo" and "--consumer" in entry]
    assert sum(entry[entry.index("--consumer") + 1] == "images" for entry in wrappers) == 1
    providers = [
        entry
        for entry in wrappers
        if entry[entry.index("--consumer") + 1] != "images"
        and "findb_fetcher.deployment_check" not in entry
    ]
    # One secret-loading wrapper per provider installs all of its consumers.
    assert sorted(entry[entry.index("--consumer") + 1] for entry in providers) == sorted(
        provider.replace("_", "-") for provider in INVENTORY["providers"]
    )
    assert all("--docker-login" not in entry for entry in providers)
    # Originals are retired by the runner decision, never by the script.
    assert not any(entry[:2] == ["docker", "rm"] for entry in log)
    assert not any(entry[:3] == ["docker", "image", "prune"] for entry in log)


def test_shared_health_failure_restores_original_identities_and_pointer():
    original = original_rows()
    result, state, pointer = execute(original, fault="activation-restarts")
    assert result.returncode != 0
    assert "deployment_transaction=failed reason=transaction_incomplete" in result.stdout
    assert "transaction_aborted" in result.stderr
    assert state["health_calls"] == 1
    assert pointer == "b" * 64 + "-122-1"
    assert {name: row["id"] for name, row in state["rows"].items()} == {
        name: row["id"] for name, row in original.items()
    }
    assert all(row["running"] for row in state["rows"].values())


@pytest.mark.parametrize("fault", ["new-exit-2", "new-exit-1"])
def test_a_new_consumer_that_ended_by_itself_is_discarded_and_originals_restored(fault):
    """A start the Source rejected ends the consumer with its own non-zero exit.

    That exit is why the transaction aborts; it must not also block the rollback.
    """
    original = original_rows()
    result, state, pointer = execute(original, fault=fault)

    assert result.returncode != 0
    # The shared observation finds the ended consumer and the script rolls back.
    assert state["health_calls"] == 1
    assert "transaction_aborted" in result.stderr
    assert "runtime_retirement_failed" not in result.stderr
    assert "transaction_rollback_failed" not in result.stderr
    assert_restored(original, state)
    assert all(row["running"] for row in state["rows"].values())
    assert pointer == "b" * 64 + "-122-1"


@pytest.mark.parametrize(
    "fault", ["new-exit-137", "new-oom", "new-error", "new-exit-2+unclean-stop"]
)
def test_a_new_consumer_that_was_killed_or_did_not_drain_still_fails_closed(fault):
    original = original_rows()
    result, state, _ = execute(original, fault=fault)

    assert result.returncode != 0
    assert state["health_calls"] == 1
    assert "reason=runtime_retirement_failed" in result.stderr
    assert "reason=transaction_rollback_failed" in result.stderr
    assert "private-error" not in result.stderr
    # Nothing that existed before the transaction was deleted.
    kept = {row["id"] for row in state["rows"].values()}
    assert {row["id"] for row in original.values()} <= kept


def _intraday_consumer(value, role="full_market"):
    (row,) = [row for row in value["consumers"] if (row["role"], row["lane"]) == (role, "intraday")]
    return row


def _helper_calls(state):
    calls = {}
    for entry in state["log"]:
        if entry[0] == "release_fetcher_provider.sh":
            # Apply mode: the per-provider heredoc's own helper call.
            calls[entry[5]] = entry[1:]
            continue
        if entry[0] != "sudo" or "--consumer" not in entry or "bash" in entry:
            continue
        index = next(
            (i for i, a in enumerate(entry) if a.endswith("/release_fetcher_provider.sh")),
            None,
        )
        if index is not None:
            calls[entry[index + 5]] = entry[index + 1 :]
    return calls


def test_lane_consumer_is_released_on_its_own_lane_and_checkpoint():
    completed, state, _ = execute(original_rows())
    assert completed.returncode == 0, completed.stderr
    calls = _helper_calls(state)
    assert set(calls) == {consumer["name"] for consumer in INVENTORY["consumers"]}
    lane = calls["findb-full-market-intraday-finlab"]
    default = calls["findb-full-market-finlab"]
    # Same provider image, Full directory and SDK cache; its own checkpoint and lane.
    assert lane[1:3] == default[1:3] and lane[8] == default[8]
    assert lane[3] == lane[2] + "/state-finlab-intraday.sqlite3"
    assert lane[4:8] == [
        "findb-full-market-intraday-finlab",
        "findb-full-market-intraday-finlab-candidate",
        "findb-full-market-intraday-finlab-previous",
        "findb-full-market-intraday-finlab-preflight",
    ]
    command = lane[9:]
    assert command[command.index("--state-path") + 1] == lane[3]
    assert command[-4:] == ["--provider", "finlab", "--lane", "intraday"]
    # The default lane keeps its pre-lane command.
    assert "--lane" not in default
    assert default[3] == default[2] + "/state-finlab.sqlite3"
    # The lane's historical consumer shares the provider's historical directory (#731).
    history = calls["findb-historical-intraday-finlab"]
    default_history = calls["findb-historical-finlab"]
    assert history[1:4] == default_history[1:4] and history[8] == default_history[8]
    assert history[4] == "findb-historical-intraday-finlab"
    assert history[9:] == [*default_history[9:], "--lane", "intraday"]
    assert default_history[9:] == [
        "findb-fetch-historical-backfill",
        "--provider",
        "finlab",
    ]


def _malformed_lane(change):
    def apply(value):
        change(_intraday_consumer(value), value)

    return apply


@pytest.mark.parametrize(
    "change",
    [
        # A lane consumer whose name extends the default one reads as its replica.
        lambda row, _: row.update(name="findb-full-market-finlab-intraday"),
        lambda row, _: row.update(role="historical", name="findb-historical-intraday-finlab"),
        lambda row, _: row.update(lane="Intraday"),
        lambda row, _: row.update(lane="default"),
        lambda row, _: row.pop("lane"),
        lambda row, value: value["consumers"].append(dict(row)),
        lambda row, _: row.update(image_key="twelve_data"),
        # Every lane has both consumers: a lane without its historical one is refused.
        lambda _, value: value["consumers"].remove(_intraday_consumer(value, "historical")),
    ],
)
def test_malformed_lane_inventory_fails_before_docker(change):
    completed, state, pointer = execute(original_rows(), inventory_change=_malformed_lane(change))
    assert completed.returncode != 0
    assert "reason=provider_inventory_invalid" in completed.stderr
    assert not any(call[0] == "docker" for call in state["log"])
    assert pointer == "b" * 64 + "-122-1"


def test_apply_installs_every_full_lane_then_every_historical_lane(tmp_path):
    source = DEPLOY.read_text()
    start = source.index("<<'PROVIDER_PROFILES'\n") + len("<<'PROVIDER_PROFILES'\n")
    script = source[start : source.index("\nPROVIDER_PROFILES\n", start)]
    helper = tmp_path / "helper"
    helper.write_text(
        '#!/usr/bin/env bash\nprintf "%s|" "$FETCHER_CONSUMER_PROFILE" "$@" >> "$LOG"\necho >> "$LOG"\n'
    )
    helper.chmod(0o755)
    calls = {}
    for lanes in ("-", "intraday,intra_day"):
        log = tmp_path / f"log-{len(calls)}"
        subprocess.run(
            [
                "bash",
                "-s",
                "--",
                str(helper),
                "finlab",
                "image",
                "/full",
                "/history",
                "/cache",
                lanes,
            ],
            input=script,
            text=True,
            check=True,
            env={**script_env(), "APP_ENVIRONMENT": "staging", "LOG": str(log)},
            timeout=10,
        )
        calls[lanes] = [line.split("|")[:-1] for line in log.read_text().splitlines()]
    assert [call[5] for call in calls["-"]] == [
        "findb-full-market-finlab",
        "findb-historical-finlab",
    ]
    lanes = calls["intraday,intra_day"]
    assert [call[5] for call in lanes] == [
        "findb-full-market-finlab",
        "findb-full-market-intraday-finlab",
        "findb-full-market-intra-day-finlab",
        "findb-historical-finlab",
        "findb-historical-intraday-finlab",
        "findb-historical-intra-day-finlab",
    ]
    # Without lanes the commands are exactly the pre-lane ones.
    assert calls["-"] == [lanes[0], lanes[3]]
    assert lanes[1][0] == "full_market"
    assert lanes[1][4] == "/full/state-finlab-intraday.sqlite3"
    assert lanes[1][-2:] == ["--lane", "intraday"]
    assert lanes[2][4] == "/full/state-finlab-intra_day.sqlite3"
    assert lanes[2][-2:] == ["--lane", "intra_day"]
    assert lanes[3][0] == "historical"
    assert lanes[3][-3:] == ["findb-fetch-historical-backfill", "--provider", "finlab"]
    # Each historical lane shares the historical directory and names its lane.
    for call, lane in ((lanes[4], "intraday"), (lanes[5], "intra_day")):
        assert call[0] == "historical"
        assert call[3:5] == ["/history", "/history/state.sqlite3"]
        assert call[-5:] == [
            "findb-fetch-historical-backfill",
            "--provider",
            "finlab",
            "--lane",
            lane,
        ]


def test_a_host_without_the_lane_consumer_installs_it_beside_the_others():
    # A release that adds a lane consumer (as bundle v8 did) meets a host without it
    # and without its checkpoint: the checkpoint gate checks installed runtimes only,
    # and the helper bootstraps the new lane's state like a first install.
    before = original_rows()
    before.pop("findb-full-market-intraday-finlab")
    installed = set(before)
    completed, state, pointer = execute(
        before, absent_checkpoints=("state-finlab-intraday.sqlite3",)
    )
    assert completed.returncode == 0, completed.stderr
    assert "checkpoint" not in completed.stderr
    calls = _helper_calls(state)
    assert calls["findb-full-market-intraday-finlab"][3].endswith("/state-finlab-intraday.sqlite3")
    assert pointer == "b" * 64 + "-122-1"
    assert state["rows"]["findb-full-market-intraday-finlab"]["id"].startswith("new-")
    # Every other consumer keeps its original for the runner decision; the new
    # lane consumer has none.
    assert set(state["rows"]) == set(original_rows()) | {name + "-previous" for name in installed}


@pytest.mark.parametrize("target", ["staging", "production"])
def test_last_provider_not_ready_blocks_all_replacements(target):
    before = original_rows()
    result, state, pointer = execute(before, target=target, fault="blocked-twse")
    assert result.returncode != 0 and "deployment_not_ready" in result.stderr
    assert set(state["probes"]) == set(INVENTORY["providers"])
    assert not state.get("provider_images")
    assert_restored(before, state)
    assert pointer == "b" * 64 + "-122-1"


@pytest.mark.parametrize("target", ["staging", "production"])
def test_late_full_credential_failure_restores_previous_batches(target):
    before = original_rows()
    result, state, pointer = execute(before, target=target, fault="credential-twse")
    assert result.returncode != 0 and "transaction_aborted" in result.stderr
    assert set(state["probes"]) == set(INVENTORY["providers"])
    assert state["credential_failure"] and state["provider_images"]
    assert_restored(before, state)
    assert pointer == "b" * 64 + "-122-1"
    assert "health_calls" not in state


def test_provider_pairs_join_on_failure_before_rollback(tmp_path):
    source = DEPLOY.read_text()
    batches = source[
        source.index("provider_batches() {") : source.index(
            "# A fresh installation has no heartbeats"
        )
    ]
    script = (
        """
set -Eeuo pipefail
providers=(one two three four)
worker() {
  touch "$1"
  for _ in {1..100}; do
    if [ -f one ] && [ -f two ]; then break; fi
    sleep 0.01
  done
  [ -f one ] && [ -f two ] || exit 21
  if [ "$1" = one ]; then exit 1; fi
  sleep 0.1
  touch joined
}
"""
        + batches
        + """
trap 'test -f joined && touch restored' ERR
provider_batches worker 2
"""
    )
    result = subprocess.run(["bash", "-c", script], cwd=tmp_path, env=script_env(), timeout=10)
    assert result.returncode != 0 and (tmp_path / "restored").exists()
    assert not (tmp_path / "three").exists()
