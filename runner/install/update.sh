#!/usr/bin/env bash
# Bring a server built from this repo up to the current repo state, for the installed components only.
# Syncs scripts, systemd units and stack configs. Never touches secrets (passwords, config.toml, tokens),
# the runner registration, daemon.json or SSH settings. In the stacks' .env it only sets MON_UID and MON_GID
# (logging also DOCKER_GID) and keeps the file root-only at mode 600. For logging it also creates or removes
# /opt/logging/docker-compose.override.yml (extra group_add for the journal gid, only when it differs from docker's).
set -Eeuo pipefail
# shellcheck source=../../common/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../common/lib.sh"

BACKUP_ROOT=/var/backups/server-init-config
KEEP_BACKUPS=5
BACKUP_DIR="${BACKUP_ROOT}/$(date +%Y%m%d-%H%M%S)"
LOCK=/run/lock/server-init-update.lock
DRYRUN=0
DO_OS=0
DO_PULL=0
DO_ROLLBACK=0
CHANGED=()
SKIPPED=()
WORK=""

usage() {
  cat <<USAGE
Usage: $0 [--dry-run] [--pull] [--os] [--rollback]

Updates what is installed on this server to the state of this repo checkout:
  host tools     health, cleanup, disk guard (+ prewarm if configured), their systemd units, kernel hardening and core dump settings,
                 plus h2ci maintenance (daily update, Telegram report, night reboot window) where it is installed
  monitoring     /opt/monitoring (Prometheus, Grafana, node_exporter, Caddy override if present)
                 (a new Grafana major first archives its data volume to /var/backups/monitoring, last 3 kept)
  logging        /opt/logging (Loki, Grafana Alloy)
  registry-cache /opt/registry-cache
  npm-cache      /opt/npm-cache
  github-runner  controller, unit and the two pinned images (common/lib.sh) in /etc/github-runner/config.env; pulls the images
Components that are not installed are skipped.

  -n, --dry-run  show what would change, change nothing
      --pull     git pull --ff-only in this checkout first (needs a git clone, not an scp copy)
      --os       also upgrade OS packages (Docker, GitLab Runner included); never reboots
      --rollback restore the files from the newest backup in ${BACKUP_ROOT} and recreate the stacks
                 (Grafana keeps its newer compose file once the newer Grafana has started on its data: that part is the archive restore in runner/README.md)

Steps that restart Docker-based caches or upgrade packages are skipped while CI jobs are running
and the script exits with code 3; rerun it when the runner is idle.
Every changed file is first copied to ${BACKUP_ROOT}/<timestamp>/ (last ${KEEP_BACKUPS} runs are kept).
USAGE
}

run() {
  if (( DRYRUN )); then
    log "[dry-run] $*"
  else
    "$@"
  fi
}

backup_to_run() {
  local dst="$1"
  [[ -e "$dst" ]] || return 0
  install -d -m 0700 "$BACKUP_ROOT"
  install -d "${BACKUP_DIR}$(dirname "$dst")"
  cp -a "$dst" "${BACKUP_DIR}${dst}"
}

# sync_file SRC DST MODE [replace|inplace]
# Returns 0 if DST was (or would be) changed, 1 if already identical.
# "inplace" keeps the inode: required for files that are single-file bind mounts in containers.
# "replace" writes a new file: required for scripts that may be running right now.
sync_file() {
  local src="$1" dst="$2" mode="$3" how="${4:-replace}" want_mode
  [[ -f "$src" ]] || die "missing source file $src"
  if [[ -f "$dst" ]] && cmp -s "$src" "$dst"; then
    if [[ "$how" == inplace ]]; then
      return 1
    fi
    want_mode=$(printf '%o' "$((8#${mode}))")
    if [[ "$(stat -c '%a' "$dst")" == "$want_mode" ]]; then
      return 1
    fi
  fi
  if (( DRYRUN )); then
    log "[dry-run] would update ${dst}"
    return 0
  fi
  backup_to_run "$dst"
  if [[ "$how" == inplace && -f "$dst" ]]; then
    cat "$src" > "$dst"
  else
    install -d "$(dirname "$dst")"
    install -m "$mode" "$src" "$dst"
  fi
  restorecon_if "$dst"
  log "updated ${dst}"
  return 0
}

# sync_tree SRC_DIR DST_DIR MODE [replace|inplace]: returns 0 if any file changed.
sync_tree() {
  local src="$1" dst="$2" mode="$3" how="${4:-replace}" f rel rc=1
  while IFS= read -r -d '' f; do
    rel="${f#"${src}"/}"
    if sync_file "$f" "${dst}/${rel}" "$mode" "$how"; then
      rc=0
    fi
  done < <(find "$src" -type f -print0)
  return "$rc"
}

grafana_tag() { awk '/image: grafana\/grafana:/ { sub(/.*grafana\/grafana:/, ""); print $1; exit }' "$1"; }

# grafana_ran_tag: which Grafana has (or may have) touched the data volume, by what actually ran, not by the compose file on disk
# (an update can sync the new compose file and abort before `docker compose up`, the old Grafana then still runs on unmigrated data).
# Prints the tag of the newest Grafana container that was ever started; nothing when it cannot tell (no docker, no container, or no
# container with a start record). "No started container" is unknown, not "never ran": `docker compose up --force-recreate` removes a
# started container and its start record, and the replacement may have failed before it started.
grafana_ran_tag() {
  local ids rows
  command -v docker >/dev/null 2>&1 || return 0
  ids=$(docker ps -aq --filter label=com.docker.compose.project=monitoring --filter label=com.docker.compose.service=grafana 2>/dev/null || true)
  [[ -n "$ids" ]] || return 0
  # shellcheck disable=SC2086
  rows=$(docker inspect -f '{{.State.StartedAt}} {{.Config.Image}}' $ids 2>/dev/null) || return 0
  # A started container whose image is not grafana/grafana:TAG prints nothing as well.
  awk '$1 !~ /^0001-/ && $2 ~ /grafana\/grafana:/ { sub(/.*grafana\/grafana:/, "", $2); print $2 }' <<<"$rows" | sort -V | tail -n 1
}

# keep_grafana_major CURRENT_COMPOSE BACKUP_COMPOSE [RAN_TAG]: restoring BACKUP_COMPOSE over CURRENT_COMPOSE must not lower the Grafana major.
# Grafana migrates its database forward and cannot read it back, so an older image on migrated data fails or reads stale tables
# (runner/README.md, "Grafana upgrade and rollback"). RAN_TAG is the output of grafana_ran_tag: the Grafana that actually ran decides.
# When it is empty (unknown) or has no numeric major the tag in CURRENT_COMPOSE is assumed to have run: the safe side, keeping a newer image on unmigrated
# data only means the planned upgrade happens, while an older image on migrated data breaks Grafana.
# Prints the tag to keep, or nothing when the restore is safe.
keep_grafana_major() {
  local cur old
  [[ -f "$1" && -f "$2" ]] || return 0
  cur="${3:-}"
  # unknown (empty) or not a version (e.g. latest): the tag on disk is assumed to have run
  [[ "${cur%%.*}" =~ ^[0-9]+$ ]] || cur=$(grafana_tag "$1")
  old=$(grafana_tag "$2")
  [[ "${cur%%.*}" =~ ^[0-9]+$ && "${old%%.*}" =~ ^[0-9]+$ ]] || return 0
  if (( ${cur%%.*} > ${old%%.*} )); then
    printf '%s\n' "$cur"
  fi
}

restore_files() {
  local f dst keep="" ran how="has already run" mon=/opt/monitoring/docker-compose.yml
  [[ -d "$BACKUP_DIR" ]] || return 0
  ran=$(grafana_ran_tag)
  [[ "${ran%%.*}" =~ ^[0-9]+$ ]] || how="may have run (no started Grafana container with a version tag on record)"
  keep=$(keep_grafana_major "$mon" "${BACKUP_DIR}${mon}" "$ran")
  log "restoring files from ${BACKUP_DIR}"
  while IFS= read -r -d '' f; do
    dst="${f#"${BACKUP_DIR}"}"
    if [[ -n "$keep" && "$dst" == "$mon" ]]; then
      # Not the old file with the image line patched: that would also bring back its older limits (Grafana 13 needs 512m, not 256m).
      continue
    fi
    if (( DRYRUN )); then
      log "[dry-run] would restore ${dst}"
    else
      cp -a "$f" "$dst"
    fi
  done < <(find "$BACKUP_DIR" -type f -print0)
  if [[ -n "$keep" ]]; then
    log "WARN: grafana ${keep} ${how} on the data and cannot be rolled back with files; ${mon} stays as installed (image grafana/grafana:${keep} and its settings), everything else is restored. To go back, restore the archive (runner/README.md, Grafana upgrade and rollback)"
  fi
  run systemctl daemon-reload
}

prune_backups() {
  [[ -d "$BACKUP_ROOT" ]] || return 0
  find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d | sort | head -n "-${KEEP_BACKUPS}" | xargs -r rm -rf --
}

need_idle() {
  local n
  n=$(ci_jobs_running)
  if (( n == 0 )); then
    return 0
  fi
  SKIPPED+=("$1")
  log "WARN: ${n} CI job container(s) running, skipping $1 (rerun when idle)"
  return 1
}

wait_url() {
  local url="$1" tries="${2:-30}" i
  for ((i = 0; i < tries; i++)); do
    if curl -fsS --max-time 3 "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

reboot_needed() {
  local running latest
  if [[ -f /var/run/reboot-required ]]; then
    return 0
  fi
  if command -v rpm >/dev/null 2>&1 && rpm -q kernel-core >/dev/null 2>&1; then
    running=$(uname -r)
    latest=$(rpm -q kernel-core --qf '%{VERSION}-%{RELEASE}.%{ARCH}\n' | sort -V | tail -n 1)
    if [[ "$running" != "$latest" ]]; then
      return 0
    fi
  fi
  return 1
}

update_os() {
  need_idle "os-packages" || return 0
  if (( DRYRUN )); then
    log "[dry-run] would upgrade OS packages"
    return 0
  fi
  log "upgrading OS packages"
  if command -v dnf >/dev/null 2>&1; then
    dnf -y upgrade --refresh
  elif command -v apt-get >/dev/null 2>&1; then
    apt-get update -q
    DEBIAN_FRONTEND=noninteractive apt-get -y -q -o Dpkg::Options::=--force-confold upgrade
  else
    die "no supported package manager"
  fi
  CHANGED+=("os-packages")
  local svc
  for svc in docker gitlab-runner; do
    if systemctl cat "$svc" >/dev/null 2>&1 && ! systemctl is-active --quiet "$svc"; then
      log "WARN: ${svc} is not active after the upgrade"
    fi
  done
  if reboot_needed; then
    log "REBOOT RECOMMENDED (new kernel or libraries). Do it when the runner is idle; this script never reboots."
  fi
}

script_path() {
  case "$1" in
    health|freshness|config-drift) echo "common/$1" ;;
    *) echo "runner/scripts/$1" ;;
  esac
}

update_host_tools() {
  local f u existed units_changed=0 cleanup_changed=0 isolation_changed=0
  local -a scripts=(health freshness config-drift runner-weekly-cleanup.sh runner-disk-guard.sh runner-engine-update.sh ci-job-isolation.sh h2ci-telegram-notify)
  local -a units=(runner-weekly-cleanup.service runner-weekly-cleanup.timer runner-disk-guard.service runner-disk-guard.timer
                  runner-engine-update.service runner-engine-update.timer ci-job-isolation.service server-freshness.service server-freshness.timer h2ci-telegram-notify@.service)
  local -a new_timers=() changed_timers=()
  local h2ci=0

  # h2ci maintenance (daily update and Telegram report, night reboot window) exists only on a host that was set up for it: its
  # daily unit or its script is the gate. On such a host everything it consists of is synced, files that already exist included.
  if [[ -f /etc/systemd/system/h2ci-daily-maintenance.service || -f /usr/local/libexec/h2ci-maintenance ]]; then
    h2ci=1
    units+=(h2ci-server-update.service h2ci-daily-maintenance.service
            h2ci-telegram-notify@daily.service.d/20-maintenance.conf
            h2ci-telegram-notify@reboot.service.d/20-reboot.conf h2ci-telegram-notify@boot.service.d/20-boot.conf
            h2ci-reboot-window.service h2ci-reboot-window.timer h2ci-reboot-report.service h2ci-reboot-report.timer)
  else
    log "h2ci maintenance: not installed, skipping"
  fi

  if [[ -f /etc/ci-prewarm.conf ]]; then
    scripts+=(ci-image-prewarm.sh)
    units+=(ci-image-prewarm.service ci-image-prewarm.timer)
  fi

  # health is shared with plain servers (common/); the other scripts belong to the runner host.
  command -v python3 >/dev/null || die "python3 is required for freshness checks"
  for f in "${scripts[@]}"; do
    if [[ "$f" == freshness || "$f" == h2ci-telegram-notify ]]; then
      python3 -c 'import ast, sys; ast.parse(open(sys.argv[1]).read())' "${REPO_ROOT}/$(script_path "$f")" \
        || die "syntax error in $f, nothing changed"
    else
      bash -n "${REPO_ROOT}/$(script_path "$f")" || die "syntax error in $(script_path "$f"), nothing changed"
    fi
  done

  if (( h2ci )); then
    python3 -c 'import ast, sys; ast.parse(open(sys.argv[1]).read())' "${REPO_ROOT}/runner/scripts/h2ci-maintenance" \
      || die "syntax error in h2ci-maintenance, nothing changed"
  fi

  printf '%s\n' "$REPO_ROOT" > "${WORK}/freshness-repo"
  if sync_file "${WORK}/freshness-repo" /etc/server-freshness/repo 0644; then
    CHANGED+=("freshness/repo")
  fi

  for f in "${scripts[@]}"; do
    if sync_file "${REPO_ROOT}/$(script_path "$f")" "/usr/local/bin/${f}" 0755; then
      CHANGED+=("scripts/${f}")
      if [[ "$f" == runner-weekly-cleanup.sh ]]; then
        cleanup_changed=1
      fi
      if [[ "$f" == ci-job-isolation.sh ]]; then
        isolation_changed=1
      fi
    fi
  done

  # Before the units: a new timer is started below and runs this script.
  if (( h2ci )); then
    if sync_file "${REPO_ROOT}/runner/scripts/h2ci-maintenance" /usr/local/libexec/h2ci-maintenance 0755; then
      CHANGED+=("scripts/h2ci-maintenance")
    fi
    if sync_file "${REPO_ROOT}/runner/cron/h2ci-telegram-daily" /etc/cron.d/h2ci-telegram-daily 0644; then
      CHANGED+=("cron/h2ci-telegram-daily")
    fi
    if sync_file "${REPO_ROOT}/runner/polkit/49-h2ci-maintenance.rules" /etc/polkit-1/rules.d/49-h2ci-maintenance.rules 0644; then
      CHANGED+=("polkit/49-h2ci-maintenance.rules")
    fi
  fi

  for u in "${units[@]}"; do
    existed=0
    if [[ -f "/etc/systemd/system/${u}" ]]; then
      existed=1
    fi
    if sync_file "${REPO_ROOT}/runner/systemd/${u}" "/etc/systemd/system/${u}" 0644; then
      CHANGED+=("systemd/${u}")
      units_changed=1
      if [[ "$u" == *.timer ]]; then
        if (( existed )); then
          changed_timers+=("$u")
        else
          new_timers+=("$u")
        fi
      fi
    fi
  done

  # Kernel hardening and no core dumps (also written by the cloud-init files and by host-tools.sh).
  local ktmp kernel_changed=0
  ktmp=$(mktemp -d)
  printf '* hard core 0\n' > "${ktmp}/50-nocore.conf"
  printf '[Coredump]\nStorage=none\nProcessSizeMax=0\n' > "${ktmp}/50-off.conf"
  if sync_file "${REPO_ROOT}/common/sysctl-hardening.conf" /etc/sysctl.d/90-ci-hardening.conf 0644; then
    CHANGED+=("sysctl/90-ci-hardening.conf"); kernel_changed=1
  fi
  if sync_file "${ktmp}/50-nocore.conf" /etc/security/limits.d/50-nocore.conf 0644; then CHANGED+=("limits.d/50-nocore.conf"); fi
  if sync_file "${ktmp}/50-off.conf" /etc/systemd/coredump.conf.d/50-off.conf 0644; then CHANGED+=("coredump.conf.d/50-off.conf"); fi
  rm -rf "$ktmp"
  if (( kernel_changed )); then run sysctl --system >/dev/null; fi

  if (( units_changed )); then
    run systemctl daemon-reload
    for u in "${new_timers[@]}"; do
      run systemctl enable --now "$u"
    done
    for u in "${changed_timers[@]}"; do
      if (( DRYRUN )) || systemctl is-active --quiet "$u"; then
        run systemctl restart "$u"
      fi
    done
  fi

  # The isolation rules live in iptables: apply them when the script is new or changed and Docker is up.
  if command -v docker >/dev/null 2>&1 && systemctl is-active --quiet docker 2>/dev/null; then
    if ! systemctl is-enabled --quiet ci-job-isolation.service 2>/dev/null; then
      run systemctl enable --now ci-job-isolation.service
    elif (( isolation_changed )); then
      run systemctl restart ci-job-isolation.service
    fi
  fi

  if (( cleanup_changed && ! DRYRUN )); then
    if ! DRY_RUN=1 /usr/local/bin/runner-weekly-cleanup.sh >/dev/null; then
      restore_files
      die "new runner-weekly-cleanup.sh fails its dry run, files restored"
    fi
  fi
  log "host tools: done"
}

update_monitoring() {
  local dir=/opt/monitoring stage="${WORK}/monitoring" prom_image zopt="" prom=0 graf=0 comp=0
  if [[ ! -f "${dir}/docker-compose.yml" ]]; then
    log "monitoring: not installed, skipping"
    return 0
  fi

  install -d -m 0755 "$stage"
  cp -a "${REPO_ROOT}/runner/stacks/monitoring/prometheus/." "${stage}/"
  if [[ -f /opt/registry-cache/docker-compose.yml ]] && ! grep -q 'job_name: registry-cache' "${stage}/prometheus.yml"; then
    cat >> "${stage}/prometheus.yml" <<'YAML'
  - job_name: registry-cache
    static_configs:
      - targets: ["127.0.0.1:5001"]
YAML
  fi
  if [[ -f /opt/logging/docker-compose.yml ]] && ! grep -q 'job_name: loki' "${stage}/prometheus.yml"; then
    prom_jobs_logging >> "${stage}/prometheus.yml"
  fi
  chmod -R a+rX "$stage"

  if command -v jq >/dev/null 2>&1; then
    jq empty "${REPO_ROOT}/runner/stacks/monitoring/grafana/dashboards/gitlab-runner.json" || die "invalid dashboard JSON, nothing changed"
  fi
  if selinux_on; then
    zopt=",z"
  fi
  prom_image=$(awk '/image: prom\/prometheus/ { print $2 }' "${REPO_ROOT}/runner/stacks/monitoring/docker-compose.yml")
  docker run --rm --entrypoint promtool -v "${stage}:/etc/prometheus:ro${zopt}" "$prom_image" \
    check config /etc/prometheus/prometheus.yml || die "promtool rejected the new Prometheus config, nothing changed"

  # Grafana migrates its database forward on a new major and cannot go back: archive the data volume first (see runner/README.md).
  if (( DRYRUN )); then
    bash "${REPO_ROOT}/runner/install/monitoring-backup.sh" --dry-run || log "WARN: the Grafana backup check failed (dry run only, nothing changed)"
  else
    bash "${REPO_ROOT}/runner/install/monitoring-backup.sh" || die "monitoring: Grafana data backup failed, nothing changed"
  fi

  if sync_file "${stage}/prometheus.yml" "${dir}/prometheus/prometheus.yml" 0644 inplace; then
    prom=1
    CHANGED+=("monitoring/prometheus.yml")
  fi
  if sync_file "${stage}/alerts.yml" "${dir}/prometheus/alerts.yml" 0644 inplace; then
    prom=1
    CHANGED+=("monitoring/alerts.yml")
  fi
  if sync_tree "${REPO_ROOT}/runner/stacks/monitoring/grafana" "${dir}/grafana" 0644 inplace; then
    graf=1
    CHANGED+=("monitoring/grafana")
  fi
  if sync_file "${REPO_ROOT}/runner/stacks/monitoring/docker-compose.yml" "${dir}/docker-compose.yml" 0644 inplace; then
    comp=1
    CHANGED+=("monitoring/docker-compose.yml")
  fi
  if (( DRYRUN )); then
    id "$MON_USER" >/dev/null 2>&1 || log "WARN: service user ${MON_USER} missing: run runner/install/users.sh before applying"
    return 0
  fi

  stack_ids "$dir"
  own_stack_dir "$dir"
  if ! (cd "$dir" && docker compose config -q); then
    restore_files
    die "monitoring: compose config invalid, files restored"
  fi
  if (( comp )); then
    (cd "$dir" && docker compose pull -q)
  fi
  chown_volumes "$dir"
  (cd "$dir" && docker compose up -d)
  if ! wait_url http://127.0.0.1:9090/-/ready 30; then
    (cd "$dir" && docker compose logs --tail 30 prometheus) || true
    restore_files
    (cd "$dir" && docker compose up -d --force-recreate) || true
    die "monitoring: prometheus not ready, files restored"
  fi
  if (( prom )); then
    curl -fsS -X POST http://127.0.0.1:9090/-/reload || log "WARN: prometheus reload failed"
  fi
  if (( graf )); then
    (cd "$dir" && docker compose restart grafana)
  fi
  wait_url http://127.0.0.1:3000/api/health 30 || log "WARN: grafana did not report healthy yet"
  log "monitoring: done"
}

# stack_sync NAME DIR CONFIG_SRC CONFIG_NAME COMPOSE_SRC HEALTH_URL
# Single-config stacks (registry, verdaccio). A change recreates the container, so it waits for an idle runner.
stack_sync() {
  local name="$1" dir="$2" cfg_src="$3" cfg_name="$4" compose_src="$5" url="$6" pending=0
  if ! cmp -s "$cfg_src" "${dir}/${cfg_name}" || ! cmp -s "$compose_src" "${dir}/docker-compose.yml"; then
    pending=1
  fi

  if (( DRYRUN )); then
    if (( pending )); then
      sync_file "$cfg_src" "${dir}/${cfg_name}" 0644 inplace || true
      sync_file "$compose_src" "${dir}/docker-compose.yml" 0644 inplace || true
      CHANGED+=("$name")
    else
      log "${name}: up to date"
    fi
    return 0
  fi

  if (( pending )); then
    need_idle "$name" || return 0
    sync_file "$cfg_src" "${dir}/${cfg_name}" 0644 inplace || true
    sync_file "$compose_src" "${dir}/docker-compose.yml" 0644 inplace || true
    CHANGED+=("$name")
    if ! (cd "$dir" && docker compose config -q); then
      restore_files
      die "${name}: compose config invalid, files restored"
    fi
    (cd "$dir" && docker compose pull -q && docker compose up -d --force-recreate)
  else
    (cd "$dir" && docker compose up -d)
  fi

  if ! wait_url "$url" 20; then
    (cd "$dir" && docker compose logs --tail 30) || true
    if (( pending )); then
      restore_files
      (cd "$dir" && docker compose up -d --force-recreate) || true
    fi
    die "${name}: not healthy at ${url}"
  fi
  log "${name}: done"
}

# Loki + Alloy. Restarting them does not affect CI jobs, so no idle check.
update_logging() {
  local dir=/opt/logging ds=/opt/monitoring/grafana/provisioning/datasources/loki.yml f changed=0 ds_changed=0 ok=0
  if [[ ! -f "${dir}/docker-compose.yml" ]]; then
    log "logging: not installed, skipping"
    return 0
  fi
  for f in loki.yaml config.alloy docker-compose.yml; do
    if sync_file "${REPO_ROOT}/runner/stacks/logging/${f}" "${dir}/${f}" 0644 inplace; then
      changed=1
      CHANGED+=("logging/${f}")
    fi
  done
  if [[ -f /opt/monitoring/docker-compose.yml ]] && sync_file "${REPO_ROOT}/runner/stacks/logging/grafana-datasource.yml" "$ds" 0644 inplace; then
    ds_changed=1
    CHANGED+=("logging/grafana-datasource.yml")
  fi
  if (( DRYRUN )); then
    id "$MON_USER" >/dev/null 2>&1 || log "WARN: service user ${MON_USER} missing: run runner/install/users.sh before applying"
    return 0
  fi

  stack_ids "$dir" logging
  own_stack_dir "$dir"
  if ! (cd "$dir" && docker compose config -q); then
    restore_files
    die "logging: compose config invalid, files restored"
  fi
  if (( changed )); then
    (cd "$dir" && docker compose pull -q)
  fi
  chown_volumes "$dir"
  if (( changed )); then
    (cd "$dir" && docker compose up -d --force-recreate)
  else
    (cd "$dir" && docker compose up -d)
  fi
  for _ in $(seq 1 45); do
    if wait_url http://127.0.0.1:3100/ready 1 && wait_url http://127.0.0.1:12345/-/ready 1; then
      ok=1
      break
    fi
  done
  if (( ! ok )); then
    (cd "$dir" && docker compose logs --tail 30) || true
    if (( changed )); then
      restore_files
      (cd "$dir" && docker compose up -d --force-recreate) || true
    fi
    die "logging: Loki or Alloy not ready"
  fi
  if (( ds_changed )); then
    (cd /opt/monitoring && docker compose restart grafana >/dev/null)
  fi
  log "logging: done"
}

update_registry_cache() {
  local dir=/opt/registry-cache
  if [[ ! -f "${dir}/docker-compose.yml" ]]; then
    log "registry-cache: not installed, skipping"
    return 0
  fi
  stack_sync registry-cache "$dir" "${REPO_ROOT}/runner/stacks/registry-cache/config.yml" config.yml \
    "${REPO_ROOT}/runner/stacks/registry-cache/docker-compose.yml" http://127.0.0.1:5000/v2/
}

update_npm_cache() {
  local dir=/opt/npm-cache bridge cfg="${WORK}/npm-config.yaml" compose="${WORK}/npm-compose.yml"
  if [[ ! -f "${dir}/docker-compose.yml" ]]; then
    log "npm-cache: not installed, skipping"
    return 0
  fi
  bridge=$(ip -4 -o addr show docker0 2>/dev/null | awk '{ print $4 }' | cut -d/ -f1 || true)
  if [[ -z "$bridge" ]]; then
    SKIPPED+=("npm-cache")
    log "WARN: docker0 bridge not found, skipping npm-cache"
    return 0
  fi
  sed "s/172\.17\.0\.1:4873/${bridge}:4873/" "${REPO_ROOT}/runner/stacks/npm-cache/config.yaml" > "$cfg"
  sed "s/172\.17\.0\.1:4873/${bridge}:4873/" "${REPO_ROOT}/runner/stacks/npm-cache/docker-compose.yml" > "$compose"
  stack_sync npm-cache "$dir" "$cfg" config.yaml "$compose" "http://${bridge}:4873/-/ping"
}

# The opt-in GitHub Actions runner: controller script, unit and the image pins of this repo checkout. Never touches the key or the
# rest of config.env. A new runner image must reach the host within 30 days of its release (GitHub stops queuing jobs to an older
# runner), so a bump of GHR_RUNNER_IMAGE in common/lib.sh lands here. The controller is restarted at once: it keeps no job in
# memory and a running pod is adopted again from its Docker labels (a restart deferred until idle would be lost, the next run sees no change).
update_github_runner() {
  local cfg=/etc/github-runner/config.env ctl=/usr/local/bin/github-runner-ctl unit=github-runner-ctl.service changed=0 cfg_changed=0 k want have
  if [[ ! -f "$cfg" ]]; then
    log "github-runner: not installed, skipping"
    return 0
  fi
  bash -n "${REPO_ROOT}/runner/scripts/github-runner-ctl" || die "syntax error in runner/scripts/github-runner-ctl, nothing changed"
  if sync_file "${REPO_ROOT}/runner/scripts/github-runner-ctl" "$ctl" 0755; then changed=1; CHANGED+=("scripts/github-runner-ctl"); fi
  if sync_file "${REPO_ROOT}/runner/systemd/${unit}" "/etc/systemd/system/${unit}" 0644; then changed=1; CHANGED+=("systemd/${unit}"); run systemctl daemon-reload; fi
  for k in GHR_RUNNER_IMAGE:GH_RUNNER_IMAGE GHR_BUILDKIT_IMAGE:GH_BUILDKIT_IMAGE; do
    want=$(sed -n "s/^${k%%:*}=\"\(.*\)\"\$/\1/p" "${REPO_ROOT}/common/lib.sh")
    [[ "$want" =~ @sha256:[0-9a-f]{64}$ ]] || die "no pinned ${k%%:*} in common/lib.sh"
    have=$({ grep -m1 "^${k#*:}=" "$cfg" || true; } | cut -d= -f2-)
    if [[ "$have" != "$want" ]]; then
      cfg_changed=1; changed=1; CHANGED+=("github-runner/${k#*:}")
      if (( DRYRUN )); then
        log "[dry-run] would set ${k#*:}=${want}"
      else
        backup_to_run "$cfg"
        env_set "$cfg" "${k#*:}" "$want"
        chown root:github-runner "$cfg"; chmod 0640 "$cfg"
        log "updated ${k#*:} in ${cfg}"
      fi
    fi
  done
  if (( DRYRUN )); then return 0; fi
  if ! GHR_CONFIG="$cfg" "$ctl" check-config >/dev/null; then
    restore_files
    die "github-runner: config.env invalid after the update, files restored"
  fi
  if (( cfg_changed )) && command -v docker >/dev/null 2>&1; then
    log "github-runner: pulling the pinned images"
    docker pull -q "$(sed -n 's/^GH_RUNNER_IMAGE=//p' "$cfg")" >/dev/null || die "github-runner: cannot pull the runner image"
    if [[ "$(sed -n 's/^GH_BUILDKIT=//p' "$cfg")" == 1 ]]; then docker pull -q "$(sed -n 's/^GH_BUILDKIT_IMAGE=//p' "$cfg")" >/dev/null || die "github-runner: cannot pull the BuildKit image"; fi
  fi
  if (( changed )) && systemctl is-active --quiet "$unit" 2>/dev/null; then
    systemctl restart "$unit"
    log "github-runner: controller restarted (running pods keep running and are adopted)"
  fi
  log "github-runner: done"
}

do_rollback() {
  local latest
  latest=$(find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | sort | tail -n 1 || true)
  [[ -n "$latest" ]] || die "no backups in ${BACKUP_ROOT}"
  BACKUP_DIR="$latest"
  # restore_files looks at the Grafana container that actually ran, not at the compose file: an update that synced the new file and
  # aborted before `docker compose up` (pull failed) left the old Grafana on unmigrated data, and the restore may put the old file back.
  restore_files
  if (( DRYRUN )); then
    return 0
  fi
  if command -v docker >/dev/null 2>&1; then
    if [[ -f /opt/monitoring/docker-compose.yml ]]; then
      (cd /opt/monitoring && docker compose up -d --force-recreate)
    fi
    if [[ -f /opt/logging/docker-compose.yml ]]; then
      (cd /opt/logging && docker compose up -d --force-recreate)
    fi
    if need_idle "stack-recreate"; then
      if [[ -f /opt/registry-cache/docker-compose.yml ]]; then
        (cd /opt/registry-cache && docker compose up -d --force-recreate)
      fi
      if [[ -f /opt/npm-cache/docker-compose.yml ]]; then
        (cd /opt/npm-cache && docker compose up -d --force-recreate)
      fi
    fi
  fi
  log "rollback done. Running update.sh again re-applies the repo state."
}

summary() {
  local verb="updated" item
  if (( DRYRUN )); then
    verb="would update"
  fi
  if (( ${#CHANGED[@]} )); then
    log "${verb}:"
    for item in "${CHANGED[@]}"; do
      printf '  - %s\n' "$item"
    done
  else
    log "everything is up to date"
  fi
  if (( ${#SKIPPED[@]} )); then
    log "SKIPPED (rerun when idle): ${SKIPPED[*]}"
  fi
}

main() {
  while (( $# )); do
    case "$1" in
      -n|--dry-run) DRYRUN=1 ;;
      --pull) DO_PULL=1 ;;
      --os) DO_OS=1 ;;
      --rollback) DO_ROLLBACK=1 ;;
      -h|--help) usage; exit 0 ;;
      *) usage >&2; die "unknown option: $1" ;;
    esac
    shift
  done

  require_root
  exec 9>"$LOCK"
  flock -n 9 || die "another update is running"
  WORK=$(mktemp -d)
  trap 'rm -rf "$WORK"' EXIT
  trap 'log "ERROR at line ${LINENO}: update aborted. Changed files are backed up in ${BACKUP_DIR} (runner/install/update.sh --rollback, files only: Grafana data is restored from /var/backups/monitoring, see runner/README.md)"' ERR

  if (( DO_ROLLBACK )); then
    do_rollback
    if (( ${#SKIPPED[@]} )); then
      exit 3
    fi
    return 0
  fi

  if (( DO_PULL )); then
    [[ -d "${REPO_ROOT}/.git" ]] || die "--pull needs a git clone, this copy has no .git"
    run git -C "$REPO_ROOT" pull --ff-only
  fi

  if (( DO_OS )); then
    update_os
  fi
  # After update_os (--os can upgrade Compose), before anything else changes: an old compose would fail npm-cache's "config -q"
  # after the host tools and monitoring were already upgraded.
  if command -v docker >/dev/null 2>&1 && [[ -f /opt/npm-cache/docker-compose.yml ]]; then
    require_compose_min 2.23.1 "npm-cache"
  fi
  update_host_tools
  if command -v docker >/dev/null 2>&1; then
    update_monitoring
    update_logging
    update_registry_cache
    update_npm_cache
    update_github_runner
  else
    log "docker not installed, skipping container stacks"
  fi

  if (( ! DRYRUN )); then
    prune_backups
  fi
  summary

  if (( ! DRYRUN )) && [[ -x /usr/local/bin/health ]]; then
    log "health check"
    /usr/local/bin/health -q --no-color || log "health exit code $? (1 = warnings, 2 = failures)"
  fi
  if (( ${#SKIPPED[@]} )); then
    exit 3
  fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
