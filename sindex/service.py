"""The Windows service: supervises the indexer process and serves the web UI.

This process stays small: it never parses files. The indexer child does all the
work, is restarted whenever it exits to recycle memory, and is stopped by
closing its stdin.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import config, control, datadir
from .indexer import EXIT_RECYCLE
from .launcher import frozen, indexer_command, watcher_command
from .platform import CREATE_FLAGS, WATCHES_CHANGES, kill_tree
from .platform.spool import create as create_spool
from .platform.spool import spool_path
from .watcher import EXIT_GAVE_UP
from .web.server import WebServer

log = logging.getLogger(__name__)

SERVICE_NAME = "sindex"
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    if not frozen():
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(PROJECT_ROOT), env.get("PYTHONPATH")]))
    return env


class WatcherProcess:
    """Keeps the watcher process running (Linux; see watcher.py). All methods are called from one thread."""

    STOP_TIMEOUT = 5  # it has nothing to finish
    BACKOFF = 1.0  # doubled every time, up to the maximum; nothing is recorded while it is not running
    MAX_BACKOFF = 900.0
    SETTINGS = ("roots", "exclude_paths", "exclude_extensions", "exclude_globs", "index_hidden", "text_extensions",
                "index_media_metadata", "index_all_names", "background_io")

    def __init__(self, data_dir: Path, extra_args: list[str]) -> None:
        self.data_dir = data_dir
        self.extra_args = extra_args
        self.proc: subprocess.Popen | None = None
        self.gave_up = False  # until a setting changes
        self._settings: list[object] | None = None
        self._start_at = 0.0  # not before; afterwards the time of the last start
        self._backoff = self.BACKOFF

    def check(self) -> None:
        """Start the process when it is not running."""
        if self.proc is not None and self.proc.poll() is not None:
            code = self.proc.returncode
            self._close()
            if code == EXIT_GAVE_UP:
                self.gave_up = True
                log.warning("changes are not noticed as they happen, see watcher.log")
            else:
                if time.monotonic() - self._start_at > 600:
                    self._backoff = self.BACKOFF
                log.error("watcher exited with code %s; restarting in %.0f s", code, self._backoff)
                self._retry_later()
        if self.proc is None and not self.gave_up and time.monotonic() >= self._start_at:
            try:
                self._start()
            except (OSError, config.ConfigError) as e:
                log.error("watcher not started: %s", e)
                self._retry_later()

    def _retry_later(self) -> None:
        self._start_at = time.monotonic() + self._backoff
        self._backoff = min(self._backoff * 2, self.MAX_BACKOFF)

    def _start(self) -> None:
        self._settings = self._read_settings()
        spool = create_spool(self.data_dir)  # before the indexer looks for it, so that it waits for the watcher
        try:
            with open(self.data_dir / "logs" / "watcher-stderr.log", "ab") as stderr:
                self.proc = subprocess.Popen(
                    watcher_command("--data-dir", str(self.data_dir), "--spool-fd", str(spool), *self.extra_args),
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr, env=child_env(),
                    cwd=str(self.data_dir), pass_fds=(spool,))
        finally:
            os.close(spool)
        self._start_at = time.monotonic()
        log.info("watcher started (pid %d)", self.proc.pid)

    def _read_settings(self) -> list[object]:
        cfg = config.load(self.data_dir)
        return [getattr(cfg, name) for name in self.SETTINGS]

    def settings_changed(self) -> None:
        """Start again if what is watched depends on the change; check() does the starting."""
        if self._settings is None or self._settings != self._read_settings():
            self.stop()

    def stop(self) -> None:
        self.gave_up = False
        self._start_at, self._backoff = 0.0, self.BACKOFF
        if self.proc is None:
            return
        self._close()
        spool_path(self.data_dir).unlink(missing_ok=True)  # worthless without the process; it names files
        log.info("watcher stopped")

    def _close(self) -> None:
        proc, self.proc = self.proc, None
        try:
            proc.stdin.close()
        except OSError as e:
            log.debug("watcher stdin already closed: %s", e)
        try:
            proc.wait(self.STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            log.warning("watcher did not stop in time; killing it")
            proc.kill()
            proc.wait()


class Supervisor:
    STOP_TIMEOUT = 30

    def __init__(self, cfg: config.Config, stop: threading.Event, extra_args: list[str] | None = None) -> None:
        self.cfg = cfg
        self.stop = stop
        self.extra_args = extra_args or []
        self.proc: subprocess.Popen | None = None
        self.watcher = WatcherProcess(cfg.data_dir, self.extra_args) if WATCHES_CHANGES else None
        self.restarts = 0
        self.last_exit: int | None = None
        self.settings_error: str | None = None  # why the last settings request was not applied
        self._data_folder: tuple[str, str] | None = None  # (folder, mode) of a queued change of the data folder
        self.moved_to: Path | None = None  # the data folder of the next start, once it was changed

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _spawn(self) -> subprocess.Popen:
        cmd = indexer_command("--data-dir", str(self.cfg.data_dir), "--stdin-stop", *self.extra_args)
        stderr = open(self.cfg.data_dir / "logs" / "indexer-stderr.log", "ab")
        try:
            return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr,
                                    env=child_env(), cwd=str(self.cfg.data_dir), creationflags=CREATE_FLAGS)
        finally:
            stderr.close()

    def _terminate(self, proc: subprocess.Popen) -> None:
        try:
            proc.stdin.close()  # asks the indexer to finish the current file and exit
        except OSError as e:
            log.debug("indexer stdin already closed: %s", e)  # it has exited on its own
        try:
            proc.wait(self.STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            log.warning("indexer did not stop in time; killing it")
            kill_tree(proc)
            proc.wait()

    def _apply_settings(self) -> bool:
        """Write the settings the web UI asked for; True if config.toml changed, so the indexer must restart.

        The web UI validated them already. A request can still fail here, for example when config.toml was
        edited by hand in the meantime; that is logged and shown in the status, and the file is left as it was.
        """
        changed = False
        for changes in control.take_settings_requests(self.cfg):
            try:
                if isinstance(changes, dict) and "data_folder" in changes:
                    self._queue_data_folder(changes["data_folder"])
                else:
                    config.apply(self.cfg.data_dir, changes)
            except (config.ConfigError, datadir.DataFolderError, OSError) as e:
                log.error("settings not applied: %s", e)
                self.settings_error = str(e)
            else:
                log.info("settings applied: %s", ", ".join(changes))
                self.settings_error = None
                changed = True
        if changed and self.watcher:
            self.watcher.settings_changed()
        return changed

    def _queue_data_folder(self, request: object) -> None:
        if not (isinstance(request, dict) and isinstance(request.get("folder"), str)
                and isinstance(request.get("mode"), str)):
            raise config.ConfigError({"data_folder": "must be a folder and a mode"})
        datadir.plan(self.cfg, request["folder"], request["mode"])  # refused now, not after the indexer stopped
        self._data_folder = (request["folder"], request["mode"])

    def _switch_data_folder(self) -> None:
        """Carry out the queued change of the data folder. Runs between two indexers, so nothing writes the index."""
        if self._data_folder is None:
            return
        folder, mode = self._data_folder
        self._data_folder = None
        if self.watcher:
            self.watcher.stop()  # it writes to the old folder
        try:
            self.moved_to = datadir.switch(self.cfg, folder, mode)
        except datadir.DataFolderError as e:
            log.error("data folder not changed to %s: %s", folder, e)
            self.settings_error = f"the data folder was not changed to {folder}: {e}"
        else:
            log.info("data folder of the next start: %s (%s)", self.moved_to, mode)
            self.settings_error = None

    def _wait_before_restart(self, seconds: float) -> bool:
        """Sleep before restarting a failed indexer, but not through a settings change (it may be the fix).

        Returns True when the service is stopping.
        """
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.stop.wait(1.0):
                return True
            self._check_watcher()
            if self._apply_settings():
                break
        return False

    def _check_watcher(self) -> None:
        if self.watcher:
            self.watcher.check()

    def run(self) -> None:
        try:
            self._run()
        finally:
            if self.watcher:
                self.watcher.stop()

    def _run(self) -> None:
        backoff = 30.0
        while not self.stop.is_set():
            started = time.monotonic()
            self._switch_data_folder()
            if self.moved_to is not None:
                # an indexer here would go on writing to the old folder, which the next start no longer reads
                log.info("indexing stays stopped until the service is restarted")
                self.stop.wait()
                return
            self._check_watcher()
            self.proc = self._spawn()
            log.info("indexer started (pid %d)", self.proc.pid)
            settings_changed = False
            while self.proc.poll() is None:
                if self.stop.wait(1.0):
                    self._terminate(self.proc)
                    log.info("indexer stopped")
                    return
                if self._apply_settings():
                    log.info("restarting the indexer to apply the new settings")
                    self._terminate(self.proc)
                    settings_changed = True
                else:
                    self._check_watcher()
            self.last_exit = code = self.proc.returncode
            if code == EXIT_RECYCLE or settings_changed:
                self.restarts += 1
                continue
            if time.monotonic() - started > 600:
                backoff = 30.0
            log.log(logging.INFO if code == 0 else logging.ERROR,
                    "indexer exited with code %s; restarting in %.0f s", code, backoff)
            if self._wait_before_restart(backoff):
                return
            backoff = min(backoff * 2, 900.0)


PROGRAM_DIR_NAME = "sindex"
ERROR_SERVICE_DOES_NOT_EXIST = 1060
ERROR_SERVICE_EXISTS = 1073


def program_dir() -> Path:
    """Where the executable installs itself: the service must not depend on the folder it was downloaded to."""
    return Path(os.environ["ProgramFiles"]) / PROGRAM_DIR_NAME


def copy_program(src: Path, dst: Path) -> None:
    """Replace the program folder `dst` by a copy of `src` (the folder with sindex.exe and its files)."""
    if src.resolve() == dst.resolve():
        return
    if dst.exists():
        shutil.rmtree(dst)  # not a merge: files of an older version would stay behind
    shutil.copytree(src, dst)


def install_executable_service(exe: Path) -> bool:
    """Register `exe service` with the service control manager, or point an existing entry at it.

    Returns whether the service was there before. Needs administrator rights.
    """
    import pywintypes

    command = f'"{exe}" service'
    scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_ALL_ACCESS)
    try:
        existed = True
        try:
            svc = win32service.OpenService(scm, SERVICE_NAME, win32service.SERVICE_ALL_ACCESS)
            win32service.ChangeServiceConfig(
                svc, win32service.SERVICE_NO_CHANGE, win32service.SERVICE_AUTO_START, win32service.SERVICE_NO_CHANGE,
                command, None, 0, None, None, None, SindexService._svc_display_name_)
        except pywintypes.error as e:
            if e.winerror != ERROR_SERVICE_DOES_NOT_EXIST:
                raise
            existed = False
            svc = win32service.CreateService(
                scm, SERVICE_NAME, SindexService._svc_display_name_, win32service.SERVICE_ALL_ACCESS,
                win32service.SERVICE_WIN32_OWN_PROCESS, win32service.SERVICE_AUTO_START,
                win32service.SERVICE_ERROR_NORMAL, command, None, 0, None, None, None)
        try:
            win32service.ChangeServiceConfig2(svc, win32service.SERVICE_CONFIG_DESCRIPTION,
                                              SindexService._svc_description_)
            win32service.ChangeServiceConfig2(svc, win32service.SERVICE_CONFIG_DELAYED_AUTO_START_INFO, True)
        finally:
            win32service.CloseServiceHandle(svc)
    finally:
        win32service.CloseServiceHandle(scm)
    return existed


def install_python_service(exe: Path) -> bool:
    """Register the service that runs from the Python environment, or update the registration of the one that is
    there (the host `exe` may have moved or the settings changed). Returns whether it was there before.
    Needs administrator rights."""
    import pywintypes

    settings = {"startType": win32service.SERVICE_AUTO_START, "exeName": str(exe),
                "description": SindexService._svc_description_, "delayedstart": True}
    try:
        win32serviceutil.InstallService("sindex.service.SindexService", SERVICE_NAME,
                                        SindexService._svc_display_name_, **settings)
    except pywintypes.error as e:
        if e.winerror != ERROR_SERVICE_EXISTS:
            raise
    else:
        return False
    win32serviceutil.ChangeServiceConfig("sindex.service.SindexService", SERVICE_NAME,
                                         displayName=SindexService._svc_display_name_, **settings)
    return True


def stop_service(timeout: float = 60.0) -> bool:
    """Stop the service if it exists and runs, and wait for it; True if it was running."""
    import pywintypes

    try:
        state = win32serviceutil.QueryServiceStatus(SERVICE_NAME)[1]
    except pywintypes.error as e:
        if e.winerror == ERROR_SERVICE_DOES_NOT_EXIST:
            return False
        raise
    if state == win32service.SERVICE_STOPPED:
        return False
    if state != win32service.SERVICE_STOP_PENDING:
        win32serviceutil.StopService(SERVICE_NAME)
    win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_STOPPED, int(timeout))
    return True


def run_core(cfg: config.Config, stop: threading.Event, extra_args: list[str] | None = None) -> None:
    supervisor = Supervisor(cfg, stop, extra_args)
    web = WebServer(cfg, supervisor)
    web.start()
    try:
        supervisor.run()
    finally:
        web.stop()


try:
    import servicemanager
    import win32service
    import win32serviceutil
except ImportError:  # pywin32 missing: console mode still works
    win32serviceutil = None

if win32serviceutil is not None:
    class SindexService(win32serviceutil.ServiceFramework):
        _svc_name_ = SERVICE_NAME
        _svc_display_name_ = "sindex content indexer"
        _svc_description_ = "Indexes the text content of local files with minimal CPU and memory use."

        def __init__(self, args) -> None:
            super().__init__(args)
            self.stop_event = threading.Event()

        def SvcStop(self) -> None:
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=Supervisor.STOP_TIMEOUT * 1000)
            self.stop_event.set()

        def SvcDoRun(self) -> None:
            servicemanager.LogMsg(servicemanager.EVENTLOG_INFORMATION_TYPE, servicemanager.PYS_SERVICE_STARTED,
                                  (self._svc_name_, ""))
            try:
                cfg = config.load()
                config.setup_logging(cfg.data_dir, "service")
                run_core(cfg, self.stop_event)
            except Exception:
                logging.getLogger(__name__).exception("service failed")
                raise
