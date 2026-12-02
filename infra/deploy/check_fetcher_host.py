"""Read-only Fetcher host eligibility, including gracefully drained releases.

The workflow supplies this guard from its own trusted SHA and an independently
checksum-verified manifest validator. Container environment values stay in memory.
"""

import argparse
import importlib.util
import json
import re
import stat
import subprocess
from pathlib import Path

# BEGIN GENERATED PROVIDER INVENTORY
PROVIDERS = ("factset", "finlab", "fmp", "hkex", "taifex", "tpex", "twelve_data", "twse")
CONSUMERS = (
    ("findb-full-market-factset", "factset", "full_market", "default", "factset"),
    ("findb-full-market-finlab", "finlab", "full_market", "default", "finlab"),
    ("findb-full-market-fmp", "fmp", "full_market", "default", "twelve_data"),
    ("findb-full-market-hkex", "hkex", "full_market", "default", "twelve_data"),
    ("findb-full-market-intraday-finlab", "finlab", "full_market", "intraday", "finlab"),
    ("findb-full-market-taifex", "taifex", "full_market", "default", "twelve_data"),
    ("findb-full-market-tpex", "tpex", "full_market", "default", "twelve_data"),
    ("findb-full-market-twelve-data", "twelve_data", "full_market", "default", "twelve_data"),
    ("findb-full-market-twse", "twse", "full_market", "default", "twelve_data"),
    ("findb-historical-factset", "factset", "historical", "default", "factset"),
    ("findb-historical-finlab", "finlab", "historical", "default", "finlab"),
    ("findb-historical-fmp", "fmp", "historical", "default", "twelve_data"),
    ("findb-historical-hkex", "hkex", "historical", "default", "twelve_data"),
    ("findb-historical-intraday-finlab", "finlab", "historical", "intraday", "finlab"),
    ("findb-historical-taifex", "taifex", "historical", "default", "twelve_data"),
    ("findb-historical-tpex", "tpex", "historical", "default", "twelve_data"),
    ("findb-historical-twelve-data", "twelve_data", "historical", "default", "twelve_data"),
    ("findb-historical-twse", "twse", "historical", "default", "twelve_data"),
)
EXPECTED_RUNTIMES = tuple(row[0] for row in CONSUMERS)
# END GENERATED PROVIDER INVENTORY

# Lanes and providers a bundle first installs: an older host lacks each whole
# group, never part of one.
LANE_SINCE_BUNDLE = {
    ("finlab", "full_market", "intraday"): 8,
    ("finlab", "historical", "intraday"): 10,
}
PROVIDER_SINCE_BUNDLE = {"twse": 9, "tpex": 9}


def _newer_groups():
    for key, since in LANE_SINCE_BUNDLE.items():
        yield since, {row[0] for row in CONSUMERS if row[1:4] == key}
    for provider, since in PROVIDER_SINCE_BUNDLE.items():
        yield since, {row[0] for row in CONSUMERS if row[1] == provider}


def required_consumers(version, names):
    required = set(EXPECTED_RUNTIMES)
    for since, group in _newer_groups():
        if version < since and not names & group:
            required -= group
        elif not group <= names:
            return None
    return required


def require_root_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0:
        raise ValueError("release directory identity invalid")
    if info.st_mode & 0o022:
        raise ValueError("release directory is writable by others")


def installed_manifest(base, validator, target, registry):
    for path in (base, base / "releases"):
        require_root_directory(path)
    pointer = base / "current"
    if not pointer.is_symlink():
        raise ValueError("current pointer unavailable")
    root = Path(pointer.readlink())
    if (
        not root.is_absolute()
        or root.parent != base / "releases"
        or not re.fullmatch(r"[0-9a-f]{64}-[A-Za-z0-9._-]+", root.name)
    ):
        raise ValueError("current pointer invalid")
    require_root_directory(root)
    if stat.S_IMODE(root.lstat().st_mode) != 0o700:
        raise ValueError("release root mode invalid")
    with validator.SourceBundleReader(root) as source:
        manifest = validator._load_manifest_bytes(source.read("release-manifest.json"))
        if type(manifest.get("fetcher_bundle_version")) is not int or manifest[
            "fetcher_bundle_version"
        ] not in (7, 8, 9, 10):
            # v7 is the rollback floor; see LANE_SINCE_BUNDLE and PROVIDER_SINCE_BUNDLE.
            raise ValueError("installed fetcher bundle format identity invalid")
        contracts = source.load_selected_contract_manifest(root / "contracts/manifest.json")
        validator.validate_manifest(manifest, contracts, source)
    if (
        manifest["unit"] != "fetcher"
        or manifest["deployment_target"] != target
        or manifest.get("registry") != registry
    ):
        raise ValueError("installed release target/unit/registry mismatch")
    return manifest


def runtime_command(target, provider, profile, lane="default"):
    # The default lane keeps the pre-lane command; another lane names itself and
    # runs on its own checkpoint.
    suffix, lane_args = ("", []) if lane == "default" else (f"-{lane}", ["--lane", lane])
    if profile == "historical":
        return [
            "findb-fetch-historical-backfill",
            "--provider",
            provider,
            *lane_args,
            "--run-forever",
        ]
    state_dir = f"/var/lib/findb-{profile.replace('_', '-')}/{target}"
    if profile == "full_market" and target == "production":
        state_dir = "/var/lib/findb-full-market"
    return [
        "findb-fetch-runtime",
        "--execution-profile",
        profile,
        "--config",
        f"/app/configs/bootstrap.{target}.v1.json",
        "--state-path",
        f"{state_dir}/state-{provider}{suffix}.sqlite3",
        "--provider",
        provider,
        *lane_args,
        "--run-forever",
    ]


def committed_runtime(row, base=Path("/opt/fetcher")):
    labels = row["Config"].get("Labels") or {}
    transaction = labels.get("com.findb.deployment.transaction")
    if transaction is None:
        return labels.get("com.findb.fetcher.accepted") == "true"
    if not re.fullmatch(r"[0-9a-f]{64}-[0-9]+-[0-9]+", transaction):
        return False
    directory = base / "transactions" / transaction
    try:
        for path in (directory, directory / "journal.json", directory / "receipt.json"):
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                return False
        journal = json.loads((directory / "journal.json").read_text())
        receipt = json.loads((directory / "receipt.json").read_text())
        return (
            journal["phase"] == "committed"
            and receipt["transaction_id"] == transaction
            and receipt["schema_version"] == 4
            and receipt["phase"] == "healthy"
            and receipt["state"] == "accepted"
            and any(
                item["id"] == row["Id"] and item["image"] == row["Config"]["Image"]
                for item in journal["healthy"]
            )
        )
    except (OSError, ValueError, KeyError):
        return False


def require_runtime(row, image, target, provider, profile, lane="default"):
    command = runtime_command(target, provider, profile, lane)[0]
    config, state = row["Config"], row["State"]
    fields = [item.split("=", 1) for item in config["Env"] if "=" in item]
    identity = [value for key, value in fields if key == "APP_ENVIRONMENT"]
    legacy = [value for key, value in fields if key == "DEPLOYMENT_TARGET"]
    if identity != [target] or any(value != target for value in legacy):
        raise ValueError("installed runtime environment mismatch")
    args = config["Cmd"]
    expected = runtime_command(target, provider, profile, lane)
    if (
        not committed_runtime(row)
        or config["Image"] != image
        or not isinstance(args, list)
        or args != expected
        or "Entrypoint" not in config
        or config["Entrypoint"] not in (None, [])
        or row.get("Path") != command
        or not isinstance(row.get("Args"), list)
        or row["Args"] != args[1:]
        or type(state.get("Running")) is not bool
        or state.get("Status") != ("running" if state.get("Running") else "exited")
        or state.get("ExitCode") != 0
        or state.get("OOMKilled") is not False
        or state.get("Error") != ""
    ):
        raise ValueError("installed runtime is not an accepted gracefully drained consumer")


def check_host(target, registry, validator, base=Path("/opt/fetcher")):
    inventory = subprocess.check_output(
        ["docker", "container", "ls", "--all", "--format", "{{.ID}}"], text=True
    ).splitlines()
    if not inventory:
        if (base / "current").exists() or (base / "current").is_symlink():
            raise ValueError("first bootstrap requires an empty host with no current release")
        return "bootstrap"
    rows = json.loads(subprocess.check_output(["docker", "inspect", *inventory], text=True))
    if len(rows) != len(inventory):
        raise ValueError("container inventory incomplete")
    manifest = installed_manifest(base, validator, target, registry)
    names = {row["Name"].removeprefix("/"): row for row in rows}
    # Only the current consumers may exist: retired providers and profiles fail here too.
    required = required_consumers(manifest["fetcher_bundle_version"], set(names))
    if required is None or set(names) != required or len(names) != len(rows):
        print("fetcher_host_eligibility=failed reason=consumer_inventory_mismatch")
        raise ValueError("missing, duplicate or unknown consumer")
    for name, provider, profile, lane, image_key in CONSUMERS:
        if name not in names:
            continue
        image = manifest["images"][image_key]
        try:
            require_runtime(names[name], image, target, provider, profile, lane)
        except (ValueError, KeyError):
            print(
                "fetcher_host_blocked reason=runtime_not_eligible "
                f"execution_profile={profile} provider={provider}"
            )
            raise
    return "running" if any(row["State"]["Running"] for row in rows) else "drained"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=("staging", "production"), required=True)
    parser.add_argument("--registry", required=True)
    parser.add_argument("--installed-validator", type=Path, required=True)
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location(
        "verified_release_validator", args.installed_validator
    )
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    try:
        mode = check_host(args.target, args.registry, validator)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError):
        raise SystemExit("fetcher_host_eligibility=failed") from None
    print("fetcher_host_eligibility=" + mode)


if __name__ == "__main__":
    main()
