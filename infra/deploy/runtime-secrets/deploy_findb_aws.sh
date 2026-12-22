#!/usr/bin/env bash
# findb_environment_contract=app-environment-v1
# Unified FinDB AWS deployment. Runtime secrets are loaded on the host
# from the instance role and are never supplied by the runner.

set -euo pipefail
set +x

if [ "${PROVIDER_WORK_REQUIRED:-true}" != true ]; then
  echo "findb_aws_deploy=failed reason=legacy_provider_execution_retired" >&2
  exit 1
fi
export PROVIDER_WORK_REQUIRED=true

: "${FINDB_RELEASE_ROOT:?validated immutable release root is required}"
release_root="$FINDB_RELEASE_ROOT"
runtime_dir="$release_root/infra/deploy/runtime-secrets"
compose_file="$release_root/docker-compose.prod.yml"
export COMPOSE_PROJECT_NAME=findb
catalog="$runtime_dir/findb.json"
runtime_command="$runtime_dir/runtime_secret_command.sh"
nginx_runtime="$runtime_dir/render_nginx_runtime.sh"
nginx_config_dir="${FINDB_NGINX_CONFIG_DIR:-/etc/findb/nginx}"

: "${AWS_REGION:?AWS_REGION is required}"
: "${AWS_ACCOUNT_ID:?AWS_ACCOUNT_ID is required}"
: "${APP_ENVIRONMENT:?APP_ENVIRONMENT is required}"
if [ "${DEPLOYMENT_TARGET+x}" = x ] && [ "$DEPLOYMENT_TARGET" != "$APP_ENVIRONMENT" ]; then
  echo "application_environment=failed reason=legacy_environment_conflict" >&2
  exit 1
fi

if [ "$AWS_REGION" != "ap-southeast-1" ] || ! [[ "$AWS_ACCOUNT_ID" =~ ^[0-9]{12}$ ]] || [[ ! "$APP_ENVIRONMENT" =~ ^(staging|production)$ ]]; then
  echo "findb_aws_deploy=failed reason=region_invalid" >&2
  exit 1
fi

: "${DASHBOARD_IMAGE_REF:?DASHBOARD_IMAGE_REF is required}"
: "${FINDB_PUBLIC_HOST:?FINDB_PUBLIC_HOST is required}"
: "${ECR_REGISTRY:?ECR_REGISTRY is required}"
: "${FINDB_IMAGE_REF:?FINDB_IMAGE_REF is required}"

expected_ecr_registry="$AWS_ACCOUNT_ID.dkr.ecr.ap-southeast-1.amazonaws.com"
expected_findb_image="$expected_ecr_registry/findb/$APP_ENVIRONMENT/backend@sha256:"
expected_dashboard_image="$expected_ecr_registry/findb/$APP_ENVIRONMENT/dashboard@sha256:"

if [ "$ECR_REGISTRY" != "$expected_ecr_registry" ] \
  || ! grep -Eq "^${expected_findb_image}[0-9a-f]{64}$" <<<"$FINDB_IMAGE_REF" \
  || ! grep -Eq "^${expected_dashboard_image}[0-9a-f]{64}$" <<<"$DASHBOARD_IMAGE_REF"; then
  echo "findb_aws_deploy=failed reason=ecr_image_contract" >&2
  exit 1
fi
# Two host modes exist. deployment_transaction.py runs apply for every new
# release. On a FinDB abort it restores the previous release by running that
# release's own copy of this script with activate: a check-only activation that
# verifies the exact DB revision and never runs a schema upgrade. Any release can
# become the previous one, so activate must keep that contract. The v3 candidate
# mode is retired (#744); any other value fails closed before Docker is touched.
deploy_mode="${FINDB_DEPLOY_MODE:-}"
case "$deploy_mode" in
  apply|activate) ;;
  *) echo "findb_aws_deploy=failed reason=deploy_mode_invalid" >&2; exit 1 ;;
esac
# Only nonsecret deployment settings are preserved across sudo. The runtime
# command itself creates and loads the secret environment after this boundary.
preserve_env=FINDB_SCHEMA_UNCHANGED,DEPLOYMENT_TRANSACTION_ID,DEPLOYMENT_REPLAY,FINDB_TRANSACTION_COMPOSE_FILE,PROVIDER_WORK_REQUIRED,AWS_REGION,AWS_ACCOUNT_ID,APP_ENVIRONMENT,ECR_REGISTRY,FINDB_IMAGE_REF,DASHBOARD_IMAGE_REF,FINDB_PUBLIC_HOST,FINDB_NGINX_CONFIG_DIR,COMPOSE_FILE,COMPOSE_PROJECT_NAME,FINDB_RELEASE_ROOT,FINDB_DEPLOY_MODE,PREDEPLOY_EXPECTED_ALEMBIC_REVISION,PREDEPLOY_EXPECTED_RDS_ENDPOINT

run_runtime() {
  local started=$SECONDS status=0 consumers="" previous="" argument
  for argument in "$@"; do
    [ "$argument" != -- ] || break
    if [ "$previous" = --consumer ]; then consumers="${consumers:+$consumers,}$argument"; fi
    previous="$argument"
  done
  sudo --preserve-env="$preserve_env" "$runtime_command" \
    --catalog "$catalog" \
    --region "$AWS_REGION" \
    --deployment-target "$APP_ENVIRONMENT" \
    --aws-account-id "$AWS_ACCOUNT_ID" \
    "$@" || status=$?
  printf 'deployment_runtime unit=findb consumers=%s seconds=%s status=%s\n' "$consumers" "$((SECONDS - started))" "$status"
  return "$status"
}

if [ ! -f "$compose_file" ]; then
  echo "findb_aws_deploy=failed reason=compose_missing" >&2
  exit 1
fi

release_services_may_have_started=0
transaction_finalized=0
fixed_candidate_containers=(
  findb-nginx findb-dashboard findb-serve findb-ingest findb-dispatcher
  findb-worker findb-raw-cleanup
)
stop_fixed_candidate_containers() {
  local names container state cleanup_failed=0
  if ! names="$(docker ps -a --format '{{.Names}}')"; then
    echo "findb_aws_deploy=failed reason=candidate_cleanup_docker_list_failed" >&2
    return 1
  fi
  for container in "${fixed_candidate_containers[@]}"; do
    # A container that has not been created cannot be active; Docker itself
    # was successfully queried above, so this is distinct from an inspection
    # failure that must fail the transaction.
    # Match a captured value: a quiet grep fed by a pipe can lose the race to
    # SIGPIPE under pipefail and silently skip an existing container.
    if ! grep -Fxq -- "$container" <<<"$names"; then
      continue
    fi
    if ! state="$(docker inspect --format '{{.State.Status}} {{.State.Running}} {{.State.Restarting}}' "$container")"; then
      echo "findb_aws_deploy=failed reason=candidate_cleanup_docker_inspect_failed container=$container" >&2
      cleanup_failed=1
      continue
    fi
    case "$state" in
      created\ false\ false|exited\ false\ false|dead\ false\ false) ;;
      *)
        if ! docker stop --time 30 "$container" >/dev/null; then
          echo "findb_aws_deploy=failed reason=candidate_cleanup_docker_stop_failed container=$container" >&2
          cleanup_failed=1
          continue
        fi
        if ! state="$(docker inspect --format '{{.State.Status}} {{.State.Running}} {{.State.Restarting}}' "$container")"; then
          echo "findb_aws_deploy=failed reason=candidate_cleanup_docker_verify_failed container=$container" >&2
          cleanup_failed=1
          continue
        fi
        case "$state" in
          created\ false\ false|exited\ false\ false|dead\ false\ false) ;;
          *)
            echo "findb_aws_deploy=failed reason=candidate_cleanup_container_still_active container=$container" >&2
            cleanup_failed=1
            ;;
        esac
        ;;
    esac
  done
  if [ "$cleanup_failed" -ne 0 ]; then
    echo "findb_aws_deploy=failed reason=candidate_cleanup_failed" >&2
    return 1
  fi
  # RabbitMQ and its durable volume are deliberately not part of this fixed
  # application/public/writer cleanup set.
  echo "findb_aws_deploy=candidate_services_fail_stopped"
}
cleanup_unaccepted_candidate() {
  status=$?
  trap - EXIT
  if [ -n "${FINDB_RELEASE_ROOT:-}" ] \
    && [ "$release_services_may_have_started" -eq 1 ] \
    && [ "$transaction_finalized" -ne 1 ]; then
    if ! stop_fixed_candidate_containers; then
      # A cleanup failure is never hidden behind the original command error.
      exit 1
    fi
    echo "findb_aws_deploy=failed reason=unaccepted_candidate_stopped" >&2
  fi
  exit "$status"
}
trap cleanup_unaccepted_candidate EXIT

require_root_owned_nginx_directory() {
  local directory="$1"
  [ -d "$directory" ] && [ ! -L "$directory" ] \
    && [ "$(stat -c '%u:%g:%a' "$directory")" = "0:0:755" ] || {
      echo "findb_aws_deploy=failed reason=nginx_config_directory_unsafe" >&2
      exit 1
    }
}

if [ -n "${FINDB_RELEASE_ROOT:-}" ]; then
  if [ "$nginx_config_dir" != /etc/findb/nginx ]; then
    echo "findb_aws_deploy=failed reason=staging_nginx_config_path_invalid" >&2
    exit 1
  fi
  require_root_owned_nginx_directory /etc
  require_root_owned_nginx_directory /etc/findb
  require_root_owned_nginx_directory "$nginx_config_dir"
  for conf in nginx.conf source-allowlist.conf cloudflare-real-ip.conf; do
    if [ -e "$nginx_config_dir/$conf" ] \
      && { [ -L "$nginx_config_dir/$conf" ] || [ ! -f "$nginx_config_dir/$conf" ]; }; then
      echo "findb_aws_deploy=failed reason=nginx_config_target_unsafe" >&2
      exit 1
    fi
  done
fi

record_stage() {
  if [ "$deploy_mode" = apply ]; then
    python3 "$release_root/infra/deploy/deployment_transaction.py" stage --root "$release_root" --stage "$1"
  fi
}

# Compose interpolation needs the compose consumer while pulling images. The
# registry token is confined to the same tmpfs Docker config and command.
run_runtime --consumer compose --ecr-registry "$ECR_REGISTRY" --docker-login -- bash -s -- "$compose_file" <<'PULL_SCRIPT'
set -euo pipefail
compose_file="$1"
docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} pull
PULL_SCRIPT

run_runtime --consumer migration --consumer compose --consumer credentials \
  --map DATABASE_URL=APPLICATION_DATABASE_URL \
  --map MIGRATION_DATABASE_URL=DATABASE_URL \
  -- bash -s -- "$compose_file" <<'MIGRATION_CHECK_SCRIPT'
set -euo pipefail
compose_file="$1"
expected_revision="${PREDEPLOY_EXPECTED_ALEMBIC_REVISION:?target revision is required}"
expected_rds_endpoint="${PREDEPLOY_EXPECTED_RDS_ENDPOINT:?RDS endpoint is required}"
revision_policy=--allow-empty-database-bootstrap
if [ "${FINDB_DEPLOY_MODE:?deployment mode is required}" = activate ] || [ "${DEPLOYMENT_REPLAY:-false}" = true ] || [ "${FINDB_SCHEMA_UNCHANGED:-false}" = true ]; then
  revision_policy=--require-exact-alembic-revision
fi
docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} run --rm --no-deps \
  -e APPLICATION_DATABASE_URL \
  -e FINDB_QUEUE_HEALTH_ADMIN_API_KEY \
  -e FINDB_LOOKUP_SERVE_API_KEY \
  -e FINDB_STATIC_CACHE_SERVE_API_KEY ingest \
  sh -euc '
    python /app/scripts/predeploy_db_check.py --expected-alembic-revision "$1" --expected-rds-endpoint "$2" "$3"
    python /app/scripts/reconcile_deployment_credentials.py --deployment-target "$4" --check-only
  ' check "$expected_revision" "$expected_rds_endpoint" "$revision_policy" "$APP_ENVIRONMENT" </dev/null
MIGRATION_CHECK_SCRIPT

record_stage rendering
if [ -n "$FINDB_RELEASE_ROOT" ]; then
    run_runtime --consumer deployment -- bash -s -- \
      "$release_root" "$nginx_config_dir" "$FINDB_PUBLIC_HOST" <<'RENDER_NGINX_SCRIPT'
set -euo pipefail
release_root="$1"
nginx_config_dir="$2"
public_host="$3"
python3 "$release_root/backend/scripts/render_nginx_public_host.py" \
  --host "$public_host" --template "$release_root/infra/nginx/nginx.conf" \
  --output "$nginx_config_dir/nginx.conf"
python3 "$release_root/backend/scripts/render_nginx_source_allowlist.py" \
  --cidrs "$SOURCE_ALLOWLIST_CIDRS" --output "$nginx_config_dir/source-allowlist.conf"
python3 "$release_root/backend/scripts/render_nginx_cloudflare_real_ip.py" \
  --output "$nginx_config_dir/cloudflare-real-ip.conf"
RENDER_NGINX_SCRIPT
fi
for conf in nginx.conf source-allowlist.conf cloudflare-real-ip.conf; do
  if [ ! -f "$nginx_config_dir/$conf" ] || [ -L "$nginx_config_dir/$conf" ]; then
    echo "findb_aws_deploy=failed reason=nginx_config_missing_or_unsafe" >&2
    exit 1
  fi
  if [ -n "${FINDB_RELEASE_ROOT:-}" ]; then
    if ! chown root:root -- "$nginx_config_dir/$conf" \
      || ! chmod 0644 -- "$nginx_config_dir/$conf"; then
      echo "findb_aws_deploy=failed reason=nginx_config_metadata_update_failed" >&2
      exit 1
    fi
    if [ "$(stat -c '%u:%g:%a' "$nginx_config_dir/$conf")" != "0:0:644" ]; then
      echo "findb_aws_deploy=failed reason=nginx_config_metadata_invalid" >&2
      exit 1
    fi
  fi
done
# Render the live lookup-key and TLS files consumed by the fixed nginx container
# into the tmpfs bind-mount source under /run.
sudo --preserve-env="$preserve_env" "$nginx_runtime" "$catalog" "$AWS_REGION" "$FINDB_PUBLIC_HOST" "$APP_ENVIRONMENT" "$AWS_ACCOUNT_ID"
for tls_file in server.crt server.key; do
  if [ ! -f "/run/findb-runtime-secrets/nginx/$tls_file" ] \
    || [ "$(stat -c '%u:%g:%a' "/run/findb-runtime-secrets/nginx/$tls_file")" != "0:0:600" ]; then
    echo "findb_aws_deploy=failed reason=tls_file_missing_or_unsafe" >&2
    exit 1
  fi
done

# Migration and internal health precede immutable acceptance. Stop the public
# entry and all old application readers/writers before changing the schema.
release_services_may_have_started=1
record_stage stopping
writer_services=(nginx dashboard serve ingest dispatcher worker raw-cleanup)
run_runtime --consumer compose -- bash -s -- "$compose_file" "${writer_services[*]}" <<'STOP_SCRIPT'
set -euo pipefail
compose_file="$1"
shift
read -r -a writer_services <<< "$1"
docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} stop --timeout 30 "${writer_services[@]}"

for service in "${writer_services[@]}"; do
  container_ids="$(docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} ps -aq "$service")"
  if [ -n "$container_ids" ]; then
    while IFS= read -r container_id; do
      [ -n "$container_id" ] || continue
      state="$(docker inspect --format '{{.State.Status}} {{.State.Running}} {{.State.Restarting}}' "$container_id")"
      case "$state" in
        exited\ false\ false|created\ false\ false) ;;
        *) echo "findb_aws_deploy=failed reason=writer_not_stopped service=$service" >&2; exit 1 ;;
      esac
      shutdown="$(docker inspect --format '{{.State.ExitCode}} {{.State.OOMKilled}}' "$container_id")"
      case "$shutdown" in
        0\ false|143\ false) ;;
        *) echo "findb_aws_deploy=failed reason=writer_shutdown_not_graceful service=$service" >&2; exit 1 ;;
      esac
    done <<< "$container_ids"
  fi
done
echo "findb_aws_deploy=writers_stopped"
STOP_SCRIPT
record_stage stopped

# Keep the migration URL confined to one-shot commands. It is mapped to the
# compose DATABASE_URL name only for this invocation and never for a long-lived
# service startup.
# Preserve the application URL under a one-shot name before mapping the
# migration URL to DATABASE_URL. The reconciliation command needs both
# identities, while neither migration credential is exposed to long-lived
# services.
record_stage database
run_runtime --consumer migration --consumer compose --consumer credentials \
  --map DATABASE_URL=APPLICATION_DATABASE_URL \
  --map MIGRATION_DATABASE_URL=DATABASE_URL \
  -- bash -s -- "$compose_file" <<'MIGRATION_SCRIPT'
set -euo pipefail
compose_file="$1"
if [ "${FINDB_DEPLOY_MODE:?deployment mode is required}" = activate ] || [ "${DEPLOYMENT_REPLAY:-false}" = true ]; then
  # An accepted release is already migrated and reconciled. Replay/activation
  # must verify exact compatibility, never perform a new schema mutation.
  docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} run --rm --no-deps ingest \
    python /app/scripts/predeploy_db_check.py \
      --expected-alembic-revision "${PREDEPLOY_EXPECTED_ALEMBIC_REVISION:?target revision is required}" \
      --expected-rds-endpoint "${PREDEPLOY_EXPECTED_RDS_ENDPOINT:?RDS endpoint is required}" \
      --require-exact-alembic-revision </dev/null
  echo "findb_aws_deploy=activation_schema_verified mutations=skipped"
  exit 0
fi
docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} run --rm --no-deps \
  -e APPLICATION_DATABASE_URL -e FINDB_QUEUE_HEALTH_ADMIN_API_KEY \
  -e FINDB_LOOKUP_SERVE_API_KEY -e FINDB_STATIC_CACHE_SERVE_API_KEY \
  -e PREDEPLOY_EXPECTED_ALEMBIC_REVISION -e PREDEPLOY_EXPECTED_RDS_ENDPOINT -e APP_ENVIRONMENT -e FINDB_SCHEMA_UNCHANGED \
  ingest sh -euc '
    python /app/scripts/preflight_catalog_schedule.py
    if [ "${FINDB_SCHEMA_UNCHANGED:-false}" != true ]; then
      alembic upgrade head
    fi
    python /app/scripts/predeploy_db_check.py --expected-alembic-revision "$PREDEPLOY_EXPECTED_ALEMBIC_REVISION" --expected-rds-endpoint "$PREDEPLOY_EXPECTED_RDS_ENDPOINT" --require-exact-alembic-revision
    python /app/scripts/reconcile_database_privileges.py
    python /app/scripts/reconcile_deployment_credentials.py --deployment-target "$APP_ENVIRONMENT"
    python /app/scripts/provision_registry.py --deployment-target "$APP_ENVIRONMENT"
  ' </dev/null
MIGRATION_SCRIPT
record_stage schema_verified
record_stage starting

if [ -n "${FINDB_RELEASE_ROOT:-}" ]; then
  release_services_may_have_started=1
fi
run_runtime --consumer compose -- bash -s -- "$compose_file" <<'UP_SCRIPT'
set -euo pipefail
phase_started=$SECONDS
finish_phase() {
  printf 'deployment_phase unit=findb phase=%s seconds=%s\n' "$1" "$((SECONDS - phase_started))"
  phase_started=$SECONDS
}
compose_file="$1"
if [ "$FINDB_DEPLOY_MODE" = apply ]; then
  docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} rm -f nginx </dev/null
fi
docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} up -d --remove-orphans </dev/null
finish_phase compose_up

if ! docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} exec -T rabbitmq rabbitmq-diagnostics -q ping </dev/null >/dev/null; then
  echo "findb_aws_deploy=failed reason=rabbitmq_unhealthy" >&2
  exit 1
fi
topology_ready=0
for attempt in $(seq 1 24); do
  queue_topology="$(docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} exec -T rabbitmq \
    rabbitmqctl list_queues -p /findb name durable --formatter json </dev/null 2>/dev/null || true)"
  if printf '%s' "$queue_topology" | python3 -c '
import json, sys
try:
    queues = json.load(sys.stdin)
except json.JSONDecodeError:
    raise SystemExit(1)
required = {"findb.normalize.v1", "findb.normalize.dlq.v1"}
actual = {item.get("name") for item in queues if item.get("durable") is True}
raise SystemExit(0 if required <= actual else 1)
'; then
    topology_ready=1
    break
  fi
  sleep 5
done
if [ "$topology_ready" -ne 1 ]; then
  echo "findb_aws_deploy=failed reason=rabbitmq_topology_invalid vhost=/findb" >&2
  exit 1
fi
for service in dispatcher worker; do
  ready=0
  for attempt in 1 2 3 4 5 6 7 8 9 10 11 12; do
    running_services="$(docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} ps --status running --services </dev/null || true)"
    if grep -Fxq -- "$service" <<<"$running_services"; then
      ready=1
      break
    fi
    sleep 5
  done
  if [ "$ready" -ne 1 ]; then
    echo "findb_aws_deploy=failed reason=service_not_running service=$service" >&2
    exit 1
  fi
done

finish_phase topology
# Both checks are read-only. Join both before checking the queue or
# allowing the parent to start recovery.
(
worker_ping_ready=0
for attempt in $(seq 1 24); do
  if docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} exec -T worker \
    celery -A app.task_queue inspect ping --timeout=10 </dev/null >/dev/null 2>&1; then
    worker_ping_ready=1
    break
  fi
  sleep 5
done
if [ "$worker_ping_ready" -ne 1 ]; then
  echo "findb_aws_deploy=failed reason=celery_worker_ping_failed" >&2
  exit 1
fi

finish_phase worker_ping
) &
worker_probe=$!
(
for service in serve ingest; do
  ready=0
  for attempt in 1 2 3 4 5 6 7 8 9 10 11 12; do
    if docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} exec -T "$service" \
      sh -lc 'python -c "import os, urllib.request; port=os.getenv(\"PORT\", \"8080\"); urllib.request.urlopen(f\"http://127.0.0.1:{port}/health\", timeout=5)"' \
      </dev/null >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 5
  done
  if [ "$ready" -ne 1 ]; then
    echo "findb_aws_deploy=failed reason=app_not_ready service=$service" >&2
    exit 1
  fi
done

ready=0
for attempt in 1 2 3 4 5 6 7 8 9 10 11 12; do
  if docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} exec -T dashboard wget -q --spider http://127.0.0.1:3333/dashboard/ </dev/null; then
    ready=1
    break
  fi
  sleep 5
done
if [ "$ready" -ne 1 ]; then
  echo "findb_aws_deploy=failed reason=dashboard_not_ready" >&2
  exit 1
fi

finish_phase app_health
) &
app_probe=$!
probe_status=0
wait "$worker_probe" || probe_status=1
wait "$app_probe" || probe_status=1
[ "$probe_status" -eq 0 ] || exit 1
finish_phase parallel_health

docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} exec -T -e CELERY_BROKER_URL ingest \
  python /app/scripts/check_queue_health.py \
  --attempts 12 --interval 5 --maximum-heartbeat-age 90 </dev/null >/dev/null

finish_phase queue_health
if [ "$FINDB_DEPLOY_MODE" = apply ]; then
  nginx_new_id="$(docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} ps -q nginx </dev/null)"
  [ -n "$nginx_new_id" ]
  [ "$(docker inspect --format '{{index .Config.Labels "com.findb.deployment.transaction"}}' "$nginx_new_id")" = "$DEPLOYMENT_TRANSACTION_ID" ]
  nginx_mount="$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/etc/nginx/serve-key.conf"}}{{.Source}} {{.RW}}{{end}}{{end}}' "$nginx_new_id")"
  [ "$nginx_mount" = '/run/findb-runtime-secrets/nginx/serve-key.conf false' ]
else
# The prior compose restart did not reliably load the newly rendered single-file
# tmpfs bind mount. Replace the exact, verified nginx container so Docker mounts
# the current source path; verify that replacement before health and key probes.
nginx_expected_project=findb
nginx_expected_service=nginx
nginx_serve_key_source=/run/findb-runtime-secrets/nginx/serve-key.conf
nginx_old_id="$(docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} ps -q nginx </dev/null)"
if [ -z "$nginx_old_id" ]; then
  echo "findb_aws_deploy=failed reason=nginx_container_missing" >&2
  exit 1
fi
nginx_old_project="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$nginx_old_id" </dev/null)"
nginx_old_service="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}}' "$nginx_old_id" </dev/null)"
if [ "$nginx_old_project" != "$nginx_expected_project" ] \
  || [ "$nginx_old_service" != "$nginx_expected_service" ]; then
  echo "findb_aws_deploy=failed reason=nginx_container_identity_invalid" >&2
  exit 1
fi
nginx_old_started_at="$(docker inspect --format '{{.State.StartedAt}}' "$nginx_old_id" </dev/null)"
docker stop --time 30 "$nginx_old_id" </dev/null >/dev/null
docker rm "$nginx_old_id" </dev/null >/dev/null
if docker inspect "$nginx_old_id" </dev/null >/dev/null 2>&1; then
  echo "findb_aws_deploy=failed reason=nginx_old_container_still_exists" >&2
  exit 1
fi
docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} up -d --no-deps nginx </dev/null >/dev/null
nginx_new_id="$(docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} ps -q nginx </dev/null)"
if [ -z "$nginx_new_id" ] || [ "$nginx_new_id" = "$nginx_old_id" ]; then
  echo "findb_aws_deploy=failed reason=nginx_container_not_replaced" >&2
  exit 1
fi
nginx_new_started_at="$(docker inspect --format '{{.State.StartedAt}}' "$nginx_new_id" </dev/null)"
if [ "$nginx_new_started_at" = "$nginx_old_started_at" ]; then
  echo "findb_aws_deploy=failed reason=nginx_started_at_unchanged" >&2
  exit 1
fi
nginx_new_project="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$nginx_new_id" </dev/null)"
nginx_new_service="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}}' "$nginx_new_id" </dev/null)"
nginx_serve_key_mount="$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/etc/nginx/serve-key.conf"}}{{.Source}} {{.RW}}{{end}}{{end}}' "$nginx_new_id" </dev/null)"
if [ "$nginx_new_project" != "$nginx_expected_project" ] \
  || [ "$nginx_new_service" != "$nginx_expected_service" ] \
  || [ "$nginx_serve_key_mount" != "$nginx_serve_key_source false" ]; then
  echo "findb_aws_deploy=failed reason=nginx_replacement_contract_invalid" >&2
  exit 1
fi
fi
ready=0
for attempt in 1 2 3 4 5 6; do
  health_status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' findb-nginx </dev/null 2>/dev/null || true)"
  if [ "$health_status" = "healthy" ]; then
    ready=1
    break
  fi
  sleep 5
done
if [ "$ready" -ne 1 ]; then
  echo "findb_aws_deploy=failed reason=nginx_not_ready" >&2
  exit 1
fi

for dashboard_path in /dashboard/ /dashboard/lookup; do
  docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} exec -T nginx \
    wget -q --no-check-certificate --spider "https://127.0.0.1$dashboard_path" </dev/null
done

finish_phase nginx_health
# Prove the recreated nginx container reads the current tmpfs lookup key.
# This is a small, read-only request that only receives the key through the
# exact same-origin Referer map used by Dashboard lookup requests.
lookup_referer="https://$FINDB_PUBLIC_HOST/dashboard/lookup"
docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} exec -T nginx \
  wget -q --no-check-certificate -O /dev/null --timeout=10 --tries=1 \
    --header="Referer: $lookup_referer" \
    "https://127.0.0.1/api/v1/serve/instruments?page_size=1" </dev/null
# A healthy page shell and a one-row instrument request can both pass while
# the default Lookup tab times out. Validate its actual response without logging it.
if ! docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} exec -T nginx \
  wget -q --no-check-certificate -O - --timeout=10 --tries=1 \
    --header="Referer: $lookup_referer" \
    "https://127.0.0.1/api/v1/serve/datasets" </dev/null | python3 -c '
import json, sys
try:
    payload = json.load(sys.stdin)
    rows = payload["data"]
    if payload["success"] is not True or not isinstance(rows, list) or not rows:
        sys.exit(1)
    if not all(row["dataset_key"] and isinstance(row["coverage"], dict) for row in rows):
        sys.exit(1)
except (ValueError, KeyError, TypeError):
    sys.exit(1)
'; then
  echo "findb_aws_deploy=failed reason=lookup_datasets_unavailable" >&2
  exit 1
fi
finish_phase lookup_auth

docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} exec -T serve \
  sh -lc 'python /app/scripts/generate_instrument_cache.py' </dev/null >/dev/null
finish_phase instrument_cache
docker compose -f "$compose_file" ${FINDB_TRANSACTION_COMPOSE_FILE:+-f "$FINDB_TRANSACTION_COMPOSE_FILE"} exec -T serve \
  sh -lc 'python -c "import os, urllib.request; port=os.getenv(\"PORT\", \"8080\"); urllib.request.urlopen(f\"http://127.0.0.1:{port}/health\", timeout=5)"' \
  </dev/null >/dev/null
if [ -n "${FINDB_RELEASE_ROOT:-}" ]; then
  for dashboard_path in /dashboard/ /dashboard/lookup; do
    curl --fail --silent --show-error --max-time 10 --proto '=https' \
      "https://${FINDB_PUBLIC_HOST}${dashboard_path}" >/dev/null
  done
fi
finish_phase public_health
echo "findb_aws_deploy=candidate_checks_passed image_refs=exact-digests"
UP_SCRIPT

if [ "$deploy_mode" = apply ]; then
  # The independent transaction watchdog owns this healthy provisional runtime.
  transaction_finalized=1
  echo "findb_aws_deploy=healthy_pending_acceptance"
  exit 0
fi

if [ "$deploy_mode" = activate ]; then
  sudo "$release_root/infra/deploy/runtime-secrets/install_findb_bootstrap.sh" \
    "$AWS_REGION" "$FINDB_PUBLIC_HOST" "$release_root" "$APP_ENVIRONMENT" "$AWS_ACCOUNT_ID"
  sudo ln -sfn "$release_root" /opt/findb/current
  transaction_finalized=1
  echo "findb_aws_deploy=activated image_refs=exact-digests"
  exit 0
fi

echo "findb_aws_deploy=failed reason=unexpected_deployment_phase" >&2
exit 1
