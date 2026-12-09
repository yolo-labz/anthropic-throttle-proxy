#!/bin/sh
# lane-watchdog — restart ONE throttler lane proxy when its health endpoint stops answering.
#
# Why this exists
#   The MiniMax lane (minimax-throttle-proxy.service, :8794) carries
#   `Restart=on-failure` + `RestartSec=5` and nothing else. systemd also applies its
#   default start limit: measured on the live unit,
#       StartLimitBurst=5   StartLimitIntervalUSec=10s
#   so five failed starts inside ten seconds put the unit into `failed` with
#   Result=start-limit-hit and systemd stops trying. That is a dead lane that only a
#   human (or this script) brings back. `Restart=on-failure` also does not cover a
#   process that is still `active` but no longer listening (deadlock, closed listener,
#   wedged event loop) — the health probe does.
#
# What counts as alive: ANY HTTP status code. A lane whose upstream is walled answers
#   /__throttle/health with 503 and is still serving (proxy.py:9102 returns
#   `status=200 if upstream_egress_ok else 503`), and a lane with a local API key
#   answers 401/403. Restarting on those would turn one provider's quota wall into a
#   restart loop, which is the opposite of the isolation this rebuild is for.
#   Only a transport failure counts: refused, timeout, empty reply (curl code 000).
#
# What it never does: start a unit the operator stopped. `systemctl --user stop` leaves
#   ActiveState=inactive with Result=success; that case is skipped, not healed. Override
#   with a marker file (below) for planned maintenance.
#
# Dependencies: curl, systemctl (POSIX sh otherwise). No jq, no python.
#
# Usage
#   lane-watchdog <systemd-user-unit> <health-url> [label]
#
# Environment
#   WATCHDOG_PROBE_TIMEOUT_S   curl --max-time per probe            (default 3)
#   WATCHDOG_STRIKES           consecutive failed probes to act     (default 2)
#   WATCHDOG_COOLDOWN_S        minimum seconds between restarts     (default 120)
#   WATCHDOG_SETTLE_TRIES      post-restart probes                  (default 10)
#   WATCHDOG_SETTLE_SLEEP_S    sleep between post-restart probes    (default 1)
#   WATCHDOG_STATE_DIR         counters/hold/cooldown               (default $XDG_STATE_HOME/lane-watchdog)
#   WATCHDOG_DRY_RUN=1         decide + log, never touch systemd
#   WATCHDOG_ALLOW_REMOTE=1    permit a non-loopback health URL (refused by default)
#
# Hold file  $WATCHDOG_STATE_DIR/<unit>.hold — exists => skip entirely; put the reason in it.
#   Use it for a planned drain ("operator switching MiniMax credentials 20:00-20:30") so
#   the watchdog does not fight the operator.
#
# Exit codes: 0 nothing to do / healthy / acted; 1 restart did not restore health; 2 usage.

set -u

PROG=${0##*/}
usage() { printf 'usage: %s <systemd-user-unit> <health-url> [label]\n' "$PROG" >&2; exit 2; }
[ $# -ge 2 ] || usage

UNIT=$1
URL=$2
LABEL=${3:-$1}

case $URL in
    http://127.0.0.1:*|http://localhost:*|http://\[::1\]:*) : ;;
    *)
        if [ "${WATCHDOG_ALLOW_REMOTE:-0}" != 1 ]; then
            printf '%s: refusing non-loopback URL %s (set WATCHDOG_ALLOW_REMOTE=1 if intended)\n' "$PROG" "$URL" >&2
            exit 2
        fi
        ;;
esac

PROBE_TIMEOUT_S=${WATCHDOG_PROBE_TIMEOUT_S:-3}
STRIKES=${WATCHDOG_STRIKES:-2}
COOLDOWN_S=${WATCHDOG_COOLDOWN_S:-120}
SETTLE_TRIES=${WATCHDOG_SETTLE_TRIES:-10}
SETTLE_SLEEP_S=${WATCHDOG_SETTLE_SLEEP_S:-1}
DRY_RUN=${WATCHDOG_DRY_RUN:-0}
STATE_DIR=${WATCHDOG_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/lane-watchdog}

mkdir -p "$STATE_DIR" 2>/dev/null || { printf '%s: cannot create %s\n' "$PROG" "$STATE_DIR" >&2; exit 2; }
STREAK_FILE=$STATE_DIR/$UNIT.failures
LAST_FILE=$STATE_DIR/$UNIT.last-restart
HOLD_FILE=$STATE_DIR/$UNIT.hold

log() { printf '%s %s[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$PROG" "$LABEL" "$*" >&2; }

# A counter file may be absent (never failed) or damaged (torn write); both mean 0.
read_int() {
    value=$(cat "$1" 2>/dev/null) || value=
    case $value in
        ''|*[!0-9]*) printf '0\n' ;;
        *) printf '%s\n' "$value" ;;
    esac
}

# 0 = answering (any HTTP status), 1 = transport failure.
probe() {
    code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time "$PROBE_TIMEOUT_S" "$URL" 2>/dev/null) || code=000
    case $code in
        000|'') return 1 ;;
        *) return 0 ;;
    esac
}

if [ -e "$HOLD_FILE" ]; then
    log "event=hold reason=$(tr -d '\n' <"$HOLD_FILE" 2>/dev/null | cut -c1-120)"
    exit 0
fi

if probe; then
    if [ "$(read_int "$STREAK_FILE")" -ne 0 ]; then
        : >"$STREAK_FILE"
        log "event=recovered"
    fi
    exit 0
fi

fails=$(( $(read_int "$STREAK_FILE") + 1 ))
printf '%s\n' "$fails" >"$STREAK_FILE"
if [ "$fails" -lt "$STRIKES" ]; then
    log "event=probe-fail n=$fails/$STRIKES url=$URL"
    exit 0
fi

now=$(date +%s)
last=$(read_int "$LAST_FILE")
if [ "$last" -ne 0 ] && [ $((now - last)) -lt "$COOLDOWN_S" ]; then
    log "event=cooling n=$fails in_$((COOLDOWN_S - (now - last)))s url=$URL"
    exit 0
fi

state=$(systemctl --user show "$UNIT" -p ActiveState --value 2>/dev/null) || state=unknown
result=$(systemctl --user show "$UNIT" -p Result --value 2>/dev/null) || result=unknown

case $state in
    activating|reloading|deactivating)
        log "event=wait state=$state (systemd is already moving the unit)"
        exit 0
        ;;
    inactive)
        if [ "$result" = success ]; then
            log "event=stopped-by-operator state=inactive result=success"
            exit 0
        fi
        ;;
esac

case $state in
    failed) action=reset-failed+start ;;
    *) action=restart ;;
esac

if [ "$DRY_RUN" = 1 ]; then
    log "event=would-act action=$action state=$state result=$result n=$fails url=$URL"
    exit 0
fi

printf '%s\n' "$now" >"$LAST_FILE"
: >"$STREAK_FILE"

case $action in
    reset-failed+start)
        # start-limit-hit (StartLimitBurst=5 / 10 s) blocks a plain start.
        systemctl --user reset-failed "$UNIT" >/dev/null 2>&1 || true
        log "event=reset-failed state=$state result=$result n=$fails"
        systemctl --user start "$UNIT" >/dev/null 2>&1 || true
        ;;
    *)
        # Process still there but not answering: restart, do not start.
        log "event=restart state=$state result=$result n=$fails"
        systemctl --user restart "$UNIT" >/dev/null 2>&1 || true
        ;;
esac

i=1
while [ "$i" -le "$SETTLE_TRIES" ]; do
    if probe; then
        log "event=restarted health=ok after=${i}s state=$state result=$result"
        exit 0
    fi
    sleep "$SETTLE_SLEEP_S"
    i=$((i + 1))
done

log "event=restart-ineffective state=$state result=$result tries=$SETTLE_TRIES url=$URL"
exit 1
