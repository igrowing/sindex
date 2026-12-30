"""The one place that looks at sys.platform: everything that differs between systems is picked here."""

from __future__ import annotations

import sys

# plain imports, not importlib: PyInstaller has to see them
if sys.platform == "win32":
    from . import windows as _impl
elif sys.platform == "darwin":
    from . import macos as _impl
else:
    from . import linux as _impl

CREATE_FLAGS: int = _impl.CREATE_FLAGS  # creationflags of a child process
# whether other users of the computer are kept out of the web UI and of the files with the token and the text
PRIVATE_WEB: bool = _impl.PRIVATE_WEB
HARD_CPU_CAP: bool = _impl.HARD_CPU_CAP  # whether the system enforces cpu_rate_percent; else throttle.py does
WATCHES_CHANGES: bool = _impl.WATCHES_CHANGES  # whether a watcher process of ours reports changes (watcher.py)
UNUSED_SETTINGS: frozenset[str] = _impl.UNUSED_SETTINGS  # settings that do nothing here; the web page hides them
apply_process_limits = _impl.apply_process_limits
apply_process_priority = _impl.apply_process_priority
browse_roots = _impl.browse_roots
cpu_times = _impl.cpu_times
data_root = _impl.data_root
default_roots = _impl.default_roots
device_of = _impl.device_of
file_access = _impl.file_access
file_attributes = _impl.file_attributes
is_local_folder = _impl.is_local_folder
keep_private = _impl.keep_private
kill_tree = _impl.kill_tree
mount_of = _impl.mount_of
on_battery = _impl.on_battery
open_file = _impl.open_file
open_folder = _impl.open_folder
open_journal = _impl.open_journal
rss_bytes = _impl.rss_bytes
same_volume = _impl.same_volume
service_manager = _impl.service_manager  # None on Windows: cli.py manages the Windows service itself
stdin_closed = _impl.stdin_closed
system_exclude_paths = _impl.system_exclude_paths
total_memory = _impl.total_memory
volume_key = _impl.volume_key
