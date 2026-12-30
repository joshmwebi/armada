#!/usr/bin/env python3
"""Core policy for Steam and games while a game is open."""
import importlib.util
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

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

    @unittest.skipUnless(hasattr(os, "sched_getaffinity"), "Linux only")
    def test_threads_born_during_a_game_leave_the_slow_cores_after_it(self):
        spec = importlib.util.spec_from_file_location("odin_game", ODIN / "odin-game.py")
        game = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(game)
        steam, usual = {2, 3, 4, 5, 6}, {}
        procs = [proc(10, 1, "steam"), proc(11, 10, "steamwebhelper"),
                 proc(20, 10, "reaper", "reaper SteamLaunch AppId=1 -- x")]
        masks = {10: set(steam), 11: set(steam), 20: set(range(8))}
        game._snapshot_procs = lambda: procs
        game.CPUSET_STATE = Path("/dev/null")
        saved_calls = (game.os.sched_getaffinity, game.os.sched_setaffinity)
        self.addCleanup(lambda: [setattr(game.os, n, f) for n, f in
                                 zip(("sched_getaffinity", "sched_setaffinity"), saved_calls)])
        game.os.sched_getaffinity = lambda tid: masks[tid]
        game.os.sched_setaffinity = lambda tid, cores: masks.__setitem__(tid, set(cores))
        saved, known = {}, set()
        game._apply_cpuset(saved, known)
        self.assertEqual(masks[11], set(c.SLOW_CORES))
        # A new thread of a known process, and a whole new helper: both inherit the slow cores.
        procs[1].tids = (11, 111)
        procs.append(proc(13, 10, "steamwebhelper"))
        masks[111], masks[13] = set(c.SLOW_CORES), set(c.SLOW_CORES)
        game._apply_cpuset(saved, known)
        game._apply_cpuset(saved, known, menu_open=True)
        for tid in (10, 11, 111, 13):
            self.assertEqual(set(saved[tid]), steam)
        self.assertEqual(set(saved[20]), set(range(8)))
        # Steam already stuck from an earlier game: heal it.
        for tid in masks:
            masks[tid] = set(c.SLOW_CORES)
        saved, known = {}, set()
        game._apply_cpuset(saved, known)
        for tid in (10, 11, 111, 13):
            self.assertEqual(set(saved[tid]), set(range(8)))

    @unittest.skipUnless(hasattr(os, "sched_getaffinity"), "Linux only")
    def test_stopping_the_service_after_a_game_leaves_steam_alone(self):
        spec = importlib.util.spec_from_file_location("odin_game", ODIN / "odin-game.py")
        game = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(game)
        steam_procs, moves, opened = [proc(10, 1, "steam")], [], iter([True, False])

        def game_open():
            try:
                return next(opened)
            except StopIteration:
                raise SystemExit
        for name in ("scheduler", "workers", "_lock_slices", "restore"):
            setattr(game, name, lambda *a: None)
        for name in ("FocusWatch", "XaliaStop"):
            setattr(game, name, mock.MagicMock())
        game.SCAN_SECONDS = 0
        game.game_open = game_open
        game.open = mock.mock_open()
        game._apply_cpuset = lambda *a: steam_procs
        game._move_steam = lambda procs, menu: moves.append(len(procs))
        with self.assertRaises(SystemExit):
            game.main()
        self.assertEqual(moves, [1, 0])

    @unittest.skipUnless(hasattr(os, "sched_getaffinity"), "Linux only")
    def test_recycled_tid_is_not_given_dead_threads_mask(self):
        spec = importlib.util.spec_from_file_location("odin_game", ODIN / "odin-game.py")
        game = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(game)
        masks = {10: set(range(8)), 20: set(range(8)), 21: {3, 4, 5, 6, 7}}
        starts = {10: 100, 20: 200, 21: 300}
        game.CPUSET_STATE = Path("/dev/null")
        game._tid_start = lambda tid: starts.get(tid)
        game.odin_cpuset.build_slice_commands = lambda active: []
        saved_calls = (game.os.sched_getaffinity, game.os.sched_setaffinity)
        self.addCleanup(lambda: [setattr(game.os, n, f) for n, f in
                                 zip(("sched_getaffinity", "sched_setaffinity"), saved_calls)])
        game.os.sched_getaffinity = lambda tid: masks[tid]
        game.os.sched_setaffinity = lambda tid, cores: masks.__setitem__(tid, set(cores))
        saved_tids = {10: [0, 1, 2, 3, 4, 5, 6, 7], 21: [0, 1, 2]}
        saved_starts = {10: 100, 21: 250}  # 21 exited (start 250) and was recycled (start 300)
        game._unlock_cpuset(saved_tids, saved_starts)
        self.assertEqual(masks[10], set(range(8)))
        self.assertEqual(masks[21], {3, 4, 5, 6, 7})


if __name__ == "__main__":
    unittest.main()
