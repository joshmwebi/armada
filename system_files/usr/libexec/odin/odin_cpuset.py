"""Standalone CPU-affinity policy prototype for the Odin 2.

The Odin 2's Snapdragon 8 Gen 2 has 8 cores in two clusters:

* cores **0-2** -- slow (little/mid) cores
* cores **3-7** -- fast (prime / A715 / X3) cores

While a game is running, the goal is to confine background OS/Steam work to
the slow cluster while keeping the game, display/audio/input, and the Steam
overlay snappy on the fast cluster.

Two complementary mechanisms (applied by a future daemon, *not* by this
module):

1. **Slice confinement** -- ``systemctl set-property --runtime system.slice
   AllowedCPUs=0-2`` traps everything under system.slice on the slow cores.

   **cgroup v2 hierarchy rule:** a child cgroup can never widen ``AllowedCPUs``
   beyond its parent's effective mask, so overriding ``AllowedCPUs=0-7`` on a
   service *inside* a restricted ``system.slice`` does nothing. System services
   that must stay fast (``inputplumber.service``, ``odin-game.service``) are
   therefore **not** exempted with an override; they are moved out of
   system.slice into a sibling top-level slice (``odin.slice``) via a drop-in
   rendered by :func:`render_exempt_slice_dropin`. Once outside the confined
   slice, they are unaffected by the confinement.

2. **Per-thread pinning** -- inside ``gamescope-session-plus@steam.service``,
   pin the game process tree to the fast cores and Steam background
   processes to the slow cores. Pinning must target **thread IDs** (TIDs),
   not just the PID/TGID: affinity set via ``sched_setaffinity`` applies per
   task, and Linux threads spawned with a wide mask keep it independently
   (:func:`expand_to_tid_affinity` maps every TID of a classified process).

**Ownership rule:** exactly one daemon (the cpuset daemon) may own the
affinity of Steam's overlay/menu-rendering ``steamwebhelper`` instances.
``odin-menu.py`` must not pin or re-pin those processes; the daemon is the
single writer that reacts to ``overlay_open``. Two writers racing on the
same TID would produce flapping affinity and lost updates.

This module is pure logic only: no subprocesses, no file or network I/O, no
live system access, so it is fully unit-testable on any machine.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence

__all__ = [
    "SLOW_CORES",
    "FAST_CORES",
    "ALL_CORES",
    "STEAM_UNIT",
    "ROOT_SLICE",
    "EXEMPT_SLICE",
    "EXEMPT_SERVICES",
    "UNTOUCHABLE_COMMS",
    "STEAM_COMMS",
    "ProcInfo",
    "render_exempt_slice_dropin",
    "classify_processes",
    "build_slice_commands",
    "expand_to_tid_affinity",
    "diff_affinity",
    "mask_to_restore",
]

# --- CPU topology -----------------------------------------------------------

SLOW_CORES = frozenset({0, 1, 2})
FAST_CORES = frozenset({3, 4, 5, 6, 7})
ALL_CORES = frozenset({0, 1, 2, 3, 4, 5, 6, 7})

# --- systemd targets ---------------------------------------------------------

#: Unit that hosts the Steam session. Per-TID pinning applies only to
#: processes whose cgroup sits directly inside this unit (exact path segment
#: match -- see :func:`_in_steam_session`).
STEAM_UNIT = "gamescope-session-plus@steam.service"

#: Slice confined to SLOW_CORES while the policy is active.
ROOT_SLICE = "system.slice"

#: Sibling top-level slice that exempt *system* services are moved into (via
#: :func:`render_exempt_slice_dropin`) so the system.slice confinement cannot
#: trap them. A top-level slice is outside system.slice's hierarchy, so this
#: is the only cgroup-v2-safe way to keep them fast.
EXEMPT_SLICE = "odin.slice"

#: Services that must NOT be restricted to the slow cores. User-session
#: services (pipewire, ...) live under user.slice and are unaffected by the
#: system.slice confinement anyway; the system services listed here
#: (inputplumber, odin-game) must be relocated to EXEMPT_SLICE instead of
#: being given an AllowedCPUs override (which cgroup v2 would ignore).
EXEMPT_SERVICES = frozenset(
    {
        STEAM_UNIT,
        "pipewire.service",
        "pipewire-pulse.service",
        "wireplumber.service",
        "inputplumber.service",
        "odin-game.service",
        "odin-menu.service",
    }
)

# --- Process classification --------------------------------------------------

#: Process comm names for display/audio/input that are never pinned per-TID
#: (they are left completely untouched).
UNTOUCHABLE_COMMS = frozenset(
    {
        "gamescope",
        "gamescope-wl",
        "Xwayland",
        "pipewire",
        "pipewire-pulse",
        "wireplumber",
        "inputplumber",
    }
)

#: Steam client and its Chromium helpers (menus, overlay, notifications).
STEAM_COMMS = frozenset({"steam", "steamwebhelper"})

#: comm of the Steam launch wrapper that roots the game process tree, and
#: the cmdline marker that distinguishes game launches from other reaper use.
GAME_ROOT_COMM = "reaper"
GAME_ROOT_CMDLINE_MARK = "SteamLaunch"


@dataclass
class ProcInfo:
    """Snapshot of one process, mirroring ``/proc/<pid>/{stat,cmdline,cgroup}``.

    ``tids`` mirrors ``/proc/<pid>/task/`` (the thread IDs). It defaults to
    ``(pid,)`` -- the main thread -- when the caller does not supply it;
    affinity is ultimately applied per TID, see
    :func:`expand_to_tid_affinity`.

    ``start_time`` mirrors field 22 of ``/proc/<pid>/stat`` (clock ticks
    since boot) so the daemon can detect PID reuse between scans.
    """

    pid: int
    ppid: int
    comm: str
    cmdline: str
    cgroup: str
    tids: tuple = ()
    start_time: int = 0

    def __post_init__(self) -> None:
        if not self.tids:
            self.tids = (self.pid,)


def _cpulist(cores: frozenset) -> str:
    """Format a core set as a CPU list such as ``0-2`` or ``0-1,4,7``."""
    ordered = sorted(cores)
    if not ordered:
        return ""
    ranges: List[tuple] = []
    start = prev = ordered[0]
    for core in ordered[1:]:
        if core == prev + 1:
            prev = core
            continue
        ranges.append((start, prev))
        start = prev = core
    ranges.append((start, prev))
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)


def _dedupe(units: Iterable[str]) -> List[str]:
    """Order-preserving de-duplication of unit names."""
    seen: set = set()
    out: List[str] = []
    for unit in units:
        if unit not in seen:
            seen.add(unit)
            out.append(unit)
    return out


def render_exempt_slice_dropin(slice_name: str = EXEMPT_SLICE) -> str:
    """Render the systemd drop-in that relocates an exempt system service.

    The drop-in is installed as
    ``/etc/systemd/system/<unit>.d/50-odin-cpuset.conf`` (the exact path is
    the daemon's job, not this module's). Moving the unit into a sibling
    top-level slice keeps it outside the confined ``system.slice`` hierarchy,
    which is the only cgroup-v2-safe way to exempt it: a child's
    ``AllowedCPUs`` can never exceed its parent's mask, so an
    ``AllowedCPUs=0-7`` override *inside* a ``0-2``-restricted system.slice
    would be silently capped.

    >>> render_exempt_slice_dropin()
    '[Service]\\nSlice=odin.slice\\n'
    """
    return f"[Service]\nSlice={slice_name}\n"


def _in_steam_session(cgroup: str) -> bool:
    """True iff ``STEAM_UNIT`` appears as an exact ``/``-separated segment.

    A substring test would false-positive on look-alike cgroups such as
    ``.../gamescope-session-plus@steam.service-other`` or
    ``.../xgamescope-session-plus@steam.service``; only an exact segment is
    the Steam session unit.
    """
    return STEAM_UNIT in cgroup.split("/")


def classify_processes(
    procs: Sequence[ProcInfo],
    overlay_open: bool = False,
    known_game_pids: Optional[set] = None,
) -> Dict[int, frozenset]:
    """Return the desired per-PID affinity map for the Steam session.

    Only processes whose ``cgroup`` sits directly inside ``STEAM_UNIT``
    (exact path-segment match) appear in the result; everything outside it is
    handled at the cgroup/slice level and is omitted here.

    Rules, in evaluation order:

    1. **Game tree** -> ``FAST_CORES``: the launcher process with
       ``comm == "reaper"`` and ``"SteamLaunch"`` in its cmdline, plus all of
       its recursive descendants (Proton, wineserver, the game exe, ...).
       PIDs listed in ``known_game_pids`` also get ``FAST_CORES``: game
       processes are often *reparented* (their reaper parent exits, so the
       ppid chain no longer reaches a root), and the daemon carries its last
       known game PIDs across scans. The membership only matters while the
       process stays inside the session cgroup -- a recycled PID that leaves
       the session immediately falls out of the map.
    2. **Display/audio/input** (``comm`` in :data:`UNTOUCHABLE_COMMS`) ->
       omitted, left untouched.
    3. **Steam** (:data:`STEAM_COMMS`) -> ``SLOW_CORES`` while playing,
       ``FAST_CORES`` while a Steam menu is open over the game. All of
       steamwebhelper moves, not only the renderer: Chromium draws through a
       separate GPU process, and leaving that behind keeps the menu slow.
       Only the one owning daemon may act on this (module docstring
       ownership rule) -- ``odin-menu.py`` must not race it.
    4. Anything else inside the session -> omitted (conservatively untouched;
       it inherits whatever the session/slice policy gives it).

    Note: rule 1 wins over rule 2, so a display comm that happens to be a
    game descendant would be pinned to the fast cores. That does not happen
    in practice (gamescope is the session's parent, not a game descendant).
    """
    # Parent -> children index for descendant walks.
    children: Dict[int, List[int]] = {}
    for p in procs:
        children.setdefault(p.ppid, []).append(p.pid)

    # Flood-fill the game tree from every reaper/SteamLaunch root. The
    # ``visited`` set makes the walk safe even against bogus ppid cycles.
    game_tree: set = set()
    stack = [
        p.pid for p in procs
        if p.comm == GAME_ROOT_COMM and GAME_ROOT_CMDLINE_MARK in p.cmdline
    ]
    while stack:
        pid = stack.pop()
        if pid in game_tree:
            continue
        game_tree.add(pid)
        stack.extend(children.get(pid, ()))

    result: Dict[int, frozenset] = {}
    for p in procs:
        if not _in_steam_session(p.cgroup):
            continue  # outside the session: handled at slice level
        if p.pid in game_tree or (known_game_pids and p.pid in known_game_pids):
            result[p.pid] = FAST_CORES
        elif p.comm in UNTOUCHABLE_COMMS:
            continue  # display/audio/input: leave untouched
        elif p.comm in STEAM_COMMS:
            result[p.pid] = FAST_CORES if overlay_open else SLOW_CORES
        # Any other process in the session is left out on purpose.
    return result


def build_slice_commands(
    active: bool,
    original_allowed: Optional[Dict[str, str]] = None,
    extra_units: Optional[Iterable[str]] = None,
) -> List[List[str]]:
    """Build the ``systemctl set-property --runtime`` command list.

    ``active=True``:

    * confine ``system.slice`` (plus any non-exempt units passed in
      ``extra_units``) to ``AllowedCPUs=0-2``.

    Exempt services (:data:`EXEMPT_SERVICES`) are **never** touched here --
    neither restricted nor overridden. They are kept fast by relocating them
    to :data:`EXEMPT_SLICE` with a drop-in from
    :func:`render_exempt_slice_dropin`, because under cgroup v2 an
    ``AllowedCPUs=0-7`` override on a child inside a ``0-2``-restricted
    system.slice would be capped by the parent mask.

    ``active=False``:

    * restore each unit that the active pass restricts (``system.slice`` +
      non-exempt ``extra_units``) to the value captured in
      ``original_allowed`` (an empty/missing entry means "stock,
      unrestricted": ``AllowedCPUs=``). Exempt units are never touched on
      restore either, even if they appear in ``extra_units`` or in
      ``original_allowed``.

    The daemon must pass the **same** ``extra_units`` list on activate and
    restore (it owns that bookkeeping) and should capture ``original_allowed``
    *before* the first activation.

    Each command is a plain list of argv strings; executing them is the
    daemon's job, never this module's.
    """
    allowed = dict(original_allowed) if original_allowed else {}
    extra = [u for u in (extra_units or []) if u not in EXEMPT_SERVICES]
    confined = _dedupe([ROOT_SLICE] + extra)

    cmds: List[List[str]] = []
    for unit in confined:
        if active:
            cmds.append(
                ["systemctl", "set-property", "--runtime", unit,
                 f"AllowedCPUs={_cpulist(SLOW_CORES)}"]
            )
        else:
            value = allowed.get(unit, "")
            cmds.append(
                ["systemctl", "set-property", "--runtime", unit,
                 f"AllowedCPUs={value}"]
            )
    return cmds


def expand_to_tid_affinity(
    desired_by_pid: Dict[int, frozenset],
    procs: Sequence[ProcInfo],
) -> Dict[int, frozenset]:
    """Expand a per-PID desired map to per-TID affinity.

    ``sched_setaffinity`` applies per task (thread), not per process: threads
    created before or independently of a pin keep whatever mask they were
    spawned with. So every TID of every classified process must be pinned
    explicitly. Each TID of a PID present in ``desired_by_pid`` maps to that
    PID's desired core set; TIDs of unclassified processes are omitted.
    ``ProcInfo.tids`` defaults to ``(pid,)`` (main thread only).
    """
    result: Dict[int, frozenset] = {}
    for p in procs:
        cores = desired_by_pid.get(p.pid)
        if cores is None:
            continue
        for tid in p.tids:
            result[tid] = cores
    return result


def mask_to_restore(current, pid, saved, normal):
    """The mask a newly seen Steam thread should get back when the game closes.

    Threads that Steam starts during a game inherit the policy's own mask. Saving
    that as "the original" left them on the slow cores after the game. Use the mask
    of their process from before the game, or else Steam's usual one (``normal``).
    """
    current = frozenset(current)
    if current != SLOW_CORES and (current != FAST_CORES or not normal):
        return sorted(current)
    # Slow cores are never Steam's own choice: they are left over from a game.
    for mask in (saved.get(pid), normal):
        if mask and frozenset(mask) != SLOW_CORES:
            return sorted(mask)
    return sorted(SLOW_CORES | FAST_CORES)


def diff_affinity(
    current: Dict[int, frozenset],
    desired: Dict[int, frozenset],
    saved_originals: Optional[Dict[int, frozenset]] = None,
) -> Dict[int, frozenset]:
    """Return only the TIDs whose affinity must actually change.

    Two cases:

    1. **Apply**: a TID in ``desired`` whose current mask (if known) differs
       from the desired one. Absent-from-``current`` counts as a change, so
       the daemon doesn't spam ``sched_setaffinity`` for tasks already in the
       right state.
    2. **Restore**: a TID in ``saved_originals`` that is no longer in
       ``desired`` (dropped from the policy, e.g. the game exited) but is
       still in ``current`` with a mask different from its original one. It
       is emitted with its saved original mask so the task restores cleanly
       (e.g. back to Steam's ``{2, 3, 4, 5, 6}``). TIDs whose current mask
       already equals the saved original are skipped.

    The daemon supplies ``saved_originals``: the mask captured the first time
    it pinned a given TID, tracked in its own applied-state bookkeeping.
    """
    changes: Dict[int, frozenset] = {
        tid: cores
        for tid, cores in desired.items()
        if tid not in current or current[tid] != cores
    }
    if saved_originals:
        for tid, original in saved_originals.items():
            if tid in desired:
                continue  # still policy-managed: the apply pass owns it
            if tid not in current:
                continue  # task gone; nothing to restore
            if current[tid] != original:
                changes[tid] = original
    return changes