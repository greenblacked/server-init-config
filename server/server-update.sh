#!/usr/bin/env bash
# server-update: update packages, clean up, and report whether a reboot is needed (Fedora and EL, dnf4 and dnf5).
# Installed as /usr/local/sbin/server-update by server/install-tools.sh. Run by server-update.timer with --security.
set -uo pipefail
CONF=${SERVER_INIT_CONF:-/etc/server-init.conf}
STATE=${SERVER_UPDATE_STATE:-/var/lib/server-update}
SBIN=${SERVER_SBIN:-/usr/local/sbin}
UNITDIR=${SERVER_UNIT_DIR:-/etc/systemd/system}
CHECK=0; SECURITY=0; REBOOT=0; SCHEDULED=0; BOOT=0; AUTO=0; H2CI=0

if (( $# == 0 && EUID != 0 )) && [[ -f $UNITDIR/h2ci-server-update.service ]]; then
  exec /usr/bin/systemctl --no-ask-password start h2ci-server-update.service
fi
if (( $# == 1 && EUID == 0 )) && [[ $1 == --h2ci-managed ]]; then
  exec /usr/local/libexec/h2ci-maintenance update
fi

usage() {
  cat <<'USAGE'
Usage: server-update [--check | --security] [--reboot] | --boot-report

  (no option)  dnf upgrade --refresh, then server-cleanup, then report reboot need and kernels
  --check      only list available updates; changes nothing
  --security   only security updates, plus the installed Docker packages (Docker's repo publishes no advisories, so dnf
               cannot tell which of its updates are security fixes); DOCKER_UPDATE=0 in /etc/server-init.conf skips them
  --reboot     reboot afterwards, but only if a reboot is needed (never reboots without this option)
  --scheduled  used by server-update.timer: also reboots when needed, unless AUTO_REBOOT=0 in
               /etc/server-init.conf or on an h2ci host (h2ci-reboot-window reboots there)
  --boot-report  used by server-update-boot.timer after a reboot started by this tool: notifies that the server is
               back (kernel, failed units, stopped containers); does nothing without a reboot marker; always exits 0
Logs to syslog (tag server-update). Exit: 0 ok (with --check: nothing to update), 100 --check found updates,
1 failed or not root, 2 bad option.
USAGE
}
for a in "$@"; do
  case "$a" in
    --check) CHECK=1 ;;
    --security) SECURITY=1 ;;
    --reboot) REBOOT=1 ;;
    --scheduled) SCHEDULED=1 ;;
    --boot-report) BOOT=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "server-update: unknown option: $a" >&2; usage >&2; exit 2 ;;
  esac
done
(( CHECK == 0 || REBOOT == 0 )) || { echo "server-update: --check and --reboot cannot be combined" >&2; exit 2; }
(( BOOT == 0 || CHECK + SECURITY + REBOOT + SCHEDULED == 0 )) || { echo "server-update: --boot-report cannot be combined" >&2; exit 2; }
[[ $EUID -eq 0 ]] || { echo "server-update: run as root (sudo server-update)" >&2; exit 1; }
# shellcheck source=/dev/null
[[ -r $CONF ]] && . "$CONF"
log() { echo "server-update: $*"; ! command -v logger >/dev/null 2>&1 || logger -t server-update -- "$*" || true; }
# the timer reboots when needed unless AUTO_REBOOT=0; a manual run reboots only with --reboot (AUTO=1: the reboot is automatic)
# an h2ci host never reboots here: h2ci-reboot-window owns the automatic reboot (drain first); a manual --reboot still works
if (( SCHEDULED == 1 && REBOOT == 0 )) && [[ ${AUTO_REBOOT:-1} == 1 ]]; then
  if [[ -f $UNITDIR/h2ci-server-update.service || -f $UNITDIR/h2ci-daily-maintenance.service ]]; then
    H2CI=1
    log "h2ci host: automatic reboot is owned by h2ci-reboot-window, not rebooting here"
  else REBOOT=1; AUTO=1; fi
fi
notify_ev() { [[ -x $SBIN/server-notify ]] && "$SBIN/server-notify" "$1" "${*:2}" || true; }
notify() { notify_ev update "$*"; }
(( BOOT )) || command -v dnf >/dev/null 2>&1 || { log "dnf not found"; exit 1; }
exec 9>/run/server-update.lock
LOCKED=1
if command -v flock >/dev/null 2>&1 && ! flock -n 9; then
  # the boot report must still notify; it only skips the state refresh
  if (( BOOT )); then LOCKED=0; else log "another server-update is running, exit"; exit 0; fi
fi
SEC=(); (( SECURITY == 0 )) || SEC=(--security)

NEED=0 RUN_K="" NEW_K=""
reboot_check() {
  local rc=0
  NEED=0
  timeout 60 dnf -q -C needs-restarting -r >/dev/null 2>&1 || rc=$?
  if (( rc > 1 )); then rc=0; timeout 60 dnf -q needs-restarting -r >/dev/null 2>&1 || rc=$?; fi
  (( rc != 1 )) || NEED=1
  (( rc <= 1 )) || log "warn: needs-restarting unavailable (exit $rc), comparing kernels only"
  RUN_K=$(uname -r)
  NEW_K=$(rpm -q kernel-core --qf '%{VERSION}-%{RELEASE}.%{ARCH}\n' 2>/dev/null | sort -V | tail -n1)
  [[ -z $NEW_K || $NEW_K == "$RUN_K" ]] || NEED=1
}
# write_state UPDATES [RESULT]: cache for health --brief (it never runs dnf at login)
write_state() {
  local upd="" res=""
  mkdir -p "$STATE" && chmod 0755 "$STATE" || return 0
  if (( CHECK || BOOT )); then   # these do not upgrade: keep the time and result of the last upgrade
    upd=$(sed -nE 's/.* updated=([0-9]+).*/\1/p' "$STATE/state" 2>/dev/null); res=$(sed -nE 's/.* uresult=([a-z]+).*/\1/p' "$STATE/state" 2>/dev/null)
  else upd=$(date +%s); res=${2:-ok}; fi
  printf 'time=%s updates=%s reboot=%s running=%s newest=%s updated=%s uresult=%s\n' "$(date +%s)" "$1" "$NEED" "$RUN_K" "${NEW_K:-$RUN_K}" \
    "${upd:-0}" "${res:-none}" > "$STATE/state.tmp" && chmod 0644 "$STATE/state.tmp" && mv -f "$STATE/state.tmp" "$STATE/state"
}

# boot_report: run by server-update-boot.timer a few minutes after boot. Without the reboot-pending marker (a reboot not started
# by server-update) it does nothing. Never fails the boot: every error is swallowed and the exit code is always 0.
boot_report() {
  local pend="$STATE/reboot-pending" to cur fl n names="" cn="" msg upd
  [[ -f $pend ]] || { log "boot report: no reboot marker, nothing to do"; return 0; }
  to=$(sed -nE 's/(^|.* )to=([^ ]+).*/\2/p' "$pend" 2>/dev/null | head -n1)
  cur=$(uname -r)
  reboot_check
  fl=$(systemctl --failed --no-legend --plain 2>/dev/null | awk '{print $1}')
  n=$(grep -c . <<<"$fl")
  (( n == 0 )) || names=" ($(head -n5 <<<"$fl" | paste -sd, -))"
  if command -v docker >/dev/null 2>&1 && timeout 20 docker info >/dev/null 2>&1; then
    cn=$(timeout 20 docker ps -a --filter status=exited --filter status=dead --filter status=restarting -q 2>/dev/null | wc -l)
    cn=", containers not running: ${cn//[[:space:]]/}"
  fi
  if [[ -n $to && $to != "$cur" ]]; then
    printf '%s\n' "$to" > "$STATE/reboot-blocked.tmp" && mv -f "$STATE/reboot-blocked.tmp" "$STATE/reboot-blocked"
    msg="back online but still on kernel $cur, expected $to; automatic reboots for $to are paused until a manual: srv update --reboot"
    msg+="; failed units: $n$names$cn"
  else
    rm -f "$STATE/reboot-blocked"
    msg="back online after reboot: kernel $cur, failed units: $n$names$cn"
  fi
  log "boot report: $msg"
  if (( LOCKED )); then
    upd=$(sed -nE 's/.* updates=([0-9?]+).*/\1/p' "$STATE/state" 2>/dev/null)
    write_state "${upd:-0}"
  fi
  notify_ev boot "$msg"
  rm -f "$pend"
}
if (( BOOT )); then boot_report || true; exit 0; fi

# docker_upgrade: docker-ce.repo has an empty updateinfo, so "dnf upgrade --security" never picks its packages. Upgrade the installed
# ones by name. The package scripts restart containerd and Docker. "live-restore" (set by server-init) keeps containers running, but
# Docker supports that for patch releases only: after a bigger jump containers can stop. DOCKER_GONE names those that did not come back.
# Not on a runner host: runner-engine-update upgrades Docker there, after draining CI.
DOCKER_GONE=""
docker_running() { timeout 20 docker ps --filter status=running --format '{{.Names}}' 2>/dev/null | sort; }
docker_upgrade() {
  local p have=() up=0 before="" vers i
  [[ ${DOCKER_UPDATE:-1} == 1 ]] || { log "Docker packages skipped (DOCKER_UPDATE=${DOCKER_UPDATE:-} in $CONF)"; return 0; }
  for p in runner-engine-update.timer h2ci-server-update.service h2ci-daily-maintenance.service; do
    [[ ! -f $UNITDIR/$p ]] || { log "runner host: Docker packages are left to runner-engine-update"; return 0; }
  done
  for p in docker-ce docker-ce-cli docker-ce-rootless-extras containerd.io docker-buildx-plugin docker-compose-plugin; do
    if rpm -q "$p" >/dev/null 2>&1; then have+=("$p"); fi
  done
  (( ${#have[@]} )) || return 0
  if systemctl is-active --quiet docker; then up=1; before=$(docker_running); fi
  vers=$(rpm -q "${have[@]}")
  dnf -y upgrade "${have[@]}" || { log "Docker packages: dnf upgrade failed"; return 1; }
  [[ $(rpm -q "${have[@]}") != "$vers" ]] || return 0   # nothing upgraded, Docker was not restarted
  # only when Docker ran before: a stopped Docker is the owner's choice
  if (( up )) && ! timeout 60 docker info >/dev/null 2>&1; then log "Docker does not answer after the upgrade"; return 1; fi
  [[ -n $before ]] || return 0
  # containers with a restart policy need a moment to start again
  for i in 1 2 3 4 5 6; do
    DOCKER_GONE=$(comm -23 <(echo "$before") <(docker_running) | paste -sd' ' -)
    [[ -n $DOCKER_GONE ]] || return 0
    (( i == 6 )) || sleep "${SERVER_UPDATE_DOCKER_WAIT:-5}"
  done
  log "warn: running before the Docker upgrade, not running now: $DOCKER_GONE"
}

if (( CHECK )); then
  out=$(dnf -q check-update --refresh "${SEC[@]}" 2>&1); rc=$?
  case $rc in
    0) n=0 ;;
    100) n=$(grep -cE '^[[:alnum:]_.+-]+\.[[:alnum:]_]+[[:space:]]+[^[:space:]]+[[:space:]]+[^[:space:]]+$' <<<"$out") ;;
    *) log "dnf check-update failed (exit $rc): $(tail -n 3 <<<"$out")"; exit 1 ;;
  esac
  reboot_check
  (( n == 0 )) || echo "$out"
  log "check: $n update(s) available, reboot needed: $( (( NEED )) && echo yes || echo no ), kernel running $RUN_K newest ${NEW_K:-$RUN_K}"
  write_state "$n" ok
  (( rc == 100 )) && exit 100
  exit 0
fi

log "start upgrade${SEC[*]:+ (security only)}"
if ! dnf -y upgrade --refresh "${SEC[@]}"; then
  log "dnf upgrade failed"
  reboot_check; write_state "?" failed
  notify "update FAILED (dnf upgrade)"
  exit 1
fi
# a failure here must not hold back the reboot into a new kernel: go on, report it, exit 1 at the end
DOCKER_RC=0 NOTE=""
if (( SECURITY )) && ! docker_upgrade; then DOCKER_RC=1; NOTE="; Docker upgrade FAILED, see: journalctl -t server-update"; fi
[[ -z $DOCKER_GONE ]] || NOTE="; containers not running since the Docker upgrade: $DOCKER_GONE (start them before the next cleanup, it removes stopped containers)"
# server-cleanup prunes stopped containers by creation date: right after a failed Docker upgrade that could delete one it just stopped
if (( DOCKER_RC )) || [[ -n $DOCKER_GONE ]]; then log "cleanup skipped: Docker or some containers did not come back"
elif [[ -x $SBIN/server-cleanup ]]; then SERVER_CLEANUP_QUIET=1 "$SBIN/server-cleanup" || log "warn: server-cleanup exit $?"; fi
reboot_check
if (( DOCKER_RC )); then write_state 0 failed; else write_state 0 ok; fi
log "done: reboot needed: $( (( NEED )) && echo yes || echo no ), kernel running $RUN_K newest ${NEW_K:-$RUN_K}"
if [[ -n $NEW_K && $NEW_K != "$RUN_K" ]]; then why="kernel $RUN_K -> $NEW_K"
else why="updated core libraries or services need a reboot (needs-restarting)"; fi
blocked=$(cat "$STATE/reboot-blocked" 2>/dev/null)
if (( NEED && REBOOT && AUTO )) && [[ -n $blocked && $blocked == "$NEW_K" && $NEW_K != "$RUN_K" ]]; then
  # the last reboot did not start this kernel: another automatic one would loop every day
  log "automatic reboot skipped: still on $RUN_K after a reboot meant for $NEW_K"
  notify "update done, automatic reboot skipped: the last reboot did not start kernel $NEW_K (still $RUN_K); check the default boot entry (grubby --default-kernel), then run: srv update --reboot$NOTE"
elif (( NEED && REBOOT )); then
  (( AUTO )) || rm -f "$STATE/reboot-blocked"   # a manual --reboot overrides the pause
  # marker for the report after boot (server-update-boot.timer)
  if mkdir -p "$STATE" && printf 'time=%s from=%s to=%s auto=%s\n' "$(date +%s)" "$RUN_K" "${NEW_K:-$RUN_K}" "$AUTO" > "$STATE/reboot-pending.tmp" \
    && chmod 0644 "$STATE/reboot-pending.tmp" && mv -f "$STATE/reboot-pending.tmp" "$STATE/reboot-pending"; then :
  else log "warn: cannot write $STATE/reboot-pending, no report after boot"; fi
  notify "update done, rebooting now ($why)$NOTE"
  log "rebooting ($why)"
  if ! systemctl reboot; then log "systemctl reboot failed"; rm -f "$STATE/reboot-pending"; exit 1; fi
elif (( NEED && H2CI )); then
  notify "update done, REBOOT PENDING ($why); h2ci-reboot-window reboots in the night window$NOTE"
elif (( NEED )); then
  notify "update done, REBOOT PENDING ($why); run: srv update --reboot$NOTE"
else
  notify "update done, no reboot needed$NOTE"
fi
exit "$DOCKER_RC"
