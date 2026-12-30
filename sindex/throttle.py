"""Keeping the indexer cheap: duty cycle, read rate, pausing. The system calls are in sindex.platform."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, MutableSequence
from datetime import datetime

from .config import Config, parse_window
from .platform import (
    HARD_CPU_CAP,
    apply_process_limits,
    apply_process_priority,
    cpu_times,
    on_battery,
    rss_bytes,
    stdin_closed,
)

__all__ = [
    "CpuMeter", "Stopped", "Throttle", "ThrottledReader", "apply_process_limits", "apply_process_priority",
    "in_schedule", "on_battery", "rss_bytes", "stdin_closed",
]

log = logging.getLogger(__name__)


class Stopped(Exception):
    """Raised from a checkpoint when the process has been asked to stop."""


def in_schedule(windows: list[str], now: datetime) -> bool:
    """Whether `now` is inside one of the "HH:MM-HH:MM" windows (no windows: always)."""
    if not windows:
        return True
    minute = now.hour * 60 + now.minute
    for window in windows:
        start, end = parse_window(window)
        if (start <= minute < end) if start < end else (minute >= start or minute < end):
            return True
    return False


class CpuMeter:
    """CPU usage of the *other* programs between successive calls of percent().

    `ledger` holds the CPU seconds used by each of our processes, in shared memory when there are workers; a process
    adds to its own `slot` only. Without it, indexing at full speed would look like a busy machine and pause itself.
    """

    PUBLISH_EVERY = 0.5

    def __init__(self, ledger: MutableSequence[float] | None = None, slot: int = 0) -> None:
        self._ledger: MutableSequence[float] = [0.0] if ledger is None else ledger
        self._slot = slot
        self._used = 0.0  # what this process has added so far; a replaced worker's successor goes on from its sum
        self._published_at = 0.0
        self._machine = cpu_times()
        self._ours = sum(self._ledger)
        self._at = time.monotonic()

    def publish(self, now: float) -> None:
        """Tell the other processes how much CPU time this one has used. Cheap enough for every checkpoint."""
        if now - self._published_at >= self.PUBLISH_EVERY:
            self._publish(now)

    def _publish(self, now: float) -> None:
        used = time.process_time()
        self._ledger[self._slot] += used - self._used
        self._used, self._published_at = used, now

    def used(self, now: float) -> float:
        """CPU seconds used so far by all of our processes."""
        self._publish(now)
        return sum(self._ledger)

    def percent(self) -> float:
        now = time.monotonic()
        self._publish(now)
        machine, ours = cpu_times(), sum(self._ledger)
        busy, total = (a - b for a, b in zip(machine, self._machine, strict=True))
        capacity = (now - self._at) * (os.cpu_count() or 1)  # CPU seconds the machine had to give
        own = ours - self._ours
        self._machine, self._ours, self._at = machine, ours, now
        if total <= 0 or capacity <= 0:
            return 0.0
        # never below 0: a worker that published late puts CPU time of the last interval into this one
        return max(0.0, 100.0 * busy / total - 100.0 * own / capacity)


class Throttle:
    """Cooperative pacing. Call `checkpoint()` often; it sleeps, pauses and stops."""

    SLICE = 0.1  # seconds of work between duty-cycle sleeps
    PAUSE_CHECK_EVERY = 5.0

    def __init__(self, cfg: Config, stop: threading.Event,
                 extra_pause: Callable[[], str | None] | None = None,
                 on_pause: Callable[[str | None], None] | None = None,
                 cpu: CpuMeter | None = None) -> None:
        self.cfg = cfg
        self.stop = stop
        self.extra_pause = extra_pause  # e.g. "paused by user"
        self.on_pause = on_pause  # notified when the pause state changes
        self.paused_reason: str | None = None
        self._work_start = time.monotonic()
        self._next_pause_check = 0.0
        self.cpu = cpu or CpuMeter()
        # cpu_rate_percent where the system has no hard cap: CPU seconds that all of our processes may still use
        self._cpu_budget = 0.0
        self._cpu_used: float | None = None  # at the last look; None: not looked yet
        self._cpu_at = 0.0
        self._bytes_budget = 0.0
        self._budget_at = time.monotonic()

    def sleep(self, seconds: float) -> None:
        if self.stop.wait(seconds):
            raise Stopped
        self._work_start = time.monotonic()  # sleeping is not work

    def resume_clock(self) -> None:
        """Time spent waiting for other processes is not work: count from now on."""
        self._work_start = time.monotonic()
        self.cpu.publish(self._work_start)

    def checkpoint(self) -> None:
        if self.stop.is_set():
            raise Stopped
        now = time.monotonic()
        self.cpu.publish(now)
        worked = now - self._work_start
        if worked >= self.SLICE:
            if self.cfg.duty_factor > 0:
                self.sleep(min(worked * self.cfg.duty_factor, 5.0))
            if now >= self._next_pause_check:
                self.wait_while_paused()
            self._work_start = time.monotonic()
        if self.cfg.cpu_rate_percent > 0 and not HARD_CPU_CAP:
            self._respect_cpu_cap()

    def _respect_cpu_cap(self) -> None:
        """Sleep off what the indexer and its workers used together beyond their share of the machine. Each of them
        does this sum by itself, from the CPU times they share."""
        now = time.monotonic()
        if now - self._cpu_at < self.SLICE:
            return
        rate = self.cfg.cpu_rate_percent / 100 * (os.cpu_count() or 1)  # CPU seconds per second
        used = self.cpu.used(now)
        if self._cpu_used is not None:
            earned = (now - self._cpu_at) * rate
            # what was not used is kept for one second at most: a rest must not be followed by a long burst
            self._cpu_budget = min(rate, self._cpu_budget + earned - (used - self._cpu_used))
        self._cpu_used, self._cpu_at = used, now
        if self._cpu_budget < 0:
            self.sleep(min(-self._cpu_budget / rate, 5.0))

    def consume(self, nbytes: int) -> None:
        """Account for bytes read from disk; sleeps to respect read_mb_per_sec."""
        rate = self.cfg.read_mb_per_sec * 1024 * 1024
        if rate > 0:
            now = time.monotonic()
            self._bytes_budget = min(rate, self._bytes_budget + (now - self._budget_at) * rate) - nbytes
            self._budget_at = now
            if self._bytes_budget < 0:
                self.sleep(-self._bytes_budget / rate)
        self.checkpoint()

    def pause_reason(self) -> str | None:
        if self.extra_pause and (reason := self.extra_pause()):
            return reason
        if self.cfg.pause_on_battery and on_battery():
            return "on battery"
        if self.cfg.schedule_windows and not in_schedule(self.cfg.schedule_windows, datetime.now()):
            return "outside the schedule"
        limit = self.cfg.pause_when_cpu_busy_percent
        if limit > 0 and self.cpu.percent() > limit:
            return "system busy"
        return None

    def wait_while_paused(self) -> None:
        while (reason := self.pause_reason()) is not None:
            if reason != self.paused_reason:
                log.info("pausing: %s", reason)
                self.paused_reason = reason
                if self.on_pause:
                    self.on_pause(reason)
            self.sleep(5.0)
        if self.paused_reason:
            log.info("resuming")
            self.paused_reason = None
            if self.on_pause:
                self.on_pause(None)
        self._next_pause_check = time.monotonic() + self.PAUSE_CHECK_EVERY


class ThrottledReader:
    """Binary file wrapper that paces reads through a Throttle (seekable)."""

    def __init__(self, raw, throttle: Throttle) -> None:
        self._raw = raw
        self._throttle = throttle

    def read(self, n: int = -1) -> bytes:
        data = self._raw.read(n)
        self._throttle.consume(len(data))
        return data

    def readinto(self, buf) -> int:
        n = self._raw.readinto(buf)
        self._throttle.consume(n or 0)
        return n

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._raw.seek(offset, whence)

    def tell(self) -> int:
        return self._raw.tell()

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        self._raw.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()
