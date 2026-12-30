import json
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from sindex import throttle as throttle_module
from sindex.throttle import CpuMeter, Throttle, in_schedule

from .conftest import windows_only

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Runs in a child process: apply_process_limits changes the priority of the whole process.
CHILD = """
import ctypes, json, sys
from ctypes import wintypes
from sindex import config, throttle
from sindex.platform import windows

cfg = config.Config()
for key, value in json.loads(sys.argv[1]).items():
    setattr(cfg, key, value)
cfg.memory_limit_mb = 0
cfg.cpu_rate_percent = 0  # no Job Object here
throttle.apply_process_limits(cfg)

k = windows.kernel32
proc = k.GetCurrentProcess()
k.GetPriorityClass.restype = wintypes.DWORD
k.GetPriorityClass.argtypes = [wintypes.HANDLE]
k.GetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
state = windows._PowerThrottlingState(1, 0, 0)
ok = k.GetProcessInformation(proc, windows.ProcessPowerThrottling, ctypes.byref(state), ctypes.sizeof(state))
print(json.dumps({"priority": k.GetPriorityClass(proc), "eco": bool(state.StateMask & 1), "eco_readable": bool(ok)}))
"""
NORMAL_PRIORITY_CLASS = 0x20
IDLE_PRIORITY_CLASS = 0x40
BELOW_NORMAL_PRIORITY_CLASS = 0x4000


def process_state(*, start_class: int = NORMAL_PRIORITY_CLASS, **settings) -> dict:
    """What apply_process_limits made of a child process that started in the priority class `start_class`.

    The class is given explicitly: a child that is not told one inherits the parent's when that is below normal, and
    the parent is not always at normal (the steps of a GitHub Actions runner start below normal).
    """
    out = subprocess.run([sys.executable, "-c", CHILD, json.dumps(settings)], cwd=PROJECT_ROOT,
                         capture_output=True, text=True, check=True, creationflags=start_class)
    return json.loads(out.stdout.strip().splitlines()[-1])


@windows_only
def test_process_limits_all_on():
    state = process_state(efficiency_mode=True, background_io=True, idle_priority=True)
    assert state["priority"] == IDLE_PRIORITY_CLASS
    if state["eco_readable"]:
        assert state["eco"]


@windows_only
def test_process_limits_can_all_be_turned_off():
    state = process_state(efficiency_mode=False, background_io=False, idle_priority=False)
    assert state["priority"] == NORMAL_PRIORITY_CLASS
    if state["eco_readable"]:
        assert not state["eco"], "turning it off must opt out of EcoQoS explicitly"


@windows_only
def test_process_limits_that_are_off_leave_the_priority_class_alone():
    # the indexer is started by the service, which decides its class; turning the switches off must not change it
    state = process_state(start_class=subprocess.BELOW_NORMAL_PRIORITY_CLASS,
                          efficiency_mode=False, background_io=False, idle_priority=False)
    assert state["priority"] == BELOW_NORMAL_PRIORITY_CLASS


@windows_only
def test_switches_are_independent():
    state = process_state(efficiency_mode=False, background_io=False, idle_priority=True)
    assert state["priority"] == IDLE_PRIORITY_CLASS
    if state["eco_readable"]:
        assert not state["eco"]


@pytest.fixture
def slept(cfg, monkeypatch):
    """A Throttle that records how long it would have slept instead of sleeping."""
    throttle = Throttle(cfg, threading.Event())
    naps: list[float] = []
    monkeypatch.setattr(throttle, "sleep", naps.append)
    return throttle, naps


@pytest.fixture
def machine(monkeypatch):
    """A machine with 4 CPUs whose clocks only move when told to."""
    class Machine:
        now = 1000.0
        busy = 0.0  # CPU seconds, all programs
        own = 0.0  # CPU seconds of this process

        def run(self, seconds: float, *, own: float = 0.0, others: float = 0.0) -> None:
            self.now += seconds
            self.busy += own + others
            self.own += own

    m = Machine()
    monkeypatch.setattr(throttle_module, "cpu_times", lambda: (int(m.busy * 100), int((m.now - 1000) * 400)))
    monkeypatch.setattr(throttle_module.time, "monotonic", lambda: m.now)
    monkeypatch.setattr(throttle_module.time, "process_time", lambda: m.own)
    monkeypatch.setattr(throttle_module.os, "cpu_count", lambda: 4)
    return m


def test_the_meter_counts_other_programs_only(machine):
    meter = CpuMeter()
    machine.run(5, own=5, others=10)  # 15 of 20 CPU seconds, 5 of them ours
    assert meter.percent() == pytest.approx(50, abs=0.5)
    machine.run(5, others=20)
    assert meter.percent() == pytest.approx(100, abs=0.5)


def test_the_meter_knows_what_the_other_sindex_processes_used(machine):
    ledger = [0.0, 0.0, 0.0]
    meter = CpuMeter(ledger, 1)
    ledger[0] += 4.0
    ledger[2] += 5.0
    machine.run(5, own=5, others=9 + 2)  # to this process, 9 s of its siblings look like other programs
    assert meter.percent() == pytest.approx(10, abs=0.5)
    assert ledger[1] == 5.0, "the siblings are told about this process as well"


def test_a_replaced_worker_goes_on_from_the_sum_of_the_one_before(machine):
    ledger = [0.0, 7.0]
    CpuMeter(ledger, 1)
    machine.own = 0.5
    CpuMeter(ledger, 1).percent()
    assert ledger[1] == 7.5


def capped(cfg, machine, monkeypatch, ledger) -> tuple[Throttle, list[float]]:
    """A Throttle held to 10% of the 4 CPUs, 0.4 CPU seconds per second, and the naps it takes."""
    monkeypatch.setattr(throttle_module, "HARD_CPU_CAP", False)
    cfg.cpu_rate_percent = 10
    throttle, naps = Throttle(cfg, threading.Event(), cpu=CpuMeter(ledger)), []
    monkeypatch.setattr(throttle, "sleep", lambda seconds: (naps.append(seconds), machine.run(seconds)))
    throttle.checkpoint()
    return throttle, naps


def test_the_cpu_cap_counts_all_sindex_processes(cfg, machine, monkeypatch):
    ledger = [0.0, 0.0]
    throttle, naps = capped(cfg, machine, monkeypatch, ledger)
    used, start = 0.0, machine.now
    for _ in range(200):  # this process and one worker, both busy whenever they are awake
        machine.run(0.1, own=0.1)
        ledger[1] += 0.1
        used += 0.2
        throttle.checkpoint()
    assert used / (machine.now - start) == pytest.approx(0.4, rel=0.05)
    assert max(naps) <= 5


def test_the_cpu_cap_does_not_slow_down_what_stays_below_it(cfg, machine, monkeypatch):
    throttle, naps = capped(cfg, machine, monkeypatch, [0.0])
    for _ in range(50):
        machine.run(1, own=0.3)
        throttle.checkpoint()
    assert naps == []


def test_a_long_rest_does_not_earn_a_long_burst(cfg, machine, monkeypatch):
    throttle, naps = capped(cfg, machine, monkeypatch, [0.0])
    machine.run(600)
    throttle.checkpoint()
    machine.run(2, own=2)
    throttle.checkpoint()
    assert naps and naps[0] == pytest.approx((2 - 0.4 - 0.8) / 0.4, abs=0.05)


@pytest.mark.parametrize("percent,hard", [(0, False), (10, True)])
def test_no_cap_of_our_own_when_it_is_off_or_the_system_has_one(cfg, machine, monkeypatch, percent, hard):
    throttle, naps = capped(cfg, machine, monkeypatch, [0.0])
    monkeypatch.setattr(throttle_module, "HARD_CPU_CAP", hard)
    cfg.cpu_rate_percent = percent
    machine.run(10, own=10)
    throttle.checkpoint()
    assert naps == []


def test_indexing_at_full_speed_does_not_pause_itself(cfg, machine):
    cfg.pause_when_cpu_busy_percent = 80
    throttle = Throttle(cfg, threading.Event())
    machine.run(5, own=19, others=0.5)
    assert throttle.pause_reason() is None
    machine.run(5, others=19)
    assert throttle.pause_reason() == "system busy"


@pytest.mark.parametrize("factor,expected", [(1.0, 0.5), (0.5, 0.25), (2.0, 1.0)])
def test_duty_cycle_sleeps_a_fraction_of_the_work_time(cfg, slept, factor, expected):
    throttle, naps = slept
    cfg.duty_factor = factor
    throttle._work_start = time.monotonic() - 0.5  # 0.5 s of work since the last sleep
    throttle.checkpoint()
    assert naps and naps[0] == pytest.approx(expected, abs=0.05)


def test_duty_cycle_off_never_sleeps(cfg, slept):
    throttle, naps = slept
    cfg.duty_factor = 0
    throttle._work_start = time.monotonic() - 10
    throttle.checkpoint()
    assert naps == []


def test_duty_cycle_sleep_is_capped(cfg, slept):
    throttle, naps = slept
    cfg.duty_factor = 3.0
    throttle._work_start = time.monotonic() - 10
    throttle.checkpoint()
    assert naps[0] == 5.0


def test_read_rate_limit_sleeps_when_over_budget(cfg, slept):
    throttle, naps = slept
    cfg.read_mb_per_sec = 1.0
    throttle.consume(3 * 1024 * 1024)  # the budget starts empty, so 3 MB at 1 MB/s takes 3 s
    assert naps and naps[0] == pytest.approx(3.0, abs=0.2)


def test_read_rate_limit_off(cfg, slept):
    throttle, naps = slept
    cfg.read_mb_per_sec = 0
    throttle.consume(500 * 1024 * 1024)
    assert naps == []


def test_waiting_for_others_is_not_work(cfg, slept):
    throttle, naps = slept
    cfg.duty_factor = 1.0
    throttle._work_start = time.monotonic() - 5.0  # five seconds since the last sleep, all of them spent waiting
    throttle.resume_clock()
    throttle.checkpoint()
    assert naps == []


@pytest.mark.parametrize("windows,at,expected", [
    ([], "12:00", True),  # no schedule: always
    (["09:00-17:00"], "09:00", True),
    (["09:00-17:00"], "16:59", True),
    (["09:00-17:00"], "17:00", False),  # the end is exclusive
    (["09:00-17:00"], "03:00", False),
    (["22:00-06:00"], "23:30", True),  # a window may pass midnight
    (["22:00-06:00"], "00:00", True),
    (["22:00-06:00"], "05:59", True),
    (["22:00-06:00"], "06:00", False),
    (["22:00-06:00"], "12:00", False),
    (["06:00-08:00", "22:00-23:00"], "22:30", True),
    (["06:00-08:00", "22:00-23:00"], "12:00", False),
])
def test_in_schedule(windows, at, expected):
    hour, minute = map(int, at.split(":"))

    assert in_schedule(windows, datetime(2026, 1, 5, hour, minute)) is expected


def _window(minutes_from_now_start: int, minutes_from_now_end: int) -> str:
    now = datetime.now()
    m = now.hour * 60 + now.minute

    def clock(offset: int) -> str:
        return f"{(m + offset) % 1440 // 60:02d}:{(m + offset) % 60:02d}"

    return f"{clock(minutes_from_now_start)}-{clock(minutes_from_now_end)}"


def test_the_indexer_pauses_outside_its_schedule(cfg):
    throttle = Throttle(cfg, threading.Event())
    assert throttle.pause_reason() is None

    cfg.schedule_windows = [_window(60, 120)]  # opens in an hour
    assert throttle.pause_reason() == "outside the schedule"

    cfg.schedule_windows = [_window(-60, 60)]  # open now
    assert throttle.pause_reason() is None
