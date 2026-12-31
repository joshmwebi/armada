#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"; trap 'rm -rf -- "$tmp"' EXIT
bin="$tmp/bin"; z="$tmp/zram0"; mkdir -p "$bin" "$z"
export PATH="$bin:$PATH" COLD_SWAP_FILE="$tmp/var/cold-swap" COLD_SWAP_ZRAM="$z" COLD_SWAP_MEMINFO="$tmp/meminfo" COLD_SWAP_ONCE=1
stub() { printf '#!/usr/bin/env bash\n%s\n' "$2" >"$bin/$1"; chmod +x "$bin/$1"; }
stub modprobe ''; stub chattr ''; stub losetup "echo \"\$*\" >>$tmp/losetup; [[ \$1 == --find ]] && echo /dev/loop9; true"
stub fallocate 'truncate -s "$2" "$3"'
stub df "printf 'Avail\n%s\n' \"\$(cat $tmp/free)\""
run() { bash "$ROOT/system_files/usr/libexec/armada/cold-swap" "$@"; }
fail() { echo "FAIL: $1" >&2; exit 1; }

echo 20000 >"$tmp/free"
run prepare >/dev/null; [[ ! -e "$COLD_SWAP_FILE" ]] || fail "made a file without kernel support"
echo none >"$z/backing_dev"; echo 100 >"$z/disksize"
run prepare >/dev/null; [[ ! -e "$COLD_SWAP_FILE" ]] || fail "touched a zram that is in use"
echo 0 >"$z/disksize"; echo 4000 >"$tmp/free"
run prepare >/dev/null; [[ "$(cat "$z/backing_dev")" == none && ! -e "$COLD_SWAP_FILE" ]] || fail "used storage that is nearly full"
echo 4500 >"$tmp/free"; run prepare
[[ "$(stat -c %s "$COLD_SWAP_FILE")" == 1073741824 ]] || fail "no smaller file when storage is tight"
echo 100 >"$tmp/free"; run prepare; [[ -e "$COLD_SWAP_FILE" ]] || fail "did not reuse the file"
rm "$COLD_SWAP_FILE"; echo 20000 >"$tmp/free"
run prepare; [[ "$(cat "$z/backing_dev")" == /dev/loop9 ]] || fail "storage not attached"
[[ "$(stat -c %s "$COLD_SWAP_FILE")" == 2147483648 ]] || fail "wrong file size"
[[ "$(stat -c %a "$COLD_SWAP_FILE")" == 600 ]] || fail "file is readable by others"

printf 'MemTotal: 8000 kB\nMemAvailable: 4000 kB\n' >"$tmp/meminfo"
run run; [[ ! -e "$z/writeback" ]] || fail "wrote with plenty of free memory"
[[ "$(cat "$z/writeback_limit")" == 524288 && "$(cat "$z/writeback_limit_enable")" == 1 ]] || fail "no wear limit"
printf 'MemTotal: 8000 kB\nMemAvailable: 1000 kB\n' >"$tmp/meminfo"
run run; [[ "$(cat "$z/idle")" == 120 && "$(cat "$z/writeback")" == type=idle ]] || fail "did not write when memory is short"
echo none >"$z/backing_dev"; rm "$z/writeback"
run run >/dev/null; [[ ! -e "$z/writeback" ]] || fail "wrote without storage"
echo "cold-swap tests passed"
