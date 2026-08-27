# Claude Code Migration Tool

A graphical desktop tool for migrating [Claude Code](https://docs.anthropic.com/en/docs/claude-code)
state from one machine to another — sessions, project memory, global config,
the desktop app's session index, and (optionally) the related project working
directories. The goal is a **transparent** migration: after running it, Claude
Code on the receiving machine shows your sessions exactly like the original.

```
┌─────────────────────────────────────────────────────────────────┐
│  Claude Code Migration Dashboard                          [_ □ ✕] │
├──────────────────────────┬──────────────────────────────────────┤
│ Projects (12)            │ Details                              │
│  └─ Options  4 sessions  │   Path:  /Users/.../Options          │
│      ├─ 💬 session ...   │   cwd:   /Users/.../Options          │
│      ├─ 💬 session ...   │   Size:  1.1 MB                      │
│      ├─ 📝 memory (2)    │                                      │
│      └─ 🗂  Working dir  │ Destination (SSH)                    │
│ Session Environments     │   Host [________] User [____] Port 22│
│ Global Config            │   ● Key-based  ○ Password            │
│ Skills / Plugins / ...   │   Key [~/.ssh/id_ed25519]            │
│                          │   [Test connection]  ✓ connected      │
│ Selected: 5.0 MB         │                                      │
│ ████████░░░░░░  40%      │            [ ▶ Start Migration ]     │
└──────────────────────────┴──────────────────────────────────────┘
```

---

## Table of Contents

- [What it migrates (the three layers)](#what-it-migrates-the-three-layers)
- [Requirements](#requirements)
- [Installation & setup](#installation--setup)
- [Quick start (HOW-TO)](#quick-start-how-to)
- [The two machines: source and destination](#the-two-machines-source-and-destination)
- [SSH authentication](#ssh-authentication)
- [How rsync is used](#how-rsync-is-used)
- [When usernames differ (path rewriting)](#when-usernames-differ-path-rewriting)
- [.claude.json merge semantics](#claudejson-merge-semantics)
- [Conflicts](#conflicts)
- [Dry runs](#dry-runs)
- [Manifests and logs](#manifests-and-logs)
- [Constraints & limitations](#constraints--limitations)
- [Platform support](#platform-support)
- [How it works (architecture)](#how-it-works-architecture)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [License](#license)

---

## What it migrates (the three layers)

Claude Code stores state in **three** separate locations. A complete,
transparent migration must handle all three. This tool does.

| Layer | What lives here | Location | How the tool handles it |
|:---:|---|---|---|
| **1. CLI transcripts** | Session transcripts (`.jsonl`), subagent transcripts, tool-result artifacts, project memory (`memory/*.md`) | `~/.claude/projects/<encoded-path>/` | Copied as a unit per session. Each session's transcript + its sidecar dir + its project memory travel together so `--resume` and project memory behave identically. |
| **2. Global config** | Per-project settings & history, MCP server definitions, account/feature flags | `~/.claude.json` | **Deep-merged** into the destination's existing `.claude.json`. The destination keeps its own account, `userID`, `machineID`, feature flags, and model caches; it only gains the migrated projects' entries and any new MCP servers. Never clobbered. |
| **3. Desktop app index** | Session manifests (title, `cwd`, timestamps, model) that the **Claude desktop app** reads to populate its "Code" tab UI | `~/Library/Application Support/Claude/claude-code-sessions/<org>/<workspace>/local_*.json` | Each manifest is correlated to a CLI session by `cliSessionId`. When you select a CLI session, its correlated desktop manifest is **auto-selected** (but you can uncheck it). Without this layer, sessions exist on disk but never appear in the desktop app. |

**Optional:** each project's **working directory** (the actual code, docs,
etc.) is shown as a *suggested* node — off by default, with reconstructible
artifacts (`.venv/`, `node_modules/`, `.git/`, `__pycache__/`, `*.pyc`, etc.)
filtered out.

---

## Requirements

### Source machine (where Claude Code currently runs)

- **macOS** or **Linux** (Windows is not yet supported — see [Platform support](#platform-support))
- **Python 3.9+** on the system `PATH`, with the standard-library `venv`
  module available (only used to bootstrap the venv; the tool runs
  inside its own isolated venv afterward, so your system Python stays
  clean). On Debian/Ubuntu this is a separate package:
  `sudo apt install python3-venv`.
- **`rsync`** — used for key-authenticated transfers. macOS ships rsync
  2.6.9 (the tool auto-detects this and adapts); `brew install rsync`
  upgrades to 3.x if you want faster/better transfers.
- **`ssh`** (OpenSSH) — for key-based transfers and connection testing
- **Claude Code** installed (so that `~/.claude/`, `~/.claude.json`, and
  the desktop app session index exist)

### Destination machine (where you want sessions to appear)

- **macOS** or **Linux**
- **`rsync`** installed (for key-auth transfers) — `brew install rsync`
  / `apt install rsync`
- **`python3`** on the destination (only needed if you want to *run the
  tool from* the destination; for a one-way push you don't need it there)
- **Claude Code** installed (so the migrated files land where Claude
  looks for them)
- **SSH server reachable** from the source (port 22 open, or your custom
  port)

### Network

- The source must be able to reach the destination over SSH
- For large working directories, bandwidth matters — a session-only
  migration is typically a few MB; a full project with assets can be GBs

---

## Installation & setup

There is **no build step** and **no system-level install**. The tool is a
single self-contained Python file.

### Option A — Run directly (recommended)

If you already have `claude_migrate.py` (downloaded, copied, or checked
out some other way), just run it:

```bash
python3 claude_migrate.py
```

Getting it from the repo instead:

```bash
git clone https://github.com/ignacioruiz/claude-code-migrate.git
cd claude-code-migrate
python3 claude_migrate.py
```

On first launch, the tool:
1. Creates an isolated venv at `~/.claude-migrate-venv`
2. Installs `PySide6` and `paramiko` into it (see
   [`requirements.txt`](requirements.txt))
3. Re-launches itself from inside that venv

This keeps your system Python untouched. Subsequent launches are instant
(the venv already exists).

### Option B — Manual venv (for development)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python claude_migrate.py
```

### Verify it works

```bash
python3 -m py_compile claude_migrate.py   # syntax check
python3 claude_migrate.py                  # should open the dashboard
```

---

## Quick start (HOW-TO)

1. **Launch the tool** on the **source** machine:
   ```bash
   python3 claude_migrate.py
   ```
   First launch takes ~30-60 seconds while it creates an isolated venv
   and installs its dependencies (one-time cost — see
   [Installation & setup](#installation--setup)).
2. **Pick what to migrate** in the left-hand tree. Expand a project to see
   its sessions (with first-prompt previews, dates, sizes), memory files,
   and the suggested working directory. Check the boxes.
   - Quick buttons: `Select all sessions`, `Deselect all`,
     `Configs only`, `All workdirs`.
   - The **transfer meter** at the bottom-left shows selected size live.
3. **Fill in the destination panel** (right side):
   - **Host** — destination IP or hostname
   - **User** — SSH username on the destination
   - **Port** — 22 (or custom)
   - **Dest `~/.claude`** — where Claude Code's state lives on the
     destination. Leave this as `~/.claude` unless the destination uses
     a non-standard location.
   - **Auth** — choose Key-based or Password (see
     [SSH authentication](#ssh-authentication))
4. **Click `Test connection`** — runs a harmless `echo` and reports the
   destination platform and `$HOME`. Green ✓ = good.
5. **(Optional) Advanced panel:**
   - Edit the **exclude filter** (applies to working directories only)
   - Toggle **Rewrite paths if usernames differ** (see
     [Path rewriting](#when-usernames-differ-path-rewriting))
   - Check **Dry-run** for a no-changes rehearsal (recommended for a
     first pass)
6. **Click `Start Migration`**. Confirm in the dialog, then watch the Log
   tab fill with rsync output and the progress bar move.
7. **On the destination (macOS only)**, fully quit and reopen Claude —
   the desktop app caches its session index in memory:
   ```bash
   osascript -e 'quit app "Claude"'   # macOS
   open -a Claude
   ```
   Your migrated sessions now appear in the Code tab. Linux has no
   desktop-app session index, so Layer 3 doesn't apply there and
   there's nothing to restart.

---

## The two machines: source and destination

The tool runs **on the source** and **pushes to** the destination. It is not
a "pull" tool. The roles:

### Source machine (runs the tool)

- Has the Claude Code sessions you want to migrate
- `~/.claude/`, `~/.claude.json`, and
  `~/Library/Application Support/Claude/claude-code-sessions/` are read
- Must have outbound SSH access to the destination
- Must have `rsync` and `ssh` on PATH (for key-auth transfers)

### Destination machine (receives the migration)

- Has Claude Code installed (so the file layout matches)
- Receives files into its own `~/.claude/`, `~/.claude.json` (merged), and
  `~/Library/Application Support/Claude/claude-code-sessions/`
- Must have an SSH server reachable from the source
- After migration: quit & reopen Claude so it re-reads the session index

> **Tip:** you can migrate *to yourself* (e.g., to a new Mac) by running the
> tool on the old machine and pointing it at the new machine's IP/hostname.

---

## SSH authentication

The tool supports two SSH auth modes. Pick one in the destination panel.

### Key-based (recommended, uses rsync)

- Fastest path — transfers go through `rsync -e ssh`
- **Already have an SSH key?** The tool's Key field defaults to
  `~/.ssh/id_ed25519`. If that (or another key you already use) is
  authorized on the destination, just copy it over and leave the GUI's
  Key field as-is (or point it at whichever key you used):
  ```bash
  ssh-copy-id user@destination-host
  ```
- **Prefer a dedicated key just for migrations?** Generate one and point
  the GUI at it instead:
  ```bash
  ssh-keygen -t ed25519 -C "migration" -f ~/.ssh/cc_migrate_key -N ""
  ssh-copy-id -i ~/.ssh/cc_migrate_key.pub user@destination-host
  ```
  Then in the tool, select **Key-based** and change the Key field to
  `~/.ssh/cc_migrate_key`.
- **Non-default key name**, either way, load it into ssh-agent so plain
  `ssh` finds it too:
  ```bash
  ssh-add ~/.ssh/cc_migrate_key
  ```
- The tool uses `StrictHostKeyChecking=accept-new`, so the first
  connection auto-accepts the destination's host key (mismatches are
  still rejected for security)

### Password-based (uses paramiko SFTP)

- No key setup needed — enter the password in the GUI
- Transfers go through **paramiko SFTP** (not rsync), because `rsync`
  uses `ssh -o BatchMode=yes` which cannot do interactive password auth
- The password is held **only in process memory** — it is never written
  to logs, the manifest, process arguments (`ps`/argv), or any file
- Slightly slower than rsync for very large trees, but bulletproof and
  zero-setup

### Test before you migrate

Always click **`Test connection`** first. It runs
`ssh … 'echo __CCM_OK__; uname -s; echo $HOME'` and reports success plus
the destination platform and home directory. If it fails, fix auth before
starting a migration.

---

## How rsync is used

`rsync` is the transfer engine for **key-based** auth (password auth uses
paramiko SFTP instead — see above). Two distinct modes:

### `.claude` state (sessions, memory, configs, aux)

Uses `rsync --files-from` with a curated list of relative paths under
`~/.claude/`:

```bash
rsync -a -r -v -z --partial --progress \
      --files-from /tmp/ccm_files_XXXX.txt \
      -e 'ssh -o BatchMode=yes -o ConnectTimeout=20 \
             -o StrictHostKeyChecking=accept-new -i ~/.ssh/KEY' \
      ~/.claude/ \
      user@host:~/.claude/
```

- `--files-from` ensures only the **selected** paths transfer (not the
  whole `.claude` tree)
- `-a -r` preserves perms/times and recurses into selected directories
  (e.g., a session's sidecar dir, or a project's `memory/` folder)
- `.claude.json` is **not** transferred by rsync — it's deep-merged
  separately (see below)

### Working directories (optional)

Each selected working directory transfers separately, with the exclude
filter applied:

```bash
rsync -a --partial --progress \
      --exclude .venv/ --exclude node_modules/ --exclude .git/ \
      --exclude __pycache__/ --exclude '*.pyc' --exclude .DS_Store ... \
      -e 'ssh ...' \
      /Users/you/Projects/myapp/ \
      user@host:/Users/you/Projects/myapp/
```

- The trailing slash on the source means "copy contents into the dest
  dir" (rsync semantics)
- Excludes are editable in the Advanced panel

### rsync version compatibility

macOS ships **rsync 2.6.9** (from 2006), which lacks `--info=progress2`.
The tool auto-detects the version and falls back from
`--info=progress2` (rsync 3.1+) to `--progress` (rsync 2.x). To get the
modern rsync on macOS: `brew install rsync`.

### Same-machine transfers

Entering `localhost` as the destination Host makes the rsync step copy
files directly instead of wrapping them in `-e ssh` — handy when
migrating between two local accounts on the same Mac. This only affects
the bulk file copy: **Test connection** and the `.claude.json`
merge/rewrite steps still connect over real SSH, so Remote Login (or an
SSH server) needs to be enabled locally even for a same-machine run.

---

## When usernames differ (path rewriting)

Claude Code encodes each project's absolute path into its folder name
(`/Users/alice/Projects/x` → `-Users-alice-Projects-x`) and stores the
plaintext path as a key in `~/.claude.json`. If the destination username
differs from the source, sessions won't resolve unless these paths are
rewritten.

When the tool detects `source_user != dest_user` (and the **Rewrite paths**
checkbox is on), it:

1. **Shows a warning modal** explaining this is the riskier mode
2. After transfer, on the destination:
   - **Renames** encoded project folders:
     `-Users-alice-...` → `-Users-bob-...`
   - **Rewrites keys** in `.claude.json`:
     `/Users/alice/Projects/x` → `/Users/bob/Projects/x`
   - **Rewrites `cwd` fields** inside each migrated `.jsonl` transcript
     (streaming line-edit, never loads the whole file)
   - **Rewrites `cwd`/`originCwd`** in migrated desktop manifests
3. Logs every rewrite to the manifest

The rewrite operates on the **home-path prefix** (`/Users/alice` →
`/Users/bob`), so path segments containing hyphens (like
`odoo-19.0.post20260624`) are preserved correctly.

> If a rewrite goes wrong, you can re-run the migration with matching
> usernames (the warning dialog explains this).

---

## .claude.json merge semantics

`~/.claude.json` is **deep-merged**, never overwritten. For each
**selected** project:

- The project's entry is merged into the destination's `projects` map
- Session history lists are **unioned and de-duplicated** (by session ID +
  timestamp)
- Any keys present in the source but missing in the destination are
  carried over

Additionally:

- **`mcpServers`** are unioned (new servers from the source are added;
  existing destination servers are preserved)

**Everything else** in the destination's `.claude.json` is left untouched:
`oauthAccount`, `userID`, `machineID`, `cachedGrowthBookFeatures`,
`*MigrationComplete` flags, model caches, etc. The destination keeps its
own identity; it only gains the migrated projects.

Before writing, the destination's `.claude.json` is backed up to
`.claude.json.bak.<timestamp>`.

---

## Conflicts

If a file already exists on the destination, the tool asks you per-file:

```
┌─ Conflict — file already exists on destination ──────┐
│ A file with the same name already exists on the      │
│ destination.                                         │
│                                                      │
│ Source:      /Users/.../session.jsonl                │
│ Destination: /Users/.../session.jsonl                │
│                                                      │
│ What do you want to do?                              │
│ [Overwrite] [Skip] [Backup & overwrite] [Cancel run]│
│ ☐ Apply this answer to all remaining conflicts       │
└──────────────────────────────────────────────────────┘
```

- **Overwrite** — replace the destination file
- **Skip** — leave the destination file as-is
- **Backup & overwrite** — copy the destination file to
  `*.bak.<timestamp>`, then replace (nothing is ever destroyed)
- **Cancel run** — abort
- **Apply to all remaining** — use the same answer for the rest of the
  run without prompting

---

## Dry runs

Check **Dry-run** in the Advanced panel for a no-changes rehearsal. The
tool will:

- Run rsync with `--dry-run` (lists what *would* transfer, writes nothing)
- Log what *would* be merged into `.claude.json`
- Skip the actual manifest copy and path rewrites
- Show **Verification: 0/N** (expected — nothing landed)

Dry-run is recommended for a first pass to confirm your selection and
connectivity before committing.

---

## Manifests and logs

Every run writes an audit trail to `~/.claude-migrate-<timestamp>/`:

| File | Contents |
|---|---|
| `manifest.json` | Full record: source/dest paths, selection (every path, workdir, project key, desktop manifest), excludes, conflict decisions, path rewrites, verification results |
| `run.log` | Verbatim timestamped log of every rsync command, transfer, merge, and verify step |

These enable **audit** and **retry/resume**. The GUI also shows the
manifest live in its **Manifest** tab.

> Passwords are never written to either file (masked as `***` where they'd
> otherwise appear).

---

## Constraints & limitations

- **Not a code-deployment tool.** It migrates Claude Code's *session
  state*, not your applications. Working directories are optional and
  filtered (no `.git/`, `.venv/`, `node_modules/`).
- **One-way push.** The source runs the tool and pushes to the
  destination. There's no "pull from source" mode.
- **rsync required for key auth.** Password auth uses paramiko SFTP and
  needs no rsync, but is slower for large trees.
- **macOS rsync is old (2.6.9).** Works, but `brew install rsync` gets
  you 3.x with better progress and performance.
- **Desktop app must be restarted** on the destination after migration —
  it caches the session index in memory. (`Cmd+Q`, not just close.)
- **Same Claude account on both machines** is assumed for Layer 3 (the
  desktop app session index is keyed by org/workspace IDs tied to your
  account). The org/workspace path is auto-detected.
- **Path rewriting when usernames differ** is the riskier mode. If
  sessions don't resolve after a rewrite, re-run with matching usernames.
- **No incremental sync.** Each run is a full transfer of the selection.
  Re-runs will re-transfer unless you Skip conflicts.

---

## Platform support

| Platform | Status |
|---|---|
| **macOS** | ✅ Fully supported (source & destination) |
| **Linux** | ✅ Fully supported (source & destination) |
| **Windows** | ❌ Not yet supported — run under [WSL](https://learn.microsoft.com/en-us/windows/wsl/) (Ubuntu). Native Windows support is planned for a future iteration. |

The `~/.claude/` layout and `~/.claude.json` structure are identical on
macOS and Linux. The only platform-specific path is the desktop app
session index (`~/Library/Application Support/Claude/...` on macOS); on
Linux the tool gracefully skips Layer 3 if that path doesn't exist.

---

## How it works (architecture)

The tool is a single file (`claude_migrate.py`, ~1900 lines) with seven
sections:

1. **Bootstrap** — platform guard, venv creation, PySide6+paramiko
   install, self-relaunch
2. **Inventory engine** — scans `~/.claude/`, `~/.claude.json`, and the
   desktop session index; correlates desktop manifests to CLI sessions via
   `cliSessionId`; builds a tree of selectable items
3. **SSH/rsync helpers** — wraps paramiko (password) and ssh subprocess
   (key) behind one `SSHConnection` API; includes SFTP bulk transfer
4. **Path rewriting + `.claude.json` deep-merge** — runs on the
   destination after transfer
5. **Transfer engine** — builds rsync/SFTP commands from the selection,
   streams progress, verifies, writes manifest
6. **GUI dashboard** (PySide6) — tree with tri-state checkboxes, detail
   panel, destination/auth panel, conflict dialogs, log/manifest tabs
7. **Threading** — `engine.run()` executes on a background Python thread;
   all GUI updates marshal to the main thread via Qt signals (required by
   macOS/AppKit)

Key data-model facts (discovered during development):

- Project identity is stored redundantly: (a) encoded folder name under
  `~/.claude/projects/`, (b) plaintext keys in `~/.claude.json` →
  `projects`, (c) per-message `cwd` inside each `.jsonl`. The tool uses
  the **plaintext keys** as the source of truth (the encoded folder name
  is lossy for hyphenated path segments).
- The desktop app's session index (`claude-code-sessions/`) is a
  **separate layer** from the CLI transcripts — both must be migrated for
  sessions to appear in the Claude desktop app.

---

## Troubleshooting

**"Start Migration does nothing / button seems unresponsive"**
Check the run log at `~/.claude-migrate-<latest>/run.log` — there may be a
silent exception. Common causes: no selection, empty host field, or auth
failure.

**"Verification: 0/N" on a real (non-dry-run) migration**
The transfer failed silently. Check `run.log` for `Permission denied`
(rsync can't do password auth — switch to key-based or the tool uses SFTP)
or `rsync: connection unexpectedly closed`.

**"rsync: --info=progress2: unknown option"**
You're on macOS rsync 2.6.9. The tool should auto-detect this, but if you
see it, `brew install rsync` to upgrade to 3.x.

**Sessions don't appear in Claude desktop app after migration**
(1) Did you migrate Layer 3 (desktop manifests)? Check the 💻 node under
each session was selected. (2) Did you **fully quit** Claude.app
(`Cmd+Q`) and reopen it? The app caches the session index in memory.

**"Permission denied (publickey,password)" with rsync**
rsync uses `ssh -o BatchMode=yes` which can't do interactive password
auth. Either set up SSH keys, or select **Password** auth in the GUI
(which switches to paramiko SFTP).

**SSH key not being used**
If you generated a non-default key (e.g. `~/.ssh/cc_migrate_key`), load
it: `ssh-add ~/.ssh/cc_migrate_key`. Or point the tool's Key field at the
full path.

**Password auth not connecting**
The tool uses paramiko with `look_for_keys=False` and `allow_agent=True`.
Make sure you're entering the destination user's password (not your
source machine's). Use `Test connection` to diagnose.

**`qt.qpa.plugin: Could not load the Qt platform plugin "xcb"` (Linux)**
Fresh Linux installs often lack the system libraries Qt's `xcb` backend
needs. Install your distro's Qt6/X11 runtime packages (e.g. on
Debian/Ubuntu, `sudo apt install libxcb-cursor0` is a common missing
piece) and re-run.

**Bootstrap seems stuck, or fails partway through installing dependencies**
If `pip install` gets interrupted (network drop, disk full, Ctrl-C), the
venv at `~/.claude-migrate-venv` can be left half-built: present enough
that the tool won't recreate it, but missing PySide6/paramiko. Delete it
and let the tool rebuild from scratch:
```bash
rm -rf ~/.claude-migrate-venv
python3 claude_migrate.py
```

---

## Development

```bash
git clone https://github.com/ignacioruiz/claude-code-migrate.git
cd claude-code-migrate
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# syntax check
python3 -m py_compile claude_migrate.py

# dependency sync check (REQUIRED_PACKAGES <-> requirements.txt)
python3 tests/test_deps_sync.py

# run
python claude_migrate.py

# headless smoke test (no display needed)
QT_QPA_PLATFORM=offscreen python claude_migrate.py
```

### Keeping dependencies in sync

The runtime venv bootstrap installs `REQUIRED_PACKAGES` (defined near the
top of `claude_migrate.py`), while `requirements.txt` pins version ranges
for development/CI. The **package names in both must always match** — if
you add or remove a dependency, update both in the same change. This is
enforced mechanically by `tests/test_deps_sync.py`, which runs standalone
(`python3 tests/test_deps_sync.py`, exit code 1 on drift) or under pytest.

The tool is intentionally a single file for portability. The major
classes/functions:

| Symbol | Role |
|---|---|
| `ClaudeInventory` | Scans `~/.claude` + `.claude.json` + desktop index into a tree of `InvItem`s |
| `SSHConnection` | Unified API over paramiko (password) and ssh subprocess (key); includes `sftp_transfer` |
| `TransferEngine` | Builds and runs rsync/SFTP commands, deep-merges `.claude.json`, rewrites paths, verifies |
| `deep_merge_claude_json` | Merges selected projects + `mcpServers` into dest config |
| `rewrite_paths_on_destination` | Username-diff path rewriting (folders, keys, `cwd`) |
| `build_ui` | Constructs the PySide6 dashboard |
| `ConflictDialog` | Per-file conflict modal with "apply to all" |
| `_make_gui_bridge_classes` | Module-level Qt signal bridge for thread-safe GUI updates |

---

## License

[MIT](LICENSE) — share freely.
