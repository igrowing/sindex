# Speed, disk space and throttling

## Two sets of defaults

A new installation writes a `config.toml` with the faster values. The frugal values in the code apply to a key that is
missing from the file. The **Background** preset on the Settings page switches to the frugal speed settings.

| Setting | New installation | Frugal default |
|---|---|---|
| `efficiency_mode`, `background_io` | off | on |
| `cpu_rate_percent` | 0 (no cap) | 10 |
| `memory_limit_mb` | 512 | 256 |
| `duty_factor` | 0.1 | 1.0 |
| `read_mb_per_sec` | 0 (no cap) | 4 |
| `pause_on_battery` | off | on |
| `pause_when_cpu_busy_percent` | 80 | 70 |
| `recycle_after_files`, `recycle_rss_mb` | 5000, 250 | 1000, 150 |
| `commit_every_files`, `commit_every_seconds` | 1000, 120 | 200, 60 |
| `sqlite_cache_mb` | 64 | 8 |

## Time and space of the first indexing

Measured with the new-installation values on an 8-thread laptop (Intel i7-1165G7): 2,505 small text and source files,
60 MB, took 11 s and made a 53 MB index. PDF files are much slower, and laptops differ, so treat the estimates in the
[README](../README.md#how-long-and-how-much-space) as orders of magnitude.

## The speed presets

| | Background | Balanced | Fast |
|---|---|---|---|
| `efficiency_mode` | on | off | off |
| `background_io` | on | on | off |
| `duty_factor` | 1.0 | 0.5 | 0 (no rests) |
| `read_mb_per_sec` | 4 | 4 | 0 (no cap) |
| `cpu_rate_percent` | 10 | 10 | 0 (no cap) |
| `extract_workers` | 3 | 3 | one less than the CPUs, 3 to 16; together at most a quarter of the memory at 250 MB each |

*Fast* takes all of the CPU that other programs leave free. `idle_priority` stays as it is (on, unless you turned it
off), so they still go first. Measured on Ubuntu 22.04 with 8 logical CPUs (Intel i7-1165G7) and 960 PDF files of 40
pages, where parsing is nearly all of the work:

| Setting | Time | CPU of the whole machine | Peak memory |
|---|---|---|---|
| *Fast* before version 0.4.1 (3 workers, `duty_factor` 0.25, 16 MB/s) | 56 s | 32% | 257 MB |
| *Fast* now (7 workers) | 38 s | 86% | 415 MB |

The CPUs are 4 cores with 2 threads each, so twice the CPU use is not twice the speed. With small text files the
single process that writes the database sets the pace, and more workers gain little.

## Tuning how hard it is throttled

All of these are in the `[throttle]` section of `config.toml`, or under *Advanced* on the Settings page. Indexing 2,506
files on an otherwise idle 8-core machine took 2.8 s unthrottled and 22 s with the frugal defaults:

| Setting (default) | What it does | Cost |
|---|---|---|
| `efficiency_mode` (true) | does nothing on Linux. Windows "Efficiency mode" (EcoQoS): low clock speeds, efficiency cores | the biggest: about 2x slower on its own |
| `background_io` (true) | low I/O and memory priority | about 1.5x slower on its own |
| `duty_factor` (1.0) | after each 0.1 s of work, sleep this many times as long: CPU share is 1 / (1 + factor) | 1.0 is 50%, 0.5 is 67%, 0.25 is 80%. Applies to each worker on its own |
| `read_mb_per_sec` (4) | cap on file reading; only matters for large files | small. Shared by the workers |
| `cpu_rate_percent` (10) | CPU cap as a percentage of the *whole machine*, for the indexer and its workers together. Windows enforces it; on Linux and macOS (WIP) the processes add up their CPU time and rest when it is used up, so short peaks go above it | rarely binding on 8 cores, but 10% of a 4-core machine is 0.4 of one core |
| `extract_workers` (3) | processes that parse files in parallel (0 = in the indexer) | 60 PDFs and 100 other files: 45 s with 0, 35 s with 3 (one 10 s PDF at the end of the queue set the floor). Each worker takes about 50 MB of RAM |
| `idle_priority` (true) | lowest CPU priority | free on an idle machine; keep it so foreground work always wins |
| `pause_on_battery`, `pause_when_cpu_busy_percent` (true, 70) | stop entirely instead of running slowly. Only the CPU use of other programs counts, not sindex's own | none while running |

Measured through the real indexer process, same files: defaults 22 s, `duty_factor = 0.5` 16 s, plus
`efficiency_mode = false` 9 s, plus `background_io = false` 6.5 s, and additionally `duty_factor = 0.25` and
`read_mb_per_sec = 16` 3.8 s. Numbers will differ on your machine, so try one change at a time.

## SSD wear: batched writes

The numbers below compare settings; a new installation uses 1000 files, 120 s and a 64 MB cache.

The index is written in batches: one transaction spans up to 200 files (`commit_every_files`) or 60 s
(`commit_every_seconds`), and it is also committed when the indexer goes idle, pauses, recycles or stops. A file's
queue entry is removed in the same transaction as its index rows, so a crash loses at most the open batch, which is
redone from the queue. Never half a file: a commit waits until the files being parsed by the workers are complete,
and the files in flight count towards the batch size.

Bytes written by the indexer process to build a 56 MB index of 2,506 files (`C:\Python314\Lib`, measured with
`psutil` write counters, so a proxy for physical writes):

| Setting | Written |
|---|---|
| one commit per file (2 MB cache) | 330 MB |
| batches of 200 files, 2 MB cache | 159 MB |
| **default:** batches of 200 files, 8 MB cache | **146 MB** |
| 1000 files, 64 MB cache | 129 MB |

Two things matter, and both were found by measuring:

- **The batch must fit in SQLite's page cache** (`sqlite_cache_mb`, 8 MB by default; a batch is capped at about half
  that many MB of text). Otherwise dirty pages spill to the log mid-transaction and hot pages are written over and
  over. Beyond 8 MB there is little further gain.
- **No savepoint per file.** FTS5 writes a new index segment on every savepoint, which brings the small-segment
  write amplification straight back.

The floor is about twice the database size, because WAL mode writes each page once to the log and once when the log
is checkpointed into the database. Reading is unaffected. The trade-off is that a new or changed file can take up to a
minute to show up in search. The indexer's status file is rewritten at most every 10 s.

## Watching for changes on Linux

Measured on Ubuntu 22.04 (i7-1165G7) with 31,004 watched folders, nothing changing:

| | |
|---|---|
| Time until all folders are watched | 0.6 s with the folder list in the disk cache; the first time after a boot takes longer |
| Memory of the watcher process | 32 MB resident, 21 MB of it not shared with other processes |
| Kernel memory for the watches | about 3 MB, with the folders already in the cache |
| CPU and bytes written in 30 s | 0 and 0 |

Each change adds about 100 bytes to the spool file.
