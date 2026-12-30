# sindex

Search **inside** your files on Windows 11 and Linux, from your browser. sindex indexes the text of your documents in the
background and keeps everything on your computer.

![Searching for "invoice": results on the left, the chosen file with its matches on the right](docs/images/search.png)

## Install

### Windows

You do not need Python or anything else.

1. Download **[sindex-windows-x64.zip](https://github.com/igrowing/sindex/releases/latest/download/sindex-windows-x64.zip)**.
2. Extract it (right-click, *Extract All*).
3. In the extracted `sindex` folder, double-click **`sindex.exe`** and accept the administrator prompt. The program is
   not code-signed, so Windows may warn you first: choose *More info*, then *Run anyway*.

That installs sindex as a Windows service that starts with the computer, and puts a **sindex search** shortcut on the
Desktop and in the Start menu. You can delete the download afterwards.

### Linux

For Ubuntu 22.04 or later; Fedora and openSUSE should work but are not tested yet. Run this in a terminal, without
`sudo`:

```sh
curl -LsSf https://raw.githubusercontent.com/igrowing/sindex/main/install.sh | sh
```

[The script](install.sh) installs [uv](https://docs.astral.sh/uv/) if you do not have it (uv brings the right Python),
then the latest release of sindex, starts its service and opens the search page.

The service belongs to you alone and starts when you log in. It indexes **your home folder**; choose other folders in
**Settings**, **What to index**. Later, a bookmark of <http://127.0.0.1:8765/> opens the search page; in another
browser run `sindex ui` once. If the terminal does not find `sindex`, open a new one.

## The first run

- sindex starts indexing straight away: **all fixed drives** on Windows (removable drives are left out), your home
  folder on Linux.
- You can search while it works. The top of the search page shows how many files are done and how many wait.
- To index only some folders, or to skip some, open **Settings** (top right), then **What to index**.
- The first indexing runs at full speed, so expect noticeable CPU use. You can change that, see below.

### How long, and how much space

Rough figures for a recent laptop with the settings of a new installation; yours will differ.

| Your files | First indexing | Index size |
|---|---|---|
| 10,000 text or source files | about 1 minute | about 200 MB |
| 100,000 text or source files | 10 to 15 minutes | about 2 GB |
| 1,000 PDF files | about 10 minutes, more for long ones | depends on their text, usually far less than the files |

The program takes 50 MB (the download is 25 MB). Keep **at least 5 GB free** on the system drive if you index a whole
computer. The index is in `%ProgramData%\sindex` (Linux: `~/.local/share/sindex`); you can move it in **Settings**.

### Fast results or low CPU use

You decide how much CPU sindex may use: faster indexing costs more CPU. The goal of *sindex* is **do not slow down your computer**.

**Recommended:** leave the settings as they are for the first run, so that it finishes soon. It has hardly any speed limits,
so plug in a laptop. When the top of the search page shows no more files waiting, switch to **Balanced**:

1. Open **Settings** (top right of the search page).
2. On the **Speed** tab, select **Balanced**.
3. Press **Save changes**. The indexer restarts and nothing is lost.

From then on sindex uses at most 10% of the CPU and still picks up new and changed files. **Background** on the same
tab is gentler still, and **Pause on battery** stops indexing while a laptop is unplugged.

## Search

Open the **sindex search** shortcut, or go to <http://127.0.0.1:8765/>.

| Type | Finds |
|---|---|
| `invoice overdue` | files with both words (also `invoices`: a word matches the start of words) |
| `"total due"` | that exact phrase |
| `invoice OR receipt` | either word |
| `invoice -draft` | `invoice` without `draft` |
| `*voice` | `voice` anywhere in a word (slower) |

The boxes under the search field also search folder and file names, match upper and lower case, or take a regular
expression. Tick **Preview** to read a result beside the list.

You can also right-click a folder and choose **Search contents with sindex** (on Windows 11 under *Show more options*),
or type `sindex overdue invoice` after <kbd>Win</kbd>+<kbd>R</kbd>.

## What it can search

- **Text:** txt, Markdown, CSV, JSON, YAML, logs, source code, HTML, XML and about 165 extensions in all
- **Documents:** PDF, Word, Excel, PowerPoint (`docx`, `xlsx`, `pptx`), OpenDocument, RTF
- **Photo and video details** such as camera, place and date (off by default, turn on in *What to index*)
- **Many languages**, ignoring accents and case

Not searched inside: scanned pages (there is no OCR), old `.doc`/`.xls`/`.ppt`, archives, PDFs that need a password,
and files without an extension.

## Privacy and safety

Nothing leaves your computer, and other computers cannot reach the search page. See the
[privacy policy](PRIVACY_POLICY.md).

> **On a shared Windows computer** (on Linux only you can open the search page): every account on it can search the index, and the file preview lets them read indexed
> files that Windows would not let them open. To stop the reading of whole files, turn off **Settings**, **Search**,
> **File preview**. Search results still show pieces of text, so do not install sindex where accounts must not see each other's
> files.

## Update or uninstall

### Windows

- **Update:** download the new zip and run its `sindex.exe` the same way. Settings and index stay.
- **Uninstall:** in an administrator prompt run `"%ProgramFiles%\sindex\sindex.exe" remove`, then delete
  `%ProgramFiles%\sindex`. Delete `%ProgramData%\sindex` too to remove the index and settings.

### Linux

- **Update:** run the same command as for the installation. It restarts the service; settings and index stay.

  ```sh
  curl -LsSf https://raw.githubusercontent.com/igrowing/sindex/main/install.sh | sh
  ```

- **Uninstall:** run `sindex remove`, then `uv tool uninstall sindex`. Delete `~/.local/share/sindex` too to remove the
  index and settings.

## If something is wrong

| Problem | What to do |
|---|---|
| A file is not found | Wait for the queue to empty (a change can take a few minutes to show). Check its type above, and **Settings**, **Health** for files that failed or were too big. |
| The page does not open | Windows: in an administrator prompt run `"%ProgramFiles%\sindex\sindex.exe" start`. Linux: run `sindex start`, then `sindex ui`. |
| The computer is slow or the fan runs | Choose **Settings**, **Speed**, **Background**, or set a **Schedule**. |
| The index is too big | **Settings**, **What to index**, *What takes the space*; skip folders you do not need, then compact the database. |
| Something else | Open the **Log** link in the status panel and [report an issue](https://github.com/igrowing/sindex/issues). |

## More

- Advanced guide on [Using sindex](docs/usage.md): search details, all settings, command line
- [Speed, disk space and throttling](docs/performance.md) concerns answered and explained
- [Developing sindex](CONTRIBUTING.md): run from source, test, build
- [Architecture](architecture.md)
- [License](LICENSE) and [third-party notices](THIRD_PARTY_NOTICES.md)
