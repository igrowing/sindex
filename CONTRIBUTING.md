# Developing sindex

[architecture.md](architecture.md) explains how the pieces fit, [agents.md](agents.md) the rules for changes.

## Set up

Windows 11 and Python 3.12+ (tested with 3.14).

```powershell
py -3.12 -m venv .venv
.venv\Scripts\pip install -e .[dev]
```

## Run it in a console (no install)

```powershell
# index a folder once, in recycled indexer processes like the service uses, then exit
.venv\Scripts\sindex --data-dir .\data index --root D:\Download
.venv\Scripts\sindex --data-dir .\data search "sample" --ext csv
# --names also matches folder and file names (a scan of the file list, so slower)
.venv\Scripts\sindex --data-dir .\data search "invoice" --names
# --names-only matches only the folder and file names, never the contents (no text is read, so it is fast)
.venv\Scripts\sindex --data-dir .\data search "invoice" --names-only

# or run everything (indexer + web UI at http://127.0.0.1:8765/) until Ctrl+C
.venv\Scripts\sindex --data-dir .\data run --root D:\Download  # for scanning of specific folder
.venv\Scripts\sindex --data-dir .\data run   # for scanning using data/config.toml
```

Reading the USN journal needs administrator rights. Without them, sindex falls back to periodic rescans.

## Test

```powershell
.venv\Scripts\ruff check sindex tests
.venv\Scripts\python -m pytest    # run tests/test_usn.py from an elevated prompt to test the journal
```

## Debug

- **Logs** are in `logs\` inside the data folder: `indexer.log`, `service.log` and `indexer-stderr.log`. The web UI
  shows them too (the **Log** link in the status panel).
- **State:** `sindex --data-dir .\data status`, or `/api/status`. `status.json` in the data folder is the indexer's own
  report.

The data folder is `%ProgramData%\sindex` for the installed service (or the one chosen in Settings):

| File | Purpose |
|---|---|
| `config.toml` | settings (roots, exclusions, throttling, web port/token); see [how it is edited](docs/usage.md#settings-page) |
| `index.db` | SQLite FTS5 index |
| `logs\` | `service.log`, `indexer.log` (with a `progress: N files indexed, M files in queue` line after every 1000 files), `indexer-stderr.log` |
| `status.json`, `paused`, `requests\`, `settings-requests\` | control files the web UI and CLI use to talk to the indexer and the service |

## Install the service from the Python environment

Needs an elevated prompt.

```powershell
.venv\Scripts\sindex install     # auto start (delayed), runs as LocalSystem
.venv\Scripts\sindex start
start http://127.0.0.1:8765/
```

Installing again (after an update) stops the service to replace its files and starts it again if it was running; a
service that was stopped stays stopped unless you pass `--start`.

To uninstall, run `sindex remove`. The service host is copied to `.venv\sindex-service\`, so keep the venv in place
while the service is installed.

## Build the Windows executable

```powershell
.venv\Scripts\pip install -e ".[build]"
.venv\Scripts\python packaging\build.py       # -> dist\sindex\sindex.exe (a folder of about 50 MB)
```

It is a folder, not a single file, on purpose: Windows expects a service to answer within seconds of starting, and a
one-file build unpacks itself into a temporary folder first, every time. The service starts `sindex.exe service`, which
starts the indexer as `sindex.exe indexer` and the parsing workers as further copies of `sindex.exe`; you will see
several `sindex.exe` processes.

## Releases

- **A push to any branch but `main`, and a pull request into `main`,** run `ruff` and the unit tests on Windows with
  Python 3.12 and 3.14 (`.github/workflows/tests.yml`).
- **A push to `main`,** including a merged pull request, runs the same checks, builds the executable and publishes the
  release `v<version>` with `sindex-windows-x64.zip` and its `.sha256` (`.github/workflows/release.yml`). The version
  comes from `pyproject.toml`. If that version is released already, nothing is published.

## Register the service by hand

**If the self-install does not work** (for example, a policy blocks the UAC prompt), copy the folder to
`C:\Program Files\sindex` yourself and register it from an administrator prompt:

```powershell
sc.exe create sindex binPath= "\"C:\Program Files\sindex\sindex.exe\" service" start= delayed-auto DisplayName= "sindex content indexer"
sc.exe start sindex
```
