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
"""
import json
import os
from pathlib import Path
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
            tids = []
            has_comp = False
            for t in (proc / "task").iterdir():
                if t.name.isdigit():
                    tids.append(int(t.name))
                    if comm == "steamwebhelper" and not has_comp:
                        try:
                            if (t / "comm").read_text().strip() == "Compositor":
                                has_comp = True
                        except OSError:
                            pass
            procs.append(odin_cpuset.ProcInfo(
                pid=pid, ppid=ppid, comm=comm, cmdline=cmdline,
                cgroup=cgroup.splitlines()[-1].split("::", 1)[-1],
                has_compositor=has_comp, tids=tuple(tids),
            ))
        except (OSError, ValueError, IndexError):
            continue
    return procs


def _apply_cpuset(saved_tids, known_game_pids):
    procs = _snapshot_procs()
    desired_pids = odin_cpuset.classify_processes(procs, overlay_open=False, known_game_pids=known_game_pids)
    for pid, cores in desired_pids.items():
        if cores == odin_cpuset.FAST_CORES:
            known_game_pids.add(pid)
    desired_tids = odin_cpuset.expand_to_tid_affinity(desired_pids, procs)
    current = {}
    for tid in desired_tids:
        try:
            cur = frozenset(os.sched_getaffinity(tid))
            current[tid] = cur
            if tid not in saved_tids:
                saved_tids[tid] = sorted(cur)
        except OSError:
            pass
    for tid, cores in odin_cpuset.diff_affinity(current, desired_tids).items():
        try:
            os.sched_setaffinity(tid, cores)
        except OSError:
            pass
    try:
        CPUSET_STATE.write_text(json.dumps({"tids": saved_tids}))
    except OSError:
        pass


def _lock_slices():
    for cmd in odin_cpuset.build_slice_commands(active=True):
        subprocess.run(cmd, capture_output=True, check=False)


def _unlock_cpuset(saved_tids=None):
    for cmd in odin_cpuset.build_slice_commands(active=False):
        subprocess.run(cmd, capture_output=True, check=False)
    if saved_tids is None and CPUSET_STATE.exists():
        try:
            saved_tids = json.loads(CPUSET_STATE.read_text()).get("tids", {})
        except (OSError, ValueError):
            saved_tids = {}
    if saved_tids:
        for tid_k, mask in list(saved_tids.items()):
            try:
                os.sched_setaffinity(int(tid_k), set(mask))
            except OSError:
                pass
        saved_tids.clear()
    try:
        CPUSET_STATE.unlink(missing_ok=True)
    except OSError:
        pass


def restore(saved_tids=None):
    scheduler(STOCK)
    workers(0)
    _unlock_cpuset(saved_tids)


def stop(*_):
    raise SystemExit


def main():
    signal.signal(signal.SIGTERM, stop)
    awake = None  # the kernel drops this request by itself if we exit
    saved_tids = {}
    known_game_pids = set()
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
                _apply_cpuset(saved_tids, known_game_pids)
            elif awake is not None:
                awake.close()
                awake = None
                known_game_pids.clear()
                restore(saved_tids)
                print("Game closed: stock settings + OS cores restored")
            time.sleep(2)
    finally:
        if awake is not None:
            awake.close()
        restore(saved_tids)


if __name__ == "__main__":
    restore() if sys.argv[1:] == ["restore"] else main()
