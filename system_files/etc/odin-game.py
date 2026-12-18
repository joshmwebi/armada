"""Odin 2: keep frames on time while a game is open. Runs as root.

Armada writes an "override" to perf-state.json from game launch to exit. During
that window this applies four scheduling changes, then puts stock values back:
  1. Shorter CPU turns (0.7 ms) ended by a precise timer. Neither helps alone.
  2. Urgent threads may interrupt a turn early.
  3. Kernel workers that hand frames to the display get top normal priority.
  4. CPU cores nap lightly. Deep sleep takes 1.3-1.9 ms to leave.
"""
import json
import os
from pathlib import Path
import signal
import struct
import sys
import time

STATE = Path("/run/armada/perf-state.json")
SCHED = Path("/sys/kernel/debug/sched")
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


def restore():
    scheduler(STOCK)
    workers(0)


def stop(*_):
    raise SystemExit


def main():
    signal.signal(signal.SIGTERM, stop)
    awake = None  # the kernel drops this request by itself if we exit
    try:
        while True:
            if game_open():
                if awake is None:
                    scheduler(GAME)
                    awake = open("/dev/cpu_dma_latency", "wb", buffering=0)
                    awake.write(struct.pack("i", MAX_WAKE_US))
                    print("Game open: frame timing changes on")
                workers(-20)
            elif awake is not None:
                awake.close()
                awake = None
                restore()
                print("Game closed: stock settings restored")
            time.sleep(2)
    finally:
        if awake is not None:
            awake.close()
        restore()


if __name__ == "__main__":
    restore() if sys.argv[1:] == ["restore"] else main()
