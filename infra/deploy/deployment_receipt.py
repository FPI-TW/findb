#!/usr/bin/env python3
"""Versioned acceptance identities; immutable release evidence is not a host lease."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

PROTOCOL = "single-pass-v1"


def validate(
    record: dict, manifest: dict, *, bundle_sha: str, transaction_id: str | None = None
) -> None:
    # Only the single-pass protocol (schema 4) can still be deployed; schema-3
    # records stay immutable in S3 but are no longer accepted (#744).
    if manifest["schema_version"] != 4 or manifest.get("deployment_protocol") != PROTOCOL:
        raise ValueError("acceptance schema mismatch")
    if type(record.get("schema_version")) is not int or record["schema_version"] != 4:
        raise ValueError("acceptance schema mismatch")
    for field in (
        "unit",
        "deployment_target",
        "commit_sha",
        "release_tag",
        "images",
        "migration_revision",
    ):
        if record.get(field) != manifest[field]:
            raise ValueError("acceptance release identity mismatch")
    if manifest["unit"] == "fetcher" and record.get("runtime_profile") != manifest.get(
        "runtime_profile"
    ):
        raise ValueError("acceptance runtime profile mismatch")
    prefix = manifest["unit"] + (
        "/production" if manifest["deployment_target"] == "production" else ""
    )
    expected_key = f"{prefix}/accepted/{manifest['commit_sha']}/{bundle_sha}.tar"
    if (
        record.get("state") != "accepted"
        or record.get("bundle_sha256") != bundle_sha
        or record.get("bundle_key") != expected_key
    ):
        raise ValueError("acceptance bundle mismatch")
    if not re.fullmatch(
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", record.get("ssm_command_id", "")
    ):
        raise ValueError("acceptance command identity invalid")
    if record.get("deployment_protocol") != PROTOCOL or record.get("phase") != "healthy":
        raise ValueError("acceptance phase mismatch")
    tx = record.get("transaction_id", "")
    if not re.fullmatch(re.escape(bundle_sha) + r"-[0-9]+-[0-9]+", tx):
        raise ValueError("acceptance transaction invalid")
    if tx != f"{bundle_sha}-{record.get('workflow_run_id')}-{record.get('workflow_run_attempt')}":
        raise ValueError("acceptance run mismatch")
    if transaction_id is not None and tx != transaction_id:
        raise ValueError("acceptance belongs to another attempt")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--record", type=Path)
    parser.add_argument("--finalize-command")
    parser.add_argument("--bucket")
    parser.add_argument("--bundle-sha", required=True)
    parser.add_argument("--transaction-id")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    if args.finalize_command:
        publish_commit(manifest, args.bundle_sha, args.finalize_command)
        return
    if not args.record:
        parser.error("--record is required for validation")
    record = json.loads(args.record.read_text())
    validate(record, manifest, bundle_sha=args.bundle_sha, transaction_id=args.transaction_id)
    if args.bucket:
        if "commit_proof" in record:
            require_commit(record, args.bucket)
        else:
            from ci_evidence import verify_legacy_finalize

            verify_legacy_finalize(record)


def put_once(bucket: str, kms_key: str, key: str, source: Path, work: Path) -> Path | None:
    """Return the existing immutable object on a collision, never overwrite it."""
    result = subprocess.run(
        [
            "aws",
            "s3api",
            "put-object",
            "--bucket",
            bucket,
            "--key",
            key,
            "--body",
            str(source),
            "--if-none-match",
            "*",
            "--server-side-encryption",
            "aws:kms",
            "--ssekms-key-id",
            kms_key,
            "--cli-error-format",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode == 0:
        return None
    try:
        error = json.loads(result.stderr)
    except ValueError:
        raise RuntimeError("acceptance upload failed") from None
    if error.get("Code") != "PreconditionFailed":
        raise RuntimeError("acceptance upload failed")
    existing = work / "existing"
    subprocess.run(
        ["aws", "s3api", "get-object", "--bucket", bucket, "--key", key, str(existing)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    return existing


def proof_key(record: dict) -> str:
    return (
        record["bundle_key"][:-4]
        + "."
        + record["transaction_id"].split("-", 1)[1]
        + ".committed.json"
    )


def verify_proof(proof: dict, record: dict) -> None:
    if proof.get("decision") != record or proof.get("phase") != "committed":
        raise ValueError("committed decision mismatch")
    if not re.fullmatch(
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
        proof.get("finalize_command_id", ""),
    ):
        raise ValueError("invalid finalize command")
    if proof["finalize_command_id"] == record["ssm_command_id"]:
        raise ValueError("finalize must be a separate command")


def publish_commit(manifest: dict, sha: str, finalize_id: str) -> None:
    """Called by the runner only after the exact SSM finalize marker."""
    bucket = os.environ["DEPLOY_BUNDLE_BUCKET"]
    tx = f"{sha}-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    prefix = manifest["unit"] + (
        "/production" if manifest["deployment_target"] == "production" else ""
    )
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        path = work / "decision.json"
        subprocess.run(
            [
                "aws",
                "s3api",
                "get-object",
                "--bucket",
                bucket,
                "--key",
                f"{prefix}/transactions/{tx}.json",
                str(path),
            ],
            stdout=subprocess.DEVNULL,
            check=True,
            timeout=30,
        )
        record = json.loads(path.read_text())
        validate(record, manifest, bundle_sha=sha, transaction_id=tx)
        proof = {
            "decision": record,
            "phase": "committed",
            "finalize_command_id": finalize_id,
        }
        verify_proof(proof, record)
        path.write_text(json.dumps(proof, sort_keys=True))
        existing = put_once(
            bucket,
            os.environ["DEPLOY_BUNDLE_KMS_KEY_ARN"],
            proof_key(record),
            path,
            work,
        )
        if existing is not None and json.loads(existing.read_text()) != proof:
            raise ValueError("commit proof collision")


def require_commit(record: dict, bucket: str) -> None:
    if record.get("commit_proof") != "finalize-v1":
        raise ValueError("unsupported commit proof")
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "proof.json"
        subprocess.run(
            [
                "aws",
                "s3api",
                "get-object",
                "--bucket",
                bucket,
                "--key",
                proof_key(record),
                str(path),
            ],
            stdout=subprocess.DEVNULL,
            check=True,
            timeout=30,
        )
        verify_proof(json.loads(path.read_text()), record)


def publish(
    *,
    manifest_path: Path,
    bundle_path: Path,
    bucket: str,
    kms_key: str,
    command_id: str,
    validator_sha: str,
    run_id: str,
    attempt: str,
) -> str:
    """Runner-only conditional publication, including a fresh decision for replay."""
    import hashlib

    manifest = json.loads(manifest_path.read_text())
    sha = hashlib.sha256(bundle_path.read_bytes()).hexdigest()
    tx = f"{sha}-{run_id}-{attempt}"
    prefix = manifest["unit"] + (
        "/production" if manifest["deployment_target"] == "production" else ""
    )
    accepted_key = f"{prefix}/accepted/{manifest['commit_sha']}/{sha}.tar"
    record = {
        key: manifest[key]
        for key in (
            "schema_version",
            "deployment_protocol",
            "unit",
            "deployment_target",
            "commit_sha",
            "images",
            "migration_revision",
            "release_tag",
        )
    }
    if manifest["unit"] == "fetcher":
        record["runtime_profile"] = manifest["runtime_profile"]
    record.update(
        bundle_sha256=sha,
        bundle_key=accepted_key,
        transaction_id=tx,
        workflow_run_id=run_id,
        workflow_run_attempt=attempt,
        ssm_command_id=command_id,
        validator_sha256=validator_sha,
        state="accepted",
        phase="healthy",
        commit_proof="finalize-v1",
        pr_ci_run_id=os.environ.get("PR_CI_RUN_ID", ""),
    )
    validate(record, manifest, bundle_sha=sha, transaction_id=tx)
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        body = work / "record.json"
        body.write_text(json.dumps(record, sort_keys=True) + "\n")
        for key, source, decision in (
            (accepted_key, bundle_path, False),
            (accepted_key[:-4] + ".acceptance.json", body, False),
            (f"{prefix}/transactions/{tx}.json", body, True),
        ):
            existing = put_once(bucket, kms_key, key, source, work)
            if existing is None:
                continue
            if key.endswith(".tar"):
                if hashlib.sha256(existing.read_bytes()).hexdigest() != sha:
                    raise ValueError("accepted bundle collision")
            else:
                value = json.loads(existing.read_text())
                validate(
                    value,
                    manifest,
                    bundle_sha=sha,
                    transaction_id=tx if decision else None,
                )
                if decision and value != record:
                    raise ValueError("transaction decision collision")
    return accepted_key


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


if __name__ == "__main__":
    main()
