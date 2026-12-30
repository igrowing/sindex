# Using sindex

Everything beyond the [quick start](../README.md): what is indexed, how search works, the settings and the command line.

## What is indexed

- **Formats:** about 165 text extensions (txt, md, csv, json, yaml, toml, ini, log, source code, ...), HTML and
  XML-family markup (xml, svg, rss, xaml, csproj, ...), docx/xlsx/pptx, odt/ods/odp, rtf, and pdf (text layer,
  including AES/RC4-encrypted PDFs that open without a password; PDFs that need one are skipped). The list is
  `text_extensions` in `config.toml` (Settings shows all of it): take out what you do not want, add your own.
  An old `extra_text_extensions` entry is merged into it. Only text between XML tags is indexed, not attribute values.
  Files are matched by extension, so extension-less files such as `README` or `Makefile` are not indexed.
- **Photos and videos (off by default):** camera make/model, GPS coordinates, the date taken, and free text
  (title, description, keywords, author) from EXIF, XMP and IPTC in jpg/jpeg/png/tiff/webp/gif/bmp and RAW
  cr2/nef/arw/dng, and from container tags in mp4/mov/m4v/mkv/webm/avi/wmv/3gp (via `pymediainfo`, which needs
  `MediaInfo.dll`; the Windows wheel bundles it). Only headers are read, never pixels or video frames. Turn it on
  with `index_media_metadata` in `config.toml`, or the *Index photo and video metadata* checkbox on the Settings
  page's *What to index* tab; like the other rules there, turning it on makes the indexer rescan, so files that
  were skipped before are picked up without a manual rebuild. The free text is searchable like any other file;
  camera, GPS, resolution, duration and date taken are filters in the *Photos & videos* section of the search
  page, which also works with no search words typed at all (browse by filter alone).
- **Languages and encodings:** it detects BOMs, UTF-8/16, cp125x, KOI8-R, cp866, ISO-8859-x, Shift-JIS, EUC-JP,
  GB18030, Big5 and EUC-KR. Search ignores accents and case: Latin accents, Greek tonos, and Hebrew/Arabic vowel
  marks don't affect matching. CJK text is indexed as bigrams.
- **Disks that come and go:** while the disk of an indexed folder is not mounted, its files stay in the index. When it is
  mounted, sindex looks for changes on it within about half a minute.
- **Change tracking:**
  - *Windows:* the NTFS USN journal. Volumes without one are rescanned periodically. Reading the journal needs
    administrator rights, which the installed service has; a console run without them rescans instead.
  - *Linux:* a small watcher process notes changes as they happen, and the indexer takes them over every
    `usn_poll_seconds` (300). When sindex starts, it looks through all folders once, because nothing was noted while it
    was off. A file that a program keeps open is read once the program closes it. Folders on network drives are
    rescanned every `rescan_hours` (24) instead.
  - *macOS (WIP):* all folders are looked through again every `rescan_hours`.

### Linux: "more than ... folders would have to be watched"

Linux limits how many folders a user can watch, and sindex uses at most three quarters of that limit. When your folders
need more, sindex rescans every `rescan_hours` instead, and *Noticing changes* in the status box of the search page says
so. Skip folders you do not need, or raise the limit and restart sindex:

```sh
echo fs.inotify.max_user_watches=524288 | sudo tee /etc/sysctl.d/60-sindex.conf
sudo sysctl --system
sindex stop; sindex start
```

## Searching

A search starts when you press Enter, or by itself `search_complete_after_s` seconds (default 1,
`[web]`; 0 = Enter only) after your last keystroke. The results come
`results_per_page` (default 50, `[web]`; 0 = all on one page) files at a time. Changing the text stops a running search, and a moving line under
the search box shows that one is running. A search has three steps, in this order of ranking:

1. the word index: every word finds the words that *start* with it (`kyo` finds `kyo` and `kyoto`, not `tokyo`; a
   trailing `*` changes nothing), accents and case ignored, ranked by relevance; instant;
2. a scan of the stored text, only for what the index cannot answer: a `*` or `?` at the start or inside a word.
   `*kyo` finds `kyo` anywhere in a word (`tokyo`, `kyoto`), `t?kyo` one letter between, `ky*to` any letters
   between. The stored text keeps its original letters, so this needs no second index and no extra disk space, but
   it reads all of it: on a 4 GB index 35-65 s when its pages are not in the disk cache, about 8 s when they are;
3. folder and file names, only if the names box is ticked.

Wildcards at the start or inside a word, **Case sensitive** and **Use RegEx** make a search slow, and the page says so
under the search box as soon as you type them. Such a search runs in the background in the server, without the 30 s
limit, and the page shows what it has found so far, every second, until it ends ("Searching… 37 files found so
far"). Editing the box stops it, and so does closing the page: the server stops a search that is not asked about
for 10 s. One slow search runs at a time; Export to CSV becomes available when it has finished.

**Sort by** (above the results) orders the list by path, file name, size or date, ascending or descending. The default,
Relevance, keeps the order of the steps above and, for two or more words, puts the files in which these words are
closest to each other first. A sort orders the files that were found, at most 2,000 (`2000+` in the summary says the
search stopped there), so with that many matches it does not reach the rest. The server keeps the files a browser tab
found for two minutes, so choosing another sort or turning a page only re-orders them (milliseconds) instead of reading
all the text again; a new search, or any change of the words or filters, searches again. The menu is part of the page address
(`sort=`), and `/api/search` takes the same values.

Below the count, a dropdown with checkboxes, **Exclude files with extension(s)** (generic choice NONE), removes
files from the found ones by extension. It lists the extensions of all found files with their counts, not just those of
the page on screen. Like a sort, this only filters the kept search, so it is instant; a new search starts again with
NONE. The choice is part of the page address (`skip_ext=md,log`; a dot stands for files without an extension, which
are only indexed when `text_extensions` lists an empty one).

**Export to CSV** (at the right end of the line with the result count) saves every file of the search on the page, not only the
page shown, in the current sort order and with the extension filters applied: at most the 2,000 files a search keeps.
The browser saves it as an ordinary download named `sindex-<what you searched>-DATE.csv` (every run of characters that
is not a letter, digit, `_` or `-` becomes one `_`, and the words are cut at 40 characters; `sindex-results-DATE.csv` when
there are no words): a browser set to ask where to save shows
its Save dialog (name and folder), the others use the Downloads folder. The columns are `path`
(the folder), `filename`, `size_bytes`, `modified` (local time) and `content` (the text shown under the file, without
the highlighting; empty for a file found by name only). The file is UTF-8 with a byte order mark, so Excel reads
non-Latin text correctly, and a name or text that starts with `=`, `+`, `-` or `@` gets a leading `'` so that a
spreadsheet cannot run it as a formula. `/api/export.csv` takes the same parameters as `/api/search`.
The button is greyed out while a search runs and when there are no results. A failed export shows its message under the
extension line until you dismiss it; `HTTP 404` there means that the running sindex is older than the page, so restart it.

Each result has **Open file** (in the app your system associates with it) and **Open folder** (in the file
manager; on Windows with the file selected). A web page cannot start programs, so both ask the sindex server to do it. The installed
Windows service runs in Windows' isolated session 0, which has no desktop, so it starts them on the desktop of the user
logged in at the console; with nobody logged in there, the request fails with a message.

Tick **Preview** (next to *Export to CSV*) and a pane opens on the right; click a result to see its file there:

- **Text, code and markdown** as written, with the search words marked and the view at the first one. A long file is
  shown in parts of 200,000 characters. *Previous* and *Next* jump from match to match, across parts too. A file that only the case, wildcard or RegEx rules tell apart is marked by
  those same rules; excluded words are not marked.
- **PDF** with its page layout (by [PDF.js](../THIRD_PARTY_NOTICES.md), which sindex serves itself), the search words
  marked and *Previous* / *Next* between them. PDF.js finds words anywhere, also inside a word, and marks nothing
  for a RegEx search. Links in a PDF are not active.
- **Images** (jpg, png, gif, webp, avif, bmp, svg) and **audio** (mp3, wav, ogg, opus, m4a, aac, flac) in the
  browser's own viewers. Sound files have no readable content for sindex, so they are found only when
  `index_all_names` is on.
- Anything else (Office documents, HEIC, TIFF, RAW, video) says that it cannot be shown; use **Open file**.

Only files that are in the index can be shown, and links or junctions put in their place are not followed. It is on
by default. On Windows, because the service reads as `LocalSystem`, anyone on this computer who can open the page can then read
whole indexed files, even those Windows would not let them open. Turn it off on the Settings page (*Search* settings,
*File preview*) or with `preview_enabled = false` in `config.toml`.

Punctuation in a word is part of the search: `kyo)` finds only text that has those four characters, and `c++` does
not find every `c`. (The word index itself throws punctuation away, so what it finds for such a word is checked
against the stored text.) To search for a `*` or `?` itself, tick Use RegEx and write `\*` or `\?`.

An exclusion (`-kyo`) drops every file with a word that starts with the term (`kyoto` too; `-*kyo` also drops
`tokyo`), and `-kyo` alone lists the files with indexed text that do not have it, newest first, without snippets (the
names box also excludes files with it in their path). Files without indexed text (binary, too big, failed) are left
out of that list, because it is not known what they contain.

Four checkboxes sit under the search box: **Also in folder- and file-names**, **Only in folder- and file-names**,
**Use RegEx** and **Case sensitive** (`sindex search --names` or `--names-only`, `--regex`, `--case` on the command
line). Names adds the folder and file names to the search. Only in names searches the folder and file names alone
(`names_only=1` in `/api/search`): it reads no stored text, so it is fast whatever the wildcards, RegEx or Case
sensitive ask for, its results have no snippet, and an exclusion alone (`-kyo`) lists every file whose path lacks the
word, also those without indexed text. The two names boxes are one choice: ticking one clears the other.
Files whose content sindex cannot read (`.doc`, `.zip`, ...) are in the names only if `index_all_names` is on
(Settings, "List the names of files that cannot be read", off by default): it stores one small row per such file
(folder number and name; no text, size or date), about 24 bytes each: 324,727 names took 7.8 MB. A scan of 305,000
files that listed 58,900 names wrote 13 MB more than one without them. Names searches scan more rows, a listed
file's size and date are read from the disk when it is shown, and a date filter leaves listed files out. A file
excluded by extension or name is never listed.
Case sensitive compares the typed letters exactly, in contents and in names (`kyo` no longer finds `KYO`);
in contents it checks the text of every file the word index found, so a very common word takes longer.
Use RegEx turns the whole query into one Python regular expression for the contents (`^` and `$` match at line
starts and ends) and, with the names box, for the full path (`D:\folder\file.txt`); case is ignored unless Case
sensitive is also ticked. A pattern is limited to 200 characters.

## Ways to open the search

On Linux and macOS (WIP): `sindex ui`, a bookmark of <http://127.0.0.1:8765/> after that, or `sindex search` in a terminal.

On Windows, `sindex install` also puts a "sindex search" shortcut to the web UI on the all-users Desktop and in the Start menu
(`sindex remove` deletes them). They open `http://<web_host>:<web_port>/` from `config.toml`; the UI is served over
plain HTTP, not HTTPS. It also wires up three more ways to reach the same search without opening that shortcut:

- **Folder and drive right-click menu:** "Search contents with sindex" on any folder, folder background or drive
  opens the web UI scoped to that folder (`sindex ui <path>` behind the scenes). On Windows 11 this classic verb
  lives under "Show more options" (or Shift+right-click) rather than the top-level menu.
- **Explorer address bar and Win+R:** typing `sindex` followed by words (for example `sindex overdue invoice`)
  opens the web UI already running that search. This works through the same "App Paths" registry mechanism that
  lets you type `notepad` or `calc`; typing an actual subcommand name (`sindex status`, `sindex install`, ...)
  still runs that subcommand instead, exactly as it would in a console.
- **Explorer search connector:** a "sindex search.searchConnector-ms" file is placed in the installing user's
  `%USERPROFILE%\Searches` folder. Opening it once adds sindex as a saved search in Explorer's navigation pane;
  typing in Explorer's search box while it is selected returns real file results (icon, preview, double-click to
  open) from `/api/search.rss`, an RSS feed generated from the same query language as the web UI's search box.

`sindex remove` undoes all three.

The service keeps its data in `%ProgramData%\sindex`, on Linux in `~/.local/share/sindex` (or the folder chosen under *Data storage* in Settings):

| File | Purpose |
|---|---|
| `config.toml` | settings (roots, exclusions, throttling, web port/token); see below for how it is edited |
| `index.db` | SQLite FTS5 index |
| `logs\` | `service.log`, `indexer.log` (with a `progress: N files indexed, M files in queue` line after every 1000 files), `indexer-stderr.log` |
| `status.json`, `paused`, `requests\`, `settings-requests\` | control files the web UI and CLI use to talk to the indexer and the service |
| `changes.spool` | Linux: names of changed files on their way to the indexer; deleted when sindex stops |

## Who can open the web UI

**On Linux and macOS (WIP)** only you can. Run `sindex ui` once: it opens the web UI in your browser and the browser keeps a
cookie, so later your bookmark is enough. Any other request is refused: another account on the computer, another
program, or a browser you have not opened this way (there you can also paste the `token` from `config.toml`). Run
`sindex ui` again if the browser forgets the cookie (after clearing its data, or 400 days). `config.toml`, the index
and the logs are readable by you only. A program that reads the search results, such as an RSS reader, has to send the
token in the `X-Sindex-Token` header.

What this does not do: protect from the administrator (`root`). And while your service is stopped, another user could
start a program of their own on the port and receive the cookie from your browser.

**On Windows** the rest of this section applies.

The index holds the text of your files, so the web UI listens on `127.0.0.1` only and no other computer can reach
it. `config.toml` is refused (and the service does not start) if `web_host` is anything but an IPv4 loopback
address, so a stray `0.0.0.0` cannot put the index on the network. Check it with
`Get-NetTCPConnection -LocalPort 8765 -State Listen`: `LocalAddress` must be `127.0.0.1`.

What this does not do: every account on this computer, and any program running under one, can still open
`http://127.0.0.1:8765/`, and the data folder is readable by whatever `%ProgramData%` allows. Pause, resume, reindex,
settings, the folder browser and the log viewer additionally need the token from `config.toml`. See the
[security model](../architecture.md#13-security-model).

## Settings page

The web UI has a **Settings** page (the gear link at the top right of the search page), in six tabs: Speed,
Schedule, What to index, Search, Health and Maintenance. One *Save changes* button stores everything changed on the first
four; a tab with a rejected value is marked and opened. Tabs with unsaved changes are marked too, and the browser
asks before you leave the page with them. It covers:

- **Speed:** the presets Background, Balanced and Fast ([measurements](performance.md#the-speed-presets)), the two pause rules, and all the other `[throttle]` values under *Advanced* (without those
  that do nothing on your system).
- **Schedule and freshness:** `schedule_windows` (for example `22:00-06:00`; the indexer pauses outside them),
  `rescan_hours` and `usn_poll_seconds`.
- **What to index:** roots and folders to skip (picked in a folder browser, with the chosen folders listed beside it;
  the browser lists folders of this computer, on Linux and macOS (WIP) starting with your home folder, the whole computer
  and the mounted disks, and needs the web token), then *Files and folders to skip anywhere* and
  *File types to skip* (side by side), the file types read as text, hidden files, and the size limits.
  The first list holds names and patterns, one per line (`exclude_globs`): a name (`node_modules`) or a pattern for
  names (`.*`, `tmp*`, `*.bak`) skips every file and folder with such a name, wherever it is; a pattern with a
  backslash, on Linux and macOS (WIP) a slash, is matched against the whole path (`*\.ssh\*`, `D:\Private\*`, `*/.ssh/*`). `*` is any text, `?` one character, and
  case is ignored. It starts with the usual cache and trash folders (`node_modules`, `__pycache__`, `venv`, ...) and
  dotfiles (`.*`). The file types list takes extensions with or without a dot, separated by spaces, commas or lines,
  and may use the wildcards too (`env pem msi*`); it starts with a few binary and key/certificate extensions
  (`exe com bin dll msi* cer pem crt`). Saving a change to these rules makes the indexer rescan, so files that are
  excluded now leave the index and files that are allowed now enter it. An old `exclude_dir_names` entry in
  `config.toml` is merged into the patterns. A separate checkbox, *Index photo and video metadata*, turns on the
  EXIF/XMP/IPTC and container-tag reading described above, with its own *Skip media files larger than* limit; it
  is one more rule that triggers a rescan when changed.
- **Search:** how long to wait after typing, results per page and *File preview*.
- **Data storage:** the data folder (settings, index, logs, request files), the size of the index, and a field to
  change the folder. *Copy the data there* stops the indexer and copies `config.toml` and the index (when it is in
  the data folder) to the new folder, which must not hold data of sindex yet; *Use the data in that folder*
  switches to data that is already there, for example an index built earlier or on another machine (it needs an
  `index.db` of this or an older version, or a `config.toml`, or both). The old folder is not touched: delete it
  yourself once the new one works. `config.toml` cannot say where its own folder is, so the choice is written to
  `data-location.txt` in the standard data folder and read at every start; it takes effect when the service is restarted,
  and indexing stays stopped until then. The folder must exist and be on a local fixed drive (SQLite's
  write-ahead log does not work on network shares). A folder given with `--data-dir` or `SINDEX_HOME` cannot be
  changed here. The index can still be kept apart from the data folder with `db_dir` in `config.toml`; the page then
  also shows the index file, the indexer refuses to start with a `db_dir` that is not a local folder and says why
  in its status, and the index folder is never indexed.

  Below it, *What takes the space* works like `du | sort -n`: the folders below the current one, biggest first,
  each counting everything below it, with its files, listed names, stored text, estimated share of the index and
  a bar. A folder name opens it, the path above leads back up; *Biggest anywhere* ranks the folders at any depth
  (a folder that only leads to one subfolder is left out, it would repeat that subfolder's numbers). The text is
  exact: the indexer records each file's text size as it stores it (`files.text_bytes`), and measures the files of
  an index from before this, a batch at a time, while it is idle. The share of the index file (word index, file
  list and the rest) is estimated as proportional to the text. *Skip…* adds the folder to *Folders to skip* after
  saying what it would remove; the indexer restarts and removes its files, and *Compact database* then makes
  the index file smaller. The section is added up when the tab is opened: on an index of 105,000 files and 227,000
  listed names in 32,000 folders it took 0.5 s for the drives or the biggest anywhere and 0.16 s inside one folder,
  with memory for the depth of the tree and the rows shown, not for every folder. `sindex du [PATH] [--top N]`
  prints the same in the terminal.
- **Indexing health:** the files that ended as error, too big, not text, cut short or empty, with their error, and a
  retry for one file or for a whole group (after raising a size limit, for example).
- **Maintenance:** rebuild everything (deletes the index, which frees its disk space at once, and starts again, so search is incomplete until it is done;
  while the disk of an indexed folder is not mounted, the index is kept and only refreshed, so that the files on that
  disk stay in it), optimize the search index, compact the database (both run when the queue is
  empty, rewrite much of the database and cannot be interrupted), and reindex a path.

The **Log** link in the status panel of the search page opens a read-only log viewer: the indexer log, the service
and web UI log, or the indexer's stderr, showing the last 64 KB to 1 MB, with a text filter, highlighted warnings and
errors, and a *Follow* switch that refreshes every 3 s. Reading a log needs the web token, because logs name the
files and folders that were indexed. (Searches are not logged.)

The page never writes `config.toml` itself: it validates the change (roots must exist, patterns and windows must be
well formed), then drops a request in `settings-requests\` and the service writes the file and restarts the indexer,
which reads the new values when it starts. A value that is out of range is refused with a message and the file stays
as it was. Every write needs the web token, like Pause and Reindex.

The service rewrites `config.toml` from a template with every key filled in, so comments you add by hand are lost;
the previous file is kept as `config.toml.bak`. Edit it by hand only while the service is stopped, or expect the
indexer to pick the change up at its next restart.

## Command line

The installed program is `"%ProgramFiles%\sindex\sindex.exe"`.

`sindex [--data-dir DIR] run | index | search | status | du [PATH] [--top N] | pause | resume | reindex PATH | install | remove | start | stop`
