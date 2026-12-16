"""Inspect actual installed consumers and write a fresh, secret-free receipt.

Run after activation on the Fetcher host, with accepted evidence copied from
its immutable object. Docker inspect values are processed in memory, never logged.
"""

import argparse
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

# BEGIN GENERATED PROVIDER INVENTORY
PROVIDERS = ("factset", "finlab", "fmp", "hkex", "taifex", "tpex", "twelve_data", "twse")
CONSUMERS = (
    ("findb-full-market-equity-fmp", "fmp", "full_market", "equity", "twelve_data"),
    ("findb-full-market-factset", "factset", "full_market", "default", "factset"),
    ("findb-full-market-finlab", "finlab", "full_market", "default", "finlab"),
    ("findb-full-market-fmp", "fmp", "full_market", "default", "twelve_data"),
    ("findb-full-market-hkex", "hkex", "full_market", "default", "twelve_data"),
    ("findb-full-market-intraday-finlab", "finlab", "full_market", "intraday", "finlab"),
    ("findb-full-market-taifex", "taifex", "full_market", "default", "twelve_data"),
    ("findb-full-market-tpex", "tpex", "full_market", "default", "twelve_data"),
    ("findb-full-market-twelve-data", "twelve_data", "full_market", "default", "twelve_data"),
    ("findb-full-market-twse", "twse", "full_market", "default", "twelve_data"),
    ("findb-historical-equity-fmp", "fmp", "historical", "equity", "twelve_data"),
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


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inspect(name: str) -> dict:
    return json.loads(subprocess.check_output(["docker", "inspect", name], text=True))[0]


def build(
    manifest_path: Path,
    accepted_path: Path,
    config_path: Path,
    provider: str,
    governor: str,
    allocation_path: Path,
) -> dict:
    manifest, accepted = (
        json.loads(manifest_path.read_bytes()),
        json.loads(accepted_path.read_bytes()),
    )
    target = manifest["deployment_target"]
    if (
        accepted.get("state") != "accepted"
        or accepted.get("deployment_target") != target
        or accepted.get("unit") != "fetcher"
        or accepted.get("runtime_profile") != "unified"
        or accepted.get("commit_sha") != manifest["commit_sha"]
        or accepted.get("images") != manifest["images"]
    ):
        raise ValueError("immutable acceptance does not bind this installation")
    # One Full and one historical consumer per provider lane, the default lane first.
    consumers = {
        (role, lane): (name, image)
        for name, owner, role, lane, image in CONSUMERS
        if owner == provider
    }
    lanes = {lane for _, lane in consumers}
    if "default" not in lanes or set(consumers) != {
        (role, lane) for role in ("full_market", "historical") for lane in lanes
    }:
        raise ValueError("provider is not in the generated consumer inventory")
    full_name, image_key = consumers[("full_market", "default")]
    order = sorted(consumers, key=lambda key: (key[0] != "full_market", key[1] != "default", key))
    actual = [(role, lane, inspect(consumers[(role, lane)][0])) for role, lane in order]
    allocation = json.loads(allocation_path.read_bytes())
    if (
        allocation["environment"] != target
        or allocation["account"]["governor_identity"] != governor
    ):
        raise ValueError("account allocation identity invalid")
    allocation["requests_per_second"] = float(allocation["requests_per_second"])
    allocation.setdefault("source_requests_per_minute", 120)
    allocation_digest = hashlib.sha256(
        json.dumps(allocation, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    identities = []
    source_key_sha256 = None
    environment_contracts = set()
    for consumer, lane, row in actual:
        env = dict(item.split("=", 1) for item in row["Config"]["Env"] if "=" in item)
        canonical, legacy = env.get("APP_ENVIRONMENT"), env.get("DEPLOYMENT_TARGET")
        if canonical is not None and legacy is not None and canonical != legacy:
            raise ValueError("installed canonical and legacy environment metadata conflict")
        if canonical is None:
            raise ValueError("installed APP_ENVIRONMENT unavailable")
        installed_environment = canonical
        environment_contracts.add("app-environment-v1")
        labels = row["Config"].get("Labels") or {}
        if "com.findb.deployment.transaction" in labels:
            from deployment_receipt import committed_runtime

            is_accepted = committed_runtime(row)
        else:
            is_accepted = labels.get("com.findb.fetcher.accepted") == "true"
        if (
            not is_accepted
            or row["Config"]["Image"] != manifest["images"][image_key]
            or installed_environment != target
            or env.get("FETCHER_ACCOUNT_STATE_PATH") != governor
            or not any(
                mount.get("Destination") == str(Path(governor).parent) and mount.get("RW")
                for mount in row["Mounts"]
            )
        ):
            raise ValueError("installed consumer image/environment/governor binding invalid")
        if env.get("FETCHER_CONSUMER_PROFILE") != consumer:
            raise ValueError("installed consumer profile differs from allocation")
        installed_allocation = env.get(
            "FETCHER_ACCOUNT_ALLOCATION_FILE",
            str(
                Path(
                    env.get(
                        "FETCHER_ACCOUNT_READINESS_FILE",
                        f"/var/lib/findb-account/readiness/{provider}.json",
                    )
                ).with_suffix(".account.json")
            ),
        )
        installed_digest = subprocess.check_output(
            [
                "docker",
                "exec",
                row["Id"],
                "python",
                "-c",
                'import hashlib,json,sys; v=json.load(open(sys.argv[1])); v["requests_per_second"]=float(v["requests_per_second"]); v.setdefault("source_requests_per_minute",120); print(hashlib.sha256(json.dumps(v,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest())',
                installed_allocation,
            ],
            text=True,
        ).strip()
        if installed_digest != allocation_digest:
            raise ValueError("running consumer allocation differs from supplied configuration")
        if consumer == "full_market":
            # Every lane runs under the provider's one Source credential.
            key_sha256 = hashlib.sha256(env["SOURCE_CLIENT_KEY"].encode()).hexdigest()
            if source_key_sha256 not in (None, key_sha256):
                raise ValueError("installed Full consumers use different Source credentials")
            source_key_sha256 = key_sha256
        if not row["State"]["Running"]:
            raise ValueError("installed consumer is not running")
        identities.append(
            {
                "consumer": consumer,
                # Only a non-default lane names itself; default receipts stay unchanged.
                **({} if lane == "default" else {"lane": lane}),
                "container_id": row["Id"],
                "image": row["Config"]["Image"],
            }
        )
    profiles = list(dict.fromkeys(consumer for consumer, _, _ in actual))
    command = actual[0][2]["Config"]["Cmd"]
    installed_config = command[command.index("--config") + 1]
    actual_digest = subprocess.check_output(
        [
            "docker",
            "exec",
            full_name,
            "python",
            "-c",
            'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())',
            installed_config,
        ],
        text=True,
    ).strip()
    if actual_digest != digest(config_path):
        raise ValueError("running config differs from supplied immutable config")
    if set(allocation["account"]["consumers"]) != set(profiles) | {"maintenance"}:
        raise ValueError("account allocation must cover actual installed consumers")
    config = json.loads(config_path.read_bytes())
    if config.get("deployment_target") != target:
        raise ValueError("installed config identity invalid")
    if manifest.get("fetcher_bundle_version", 3) >= 4:
        if (
            set(config) != {"version", "deployment_target", "poll_seconds"}
            or type(config.get("version")) is not int
            or config["version"] != 1
            or type(config.get("poll_seconds")) is not int
            or not 1 <= config["poll_seconds"] <= 30
        ):
            raise ValueError("installed bootstrap config invalid")
    elif config.get("desired_state") != "stopped":
        raise ValueError("installed config identity invalid")
    return {
        "kind": "deployed-installed",
        "environment": target,
        "environment_contracts": sorted(environment_contracts),
        "runtime_id": actual[0][2]["Id"],
        "source_key_sha256": source_key_sha256,
        "artifact_sha256": digest(manifest_path),
        "config_sha256": digest(config_path),
        "manifest_sha256": digest(manifest_path),
        "accepted_sha256": digest(accepted_path),
        "bundle_sha256": accepted["bundle_sha256"],
        "installed_at": datetime.now(timezone.utc).isoformat(),
        "governor_identity": governor,
        "account_allocation_sha256": allocation_digest,
        "consumers": profiles + ["maintenance"],
        "installed_consumers": identities,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "accepted", "config", "allocation", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument(
        "--provider",
        required=True,
        choices=PROVIDERS,
    )
    parser.add_argument("--governor", required=True)
    args = parser.parse_args()
    receipt = build(
        args.manifest,
        args.accepted,
        args.config,
        args.provider,
        args.governor,
        args.allocation,
    )
    args.output.write_text(json.dumps(receipt, sort_keys=True) + "\n")
    args.output.chmod(0o600)


if __name__ == "__main__":
    main()
