#!/usr/bin/env bash
# Uses a fake evtest producer; no systemd or hardware required.

set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ "${ARMADA_POWERBUTTON_TEST_FIXTURE:-}" == 1 ]]; then
    tmp="$ARMADA_POWERBUTTON_TEST_TMP"
    source "$ROOT/system_files/usr/libexec/armada/powerbuttond"

    log() { :; }
    power_device() { printf '/dev/input/fake\n'; }
    armada_find_lid_dev() { return 1; }
    armada_lid_closed() { return 1; }
    steam_uri() { printf '%s\n' "$1" >"$tmp/fresh-consumed"; }
    evtest() {
        exec 9<>"$tmp/block"
        if [[ ! -e "$tmp/old-started" ]]; then
            printf '%s\n' "$BASHPID" >"$tmp/old-producer-pid"
            touch "$tmp/old-started"
            printf 'old-event\n'
        else
            printf '%s\n' "$BASHPID" >"$tmp/fresh-producer-pid"
            touch "$tmp/fresh-started"
            printf 'Event: (KEY_POWER), value 1\n'
            printf 'Event: (KEY_POWER), value 0\n'
        fi
        IFS= read -r -u 9 _
    }

    powerbutton_main
    exit $?
fi

tmp="$(mktemp -d)"
daemon_pid=
cleanup() {
    [[ -n "$daemon_pid" ]] && kill "$daemon_pid" 2>/dev/null || true
    [[ -n "$daemon_pid" ]] && wait "$daemon_pid" 2>/dev/null || true
    rm -rf -- "$tmp"
}
trap cleanup EXIT
mkfifo "$tmp/block"

wait_for_file() {
    local file=$1
    local attempts=100
    while [[ ! -e "$file" ]] && (( attempts > 0 )); do
        sleep 0.01
        attempts=$((attempts - 1))
    done
    [[ -e "$file" ]]
}

ARMADA_POWERBUTTON_TEST_FIXTURE=1 \
ARMADA_POWERBUTTON_TEST_TMP="$tmp" \
ARMADA_POWERBUTTON_PID_FILE="$tmp/daemon-pid" \
    bash "$0" &
daemon_pid=$!

wait_for_file "$tmp/daemon-pid"
wait_for_file "$tmp/old-started"
[[ "$(<"$tmp/daemon-pid")" == "$daemon_pid" ]]
old_producer_pid="$(<"$tmp/old-producer-pid")"

kill -USR1 "$daemon_pid"

wait_for_file "$tmp/fresh-started"
wait_for_file "$tmp/fresh-consumed"
[[ "$(<"$tmp/daemon-pid")" == "$daemon_pid" ]]
[[ "$(<"$tmp/fresh-consumed")" == shortpowerpress ]]
fresh_producer_pid="$(<"$tmp/fresh-producer-pid")"
[[ "$fresh_producer_pid" != "$old_producer_pid" ]]
if kill -0 "$old_producer_pid" 2>/dev/null; then
    printf 'old power-button stream survived resume\n' >&2
    exit 1
fi

kill "$daemon_pid"
wait "$daemon_pid" 2>/dev/null || true
daemon_pid=

# Standalone defaults must agree with the root hook's runtime-directory path.
(
    unset ARMADA_POWERBUTTON_PID_FILE ARMADA_LID_CLOSE_MARKER ARMADA_USER_RUNTIME_DIR
    XDG_RUNTIME_DIR="$tmp/default-runtime"
    source "$ROOT/system_files/usr/libexec/armada/powerbuttond"
    [[ "$PID_FILE" == "$tmp/default-runtime/armada-powerbuttond/pid" ]]
    [[ "$LID_CLOSE_MARKER" == "$tmp/default-runtime/armada-powerbuttond/lid-close-ms" ]]
)

# A refused sleep leaves Steam on a black screen, so a blocked one is never sent.
(
    source "$ROOT/system_files/usr/libexec/armada/powerbuttond"
    STEAM_DIR="$tmp"
    STEAM_BIN="$tmp/steam"
    printf '#!/bin/sh\necho "$2" >>"%s/sent"\n' "$tmp" >"$STEAM_BIN"
    chmod +x "$STEAM_BIN"
    log() { printf '%s\n' "$*" >>"$tmp/log"; }
    inhibitors='["idle","a","b","block",0,1],["handle-power-key:sleep","u","p","delay",0,2]'
    busctl() { :; }
    timeout() { printf '{"type":"a(ssssuu)","data":[[%s]]}\n' "$inhibitors"; }
    steam_uri shortpowerpress
    [[ "$(<"$tmp/sent")" == steam://shortpowerpress ]]
    inhibitors+=',["idle:sleep","backup","busy","block",0,3]'
    steam_uri shortpowerpress
    [[ "$(<"$tmp/sent")" == steam://shortpowerpress ]]
    grep -q 'blocked by backup: busy' "$tmp/log"
    # The long-press menu still opens, and a failed lookup must not kill the button.
    steam_uri longpowerpress
    timeout() { return 124; }
    steam_uri shortpowerpress
    [[ "$(wc -l <"$tmp/sent")" -eq 3 ]]
)

# Killing a pipeline parent does not terminate its children.
source "$ROOT/system_files/usr/libexec/armada/powerbuttond"
LID_CLOSE_MARKER="$tmp/lid-close-ms"
powerbutton_mark_lid_close
[[ "$(<"$LID_CLOSE_MARKER")" =~ ^[0-9]+$ ]]
rm -f -- "$LID_CLOSE_MARKER"
(
    sleep 100 | while read -r _; do :; done
) &
lidpid=$!
lid_children=()
attempts=100
while (( attempts > 0 )); do
    mapfile -t lid_children < <(pgrep -P "$lidpid" || true)
    ((${#lid_children[@]} > 0)) && break
    sleep 0.01
    attempts=$((attempts - 1))
done
((${#lid_children[@]} > 0))
lid_parent_pid=$lidpid
powerbutton_stop_watchers
wait_for_pid_exit() {
    local pid=$1 attempts=100
    while kill -0 "$pid" 2>/dev/null && (( attempts > 0 )); do
        sleep 0.01
        attempts=$((attempts - 1))
    done
    ! kill -0 "$pid" 2>/dev/null
}
if ! wait_for_pid_exit "$lid_parent_pid"; then
    printf 'lid watcher parent survived cleanup\n' >&2
    exit 1
fi
for child_pid in "${lid_children[@]}"; do
    if ! wait_for_pid_exit "$child_pid"; then
        printf 'lid watcher child survived cleanup: %s\n' "$child_pid" >&2
        exit 1
    fi
done

printf 'powerbutton resume and cleanup test passed\n'
