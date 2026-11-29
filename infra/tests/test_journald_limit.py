"""Every host caps journald once and restarts it only when the limit changes (#754 G2b)."""

import re
import subprocess
from pathlib import Path

import pytest
from script_env import script_env

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "infra/deploy/ensure_journald_limit.sh"
WANT = "[Journal]\nSystemMaxUse=200M\nSystemKeepFree=1G\n"


@pytest.fixture
def host(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    for name in ("systemctl", "journalctl"):
        stub = bin_dir / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\n')
        stub.chmod(0o755)
    env = {
        **script_env(),
        "JOURNALD_CONF_DIR": str(tmp_path / "journald.conf.d"),
        "JOURNALD_LIMIT_PATH": f"{bin_dir}:/usr/bin:/bin",
    }
    return tmp_path, env, calls


def _run(env: dict[str, str]) -> str:
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, check=True, capture_output=True, text=True
    ).stdout


def _calls(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


def test_first_run_writes_the_limit_restarts_and_trims(host) -> None:
    tmp_path, env, calls = host
    assert _run(env).strip() == "journald_limit=ok"
    conf = tmp_path / "journald.conf.d/90-findb-size.conf"
    assert conf.read_text() == WANT
    assert conf.stat().st_mode & 0o777 == 0o644
    assert _calls(calls) == [
        "systemctl restart systemd-journald",
        "journalctl --vacuum-size=200M",
    ]


def test_an_unchanged_limit_does_not_restart_journald(host) -> None:
    _, env, calls = host
    _run(env)
    calls.unlink()
    _run(env)
    assert _calls(calls) == ["journalctl --vacuum-size=200M"]


def test_a_changed_file_is_restored(host) -> None:
    tmp_path, env, calls = host
    _run(env)
    conf = tmp_path / "journald.conf.d/90-findb-size.conf"
    conf.write_text("[Journal]\nSystemMaxUse=4G\n")
    calls.unlink()
    _run(env)
    assert conf.read_text() == WANT
    assert _calls(calls)[0] == "systemctl restart systemd-journald"


@pytest.mark.parametrize(
    ("path", "units"),
    [
        ("infra/tofu/production/compute.tf", "local.units"),
        ("infra/tofu/staging/main.tf", "local.unit_config"),
    ],
)
def test_both_environments_apply_it_to_every_host(path: str, units: str) -> None:
    text = (ROOT / path).read_text()
    block = re.search(r'resource "aws_ssm_association" "journald_limit" \{.*?\n\}\n', text, re.S)
    assert block is not None
    body = block.group(0)
    assert f"for_each                         = {units}" in body
    assert "deploy/ensure_journald_limit.sh" in body
    assert 'name                             = "AWS-RunShellScript"' in body
