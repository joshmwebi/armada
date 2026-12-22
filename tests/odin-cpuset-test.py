#!/usr/bin/env python3
"""Core policy for Steam and games while a game is open."""
import importlib.util
import os
from pathlib import Path
import sys
import unittest

ODIN = Path(__file__).resolve().parents[1] / "system_files/usr/libexec/odin"
sys.path.insert(0, str(ODIN))
import odin_cpuset as c

CG = "/user.slice/user-1000.slice/user@1000.service/session.slice/" + c.STEAM_UNIT


def proc(pid, ppid, comm, cmdline=""):
    return c.ProcInfo(pid=pid, ppid=ppid, comm=comm, cmdline=cmdline, cgroup=CG)


PROCS = [proc(10, 1, "steam"), proc(11, 10, "steamwebhelper"),
         proc(12, 11, "steamwebhelper", "--type=gpu-process"),
         proc(20, 10, "reaper", "reaper SteamLaunch AppId=1 -- x"), proc(21, 20, "Game.exe"),
         proc(30, 1, "gamescope-wl"), proc(31, 1, "Xwayland")]


class Policy(unittest.TestCase):
    def test_playing(self):
        r = c.classify_processes(PROCS)
        self.assertEqual({r[p] for p in (10, 11, 12)}, {c.SLOW_CORES})
        self.assertEqual({r[p] for p in (20, 21)}, {c.FAST_CORES})

    def test_menu_open_moves_all_of_steam(self):
        r = c.classify_processes(PROCS, overlay_open=True)
        self.assertEqual({r[p] for p in (10, 11, 12, 20, 21)}, {c.FAST_CORES})

    def test_display_untouched(self):
        for menu in (False, True):
            r = c.classify_processes(PROCS, overlay_open=menu)
            self.assertNotIn(30, r)
            self.assertNotIn(31, r)

    @unittest.skipUnless(hasattr(os, "sched_getaffinity"), "Linux only")
    def test_menu_is_not_remembered_as_a_game(self):
        spec = importlib.util.spec_from_file_location("odin_game", ODIN / "odin-game.py")
        game = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(game)
        game._snapshot_procs = lambda: PROCS
        game.CPUSET_STATE = Path("/dev/null")
        game.os.sched_getaffinity = lambda tid: set(range(8))
        game.os.sched_setaffinity = lambda tid, cores: None
        known = set()
        game._apply_cpuset({}, known, menu_open=True)
        self.assertEqual(known, {20, 21})


if __name__ == "__main__":
    unittest.main()
