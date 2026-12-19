# wizTree MCP

<p align="center">
  <a href="README.md">简体中文</a> | <strong>English</strong>
</p>

<p align="center">
<img width="50%" alt="Immagine Codex 22 ago 2026, 11_20_52" src="https://github.com/user-attachments/assets/41ac94ed-4db3-4fff-a39b-894fe73800bd" />
</p>

## How it works

wizTreeMCP is a Python **MCP** server that drives [WizTree](https://antibody-software.com/wiztree) from an LLM.
You can connect it to Claude Code, Cursor, or DeepSeek Harness and ask in natural language:
*"what's taking up space on drive C:?"*, *"find all files over 1 GB in Downloads"*,
*"how much space do videos take in this folder?"*, *"are there any python orphan dependencies that I can cleanup?"*.

**Very useful for cleaning up unused WSL, Python, Docker, and npm cache files. Use local models for better privacy.**

Modular architecture backed by [`wiztree_core/`](wiztree_core/) with [`wiztree_mcp.py`](wiztree_mcp.py) kept as the compatibility facade and entry point. Works on **Windows** only, because WizTree is a Windows application.

<img width="100%" alt="Immagine Codex 22 ago 2026, 12_10_34" src="https://github.com/user-attachments/assets/bbd35d4e-aae7-4d5d-a6b5-95a94874e674" />

WizTree has no API: it has a command line that exports a CSV of everything it has scanned. The server builds on that:

```
LLM (MCP client) --stdio--> wiztree_mcp.py --CLI--> WizTree64.exe
                                  |                      |
                                  |<-- CSV + filetypes --+
                                  |
                  fast-path CSV streaming  <--+
                  + background SQLite (.db) --+ (auto-indexed >= 25k rows)
```

A scan runs **once** and is saved as a CSV *snapshot* in the cache (together with WizTree's native `/exportfiletypes` summary CSV). Large snapshots (`>= 25,000` rows by default) automatically build a local SQLite index (`.db`) in a background daemon thread right after scan/import, so `wiztree_scan` returns immediately while queries fall back to fast-path CSV streaming until the index is ready and then drop to milliseconds.

WizTree is auto-discovered via `WIZTREE_EXE` / `WIZTREE_DIR`, portable directories, standard `Program Files` paths, Windows Registry (`Uninstall` keys, `WizTreeMFT` association, `App Paths`), `PATH`, Scoop/Chocolatey/WinGet, or an already running WizTree GUI process.

Snapshots are reused automatically: if you scanned `C:\` and then ask something about `C:\Users\me\Downloads`, the server reuses the existing snapshot instead of doing the work again.

---

## Installation

Requires Python 3.10+.

```bash
cd wiztree-mcp
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

`WizTree64.exe` is auto-discovered across portable folders, `Program Files`, Windows Registry (`Uninstall` / `WizTreeMFT` / `App Paths`), `PATH`, Scoop/Chocolatey/WinGet, and running GUI instances. If needed, set `WIZTREE_EXE` (or `WIZTREE_DIR`) explicitly.

---

## Connecting to Claude Code

One command, no JSON editing — it handles the merge:

```bash
claude mcp add wiztree --scope user -- "C:\path\to\wiztree-mcp\.venv\Scripts\python.exe" "C:\path\to\wiztree-mcp\wiztree_mcp.py"
```

`--scope` controls where the registration is stored:

| Scope | Where it applies | When to use it |
| --- | --- | --- |
| `user` | all folders | what you want almost always |
| `project` | writes a `.mcp.json` in the current folder | to share with people working on the same repo |
| `local` (default) | only you, only in this folder | quick experiments |

Verify:

```bash
claude mcp list
```

Then **exit and restart `claude`**: MCP servers connect at session startup, never hot.
Inside the session the tools are named `mcp__wiztree__wiztree_scan` and the like, but you do not need to name them: just ask *"what's using space on D:"*.

If you prefer project scope without the CLI, you can also write a `.mcp.json` by hand in the folder from which you launch `claude`, using the same structure shown below for Cursor. On the first session Claude Code asks you to approve it, because a project `.mcp.json` is not trusted automatically.

---

## Connecting to Cursor

<p align="center">
<img width="70%" alt="Gemini_Generated_Image_pzvhkrpzvhkrpzvh" src="https://github.com/user-attachments/assets/5b121bf7-047e-4dcd-a667-e50dd209ed08" />
</p>

Open Cursor MCP settings (`Settings → MCP → Add new MCP server`) or create `%USERPROFILE%\.cursor\mcp.json` manually for a global setup, or `.cursor\mcp.json` inside a project to configure it only there:

```json
{
  "mcpServers": {
    "wiztree": {
      "command": "C:\\path\\to\\wiztree-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\wiztree-mcp\\wiztree_mcp.py"],
      "env": {
        "WIZTREE_EXE": "C:\\path\\to\\WizTree64.exe"
      }
    }
  }
}
```

Point to `.venv\Scripts\python.exe`, not system `python`: that way you do not need to activate the environment and Cursor always finds the dependencies.

The file [`cursor-mcp.json`](cursor-mcp.json) provides a ready-to-edit template snippet (replace the placeholder paths with your actual installation paths).

Or let the script merge it automatically — it detects your WizTree path, keeps other configured servers, and creates a backup:

```bash
.venv\Scripts\python.exe install_mcp.py
```

Restart Cursor: in the MCP list you should see `wiztree` with 18 tools. **Agent** mode is required; MCP tools are not called in Ask mode.

---

## Connecting to DeepSeek Harness

DeepSeek Harness (`dsh`) has no `mcpServers` key: it mounts each MCP server as a **plugin instance** of `@deepseek-ai/dsh-mcp-client` in a YAML file (`cordis.patch.yml`). One plugin instance = one MCP server.

| | Claude Code / Cursor | DeepSeek Harness |
| --- | --- | --- |
| format | JSON | YAML |
| file | `mcp.json` / `.mcp.json` | `cordis.patch.yml` |
| structure | `mcpServers` object | **list** of plugins at the top level |
| one server | one entry in the object | one entry with `name: '@deepseek-ai/dsh-mcp-client'` |
| transport | implicit | explicit `transport: stdio` |

The entry to add to the list:

```yaml
- id: mcp-wiztree
  name: '@deepseek-ai/dsh-mcp-client'
  config:
    serverName: wiztree
    transport: stdio
    command: C:\path\to\wiztree-mcp\.venv\Scripts\python.exe
    args:
      - C:\path\to\wiztree-mcp\wiztree_mcp.py
    env:
      WIZTREE_EXE: C:\path\to\WizTree64.exe
      WIZTREE_MCP_CACHE: D:\Cache\wiztree-mcp
      PYTHONUTF8: '1'
    toolCallTimeoutMs: 900000
```

The file [`dsh-cordis-patch.yml`](dsh-cordis-patch.yml) provides a template snippet (replace the placeholder paths with your actual installation paths). You can also configure the server through the DeepSeek Harness GUI form (passing `env` JSON).

Where to put it: in the profile's `cordis.patch.yml`, or in the harness home one (`$DSH_HOME`, default `~/.dsh`). Layers stack in this order — profile bundle, profile `cordis.patch.yml`, harness home `cordis.patch.yml`, and finally overlays passed with `--patch`. Check the effective result with `dsh --dump-config`.

Three things that matter here:

- **`toolCallTimeoutMs: 900000`.** The default is 60000 ms (one minute). Scanning a full drive without administrator privileges takes much longer and the call would be cut off halfway.
- **Windows paths without double quotes.** In YAML, double quotes interpret escape sequences, so `"C:\Users\..."` fails to parse on `\U`. Without quotes, or with single quotes, backslashes stay literal.
- **Tool names** become `mcp__wiztree__wiztree_scan` and so on, the same convention as Claude Code.

DeepSeek Harness is in developer preview, so this format may change between releases: compare with the [official MCP documentation](https://deepseekdocs.com/en/docs/features/mcp) if anything differs.

---

## Tools (18)

| Tool | Purpose |
| --- | --- |
| `wiztree_info` | Which executable is used, version, elevation status, compat flags, SQLite threshold, active background index jobs, and cache location. Call this first when something goes wrong. |
| `wiztree_list_drives` | List of drives with capacity, used space, and free space (protected against modal dialogs and hung network shares). |
| `wiztree_scan` | Scan a drive, folder, or `.mft`/`.csv` file and create the snapshot (with native `/exportfiletypes` summary). Single-pass summary; supports `all_dates`, `all_sizes`, `mft_rec_no`, `filter_full_path`, `max_depth`. |
| `wiztree_top_files` | Largest or oldest files (`older_than_days`, `sort_by`: `size`, `allocated`, `modified`, `accessed`, `created`). |
| `wiztree_top_folders` | Largest, highest-file-count, or empty folders (`sort_by`: `size`, `allocated`, `own_size`, `files`, `folders`, `empty_only`). |
| `wiztree_folder_breakdown` | What is *inside* a folder, one level at a time, with accurate allocated/logical percentage. |
| `wiztree_file_types` | Space aggregated by extension (instant with Windows type descriptions via `/exportfiletypes` on whole snapshots). |
| `wiztree_search` | Search by glob (`*.iso`), plain word (substring match on name or full path), or regex. |
| `wiztree_duplicates` | Parallel duplicate finder with NTFS hardlink deduplication. Files `<= 128 KB` are hashed completely; larger files sample head/middle/tail 64 KB windows (or whole file with `verify="full"`). |
| `wiztree_treemap` | Generates WizTree's PNG treemap with explicit CLI flags; reuses unfiltered matching snapshots without UAC. |
| `wiztree_export_csv` | Raw CSV export with full WizTree 4.35 CLI options including `/exportfiletypes`, `/sortbyfiletypes`, `/exportdrivecapacity`. |
| `wiztree_dump_mft` | Dump an NTFS drive's raw Master File Table (`.mft`) via `/dumpmftfile` once (elevated), then query/scan/treemap offline without repeated UAC prompts. |
| `wiztree_diff` | Compare two snapshots to find growing/shrinking folders and newly added/removed files. |
| `wiztree_gui_state` | Reads open WizTree GUI windows: loaded target, selected drive, tabs, status bar. |
| `wiztree_open_gui` | Opens the WizTree window (detached stdio, optional `admin=true`) and returns immediately. |
| `wiztree_import_csv` | Registers a CSV exported from the GUI as a snapshot (never modified or deleted). |
| `wiztree_list_scans` | Cached snapshots with admin, index (`yes`/`building...`/`no`), filetypes, and filter flags. |
| `wiztree_clear_cache` | Clears cached snapshots, cancels in-flight background indexing safely, and deletes sidecar `.db`/`.filetypes.csv` files and cached treemap PNGs. |

All query tools accept `path`, `refresh`, `max_age_minutes`, `admin`, `filter`, `filter_exclude`, `timeout_seconds` and scan on their own if no valid snapshot is found: the LLM can go straight to `wiztree_top_files` without calling `wiztree_scan` first.

---

## Using the GUI and the AI together

You can keep the WizTree window open, click around, and ask questions from chat at the same time.

WizTree draws the file list in a `TVirtualDrawTree`: an *owner-drawn* control where rows do not exist as text but are painted on the fly. From outside the process they are pixels, not data. **The results you see on screen are not readable.**

What the window does expose through normal Win32 messages is **where it is pointing**, and that is enough:

```
1. WizTree window (pid 58140)
   Title           : [C:\Users\...\wiztree mcp test]  - WizTree
   Loaded target   : C:\Users\...\wiztree mcp test
   Drive selector  : <Select folder...>
   Available       : [C:] OS , [D:] Local Disk , <Select folder...>, ...
   Tabs            : File View, Tree View
```

So the flow is: click `[D:]` in the GUI → ask *"what's using space here?"* → `wiztree_gui_state` reads that the window points to `D:` → the other tools answer about `D:`. No need to type any path.

Two ways to share data with the window open:

- **Re-scan (zero friction).** The server scans on its own the target it reads from the GUI.
- **CSV handoff (instant).** In the GUI do `File > Export`, then `wiztree_import_csv`. No re-scan, and if the GUI was running as administrator you inherit the MFT scan.

Both approaches coexist: a command-line export runs cleanly while a WizTree window is open, without disturbing it.

Note: `WizTree64.exe path.csv` loads the CSV only in headless mode (with `/export` or `/treemapimagefile`). Launched without switches it does **not** open the GUI on that CSV; in the GUI the CSV is opened from the drive dropdown (`<CSV File>`).

---

## Fast scans: `admin` & offline `.mft`

On NTFS volumes WizTree reads the **MFT** directly, which is why it scans a full drive in seconds. Reading the MFT requires administrator privileges.

- **Non-elevated** process: WizTree falls back to a recursive folder scan. On `C:\` it can take several minutes; on a single folder it is still fast (~500k files in ~5 seconds).
- **`admin: true`**: the server starts WizTree elevated and waits for that process to finish before reading the export. This triggers the **Windows UAC prompt** (unless the MCP server itself is already elevated). Cancelling consent returns a readable tool error.
- **Offline `.mft` workflow**: call `wiztree_dump_mft(path="C:")` once (elevated), then pass the saved `.mft` file to `wiztree_scan`, `wiztree_treemap`, or `wiztree_export_csv` repeatedly with zero UAC prompts.

If you need fast full-drive scans often, launch your MCP client as administrator: the server inherits elevation and scans run immediately with no prompts. `wiztree_info` shows which mode you are in.

---

## Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `WIZTREE_EXE` | auto-discovery | Full path to `WizTree64.exe`. |
| `WIZTREE_DIR` | — | Folder containing the executable, alternative to `WIZTREE_EXE`. |
| `WIZTREE_MCP_CACHE` | `%LOCALAPPDATA%\wiztree-mcp` | Where CSV snapshots, SQLite indexes, and treemaps are stored (recommended to move off C: if space is tight). |
| `WIZTREE_MCP_MAX_SCANS` | `12` | How many snapshots to keep before deleting the oldest. |
| `WIZTREE_MCP_MAX_TREEMAPS` | `20` | How many cached `treemap-*.png` files to retain. |
| `WIZTREE_MCP_SQLITE_THRESHOLD` | `25000` | Row count threshold for building a SQLite query index in the background daemon thread. |

---

## Tests

Unit & launch regression tests (no UAC prompt or real scan):

```bash
.venv\Scripts\python.exe -m unittest test_launch.py test_unit.py -v
```

End-to-end stdio smoke test:

```bash
.venv\Scripts\python.exe test_smoke.py
```

Starts the server over stdio exactly as an MCP client does, auto-discovers WizTree, creates a test tree (with spaces and commas in names), and exercises all 18 tools end-to-end.

To try it on real data:

```bash
.venv\Scripts\python.exe test_manual.py "C:\Users\me\AppData\Local"
```

---

## Implementation details that may save you time

Field notes discovered while working with the WizTree 4.32–4.35 CLI:

- **CSV headers are localized.** In Chinese the first column is `文件名称`, in Italian `Nome file`. The first 7 columns are always in the same order, while optional ones (`DRIVECAPACITY`, `CREATEDDATE`, `MFTRECNO`, …) keep stable uppercase ASCII names. The parser keys on position for the first 7 columns and on name for the rest.
- **No quotes inside arguments.** Passing `/export="C:\out.csv"` from `subprocess` makes WizTree open an invisible modal error window and hang forever. Values must be passed bare (`/export=C:\out.csv`) so Python quotes each argv entry for `CreateProcess`.
- **Trailing dot on extension-less files.** WizTree 4.32 exports extension-less files as `payload.`, while WizTree 4.35 exports `payload`. The parser handles both cleanly.
- **WizTree can re-read its own CSV and MFT exports.** Passing an exported `.csv` or `.mft` as the scan target works: that is how treemaps are rendered from snapshots and how offline `.mft` analysis works without touching the disk or triggering UAC.
- **Nonexistent path = exit code 0 and no file.** Always check that the output file exists (and check timeout / exit code first so partial files are never cached).
- **Global mutex (`WizTreeMutex`).** CLI invocations are serialized with a lock.
- **Duplicate finder is GUI-only.** No CLI switch reaches WizTree's built-in duplicate finder. `wiztree_duplicates` therefore groups candidates by size from the snapshot, deduplicates NTFS hardlinks via `os.stat` `(st_dev, st_ino)`, and hashes only same-size files in parallel.
- **`/exportlimit=N`** truncates the export to N rows *in traversal order*, not a global top-N. Ranking is therefore done inside `wiztree-mcp` via streaming heaps or SQLite indexes.
- **`/sortby` values:** `0` file name, `1` size desc, `2` allocated desc, `3` modification date desc.
- **AppCompat `RUNASADMIN` compat layer.** If Windows sets `~ RUNASADMIN` on `WizTree64.exe`, non-admin `CreateProcess` raises `WinError 740`. The server automatically retries non-admin launches with `__COMPAT_LAYER=RunAsInvoker`.
- **Non-admin `MFTRECNO` values are synthetic.** Hardlink deduplication uses `os.stat` `(st_dev, st_ino)` rather than trusting `MFTRECNO` on non-elevated scans.
- **Filter syntax.** WizTree's `/filter` accepts wildcards, `|` (OR), space (AND), and size filters like `>100m` or `a>100m` (allocated).

---

## Credits & License

MIT. Originally created by [AlessandroBonomo28/wiztree-mcp](https://github.com/AlessandroBonomo28/wiztree-mcp). WizTree is software by [Antibody Software](https://antibody-software.com/wiztree), distributed under its own license: this project only invokes its command line.
