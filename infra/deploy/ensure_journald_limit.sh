#!/usr/bin/env bash
# Cap systemd-journald on a FinDB host (#754 PR G2b). Idempotent for SSM State Manager:
# container logs use Docker's json-file driver, so the journal holds only host
# services, and 200 MiB keeps weeks of them while leaving the disk to data.

set -euo pipefail
export PATH="${JOURNALD_LIMIT_PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"

dir="${JOURNALD_CONF_DIR:-/etc/systemd/journald.conf.d}"
conf="$dir/90-findb-size.conf"
want="$(mktemp)"
trap 'rm -f "$want"' EXIT
printf '[Journal]\nSystemMaxUse=200M\nSystemKeepFree=1G\n' > "$want"

mkdir -p "$dir"
if ! cmp -s "$want" "$conf"; then
  install -m 0644 "$want" "$conf"
  # journald reads its limits only at start; restarting it keeps existing entries.
  systemctl restart systemd-journald
fi
journalctl --vacuum-size=200M >/dev/null 2>&1
echo "journald_limit=ok"
