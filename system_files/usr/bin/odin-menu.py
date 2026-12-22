"""Odin 2 Game Mode smoothness: automatic CPU scheduling hints.

1. In menus only:
   - Run Steam's compositor renderer on the prime core (core 7).
   - Boost steamwebhelper threads with uclamp.min=512 (reset to 0 when a game
     opens so it doesn't fight odin-game's slow-core pin during gameplay).
2. Always:
   - Tell the kernel that Gamescope's main thread (gamescope-xwm) needs a fast
     CPU (uclamp.min=1024).
   - Boost Xwayland threads with uclamp.min=512 (RESET_ON_FORK so child
     processes don't inherit it).
"""
import ctypes
import json
import os
from pathlib import Path
import selectors
import signal
import struct
import subprocess

STATE = Path("/run/armada/perf-state.json")
HELPER = Path.home() / ".steam/root/steamrtarm64/steamwebhelper"
DEFAULT = {2, 3, 4, 5, 6}  # Steam ARM launcher taskset 0x7c
PRIME = {7}
MENU_UCLAMP = 512
SYS_sched_setattr = 274  # aarch64
# RESET_ON_FORK | KEEP_POLICY | KEEP_PARAMS | UTIL_CLAMP_MIN | UTIL_CLAMP_MAX
UCLAMP_FLAGS = 0x01 | 0x08 | 0x10 | 0x20 | 0x40
_LIBC = ctypes.CDLL(None, use_errno=True)


def set_uclamp_tid(tid, umin, umax=1024):
    """Set uclamp min/max on one thread without changing its policy/nice."""
    attr = struct.pack("<IIQiIQQQII", 56, 0, UCLAMP_FLAGS, 0, 0, 0, 0, 0, umin, umax)
    buf = ctypes.create_string_buffer(attr, 56)
    return _LIBC.syscall(SYS_sched_setattr, int(tid), buf, 0) == 0


def set_uclamp_comm(comm, umin):
    """Apply uclamp.min to every thread of our processes matching comm."""
    uid = os.getuid()
    count = 0
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.stat().st_uid != uid or proc.joinpath("comm").read_text().strip() != comm:
                continue
            for task in (proc / "task").iterdir():
                if task.name.isdigit() and set_uclamp_tid(int(task.name), umin):
                    count += 1
        except OSError:
            continue
    return count


def menu_only(apps):
    if apps != "GAMESCOPE_FOCUSABLE_APPS(CARDINAL) = 769":
        return False
    try:
        state = json.loads(STATE.read_text())
        return isinstance(state, dict) and "global" in state and "override" not in state
    except (OSError, ValueError):
        return False


def renderer():
    # The browser, GPU and utility processes also call themselves steamwebhelper.
    matches = []
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.stat().st_uid != os.getuid() or proc.joinpath("comm").read_text().strip() != "steamwebhelper":
                continue
            if not (proc / "exe").samefile(HELPER):
                continue
            if "gamescope-session-plus@steam.service" not in (proc / "cgroup").read_text():
                continue
            if any(p.read_text().strip() == "Compositor" for p in (proc / "task").glob("*/comm")):
                matches.append(int(proc.name))
        except OSError:
            continue
    return matches[0] if len(matches) == 1 else None


def release(pid):
    if pid is None:
        return
    proc = Path("/proc") / str(pid)
    try:
        if not (proc / "exe").samefile(HELPER):
            return
        # New worker threads can inherit their creator's mask.
        for tid in [pid] + [int(t.name) for t in (proc / "task").iterdir() if t.name != str(pid)]:
            try:
                if os.sched_getaffinity(tid) == PRIME:
                    os.sched_setaffinity(tid, DEFAULT)
            except ProcessLookupError:
                pass
        print(f"Released core 7 for gameplay or shutdown (renderer {pid})")
    except FileNotFoundError:
        pass


def compositor():
    """Thread id of Gamescope's main (steamcompmgr) thread."""
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.joinpath("comm").read_text().strip() != "gamescope-wl" or proc.stat().st_uid != os.getuid():
                continue
            for task in (proc / "task").iterdir():
                if (task / "comm").read_text().strip() == "gamescope-xwm":
                    return int(task.name)
        except OSError:
            continue
    return None


def boost(tid, minimum):
    """Set the thread's minimum utilization hint (0 is stock, 1024 the maximum)."""
    done = subprocess.run(["uclampset", "-m", str(minimum), "-p", str(tid)], capture_output=True, text=True)
    print(f"Gamescope thread {tid} minimum utilization {minimum}: {done.stderr.strip() or 'ok'}")
    return done.returncode == 0


def steam_display():
    """Find Gamescope's Steam Xwayland display (lowest :N with -rootless)."""
    found = []
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.stat().st_uid != os.getuid() or proc.joinpath("comm").read_text().strip() != "Xwayland":
                continue
            args = (proc / "cmdline").read_bytes().split(b"\0")
            if b"-rootless" not in args:
                continue
            for arg in args[1:]:
                s = arg.decode("ascii", "ignore")
                if s.startswith(":") and s[1:].isdigit():
                    found.append((int(s[1:]), s))
                    break
        except OSError:
            continue
    return min(found)[1] if found else os.environ.get("DISPLAY", ":0")


def stop(*_):
    raise SystemExit


def main():
    signal.signal(signal.SIGTERM, stop)
    pinned = None
    boosted = None
    menu_boosted = False
    apps = ""
    disp = steam_display()
    with selectors.DefaultSelector() as events:
        watchers = [
            ["stdbuf", "-oL", "xprop", "-display", disp, "-spy", "-root", "GAMESCOPE_FOCUSABLE_APPS"],
            ["inotifywait", "-mq", "-e", "moved_to,close_write,delete",
             "--include", "perf-state[.]json$", str(STATE.parent)],
        ]
        try:
            for cmd in watchers:
                child = subprocess.Popen(cmd, stdout=subprocess.PIPE)
                events.register(child.stdout, selectors.EVENT_READ, child)
            while True:
                # Periodic rediscovery covers Steam/Chromium renderer restarts.
                for key, _ in events.select(5):
                    data = os.read(key.fd, 8192)
                    if not data:
                        raise RuntimeError(f"Monitor exited: {key.data.args}")
                    if key.data.args[0] == "stdbuf":
                        apps = data.decode().splitlines()[-1].strip()
                if boosted is None or not Path(f"/proc/{boosted}").exists():
                    tid = compositor()
                    boosted = tid if tid is not None and boost(tid, 1024) else None
                set_uclamp_comm("Xwayland", MENU_UCLAMP)
                in_menu = menu_only(apps)
                if in_menu:
                    n = set_uclamp_comm("steamwebhelper", MENU_UCLAMP)
                    if not menu_boosted:
                        print(f"Menu active: steamwebhelper uclamp.min={MENU_UCLAMP} ({n} threads)")
                        menu_boosted = True
                elif menu_boosted:
                    n = set_uclamp_comm("steamwebhelper", 0)
                    print(f"Game active: steamwebhelper uclamp.min=0 ({n} threads)")
                    menu_boosted = False
                target = renderer() if in_menu else None
                if target != pinned:
                    release(pinned)
                    pinned = None
                if target is not None and pinned is None:
                    try:
                        if os.sched_getaffinity(target) == DEFAULT:
                            pinned = target
                            os.sched_setaffinity(target, PRIME)
                            print(f"Steam menu renderer {target} on core 7")
                    except ProcessLookupError:
                        pinned = None
        finally:
            release(pinned)
            if menu_boosted:
                set_uclamp_comm("steamwebhelper", 0)
            set_uclamp_comm("Xwayland", 0)
            if boosted is not None:
                boost(boosted, 0)
            for key in list(events.get_map().values()):
                key.data.terminate()
                key.data.wait()


if __name__ == "__main__":
    main()
