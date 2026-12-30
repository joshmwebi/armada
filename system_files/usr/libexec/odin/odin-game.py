"""Odin 2: keep frames on time while a game is open. Runs as root.

Armada writes an "override" to perf-state.json from game launch to exit. During
that window this applies five scheduling changes, then puts stock values back:
  1. Shorter CPU turns (0.7 ms) ended by a precise timer. Neither helps alone.
  2. Urgent threads may interrupt a turn early.
  3. Kernel workers that hand frames to the display get top normal priority.
  4. CPU cores nap lightly. Deep sleep takes 1.3-1.9 ms to leave.
  5. OS core-locking: confines system.slice (exempting odin.slice services like
     inputplumber and odin-game) and Steam background helper threads to slow
     cores 0-2 while keeping the game tree on fast cores 3-7.
  6. While a Steam menu is open over the game, Steam moves to the fast cores
     with a minimum-speed hint, and goes back when the menu closes. Gamescope
     reports the change, so it happens at once instead of on the next scan.
  7. Proton's Xalia (controller support for mouse-only launchers) is stopped
     once the game itself is drawing. It polls 1,800 times a second.
"""
import ctypes
import json
import os
from pathlib import Path
import select
import signal
import struct
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import odin_cpuset

STATE = Path("/run/armada/perf-state.json")
SCHED = Path("/sys/kernel/debug/sched")
CPUSET_STATE = Path("/run/odin-cpuset-state.json")
# Stock values on Armada Preview 20261214.f3f57ca (kernel 7.2.6).
STOCK = {"base_slice_ns": ["2800000"], "features": ["NO_HRTICK", "RUN_TO_PARITY"]}
GAME = {"base_slice_ns": ["700000"], "features": ["HRTICK", "NO_RUN_TO_PARITY"]}
WORKERS = "kworker/u32:"
SCAN_SECONDS = 2
STEAM_APP = "769"  # Gamescope's focused app while any Steam menu has input
MENU_UCLAMP = 512
XALIA_CHECK_SECONDS = 15
XALIA_GPU_SHARE = 0.25  # launchers sit near zero, games do not
SYS_sched_setattr = 274  # aarch64
# RESET_ON_FORK | KEEP_POLICY | KEEP_PARAMS | UTIL_CLAMP_MIN | UTIL_CLAMP_MAX
UCLAMP_FLAGS = 0x01 | 0x08 | 0x10 | 0x20 | 0x40
_LIBC = ctypes.CDLL(None, use_errno=True)
MAX_WAKE_US = 100  # rules out the deep sleep states, keeps the light one


def game_open():
    try:
        return bool(json.loads(STATE.read_text()).get("override"))
    except (OSError, ValueError, AttributeError):
        return False


def scheduler(values):
    for name, settings in values.items():
        for value in settings:
            (SCHED / name).write_text(value)


def workers(nice):
    """Set the priority of ordinary unbound kernel workers.

    They come and go, so this is repeated while playing. The kernel's own
    high-priority pool has a different number and is left alone.
    """
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if (proc / "comm").read_text().startswith(WORKERS):
                os.setpriority(os.PRIO_PROCESS, int(proc.name), nice)
        except OSError:
            continue


def _snapshot_procs():
    procs = []
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            pid = int(proc.name)
            comm = (proc / "comm").read_text().strip()
            cgroup = (proc / "cgroup").read_text().strip()
            if "gamescope-session-plus@steam.service" not in cgroup:
                continue
            stat = (proc / "stat").read_text()
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
            cmdline = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "ignore")
            tids = [int(t.name) for t in (proc / "task").iterdir() if t.name.isdigit()]
            procs.append(odin_cpuset.ProcInfo(
                pid=pid, ppid=ppid, comm=comm, cmdline=cmdline,
                cgroup=cgroup.splitlines()[-1].split("::", 1)[-1],
                tids=tuple(tids),
            ))
        except (OSError, ValueError, IndexError):
            continue
    return procs


class FocusWatch:
    """Follow Gamescope's focused app. Any Steam menu over a game makes it Steam.

    xprop runs as the session user because root has no access to that display.
    """

    def __init__(self):
        self.child = None
        self.app = ""

    @staticmethod
    def _session():
        found = []
        for proc in Path("/proc").glob("[0-9]*"):
            try:
                if (proc / "comm").read_text().strip() != "Xwayland":
                    continue
                args = (proc / "cmdline").read_bytes().split(b"\0")
                if b"-rootless" not in args:
                    continue
                name = next(a.decode() for a in args[1:] if a[:1] == b":" and a[1:].isdigit())
                found.append((int(name[1:]), name, proc.stat().st_uid))
            except (OSError, StopIteration):
                continue
        return min(found) if found else None

    def start(self):
        session = self._session()
        if session is None:
            return
        _, display, uid = session
        self.child = subprocess.Popen(
            ["stdbuf", "-oL", "xprop", "-display", display, "-spy", "-root", "GAMESCOPE_FOCUSED_APP"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, user=uid, env={"PATH": "/usr/bin", "LC_ALL": "C"})

    def stop(self):
        if self.child is not None:
            self.child.terminate()
            self.child.wait()
        self.child = None
        self.app = ""

    def wait(self, seconds):
        """Sleep up to `seconds`; return True as soon as the focused app changes."""
        if self.child is None:
            time.sleep(seconds)
            return False
        if not select.select([self.child.stdout], [], [], seconds)[0]:
            return False
        data = os.read(self.child.stdout.fileno(), 8192)
        if not data:  # the session went away; the next scan starts a new one
            self.stop()
            time.sleep(seconds)
            return False
        before, self.app = self.app, data.decode().strip().rsplit("=", 1)[-1].strip()
        return self.app != before

    @property
    def menu_open(self):
        return self.app == STEAM_APP


def _uclamp(tid, minimum):
    """Set one thread's minimum utilization hint, keeping its policy and nice."""
    attr = struct.pack("<IIQiIQQQII", 56, 0, UCLAMP_FLAGS, 0, 0, 0, 0, 0, minimum, 1024)
    return _LIBC.syscall(SYS_sched_setattr, tid, ctypes.create_string_buffer(attr, 56), 0) == 0


def _move_steam(procs, menu_open):
    """Move Steam between the slow and fast cores without a full /proc scan."""
    cores = odin_cpuset.FAST_CORES if menu_open else odin_cpuset.SLOW_CORES
    for proc in procs:
        if proc.comm not in odin_cpuset.STEAM_COMMS:
            continue
        try:
            tids = [int(t) for t in os.listdir(f"/proc/{proc.pid}/task")]
        except OSError:
            continue
        for tid in tids:
            try:
                os.sched_setaffinity(tid, cores)
                _uclamp(tid, MENU_UCLAMP if menu_open else 0)
            except OSError:
                pass


class XaliaStop:
    """Stop xalia.exe once something in the game tree is really drawing."""

    def __init__(self):
        self.checked = 0.0
        self.last = {}

    @staticmethod
    def _gpu_ns(pid):
        total, seen = 0, set()
        for info in Path(f"/proc/{pid}/fdinfo").iterdir():
            try:
                fields = dict(line.split(":", 1) for line in info.read_text().splitlines() if ":" in line)
            except (OSError, ValueError):
                continue
            client = fields.get("drm-client-id")
            if client is None or client in seen:
                continue
            seen.add(client)
            total += int(fields.get("drm-engine-gpu", "0 ns").split()[0])
        return total

    def check(self, game_pids, procs):
        now = time.monotonic()
        if now - self.checked < XALIA_CHECK_SECONDS:
            return
        targets = [p.pid for p in procs if p.pid in game_pids and "xalia.exe" in p.cmdline.lower()]
        if not targets:
            self.last = {}
            return
        elapsed, self.checked, current = now - self.checked, now, {}
        for pid in game_pids:
            try:
                current[pid] = self._gpu_ns(pid)
            except OSError:
                continue
        busy = any(current[p] - self.last[p] > XALIA_GPU_SHARE * elapsed * 1e9
                   for p in current if p in self.last)
        self.last = current
        if busy:
            for pid in targets:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            print("Game is drawing: stopped Xalia")


def _tid_start(tid):
    """Thread start time in clock ticks (field 22 of /proc/<tid>/stat), or None."""
    try:
        return int(Path(f"/proc/{tid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _apply_cpuset(saved_tids, known_game_pids, menu_open=False, saved_starts=None):
    procs = _snapshot_procs()
    # Learn game processes from the closed-menu view only. With a menu open,
    # Steam is also on the fast cores and must not be remembered as a game.
    playing = odin_cpuset.classify_processes(procs, overlay_open=False, known_game_pids=known_game_pids)
    known_game_pids.update(pid for pid, cores in playing.items() if cores == odin_cpuset.FAST_CORES)
    desired_pids = odin_cpuset.classify_processes(
        procs, overlay_open=menu_open, known_game_pids=known_game_pids)
    desired_tids = odin_cpuset.expand_to_tid_affinity(desired_pids, procs)
    steam_pid = {tid: p.pid for p in procs if p.comm in odin_cpuset.STEAM_COMMS for tid in p.tids}
    # Steam's main process is seen on the first scan, before anything is moved.
    normal = next((saved_tids[p.pid] for p in procs if p.comm == "steam" and p.pid in saved_tids), None)
    current = {}
    for tid in desired_tids:
        try:
            cur = frozenset(os.sched_getaffinity(tid))
            current[tid] = cur
            start = _tid_start(tid) if saved_starts is not None else None
            recycled = (saved_starts is not None and tid in saved_tids and start is not None
                        and saved_starts.get(tid) is not None and saved_starts[tid] != start)
            if tid not in saved_tids or recycled:
                saved_tids[tid] = (odin_cpuset.mask_to_restore(cur, steam_pid[tid], saved_tids, normal)
                                   if tid in steam_pid else sorted(cur))
                if saved_starts is not None:
                    saved_starts[tid] = start
        except OSError:
            pass
    for tid, cores in odin_cpuset.diff_affinity(current, desired_tids).items():
        try:
            os.sched_setaffinity(tid, cores)
        except OSError:
            pass
    try:
        state = {"tids": saved_tids}
        if saved_starts is not None:
            state["starts"] = saved_starts
        CPUSET_STATE.write_text(json.dumps(state))
    except OSError:
        pass
    return procs


def _lock_slices():
    for cmd in odin_cpuset.build_slice_commands(active=True):
        subprocess.run(cmd, capture_output=True, check=False)


def _unlock_cpuset(saved_tids=None, saved_starts=None):
    for cmd in odin_cpuset.build_slice_commands(active=False):
        subprocess.run(cmd, capture_output=True, check=False)
    if saved_tids is None and CPUSET_STATE.exists():
        try:
            data = json.loads(CPUSET_STATE.read_text())
            saved_tids = data.get("tids", {})
            if saved_starts is None:
                saved_starts = data.get("starts", {})
        except (OSError, ValueError):
            saved_tids = {}
    if saved_tids:
        starts = {int(k): v for k, v in (saved_starts or {}).items()}
        for tid_k, mask in list(saved_tids.items()):
            tid = int(tid_k)
            want_start = starts.get(tid)
            if want_start is not None and _tid_start(tid) != want_start:
                continue  # thread exited or TID was recycled
            try:
                os.sched_setaffinity(tid, set(mask))
            except OSError:
                pass
        saved_tids.clear()
    if saved_starts is not None:
        saved_starts.clear()
    try:
        CPUSET_STATE.unlink(missing_ok=True)
    except OSError:
        pass


def restore(saved_tids=None, saved_starts=None):
    scheduler(STOCK)
    workers(0)
    _unlock_cpuset(saved_tids, saved_starts)


def stop(*_):
    raise SystemExit


def main():
    signal.signal(signal.SIGTERM, stop)
    awake = None  # the kernel drops this request by itself if we exit
    saved_tids = {}
    saved_starts = {}
    known_game_pids = set()
    focus = FocusWatch()
    xalia = XaliaStop()
    procs = []
    try:
        while True:
            if game_open():
                if awake is None:
                    scheduler(GAME)
                    awake = open("/dev/cpu_dma_latency", "wb", buffering=0)
                    awake.write(struct.pack("i", MAX_WAKE_US))
                    _lock_slices()
                    print("Game open: frame timing + OS core-locking on")
                workers(-20)
                if focus.child is None:
                    focus.start()
                procs = _apply_cpuset(saved_tids, known_game_pids, focus.menu_open, saved_starts)
                xalia.check(known_game_pids, procs)
            elif awake is not None:
                awake.close()
                awake = None
                # Once more, for threads Steam started since the last scan.
                procs = _apply_cpuset(saved_tids, known_game_pids, False, saved_starts)
                known_game_pids.clear()
                focus.stop()
                _move_steam(procs, False)
                restore(saved_tids, saved_starts)
                procs = []  # stopping the service now must not move Steam again
                print("Game closed: stock settings + OS cores restored")
            deadline = time.monotonic() + SCAN_SECONDS
            while (left := deadline - time.monotonic()) > 0:
                if focus.wait(left) and awake is not None:
                    _move_steam(procs, focus.menu_open)
    finally:
        focus.stop()
        _move_steam(procs, False)
        if awake is not None:
            awake.close()
        restore(saved_tids, saved_starts)


if __name__ == "__main__":
    restore() if sys.argv[1:] == ["restore"] else main()
