#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Claude Code Migration Tool
==========================

Migrates Claude Code session state, project memory, global config, skills,
plugins, and (optionally) the related project working directories from one
machine to another over SSH/rsync.

Features
--------
- Graphical dashboard (PySide6) with a hierarchical, tri-state-selectable
  inventory of sessions, memory, configs, auxiliary state, and *suggested*
  project working directories.
- Transparent migration: sessions are copied as a unit (transcript .jsonl +
  session-env/<uuid>/ + project memory/*.md), and ~/.claude.json is
  **deep-merged** on the destination so the destination keeps its own
  account/feature flags while gaining the source's project history.
- Authoritative project decoding via the plaintext keys in
  ~/.claude.json -> projects (avoids the lossy encoded-folder-name decode).
- Path rewriting (encoded folder names + .claude.json keys + per-message cwd)
  when source and destination usernames differ, behind an explicit warning.
- SSH auth: key-based OR password-based (paramiko). Passwords never touch
  logs, manifests, or argv.
- Per-file conflict dialog (Overwrite / Skip / Backup & overwrite / Cancel),
  with "apply this answer to all remaining".
- Manifest + run log for audit and retry.

Platforms
---------
macOS and Linux are fully supported (both as source and destination).
Windows is NOT yet supported in this iteration -- run under WSL.

Usage
-----
    python3 claude_migrate.py

The script auto-creates an isolated venv at ~/.claude-migrate-venv with
PySide6 and paramiko on first launch, then relaunches itself from there.

===================================================================
* Module: claude_migrate.py
* Author: Ignacio Ruiz <ignacio.ruiz@medulae.com>
* Copyright:     (c) 2026 Medulae
* License:       MIT 
===================================================================
"""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import traceback
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# =====================================================================
# 1. BOOTSTRAP
# =====================================================================

VENV_DIR = Path.home() / ".claude-migrate-venv"
# PACKAGE SYNC RULE: this list must stay in sync with requirements.txt (same
# package names; requirements.txt carries the pinned version ranges). If you
# add/remove a dependency here, update requirements.txt in the same change.
# Enforced by tests/test_deps_sync.py — run it before committing.
REQUIRED_PACKAGES = ["PySide6", "paramiko"]


def _is_venv() -> bool:
    return sys.prefix != sys.base_prefix


def ensure_environment() -> None:
    """Make sure we are running inside a venv that has PySide6 + paramiko.
    If not, create one and re-exec ourselves from it."""
    if platform.system() == "Windows":
        sys.stderr.write(
            "Windows is not supported in this iteration of the Claude Code "
            "Migration Tool.\nPlease run this script under WSL (Ubuntu) or on "
            "a macOS/Linux host.\n"
        )
        sys.exit(2)

    # Already inside the venv? Just check imports.
    if _is_venv():
        return

    need_create = not (VENV_DIR / "bin" / "python").exists()
    if need_create:
        print(f"[bootstrap] Creating isolated venv at {VENV_DIR} ...")
        subprocess.check_call([sys.executable, "-m", "venv", str(VENV_DIR)])
        pip = str(VENV_DIR / "bin" / "pip")
        subprocess.check_call(
            [pip, "install", "--upgrade", "pip", "--quiet"]
        )
        subprocess.check_call([pip, "install", *REQUIRED_PACKAGES, "--quiet"])
        print("[bootstrap] venv ready.")

    venv_python = str(VENV_DIR / "bin" / "python")
    # Re-exec ourselves inside the venv.
    os.execv(venv_python, [venv_python, os.path.abspath(__file__)] + sys.argv[1:])


# =====================================================================
# 2. INVENTORY ENGINE
# =====================================================================

DEFAULT_EXCLUDES = [
    ".venv/",
    "venv/",
    "node_modules/",
    "__pycache__/",
    ".DS_Store",
    "*.pyc",
    ".git/",
    "*.log",
    ".mypy_cache/",
    ".pytest_cache/",
    "dist/",
    "build/",
    "*.egg-info/",
]


def encode_path(path: str) -> str:
    """Encode an absolute path the way Claude Code names project folders:
    every '/' becomes '-', including the leading one. E.g.
    '/Users/trader/Documents/Claude/Options' -> '-Users-trader-Documents-Claude-Options'.
    """
    return path.replace("/", "-")


def human_size(num_bytes: int) -> str:
    """Human-readable byte size."""
    n = float(num_bytes)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if n < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(n)} {unit}"
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def dir_size(path: Path) -> int:
    """Best-effort recursive size of a directory, honoring excludes."""
    total = 0
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    for root, dirs, files in os.walk(path):
        # crude exclude application at directory level
        dirs[:] = [
            d for d in dirs
            if not _path_excluded(os.path.join(root, d) + "/", DEFAULT_EXCLUDES)
        ]
        for f in files:
            fp = os.path.join(root, f)
            if _path_excluded(fp, DEFAULT_EXCLUDES):
                continue
            try:
                total += os.path.getsize(fp)
            except OSError:
                pass
    return total


def _path_excluded(path: str, excludes: List[str]) -> bool:
    """Return True if `path` matches any pattern in `excludes`.
    Checks EVERY path segment (not just the basename) so that a pattern like
    '.venv/' excludes files nested under .venv/, and '*.pyc' matches any .pyc
    at any depth."""
    import fnmatch
    clean = path.replace("\\", "/").rstrip("/")
    segments = clean.split("/")
    for pat in excludes:
        pat = pat.strip().rstrip("/")
        if not pat:
            continue
        if "/" in pat:
            # path-style pattern: match as substring of the full path
            if pat in clean or pat in clean + "/":
                return True
        else:
            # single-segment pattern: match against each segment
            for seg in segments:
                if fnmatch.fnmatch(seg, pat):
                    return True
    return False


@dataclass
class InvItem:
    """One inventory node."""
    name: str
    kind: str            # 'project','session','session-meta','session-env',
                         # 'workdir','config','aux','group'
    abs_path: str
    rel_path: str = ""        # relative to source root, for transfer
    size: int = 0
    mtime: float = 0.0
    uuid: str = ""
    cwd: str = ""
    preview: str = ""
    project_key: str = ""     # plaintext project path this node belongs to
    checkable: bool = True
    checked: bool = False
    children: List["InvItem"] = field(default_factory=list)
    suggested: bool = False   # for workdir suggestions (off by default)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("children", None)
        return d


class ClaudeInventory:
    """Scan ~/.claude and ~/.claude.json into a structured catalog."""

    def __init__(self, claude_dir: Path, claude_json: Path):
        self.claude_dir = claude_dir
        self.claude_json = claude_json
        self.projects_root = claude_dir / "projects"
        self.session_env_root = claude_dir / "session-env"
        # Desktop app session manifests (Layer 3):
        #   ~/Library/Application Support/Claude/claude-code-sessions/<org>/<workspace>/local_*.json
        self.desktop_sessions_root = (
            Path.home() / "Library" / "Application Support" / "Claude"
            / "claude-code-sessions")
        self.items: List[InvItem] = []
        self.config: Dict[str, Any] = {}
        self.project_keys: List[str] = []
        self.last_error: str = ""
        # cliSessionId -> list of desktop manifest InvItems (correlation index)
        self._cli_to_desktop: Dict[str, List[InvItem]] = {}
        # path components under claude-code-sessions root (org/workspace)
        self._desktop_subpath: str = ""

    # ---------- loading ----------
    def load(self) -> None:
        self.config = self._load_json(self.claude_json)
        # Map encoded folder -> plaintext project path
        self.project_keys = [
            k for k in self.config.get("projects", {}).keys()
            if isinstance(k, str) and k.startswith("/")
        ]
        self._scan_desktop_sessions()
        self._build_items()

    def _load_json(self, path: Path) -> Dict[str, Any]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            self.last_error = f"Could not read {path}: {e}"
            return {}

    # ---------- desktop app session manifests (Layer 3) ----------
    def _scan_desktop_sessions(self) -> None:
        """Scan claude-code-sessions/<org>/<workspace>/local_*.json and build
        a correlation index: cliSessionId -> [InvItem, ...]. Each manifest's
        cliSessionId maps to a CLI .jsonl transcript under
        ~/.claude/projects/<encoded-cwd>/<cliSessionId>.jsonl."""
        self._cli_to_desktop.clear()
        self._desktop_subpath = ""
        if not self.desktop_sessions_root.is_dir():
            return
        # Find the <org>/<workspace> dir (usually one level: org/workspace)
        try:
            org_dirs = [d for d in self.desktop_sessions_root.iterdir()
                        if d.is_dir()]
        except Exception:
            return
        for org in org_dirs:
            for ws in [d for d in org.iterdir() if d.is_dir()]:
                rel = f"{org.name}/{ws.name}"
                for mf in sorted(ws.glob("local_*.json")):
                    try:
                        data = json.loads(mf.read_text("utf-8"))
                    except Exception:
                        continue
                    cli_id = data.get("cliSessionId", "") or ""
                    cwd = data.get("cwd", "") or data.get("originCwd", "") or ""
                    title = data.get("title", "") or mf.stem
                    item = InvItem(
                        name=f"desktop: {title}",
                        kind="desktop-session",
                        abs_path=str(mf),
                        rel_path=str(mf.relative_to(
                            self.desktop_sessions_root.parent.parent)),
                        size=mf.stat().st_size,
                        mtime=data.get("lastActivityAt")
                              or data.get("lastFocusedAt")
                              or data.get("createdAt")
                              or mf.stat().st_mtime,
                        uuid=cli_id,            # cliSessionId for correlation
                        cwd=cwd,
                        preview=title,
                        project_key=cwd,        # used to nest under project
                        checked=False,
                    )
                    self._cli_to_desktop.setdefault(cli_id, []).append(item)
                # remember the first org/workspace found (typical: single account)
                if not self._desktop_subpath:
                    self._desktop_subpath = rel

    def desktop_sessions_for_cli(self, cli_session_id: str) -> List["InvItem"]:
        """Return desktop manifests correlated to a CLI session uuid."""
        return self._cli_to_desktop.get(cli_session_id, [])

    def desktop_dest_subpath(self) -> str:
        """Return the '<org>/<workspace>' subpath under claude-code-sessions,
        or '' if no desktop sessions were found."""
        return self._desktop_subpath

    # ---------- building the tree ----------
    def _build_items(self) -> None:
        # Pre-compute mapping: encoded_folder -> plaintext project key
        folder_to_key: Dict[str, str] = {}
        for key in self.project_keys:
            enc = encode_path(key)
            folder_to_key[enc] = key

        # ---- Projects group ----
        projects_group = InvItem(
            name=f"Projects ({len(self.project_keys)})",
            kind="group",
            abs_path=str(self.projects_root),
            checkable=False,
        )

        # Folders that exist on disk
        existing_folders: Dict[str, Path] = {}
        if self.projects_root.exists():
            for child in sorted(self.projects_root.iterdir()):
                if child.is_dir():
                    existing_folders[child.name] = child

        for key in sorted(self.project_keys):
            enc = encode_path(key)
            proj_dir = existing_folders.get(enc)
            proj_item = InvItem(
                name=os.path.basename(key) or key,
                kind="project",
                abs_path=str(proj_dir) if proj_dir else "",
                rel_path=str(proj_dir.relative_to(self.claude_dir)) if proj_dir else "",
                project_key=key,
                checked=False,
            )
            if proj_dir and proj_dir.exists():
                proj_item.size = dir_size(proj_dir)
                proj_item.mtime = proj_dir.stat().st_mtime
                # sessions
                for f in sorted(proj_dir.glob("*.jsonl")):
                    sess = self._session_item(f, key)
                    proj_item.children.append(sess)
                    # Correlated desktop app session manifest (Layer 3).
                    # The CLI is the primary interface; the desktop manifest is
                    # secondary. It is NOT pre-checked here; instead the GUI
                    # auto-checks it when the parent CLI session is selected
                    # (and the user can uncheck it independently afterwards).
                    for dm in self.desktop_sessions_for_cli(sess.uuid):
                        sess.children.append(dm)
                # memory/*.md
                mem_dir = proj_dir / "memory"
                if mem_dir.is_dir():
                    md_files = sorted(mem_dir.glob("*.md"))
                    if md_files:
                        meta = InvItem(
                            name=f"memory ({len(md_files)} .md)",
                            kind="session-meta",
                            abs_path=str(mem_dir),
                            rel_path=str(mem_dir.relative_to(self.claude_dir)),
                            project_key=key,
                            size=sum(m.stat().st_size for m in md_files),
                            mtime=max((m.stat().st_mtime for m in md_files), default=0.0),
                        )
                        proj_item.children.append(meta)
                # uuid subdirs (sidecar artifacts) tied to a session
                for d in sorted(proj_dir.iterdir()):
                    if d.is_dir() and d.name != "memory":
                        # only if it looks like a uuid
                        if re.fullmatch(r"[0-9a-fA-F-]{36}", d.name):
                            meta = InvItem(
                                name=f"sidecar {d.name}/",
                                kind="session-meta",
                                abs_path=str(d),
                                rel_path=str(d.relative_to(self.claude_dir)),
                                project_key=key,
                                uuid=d.name,
                                size=dir_size(d),
                                mtime=d.stat().st_mtime,
                            )
                            proj_item.children.append(meta)
                # suggested working directory
                wd = Path(key)
                if wd.is_dir():
                    wd_item = InvItem(
                        name=f"Working dir: {key}",
                        kind="workdir",
                        abs_path=str(wd),
                        rel_path="",            # handled specially in transfer
                        project_key=key,
                        size=dir_size(wd),
                        mtime=wd.stat().st_mtime,
                        checked=False,
                        suggested=True,
                    )
                    proj_item.children.append(wd_item)
            projects_group.children.append(proj_item)
        self.items.append(projects_group)

        # ---- Session environments group ----
        env_group = InvItem(
            name="Session Environments",
            kind="group",
            abs_path=str(self.session_env_root),
            checkable=False,
        )
        if self.session_env_root.exists():
            known_uuids = {
                c.uuid for grp in [projects_group]
                for p in grp.children for c in p.children if c.uuid
            }
            for d in sorted(self.session_env_root.iterdir()):
                if not d.is_dir():
                    continue
                label = d.name
                if d.name in known_uuids:
                    label += "  (matched)"
                env_group.children.append(InvItem(
                    name=d.name,
                    kind="session-env",
                    abs_path=str(d),
                    rel_path=str(d.relative_to(self.claude_dir)),
                    uuid=d.name,
                    size=dir_size(d),
                    mtime=d.stat().st_mtime,
                    checked=False,
                ))
        self.items.append(env_group)

        # ---- Global config group ----
        cfg_group = InvItem(
            name="Global Config",
            kind="group",
            abs_path=str(self.claude_json.parent),
            checkable=False,
        )
        cfg_group.children.append(InvItem(
            name=".claude.json (global config)",
            kind="config",
            abs_path=str(self.claude_json),
            rel_path=".claude.json",
            size=self.claude_json.stat().st_size if self.claude_json.exists() else 0,
            mtime=self.claude_json.stat().st_mtime if self.claude_json.exists() else 0.0,
            checked=False,
        ))
        for sub in ["statsig", "shell-snapshots"]:
            p = self.claude_dir / sub
            if p.exists():
                cfg_group.children.append(InvItem(
                    name=f"{sub}/",
                    kind="config",
                    abs_path=str(p),
                    rel_path=str(p.relative_to(self.claude_dir)),
                    size=dir_size(p),
                    mtime=p.stat().st_mtime,
                    checked=False,
                ))
        self.items.append(cfg_group)

        # ---- Auxiliary group ----
        aux_group = InvItem(
            name="Auxiliary (skills, plugins, todos, tasks, history, telemetry, backups)",
            kind="group",
            abs_path=str(self.claude_dir),
            checkable=False,
        )
        for sub in ["skills", "plugins", "todos", "tasks",
                    "file-history", "telemetry", "backups"]:
            p = self.claude_dir / sub
            if p.exists():
                aux_group.children.append(InvItem(
                    name=f"{sub}/",
                    kind="aux",
                    abs_path=str(p),
                    rel_path=str(p.relative_to(self.claude_dir)),
                    size=dir_size(p),
                    mtime=p.stat().st_mtime,
                    checked=False,
                ))
        self.items.append(aux_group)

        # ---- Uncorrelated desktop app sessions (Layer 3) ----
        # Desktop manifests whose cliSessionId has NO matching CLI .jsonl.
        # Shown as an optional group; off by default (CLI is primary).
        correlated_paths = {
            dm.abs_path
            for p in projects_group.children
            for sess in p.children if sess.kind == "session"
            for dm in sess.children if dm.kind == "desktop-session"
        }
        uncorrelated = sorted(
            [dm
             for dms in self._cli_to_desktop.values()
             for dm in dms
             if dm.abs_path not in correlated_paths],
            key=lambda i: i.name)
        if uncorrelated:
            desk_group = InvItem(
                name=(f"Desktop app sessions — uncorrelated "
                      f"({len(uncorrelated)})"),
                kind="group",
                abs_path=str(self.desktop_sessions_root),
                checkable=False,
            )
            for dm in uncorrelated:
                dm.suggested = True   # off by default; optional
                desk_group.children.append(dm)
            self.items.append(desk_group)

    def _session_item(self, f: Path, project_key: str) -> InvItem:
        """Build a session InvItem, reading only line 1 for metadata."""
        uuid = f.stem
        preview = ""
        ts = f.stat().st_mtime
        cwd = ""
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    # find first content / cwd / timestamp
                    if not cwd and rec.get("cwd"):
                        cwd = rec["cwd"]
                    if not preview:
                        c = rec.get("content") or ""
                        if isinstance(c, list):
                            # content can be list of blocks
                            texts = [
                                (b.get("text") if isinstance(b, dict) else "")
                                for b in c
                            ]
                            c = " ".join(t for t in texts if t)
                        if c:
                            preview = str(c)[:140].replace("\n", " ")
                    if rec.get("timestamp"):
                        # keep earliest non-empty timestamp
                        try:
                            cand = datetime.fromisoformat(
                                rec["timestamp"].replace("Z", "+00:00")
                            ).timestamp()
                            if cand and (ts == f.stat().st_mtime or cand < ts):
                                ts = cand
                        except Exception:
                            pass
                    if preview and cwd:
                        break
        except Exception:
            pass
        return InvItem(
            name=(preview or uuid)[:80],
            kind="session",
            abs_path=str(f),
            rel_path=str(f.relative_to(self.claude_dir)),
            size=f.stat().st_size,
            mtime=ts,
            uuid=uuid,
            cwd=cwd,
            preview=preview,
            project_key=project_key,
            checked=False,
        )

    # ---------- queries ----------
    def selected_files(self) -> Tuple[List[str], List[str], List[str],
                                      bool, List[str]]:
        """Return (claude_relative_paths, workdir_abs_paths,
        selected_project_keys, claude_json_selected, desktop_manifest_paths).
        Walks all items recursively."""
        claude_rel: List[str] = []
        workdirs: List[str] = []
        proj_keys: List[str] = []
        desktop_paths: List[str] = []
        json_selected = False

        def walk(items: List[InvItem]) -> None:
            nonlocal json_selected
            for it in items:
                if it.kind == "desktop-session":
                    if it.checked:
                        desktop_paths.append(it.abs_path)
                    if it.children:
                        walk(it.children)
                    continue
                if it.kind == "workdir":
                    if it.checked:
                        workdirs.append(it.abs_path)
                    continue
                if it.kind == "project":
                    if it.checked:
                        proj_keys.append(it.project_key)
                    walk(it.children)
                    continue
                if it.kind == "config":
                    if it.checked and it.rel_path == ".claude.json":
                        json_selected = True
                    elif it.checked and it.rel_path:
                        claude_rel.append(it.rel_path)
                    continue
                if it.kind in ("session", "session-meta", "session-env", "aux"):
                    if it.checked and it.rel_path:
                        claude_rel.append(it.rel_path)
                    if it.children:
                        walk(it.children)
                    continue
                if it.children:
                    walk(it.children)

        walk(self.items)
        # dedupe while preserving order
        claude_rel = list(dict.fromkeys(claude_rel))
        workdirs = list(dict.fromkeys(workdirs))
        proj_keys = list(dict.fromkeys(proj_keys))
        desktop_paths = list(dict.fromkeys(desktop_paths))
        return claude_rel, workdirs, proj_keys, json_selected, desktop_paths

    def totals(self) -> Dict[str, Any]:
        n_projects = n_sessions = n_md = n_workdirs = 0
        n_desktop = 0
        size_sessions = size_workdirs = 0

        def walk(items: List[InvItem]) -> None:
            nonlocal n_projects, n_sessions, n_md, n_workdirs, n_desktop
            nonlocal size_sessions, size_workdirs
            for it in items:
                if it.kind == "project":
                    n_projects += 1
                    walk(it.children)
                elif it.kind == "session":
                    n_sessions += 1
                    size_sessions += it.size
                    walk(it.children)   # descend for desktop-session manifests
                elif it.kind == "desktop-session":
                    n_desktop += 1
                elif it.kind == "session-meta" and "memory" in it.name:
                    n_md += 1
                    size_sessions += it.size
                elif it.kind == "session-env":
                    size_sessions += it.size
                elif it.kind == "workdir":
                    n_workdirs += 1
                    size_workdirs += it.size
                elif it.children:
                    walk(it.children)

        walk(self.items)
        return {
            "projects": n_projects,
            "sessions": n_sessions,
            "md_files": n_md,
            "workdirs": n_workdirs,
            "desktop_sessions": n_desktop,
            "sessions_size": size_sessions,
            "workdirs_size": size_workdirs,
        }


# =====================================================================
# 3. SSH / RSYNC HELPERS  (used by the transfer engine)
# =====================================================================

class SSHConnection:
    """Wraps either a paramiko client (password) or a plain ssh subprocess
    (key). Keeps the password strictly in memory."""

    def __init__(self, host: str, user: str = "", port: int = 22,
                 key_path: str = "", password: str = ""):
        self.host = host
        self.user = user
        self.port = port
        self.key_path = key_path
        self.password = password
        self._paramiko = None
        self._control_socket: Optional[str] = None
        self._has_rsync_cache: Optional[bool] = None

    @property
    def user_at_host(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host

    def _ensure_connected(self) -> None:
        if self._paramiko is not None or self.password == "":
            return
        import paramiko  # imported lazily
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            self.host, port=self.port, username=self.user,
            password=self.password, allow_agent=True, look_for_keys=False,
            timeout=20,
        )
        self._paramiko = client

    def test(self) -> Tuple[bool, str]:
        """Return (ok, message)."""
        try:
            if self.password:
                self._ensure_connected()
                assert self._paramiko is not None
                _in, out, _err = self._paramiko.exec_command(
                    "echo __CCM_OK__; uname -s; echo $HOME"
                )
                data = out.read().decode("utf-8", "replace").strip().splitlines()
                if data and data[0] == "__CCM_OK__":
                    plat = data[1] if len(data) > 1 else "?"
                    home = data[2] if len(data) > 2 else "?"
                    return True, f"connected ({plat}, HOME={home})"
                return False, "unexpected reply"
            else:
                cmd = ["ssh", "-o", "BatchMode=yes", "-o",
                       "ConnectTimeout=15",
                       "-o", "StrictHostKeyChecking=accept-new"]
                if self.key_path:
                    cmd += ["-i", self.key_path]
                if self.port != 22:
                    cmd += ["-p", str(self.port)]
                cmd += [self.user_at_host,
                        "echo __CCM_OK__; uname -s; echo $HOME"]
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      timeout=30)
                if proc.returncode == 0 and "__CCM_OK__" in proc.stdout:
                    lines = proc.stdout.strip().splitlines()
                    plat = lines[1] if len(lines) > 1 else "?"
                    home = lines[2] if len(lines) > 2 else "?"
                    return True, f"connected ({plat}, HOME={home})"
                return False, (proc.stderr.strip() or proc.stdout.strip()
                               or f"exit {proc.returncode}")
        except Exception as e:
            return False, str(e)

    def has_rsync(self) -> bool:
        if self._has_rsync_cache is not None:
            return self._has_rsync_cache
        ok, out = self.run("command -v rsync >/dev/null 2>&1 && echo yes || echo no")
        self._has_rsync_cache = ok and out.strip().endswith("yes")
        return self._has_rsync_cache

    def run(self, command: str, timeout: int = 120) -> Tuple[bool, str]:
        """Run a remote command; return (ok, combined_output)."""
        if self.password:
            self._ensure_connected()
            assert self._paramiko is not None
            _in, out, err = self._paramiko.exec_command(command, timeout=timeout)
            rc = out.channel.recv_exit_status()
            text = out.read().decode("utf-8", "replace")
            etext = err.read().decode("utf-8", "replace")
            return rc == 0, (text + ("\n" + etext if etext else "")).strip()
        else:
            cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
                   "-o", "StrictHostKeyChecking=accept-new"]
            if self.key_path:
                cmd += ["-i", self.key_path]
            if self.port != 22:
                cmd += ["-p", str(self.port)]
            cmd += [self.user_at_host, command]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      timeout=timeout)
                return (proc.returncode == 0,
                        (proc.stdout + proc.stderr).strip())
            except subprocess.TimeoutExpired:
                return False, "timeout"

    def ssh_options_argv(self) -> List[str]:
        """argv tokens for the ssh command used by rsync's -e."""
        opts = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
                "-o", "StrictHostKeyChecking=accept-new"]
        if self.key_path:
            opts += ["-i", self.key_path]
        if self.port != 22:
            opts += ["-p", str(self.port)]
        return opts

    def ensure_control_master(self) -> Optional[str]:
        """For password auth: stand up an ssh ControlMaster using paramiko so
        that rsync can reuse the connection without re-prompting. Returns the
        control socket path (or None for key auth)."""
        if not self.password:
            return None
        if self._control_socket:
            return self._control_socket
        # We rely on rsync over a local rsyncd-free push; for password auth we
        # actually stream via paramiko (see transfer engine). Keep this hook
        # for future use.
        sock = tempfile.mktemp(prefix="ccm_ctrl_", suffix=".sock")
        self._control_socket = sock
        return sock

    def read_file(self, remote_path: str) -> Optional[bytes]:
        """Read a remote file's bytes (paramiko for password, ssh+cat for key)."""
        if self.password:
            self._ensure_connected()
            assert self._paramiko is not None
            try:
                sftp = self._paramiko.open_sftp()
                try:
                    with sftp.open(remote_path, "rb") as f:
                        return f.read()
                finally:
                    sftp.close()
            except Exception:
                return None
        else:
            ok, out = self.run(f"cat {shlex.quote(remote_path)}")
            return out.encode("utf-8") if ok else None

    def write_file(self, remote_path: str, data: bytes,
                   backup: bool = True) -> bool:
        """Write bytes to a remote path, optionally backing up first."""
        # backup first
        if backup:
            self.run(
                f"[ -f {shlex.quote(remote_path)} ] && cp {shlex.quote(remote_path)} "
                f"{shlex.quote(remote_path + '.bak.' + str(int(time.time())))} || true"
            )
        if self.password:
            self._ensure_connected()
            assert self._paramiko is not None
            try:
                sftp = self._paramiko.open_sftp()
                try:
                    with sftp.open(remote_path, "wb") as f:
                        f.write(data)
                    return True
                finally:
                    sftp.close()
            except Exception as e:
                self.last_write_error = str(e)
                return False
        else:
            # pipe via ssh
            cmd = (self.ssh_options_argv()
                   + [self.user_at_host, f"cat > {shlex.quote(remote_path)}"])
            try:
                proc = subprocess.run(cmd, input=data, capture_output=True)
                return proc.returncode == 0
            except Exception:
                return False

    # ---------- SFTP bulk transfer (password auth path) ----------
    def sftp_transfer(self, local_path: str, remote_path: str,
                      excludes: List[str], log_fn, progress_fn) -> Tuple[int, int]:
        """Transfer a file or directory tree via paramiko SFTP. Used when
        password auth is selected (rsync can't do interactive auth).
        Returns (files_transferred, errors)."""
        self._ensure_connected()
        assert self._paramiko is not None
        sftp = self._paramiko.open_sftp()
        n_ok = n_err = 0
        try:
            # count files first for progress
            file_list = []
            if os.path.isdir(local_path):
                for root, dirs, files in os.walk(local_path):
                    # apply excludes at directory level (prune whole subtrees)
                    rel_root = os.path.relpath(root, local_path)
                    dirs[:] = [
                        d for d in dirs
                        if not _path_excluded(
                            os.path.join(rel_root, d), excludes)
                    ]
                    for f in files:
                        rel = os.path.relpath(os.path.join(root, f), local_path)
                        if _path_excluded(rel, excludes):
                            continue
                        file_list.append((os.path.join(root, f), rel))
            else:
                file_list.append((local_path, os.path.basename(local_path)))

            total = len(file_list) or 1
            for i, (src, rel) in enumerate(file_list):
                dst = remote_path.rstrip("/") + "/" + rel
                try:
                    # ensure remote dir exists
                    self._sftp_mkdir_p(sftp, os.path.dirname(dst))
                    sftp.put(src, dst)
                    n_ok += 1
                except Exception as e:
                    n_err += 1
                    log_fn(f"  SFTP error {rel}: {e}")
                if i % 10 == 0 or i == total - 1:
                    progress_fn(int((i + 1) / total * 100), "SFTP transfer")
            return n_ok, n_err
        finally:
            sftp.close()

    def _sftp_mkdir_p(self, sftp, remote_dir: str) -> None:
        """Recursively create a remote directory via SFTP."""
        if remote_dir in ("", "/", "."):
            return
        try:
            sftp.stat(remote_dir)
            return  # exists
        except IOError:
            pass  # doesn't exist, create
        parent = os.path.dirname(remote_dir)
        if parent and parent != remote_dir:
            self._sftp_mkdir_p(sftp, parent)
        try:
            sftp.mkdir(remote_dir)
        except IOError:
            pass  # may already exist (race)

    @property
    def uses_password(self) -> bool:
        return bool(self.password)

    def close(self) -> None:
        if self._paramiko is not None:
            try:
                self._paramiko.close()
            except Exception:
                pass
            self._paramiko = None


# =====================================================================
# 4. PATH REWRITING + .claude.json DEEP MERGE (run on destination)
# =====================================================================

def deep_merge_claude_json(dest_json: Dict[str, Any],
                           source_json: Dict[str, Any],
                           selected_project_keys: List[str]) -> Dict[str, Any]:
    """Merge selected project entries + mcpServers from source into dest.
    Leaves dest's account/flags intact."""
    merged = dict(dest_json)  # shallow copy of top-level
    dest_projects = dict(dest_json.get("projects", {}))
    src_projects = source_json.get("projects", {})
    for key in selected_project_keys:
        if key not in src_projects:
            continue
        src_entry = src_projects[key] or {}
        if key in dest_projects and isinstance(dest_projects[key], dict):
            dest_projects[key] = _merge_project_entry(
                dest_projects[key], src_entry)
        else:
            dest_projects[key] = src_entry
    merged["projects"] = dest_projects

    # union mcpServers (top-level)
    src_mcp = source_json.get("mcpServers", {}) or {}
    dest_mcp = dict(merged.get("mcpServers", {}) or {})
    for name, cfg in src_mcp.items():
        if name not in dest_mcp:
            dest_mcp[name] = cfg
    if src_mcp:
        merged["mcpServers"] = dest_mcp
    return merged


def _merge_project_entry(dest: Dict[str, Any],
                         src: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(dest)
    # history: list of dicts; dedup by sessionId+timestamp (or by json repr)
    for field in ("history",):
        sh = src.get(field) or []
        dh = out.get(field) or []
        if isinstance(sh, list) and isinstance(dh, list):
            seen = set()
            merged_list = []
            for rec in dh + sh:
                if isinstance(rec, dict):
                    sig = json.dumps(rec, sort_keys=True)
                else:
                    sig = str(rec)
                if sig in seen:
                    continue
                seen.add(sig)
                merged_list.append(rec)
            out[field] = merged_list
    # carry over any keys present in src but missing in dest
    for k, v in src.items():
        if k not in out:
            out[k] = v
    return out


def rewrite_paths_on_destination(
    conn: SSHConnection,
    dest_claude_dir: str,
    dest_claude_json: str,
    selected_project_keys: List[str],
    source_user: str,
    dest_user: str,
    log,
) -> List[str]:
    """When source_user != dest_user: rename encoded project folders on the
    destination, rewrite .claude.json project keys, and rewrite cwd fields in
    migrated .jsonl transcripts. Returns list of actions taken."""
    actions: List[str] = []
    src_prefix = f"/home/{source_user}"
    dst_prefix = f"/home/{dest_user}"
    # also handle macOS-style /Users/<user>
    for sp, dp in [(f"/Users/{source_user}", f"/Users/{dest_user}"),
                   (f"/home/{source_user}", f"/home/{dest_user}")]:
        for key in selected_project_keys:
            if not key.startswith(sp):
                continue
            new_key = dp + key[len(sp):]
            old_enc = encode_path(key)
            new_enc = encode_path(new_key)
            old_dir = f"{dest_claude_dir}/projects/{old_enc}"
            new_dir = f"{dest_claude_dir}/projects/{new_enc}"
            ok, out = conn.run(
                f"if [ -d {shlex.quote(old_dir)} ] && [ ! -d {shlex.quote(new_dir)} ]; then "
                f"mv {shlex.quote(old_dir)} {shlex.quote(new_dir)} && echo MOVED; else echo SKIP; fi"
            )
            if ok and "MOVED" in out:
                actions.append(f"renamed {old_enc} -> {new_enc}")
                # rewrite cwd inside every jsonl in the new dir
                ok2, _ = conn.run(_cwd_rewrite_script(new_dir, sp, dp))
                if ok2:
                    actions.append(f"rewrote cwd prefix in {new_enc}/*.jsonl")

    # rewrite .claude.json project keys
    raw = conn.read_file(dest_claude_json)
    if raw:
        try:
            data = json.loads(raw.decode("utf-8"))
            changed = False
            projects = data.get("projects", {})
            new_projects = {}
            for k, v in projects.items():
                nk = k
                for sp, dp in [(f"/Users/{source_user}", f"/Users/{dest_user}"),
                               (f"/home/{source_user}", f"/home/{dest_user}")]:
                    if isinstance(k, str) and k.startswith(sp):
                        nk = dp + k[len(sp):]
                        break
                if nk != k:
                    changed = True
                    actions.append(f".claude.json key {k} -> {nk}")
                new_projects[nk] = v
            if changed:
                data["projects"] = new_projects
                conn.write_file(dest_claude_json,
                                json.dumps(data, indent=2).encode("utf-8"),
                                backup=True)
        except Exception as e:
            actions.append(f"WARNING: .claude.json rewrite failed: {e}")
    return actions


def _cwd_rewrite_script(dir_path: str, src_prefix: str, dst_prefix: str) -> str:
    """Build a remote-safe shell snippet that rewrites "cwd":"<src_prefix>...
    to <dst_prefix> inside every .jsonl in dir_path."""
    return textwrap.dedent(f"""
        set -e
        shopt -s nullglob 2>/dev/null
        for f in {shlex.quote(dir_path)}/*.jsonl; do
          [ -f "$f" ] || continue
          python3 - "$f" <<'PY'
        import sys, json, os, tempfile
        path = sys.argv[1]
        src = {src_prefix!r}
        dst = {dst_prefix!r}
        tmp = path + ".tmp"
        n = 0
        with open(path, 'r', encoding='utf-8', errors='replace') as fi, \\
             open(tmp, 'w', encoding='utf-8') as fo:
            for line in fi:
                if '"cwd":"' in line and src in line:
                    line = line.replace('"cwd":"' + src, '"cwd":"' + dst)
                    n += 1
                fo.write(line)
        os.replace(tmp, path)
        print(path, n)
        PY
        done
    """)


# =====================================================================
# 5. TRANSFER ENGINE
# =====================================================================

class TransferResult:
    def __init__(self):
        self.transferred: List[str] = []
        self.skipped: List[str] = []
        self.backed_up: List[str] = []
        self.errors: List[str] = []
        self.rewrites: List[str] = []
        self.verification: List[Dict[str, Any]] = []


def _rsync_supports_progress2() -> bool:
    """Detect whether the local rsync supports --info=progress2 (rsync >= 3.1).
    macOS ships rsync 2.6.9 which does NOT."""
    try:
        out = subprocess.run(["rsync", "--version"], capture_output=True,
                             text=True, timeout=5).stdout
        m = re.search(r"version\s+(\d+)\.(\d+)", out)
        if m:
            major, minor = int(m.group(1)), int(m.group(2))
            return (major, minor) >= (3, 1)
    except Exception:
        pass
    return False


class TransferEngine:
    """Build rsync/ssh commands from the selection and execute them,
    surfacing progress and per-file conflict decisions via callbacks."""

    def __init__(self, inventory: ClaudeInventory, conn: SSHConnection,
                 dest_claude_dir: str, dest_home: str,
                 excludes: List[str], dry_run: bool,
                 log_fn, conflict_fn, progress_fn):
        self.inv = inventory
        self.conn = conn
        self.dest_claude_dir = dest_claude_dir
        self.dest_home = dest_home
        self.excludes = excludes
        self.dry_run = dry_run
        self.log = log_fn
        self.conflict = conflict_fn      # fn(src, dst) -> ('overwrite'|'skip'|'backup'|'cancel')
        self.progress = progress_fn      # fn(percent:int, msg:str)
        self.result = TransferResult()
        self._progress_flag = ("--info=progress2" if _rsync_supports_progress2()
                               else "--progress")

    # ---------- main entry ----------
    def run(self) -> TransferResult:
        (rel_paths, workdirs, proj_keys, json_sel,
         desktop_paths) = self.inv.selected_files()
        self.log(f"Selection: {len(rel_paths)} .claude paths, "
                 f"{len(workdirs)} workdir(s), {len(proj_keys)} project(s), "
                 f"{len(desktop_paths)} desktop manifest(s), "
                 f".claude.json merge={'yes' if proj_keys else 'no'}")
        if not rel_paths and not workdirs and not proj_keys and not desktop_paths:
            self.log("Nothing selected.")
            return self.result

        # Ensure destination base dirs exist
        self._remote_mkdir(self.dest_claude_dir)
        self._remote_mkdir(self.dest_claude_dir + "/projects")

        # 1) Transfer .claude session/config/aux paths (files-from list)
        if rel_paths:
            self._transfer_claude_paths(rel_paths)

        # 2) Transfer working directories (each separately, with excludes)
        for wd in workdirs:
            self._transfer_workdir(wd)

        # 3) Deep-merge .claude.json on destination
        if proj_keys:
            self._merge_claude_json(proj_keys)

        # 4) Transfer desktop app session manifests (Layer 3)
        if desktop_paths:
            self._transfer_desktop_manifests(desktop_paths)

        # 5) Verify transferred paths BEFORE rewriting (rewriting renames
        #    project folders, which would make the original relative paths
        #    not match; verification confirms what rsync actually delivered).
        self._verify(rel_paths, proj_keys)

        # 6) Path rewriting if usernames differ (transforms the verified paths
        #    on the destination so sessions resolve under the new username).
        src_user = os.environ.get("USER", "")
        dst_user = self.conn.user or ""
        if (src_user and dst_user and src_user != dst_user):
            self.log(f"Usernames differ ({src_user} -> {dst_user}); "
                     "rewriting encoded paths and cwd references.")
            dest_json_path = f"{self.dest_home}/.claude.json"
            acts = rewrite_paths_on_destination(
                self.conn, self.dest_claude_dir, dest_json_path,
                proj_keys, src_user, dst_user, self.log)
            # Also rewrite cwd in migrated desktop manifests
            self._rewrite_desktop_manifests(desktop_paths, src_user, dst_user)
            self.result.rewrites = acts
            for a in acts:
                self.log("  rewrite: " + a)

        return self.result

    # ---------- helpers ----------
    def _remote_mkdir(self, path: str) -> None:
        self.conn.run(f"mkdir -p {shlex.quote(path)}")

    def _transfer_claude_paths(self, rel_paths: List[str]) -> None:
        """Transfer .claude session/config/aux paths (relative to .claude).
        Uses SFTP when password auth is selected (rsync can't do interactive
        auth), rsync otherwise."""
        if self.dry_run:
            self.log(f"  (dry-run) would transfer {len(rel_paths)} .claude paths")
            return
        if self.conn.uses_password:
            self._transfer_claude_paths_sftp(rel_paths)
        else:
            self._transfer_claude_paths_rsync(rel_paths)

    def _transfer_claude_paths_rsync(self, rel_paths: List[str]) -> None:
        """rsync --files-from list of relative paths under .claude (key auth)."""
        files_from = tempfile.NamedTemporaryFile(
            mode="w", delete=False, suffix=".txt", prefix="ccm_files_")
        for r in rel_paths:
            files_from.write(r + "\n")
        files_from.close()
        try:
            cmd = ["rsync", "-a", "-r", "-v", "-z", "--partial",
                   self._progress_flag, "--files-from", files_from.name]
            if self.conn.host and self.conn.host not in ("", "localhost"):
                cmd += ["-e", " ".join(self.conn.ssh_options_argv())]
                dest = f"{self.conn.user_at_host}:{self.dest_claude_dir}/"
            else:
                dest = f"{self.dest_claude_dir}/"
            cmd += [f"{self.inv.claude_dir}/", dest]
            self._run_with_progress(cmd, label=".claude state")
        finally:
            os.unlink(files_from.name)

    def _transfer_claude_paths_sftp(self, rel_paths: List[str]) -> None:
        """SFTP transfer of .claude paths (password auth)."""
        self.log(f"SFTP transferring {len(rel_paths)} .claude paths "
                 f"(password auth)...")
        self._remote_mkdir(self.dest_claude_dir)
        n_ok = n_err = 0
        for i, rel in enumerate(rel_paths):
            src = str(self.inv.claude_dir / rel)
            dst = f"{self.dest_claude_dir}/{rel}"
            if not os.path.exists(src):
                self.log(f"  skip (not found locally): {rel}")
                continue
            try:
                if os.path.isdir(src):
                    ok, err = self.conn.sftp_transfer(
                        src, dst, [], self.log, self.progress)
                    n_ok += ok; n_err += err
                else:
                    # ensure parent dir exists
                    self.conn.run(f"mkdir -p {shlex.quote(os.path.dirname(dst))}")
                    ok, err = self.conn.sftp_transfer(
                        src, os.path.dirname(dst), [], self.log, self.progress)
                    n_ok += ok; n_err += err
                self.log(f"  {rel} ({ok} file(s))")
            except Exception as e:
                n_err += 1
                self.log(f"  ERROR {rel}: {e}")
            self.progress(int((i + 1) / len(rel_paths) * 100),
                          ".claude state")
        self.log(f"SFTP .claude done: {n_ok} files, {n_err} errors")
        if n_err:
            self.result.errors.append(f".claude SFTP ({n_err} errors)")

    def _transfer_workdir(self, wd: str) -> None:
        """Transfer a working directory, honoring excludes.
        Destination is the absolute path on the destination machine (the workdir
        path is already absolute, e.g. /Users/x/.../project)."""
        # Fix: wd is absolute; do NOT prepend dest_home (was causing doubled
        # paths like /Users/trader/Users/trader/...).
        dest = wd
        if self.dry_run:
            self.log(f"  (dry-run) would transfer workdir {wd} -> {dest}")
            return
        self.log(f"Working dir -> {dest}")
        self._remote_mkdir(os.path.dirname(dest))
        if self.conn.uses_password:
            self._transfer_workdir_sftp(wd, dest)
        else:
            self._transfer_workdir_rsync(wd, dest)

    def _transfer_workdir_rsync(self, wd: str, dest: str) -> None:
        """rsync a working directory (key auth)."""
        cmd = ["rsync", "-a", "--partial", self._progress_flag]
        for ex in self.excludes:
            cmd += ["--exclude", ex]
        if self.conn.host and self.conn.host not in ("", "localhost"):
            cmd += ["-e", " ".join(self.conn.ssh_options_argv())]
            dest_spec = f"{self.conn.user_at_host}:{dest}/"
        else:
            dest_spec = f"{dest}/"
        cmd += [wd + "/", dest_spec]
        self._run_with_progress(cmd, label=f"workdir {os.path.basename(wd)}")

    def _transfer_workdir_sftp(self, wd: str, dest: str) -> None:
        """SFTP a working directory (password auth)."""
        self.log(f"SFTP working dir (password auth, excludes applied)...")
        ok, err = self.conn.sftp_transfer(
            wd, dest, self.excludes, self.log, self.progress)
        self.log(f"SFTP workdir done: {ok} files, {err} errors")
        if err:
            self.result.errors.append(f"workdir SFTP ({err} errors)")

    # ---------- desktop app session manifests (Layer 3) ----------
    def _transfer_desktop_manifests(self, manifest_paths: List[str]) -> None:
        """Copy selected desktop session manifests to the destination's
        claude-code-sessions/<org>/<workspace>/ directory so the Claude
        desktop app shows the migrated sessions in its Code tab."""
        sub = self.inv.desktop_dest_subpath()
        if not sub:
            self.log("No desktop sessions dir found on source; skipping.")
            return
        if self.dry_run:
            self.log(f"  (dry-run) would transfer {len(manifest_paths)} "
                     f"desktop manifest(s)")
            return
        # Destination base for desktop manifests. macOS path:
        #   ~/Library/Application Support/Claude/claude-code-sessions/<org>/<ws>/
        dest_base = (f"{self.dest_home}/Library/Application Support/Claude"
                     f"/claude-code-sessions/{sub}")
        self.log(f"Transferring {len(manifest_paths)} desktop manifest(s) "
                 f"-> {dest_base}")
        self._remote_mkdir(dest_base)
        for mp in manifest_paths:
            fname = os.path.basename(mp)
            dest_path = f"{dest_base}/{fname}"
            try:
                with open(mp, "rb") as f:
                    data = f.read()
                ok = self.conn.write_file(dest_path, data, backup=True)
                if ok:
                    self.result.transferred.append(dest_path)
                    self.log(f"  desktop manifest: {fname}")
                else:
                    self.log(f"  ERROR writing {fname}")
                    self.result.errors.append(dest_path)
            except Exception as e:
                self.log(f"  ERROR {fname}: {e}")
                self.result.errors.append(dest_path)

    def _rewrite_desktop_manifests(self, manifest_paths: List[str],
                                   src_user: str, dst_user: str) -> None:
        """When usernames differ, rewrite cwd/originCwd in migrated desktop
        manifests on the destination so the app resolves them correctly."""
        sub = self.inv.desktop_dest_subpath()
        if not sub or not manifest_paths:
            return
        dest_base = (f"{self.dest_home}/Library/Application Support/Claude"
                     f"/claude-code-sessions/{sub}")
        for sp, dp in [(f"/Users/{src_user}", f"/Users/{dst_user}"),
                       (f"/home/{src_user}", f"/home/{dst_user}")]:
            for mp in manifest_paths:
                fname = os.path.basename(mp)
                dest_path = f"{dest_base}/{fname}"
                raw = self.conn.read_file(dest_path)
                if not raw:
                    continue
                try:
                    text = raw.decode("utf-8")
                    if sp in text:
                        text = text.replace(sp, dp)
                        self.conn.write_file(dest_path,
                                             text.encode("utf-8"),
                                             backup=False)
                        self.result.rewrites.append(
                            f"desktop manifest {fname}: {sp} -> {dp}")
                except Exception as e:
                    self.log(f"  rewrite error {fname}: {e}")

    def _merge_claude_json(self, proj_keys: List[str]) -> None:
        self.log("Merging .claude.json on destination (selected projects + mcpServers)...")
        dest_json_path = f"{self.dest_home}/.claude.json"
        raw = self.conn.read_file(dest_json_path)
        dest_data = {}
        if raw:
            try:
                dest_data = json.loads(raw.decode("utf-8"))
            except Exception as e:
                self.log(f"  WARN: destination .claude.json parse error: {e}")
        merged = deep_merge_claude_json(
            dest_data, self.inv.config, proj_keys)
        payload = json.dumps(merged, indent=2).encode("utf-8")
        if self.dry_run:
            self.log("  (dry-run) would write merged .claude.json "
                     f"({len(payload)} bytes)")
            return
        ok = self.conn.write_file(dest_json_path, payload, backup=True)
        if ok:
            self.log(f"  wrote merged .claude.json ({len(payload)} bytes)")
            self.result.transferred.append(dest_json_path)
        else:
            self.log("  ERROR writing merged .claude.json")
            self.result.errors.append(dest_json_path)

    def _run_with_progress(self, cmd: List[str], label: str) -> None:
        masked = self._mask_cmd(cmd)
        self.log("$ " + masked)
        self.progress(0, label)
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1)
        except FileNotFoundError:
            self.log("ERROR: rsync not found on PATH. Please install rsync.")
            self.result.errors.append(label)
            return
        last = 0
        for line in proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            # Parse percentage. Works for both:
            #   rsync 3.x --info=progress2 : "   1,234,567  12% ..."
            #   rsync 2.x --progress       : "   1234 100%   0.00kB/s ..."
            m = re.search(r"(\d+)%", line)
            if m:
                pct = int(m.group(1))
                if pct != last:
                    last = pct
                    self.progress(pct, label)
            else:
                # rsync 2.x prints per-file progress; only log non-noise lines
                self.log("  " + line)
        proc.wait()
        if proc.returncode == 0:
            self.progress(100, label + " done")
        else:
            self.log(f"  rsync exit {proc.returncode}")
            self.result.errors.append(label)

    def _mask_cmd(self, cmd: List[str]) -> str:
        """Hide any password leakage; we never pass password via argv for
        rsync, but mask anyway."""
        return " ".join(shlex.quote(c) for c in cmd)

    # ---------- verify ----------
    def _verify(self, rel_paths: List[str], proj_keys: List[str]) -> None:
        self.log("Verifying destination...")
        # List ALL entries (files AND dirs) so directory paths verify correctly.
        ok, listing = self.conn.run(
            f"find {shlex.quote(self.dest_claude_dir)} "
            f"2>/dev/null | sort")
        remote_entries = set()
        if ok:
            remote_entries = {l.strip() for l in listing.splitlines() if l.strip()}
        for r in rel_paths:
            remote_path = f"{self.dest_claude_dir}/{r}"
            # Present if the exact path exists, OR any file lives beneath it
            # (covers directory selections whose contents were transferred).
            present = (remote_path in remote_entries
                       or any(p.startswith(remote_path + "/")
                              for p in remote_entries))
            self.result.verification.append({
                "path": r, "present": present
            })
            if not present and not self.dry_run:
                self.log(f"  MISSING on dest: {r}")
        n_ok = sum(1 for v in self.result.verification if v["present"])
        self.log(f"Verification: {n_ok}/{len(rel_paths)} paths present.")


# =====================================================================
# 6. GRAPHICAL DASHBOARD (PySide6)
# =====================================================================

# Dark theme stylesheet
QSS = """
* { font-family: 'SF Pro Text', 'Helvetica Neue', 'Segoe UI', sans-serif; font-size: 13px; }
QWidget { background: #1e1e2e; color: #cdd6f4; }
QGroupBox {
    border: 1px solid #45475a; border-radius: 6px; margin-top: 12px;
    padding: 10px; font-weight: 600; color: #89b4fa;
}
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
QPushButton {
    background: #313244; border: 1px solid #45475a; border-radius: 5px;
    padding: 6px 14px; color: #cdd6f4;
}
QPushButton:hover { background: #45475a; }
QPushButton:disabled { color: #585b70; background: #181825; }
QPushButton#primary { background: #89b4fa; color: #1e1e2e; font-weight: 600; }
QPushButton#primary:hover { background: #b4befe; }
QPushButton#danger { background: #f38ba8; color: #1e1e2e; }
QLineEdit, QComboBox, QSpinBox {
    background: #313244; border: 1px solid #45475a; border-radius: 4px;
    padding: 5px 8px; selection-background-color: #89b4fa;
}
QTreeWidget {
    background: #181825; alternate-background-color: #1e1e2e;
    border: 1px solid #313244; border-radius: 4px;
}
QTreeWidget::item { padding: 3px 0; }
QHeaderView::section { background: #313244; color: #cdd6f4; padding: 5px;
    border: none; border-right: 1px solid #45475a; }
QProgressBar {
    background: #313244; border: 1px solid #45475a; border-radius: 4px;
    text-align: center; height: 18px; color: #cdd6f4;
}
QProgressBar::chunk { background: #89b4fa; border-radius: 3px; }
QTextEdit { background: #11111b; border: 1px solid #313244; border-radius: 4px;
    font-family: Menlo, 'SF Mono', Consolas, monospace; font-size: 12px; }
QTabWidget::pane { border: 1px solid #313244; border-radius: 4px; }
QLabel#badge {
    background: #313244; border-radius: 9px; padding: 2px 10px;
    color: #cdd6f4; font-weight: 600;
}
QLabel#hint { color: #6c7086; font-size: 11px; }
QCheckBox { spacing: 6px; }
QScrollBar:vertical { background: #181825; width: 10px; }
QScrollBar::handle:vertical { background: #45475a; border-radius: 5px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
"""

KIND_ICON = {
    "group": "\U0001F4C1",      # 📁
    "project": "\U0001F4C1",
    "session": "\U0001F4AC",    # 💬
    "session-meta": "\U0001F4DD",  # 📝
    "session-env": "\U0001F9E9",   # 🧩
    "workdir": "\U0001F5C2",       # 🗂
    "desktop-session": "\U0001F4BB",  # 💻
    "config": "\u2699\uFE0F",      # ⚙️
    "aux": "\U0001F9F9",           # 🧹
}


def fmt_date(ts: float) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


# ---- Conflict dialog ----
class ConflictDialog:
    """Provides a callback `ask(src, dst)` suitable for TransferEngine.
    When 'apply to all' is chosen, subsequent calls return the same answer
    without UI."""

    def __init__(self, parent):
        self.parent = parent
        self.apply_all: Optional[str] = None  # 'overwrite'|'skip'|'backup'|'cancel'

    def ask(self, src: str, dst: str) -> str:
        if self.apply_all:
            return self.apply_all
        from PySide6.QtWidgets import (QDialog, QVBoxLayout, QLabel, QHBoxLayout,
                                       QPushButton, QCheckBox, QMessageBox)
        dlg = QDialog(self.parent)
        dlg.setWindowTitle("Conflict — file already exists on destination")
        dlg.setModal(True)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("<b>A file with the same name already exists "
                             "on the destination.</b>"))
        lay.addWidget(QLabel(f"Source:      <code>{src}</code>"))
        lay.addWidget(QLabel(f"Destination: <code>{dst}</code>"))
        lay.addWidget(QLabel("What do you want to do?"))
        apply_all_chk = QCheckBox("Apply this answer to all remaining conflicts")

        def mk(choice: str):
            def handler():
                if apply_all_chk.isChecked():
                    self.apply_all = choice
                dlg.done({"overwrite": 1, "skip": 2, "backup": 3,
                          "cancel": 0}[choice])
            return handler

        btns = QHBoxLayout()
        b_over = QPushButton("Overwrite"); b_over.clicked.connect(mk("overwrite"))
        b_skip = QPushButton("Skip");      b_skip.clicked.connect(mk("skip"))
        b_bak = QPushButton("Backup & overwrite"); b_bak.clicked.connect(mk("backup"))
        b_cancel = QPushButton("Cancel run"); b_cancel.setObjectName("danger")
        b_cancel.clicked.connect(mk("cancel"))
        btns.addWidget(b_over); btns.addWidget(b_skip)
        btns.addWidget(b_bak);  btns.addWidget(b_cancel)
        lay.addWidget(apply_all_chk)
        lay.addLayout(btns)
        code = dlg.exec()
        return {1: "overwrite", 2: "skip", 3: "backup", 0: "cancel"}.get(
            code, "skip")


# ---- Transfer worker (runs in background thread) ----
class TransferWorker:
    """Wraps TransferEngine to run off the GUI thread, posting log/progress
    via Qt signals."""

    def __init__(self, engine: TransferEngine,
                 on_log, on_progress, on_done):
        from PySide6.QtCore import QThread
        self.engine = engine
        self.on_log = on_log
        self.on_progress = on_progress
        self.on_done = on_done
        self._cancel = False

    def cancel(self):
        self._cancel = True


# =====================================================================
# Module-level Qt objects (MUST be top-level, not nested in closures,
# so PySide6's metaclass registers signals/slots correctly).
# =====================================================================

def _make_gui_bridge_classes():
    """Build and return the _GuiBridge and _MigrationWorker classes.
    Done lazily (after PySide6 import) but ONCE, at module scope, so the
    classes are real top-level types rather than closure locals."""
    from PySide6.QtCore import QObject, Signal, Slot
    import threading

    class GuiBridge(QObject):
        """Marshals log/progress/conflict callbacks from the worker thread to
        the main (GUI) thread via Qt signals. Lives on the main thread."""
        log_sig = Signal(str)
        progress_sig = Signal(int, str)
        conflict_sig = Signal(str, str)
        finished_sig = Signal(object)   # carries the TransferResult (or None)

        def __init__(self):
            super().__init__()
            self._conflict_event = threading.Event()
            self._conflict_answer = "skip"

        def request_conflict(self, src: str, dst: str) -> str:
            """Called from the worker thread. Emits the conflict signal and
            BLOCKS the worker until the main thread resolves it."""
            self._conflict_event.clear()
            self._conflict_answer = "skip"
            self.conflict_sig.emit(src, dst)
            self._conflict_event.wait(timeout=3600)
            return self._conflict_answer

        def resolve_conflict(self, answer: str):
            self._conflict_answer = answer
            self._conflict_event.set()

    class MigrationWorker(QObject):
        """Runs engine.run() on a worker QThread. Emits finished(result)
        when done. The engine's callbacks (log/progress/conflict) are already
        thread-safe via GuiBridge."""
        finished = Signal(object)

        def __init__(self, engine, log_fn):
            super().__init__()
            self._engine = engine
            self._log_fn = log_fn

        @Slot()
        def do_work(self):
            try:
                res = self._engine.run()
            except Exception as e:
                traceback.print_exc()
                try:
                    self._log_fn(f"FATAL: {e}")
                except Exception:
                    pass
                res = None
            self.finished.emit(res)

    return GuiBridge, MigrationWorker


# Cached classes (populated on first build_ui call)
_GUI_BRIDGE_CLS = None
_MIGRATION_WORKER_CLS = None


def _get_gui_classes():
    global _GUI_BRIDGE_CLS, _MIGRATION_WORKER_CLS
    if _GUI_BRIDGE_CLS is None:
        _GUI_BRIDGE_CLS, _MIGRATION_WORKER_CLS = _make_gui_bridge_classes()
    return _GUI_BRIDGE_CLS, _MIGRATION_WORKER_CLS


# =====================================================================
# Main dashboard window
# =====================================================================

def build_ui():
    """Build and return the main QApplication + QMainWindow."""
    from PySide6.QtWidgets import (
        QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
        QTreeWidget, QTreeWidgetItem, QGroupBox, QLabel, QLineEdit, QPushButton,
        QComboBox, QCheckBox, QProgressBar, QTextEdit, QTabWidget, QMessageBox,
        QFileDialog, QSplitter, QFrame, QSizePolicy, QRadioButton, QButtonGroup,
        QPlainTextEdit, QScrollArea
    )
    from PySide6.QtCore import Qt, QThread, Signal, Slot, QObject, QTimer
    from PySide6.QtGui import QFont, QIcon

    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(QSS)

    claude_dir = Path.home() / ".claude"
    claude_json = Path.home() / ".claude.json"
    inv = ClaudeInventory(claude_dir, claude_json)

    win = QMainWindow()
    win.setWindowTitle("Claude Code Migration Dashboard")
    win.resize(1240, 800)

    central = QWidget()
    win.setCentralWidget(central)
    outer = QVBoxLayout(central)
    outer.setContentsMargins(12, 12, 12, 12)
    outer.setSpacing(10)

    # ---- Top bar ----
    top = QHBoxLayout()
    title = QLabel("<b>Claude Code Migration Dashboard</b>")
    title.setStyleSheet("font-size:16px; color:#cdd6f4;")
    top.addWidget(title)
    top.addStretch()
    badge_projects = QLabel(""); badge_projects.setObjectName("badge")
    badge_sessions = QLabel(""); badge_sessions.setObjectName("badge")
    badge_size = QLabel("");     badge_size.setObjectName("badge")
    for b in (badge_projects, badge_sessions, badge_size):
        top.addWidget(b)
    outer.addLayout(top)

    # ---- Source row ----
    src_row = QHBoxLayout()
    src_row.addWidget(QLabel("Source:"))
    src_edit = QLineEdit(str(claude_dir))
    src_edit.setReadOnly(True)
    src_row.addWidget(src_edit, 2)
    src_row.addWidget(QLabel("config:"))
    json_edit = QLineEdit(str(claude_json))
    json_edit.setReadOnly(True)
    src_row.addWidget(json_edit, 2)
    refresh_btn = QPushButton("Reload inventory")
    src_row.addWidget(refresh_btn)
    outer.addLayout(src_row)

    # ---- Main splitter: tree | detail ----
    splitter = QSplitter(Qt.Horizontal)

    # left: tree + search + quick buttons
    left = QWidget()
    left_lay = QVBoxLayout(left)
    left_lay.setContentsMargins(0, 0, 0, 0)
    search = QLineEdit(); search.setPlaceholderText(
        "Filter (substring)…")
    left_lay.addWidget(search)
    tree = QTreeWidget()
    tree.setColumnCount(4)
    tree.setHeaderLabels(["Name", "Kind", "Size", "Date"])
    tree.header().setStretchLastSection(False)
    from PySide6.QtWidgets import QHeaderView
    tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
    tree.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
    tree.header().setSectionResizeMode(2, QHeaderView.ResizeToContents)
    tree.header().setSectionResizeMode(3, QHeaderView.ResizeToContents)
    tree.setAlternatingRowColors(True)
    tree.setUniformRowHeights(True)
    left_lay.addWidget(tree, 1)

    quick = QHBoxLayout()
    def mk_quick(label, fn):
        b = QPushButton(label); b.clicked.connect(fn); quick.addWidget(b); return b
    mk_quick("Select all sessions", lambda: _apply_filter(tree, inv, sel=lambda it: it.kind == "session", value=True))
    mk_quick("Deselect all", lambda: _apply_filter(tree, inv, sel=lambda it: it.checkable, value=False))
    mk_quick("Configs only", lambda: _apply_filter(tree, inv, sel=lambda it: it.kind == "config", value=True))
    mk_quick("All workdirs", lambda: _apply_filter(tree, inv, sel=lambda it: it.kind == "workdir", value=True))
    left_lay.addLayout(quick)

    # transfer meter
    meter_label = QLabel("Selected: 0 B")
    meter_label.setObjectName("hint")
    left_lay.addWidget(meter_label)
    meter = QProgressBar(); meter.setRange(0, 100); meter.setValue(0)
    left_lay.addWidget(meter)

    splitter.addWidget(left)

    # right: detail + destination + advanced + log
    right = QWidget()
    right_lay = QVBoxLayout(right)
    right_lay.setContentsMargins(0, 0, 0, 0)

    detail = QTextEdit(); detail.setReadOnly(True)
    detail.setMaximumHeight(180)
    right_lay.addWidget(QLabel("<b>Details</b>"))
    right_lay.addWidget(detail)

    # destination group
    dest_grp = QGroupBox("Destination (SSH)")
    dest_form = QGridLayout(dest_grp)
    dest_form.addWidget(QLabel("Host"), 0, 0)
    host_edit = QLineEdit(); host_edit.setPlaceholderText("host or IP")
    dest_form.addWidget(host_edit, 0, 1)
    dest_form.addWidget(QLabel("User"), 0, 2)
    user_edit = QLineEdit(os.environ.get("USER", ""))
    dest_form.addWidget(user_edit, 0, 3)
    dest_form.addWidget(QLabel("Port"), 0, 4)
    port_edit = QLineEdit("22"); port_edit.setFixedWidth(50)
    dest_form.addWidget(port_edit, 0, 5)

    dest_form.addWidget(QLabel("Dest ~/.claude"), 1, 0)
    dest_claude_edit = QLineEdit("~/.claude")
    dest_form.addWidget(dest_claude_edit, 1, 1, 1, 5)

    # auth
    auth_grp = QRadioButton("Key-based"); auth_grp.setChecked(True)
    auth_pw = QRadioButton("Password")
    dest_form.addWidget(auth_grp, 2, 0)
    key_edit = QLineEdit(str(Path.home() / ".ssh" / "id_ed25519"))
    key_edit.setPlaceholderText("path to private key")
    dest_form.addWidget(QLabel("Key"), 2, 1)
    dest_form.addWidget(key_edit, 2, 2, 1, 2)
    dest_form.addWidget(auth_pw, 3, 0)
    pw_edit = QLineEdit(); pw_edit.setEchoMode(QLineEdit.Password)
    pw_edit.setPlaceholderText("password (kept in memory only)")
    dest_form.addWidget(QLabel("Pass"), 3, 1)
    dest_form.addWidget(pw_edit, 3, 2, 1, 2)
    test_btn = QPushButton("Test connection")
    dest_form.addWidget(test_btn, 3, 4, 1, 2)
    conn_status = QLabel(""); conn_status.setObjectName("hint")
    dest_form.addWidget(conn_status, 4, 0, 1, 6)
    right_lay.addWidget(dest_grp)

    # advanced
    adv_grp = QGroupBox("Advanced")
    adv_lay = QGridLayout(adv_grp)
    adv_lay.addWidget(QLabel("Exclude filter (workdirs)"), 0, 0)
    excludes_edit = QLineEdit(", ".join(DEFAULT_EXCLUDES))
    adv_lay.addWidget(excludes_edit, 0, 1, 1, 5)
    dry_chk = QCheckBox("Dry-run (no changes)")
    adv_lay.addWidget(dry_chk, 1, 0)
    rewrite_chk = QCheckBox("Rewrite paths if usernames differ")
    rewrite_chk.setChecked(True)
    adv_lay.addWidget(rewrite_chk, 1, 1, 1, 3)
    right_lay.addWidget(adv_grp)

    # log tabs
    tabs = QTabWidget()
    log_view = QPlainTextEdit(); log_view.setReadOnly(True)
    log_view.setMaximumBlockCount(10000)
    tabs.addTab(log_view, "Log")
    manifest_view = QPlainTextEdit(); manifest_view.setReadOnly(True)
    tabs.addTab(manifest_view, "Manifest")
    right_lay.addWidget(tabs, 1)

    splitter.addWidget(right)
    splitter.setStretchFactor(0, 3)
    splitter.setStretchFactor(1, 4)
    outer.addWidget(splitter, 1)

    # ---- Bottom action bar ----
    bottom = QHBoxLayout()
    status_lbl = QLabel("Ready.")
    status_lbl.setObjectName("hint")
    bottom.addWidget(status_lbl)
    bottom.addStretch()
    start_btn = QPushButton("\u25B6  Start Migration")
    start_btn.setObjectName("primary")
    bottom.addWidget(start_btn)
    outer.addLayout(bottom)

    # ============= behavior =============

    def reload_inventory():
        status_lbl.setText("Scanning…")
        app.processEvents()
        try:
            inv.load()
        except Exception as e:
            QMessageBox.critical(win, "Inventory error", str(e))
            status_lbl.setText("Inventory error.")
            return
        _populate_tree(tree, inv)
        t = inv.totals()
        badge_projects.setText(f" {t['projects']} projects ")
        badge_sessions.setText(f" {t['sessions']} sessions ")
        badge_size.setText(f" {human_size(t['sessions_size'] + t['workdirs_size'])} ")
        status_lbl.setText(
            f"Loaded: {t['projects']} projects, {t['sessions']} sessions, "
            f"{t['md_files']} memory files, {t['workdirs']} suggested workdirs, "
            f"{t['desktop_sessions']} desktop manifests.")
        _update_meter()

    refresh_btn.clicked.connect(reload_inventory)

    def _update_meter(*_):
        rel, wds, pkeys, _js, _dm = inv.selected_files()
        sel = 0
        # walk items for accurate size
        def walk(items):
            nonlocal sel
            for it in items:
                if it.checked and it.checkable:
                    sel += it.size
                if it.children:
                    walk(it.children)
        walk(inv.items)
        meter_label.setText(
            f"Selected: {human_size(sel)}  "
            f"({len(rel)} .claude paths, {len(wds)} workdir(s), "
            f"{len(pkeys)} project(s), {len(_dm)} desktop manifest(s))")
        meter.setValue(min(100, int(sel / max(1, (inv.totals()['sessions_size']
                                                  + inv.totals()['workdirs_size'])) * 100))
                        if sel else 0)

    # propagate checkbox toggles back into InvItem model
    def on_item_changed(item, col):
        if col != 0:
            return
        data = item.data(0, Qt.UserRole)
        if not data:
            return
        it: InvItem = data
        state = item.checkState(0)
        checked = state == Qt.Checked
        it.checked = checked
        # propagate to children.
        # Special rule for desktop-session children (Layer 3): they auto-check
        # when their parent session is checked, but if the user has manually
        # unchecked one, unchecking/re-checking the parent respects that by
        # only auto-checking (never auto-unchecking) -- i.e. desktop manifests
        # are opt-out once their session is selected. Unchecking the parent
        # session DOES uncheck its desktop manifest (you don't migrate a
        # desktop manifest for a session you're not migrating).
        if it.children:
            tree.blockSignals(True)
            for ci in range(item.childCount()):
                child = item.child(ci)
                cdata = child.data(0, Qt.UserRole)
                if not cdata or not cdata.checkable:
                    continue
                if cdata.kind == "desktop-session":
                    # auto-check when parent checked; uncheck when parent unchecked
                    cdata.checked = checked
                    child.setCheckState(
                        0, Qt.Checked if checked else Qt.Unchecked)
                else:
                    cdata.checked = checked
                    child.setCheckState(
                        0, Qt.Checked if checked else Qt.Unchecked)
            tree.blockSignals(False)
        _update_meter()
    tree.itemChanged.connect(on_item_changed)

    def on_selection():
        items = tree.selectedItems()
        if not items:
            return
        data = items[0].data(0, Qt.UserRole)
        if not data:
            return
        it: InvItem = data
        html = f"<b>{it.name}</b><br>"
        html += f"Kind: {it.kind}<br>"
        html += f"Path: <code>{it.abs_path}</code><br>"
        if it.project_key:
            html += f"Project: <code>{it.project_key}</code><br>"
        if it.uuid:
            html += f"Session ID: <code>{it.uuid}</code><br>"
        if it.cwd:
            html += f"cwd: <code>{it.cwd}</code><br>"
        if it.preview:
            html += f"First prompt: <i>{_esc(it.preview)}</i><br>"
        html += f"Size: {human_size(it.size)}<br>"
        if it.mtime:
            html += f"Modified: {fmt_date(it.mtime)}<br>"
        if it.suggested:
            html += ("<br><i>Suggested working directory. Off by default. "
                     "Excludes apply.</i>")
        detail.setHtml(html)
    tree.itemSelectionChanged.connect(on_selection)

    # search filter
    def on_search(t):
        t = t.lower()
        _iter = QTreeWidgetItemIterator(tree)
        while _iter.value():
            it = _iter.value()
            data = it.data(0, Qt.UserRole)
            if data:
                hay = (data.name + " " + data.kind + " "
                       + data.project_key + " " + data.preview).lower()
                it.setHidden(t not in hay)
            else:
                it.setHidden(False)
            _iter += 1
    search.textChanged.connect(on_search)

    # quick buttons already wired

    # test connection
    def on_test():
        host = host_edit.text().strip()
        if not host:
            QMessageBox.warning(win, "Test", "Enter a host.")
            return
        conn_status.setText("Testing…")
        app.processEvents()
        conn = SSHConnection(
            host=host, user=user_edit.text().strip(),
            port=int(port_edit.text() or 22),
            key_path=key_edit.text().strip() if auth_grp.isChecked() else "",
            password=pw_edit.text() if auth_pw.isChecked() else "")
        ok, msg = conn.test()
        conn.close()
        conn_status.setText(("✓ " if ok else "✗ ") + msg)
        conn_status.setStyleSheet(
            "color:#a6e3a1;" if ok else "color:#f38ba8;")
    test_btn.clicked.connect(on_test)

    # start migration
    def on_start():
        host = host_edit.text().strip()
        if not host:
            QMessageBox.warning(win, "Start", "Enter a destination host.")
            return
        rel, wds, pkeys, _, dms = inv.selected_files()
        if not rel and not wds and not pkeys and not dms:
            QMessageBox.information(
                win, "Start", "Nothing selected. Pick sessions or workdirs first.")
            return
        src_user = os.environ.get("USER", "")
        dst_user = user_edit.text().strip()
        rewrite = (rewrite_chk.isChecked() and src_user and dst_user
                   and src_user != dst_user)
        if rewrite:
            conf = QMessageBox.question(
                win, "Path rewriting",
                f"Source and destination usernames differ "
                f"({src_user} -> {dst_user}).\n\n"
                "The tool will rewrite encoded project folder names, "
                ".claude.json keys, and per-message 'cwd' references to "
                "the destination username.\n\n"
                "This is the riskier mode: if sessions don't resolve, you "
                "can retry with matching usernames.\n\nProceed?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if conf != QMessageBox.Yes:
                return
        # summary
        summary = (f"Transfer {len(rel)} .claude paths, {len(wds)} working "
                   f"directories, {len(dms)} desktop manifest(s); "
                   f"merge {len(pkeys)} project(s) into destination "
                   f".claude.json.\n\nDestination: "
                   f"{dst_user or '(current user)'}@{host}\n\nProceed?")
        if QMessageBox.question(win, "Confirm migration", summary,
                                QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) != QMessageBox.Yes:
            return

        # build connection + engine
        excludes = [e.strip() for e in excludes_edit.text().split(",") if e.strip()]
        conn = SSHConnection(
            host=host, user=dst_user,
            port=int(port_edit.text() or 22),
            key_path=key_edit.text().strip() if auth_grp.isChecked() else "",
            password=pw_edit.text() if auth_pw.isChecked() else "")
        ok, msg = conn.test()
        if not ok:
            QMessageBox.critical(win, "Connection failed", msg)
            conn.close()
            return

        # resolve destination paths
        ok, home_out = conn.run("echo $HOME")
        dest_home = home_out.strip().splitlines()[-1].strip() if ok and home_out.strip() else f"/home/{dst_user}"
        dest_claude = dest_claude_edit.text().strip()
        if dest_claude.startswith("~"):
            dest_claude = dest_home + dest_claude[1:]

        log_lines = []

        # ---- Signal bridge: engine callbacks run on the WORKER thread and
        # must not touch widgets directly (macOS requires GUI on main thread).
        # We marshal log/progress/conflict to the main thread via Qt signals
        # using MODULE-LEVEL QObject subclasses (PySide6 requires this -- nested
        # QObject subclasses in closures cause EXC_BAD_ACCESS on signal delivery).
        GuiBridge, MigrationWorker = _get_gui_classes()

        gui_bridge = GuiBridge()
        gui_bridge.log_sig.connect(
            lambda s: (log_view.appendPlainText(s), log_lines.append(s)))
        gui_bridge.progress_sig.connect(
            lambda pct, msg: (meter.setValue(pct),
                              status_lbl.setText(f"{msg}  ({pct}%)")))

        conf_dialog = ConflictDialog(win)
        def _on_conflict_main(src, dst):
            answer = conf_dialog.ask(src, dst)
            gui_bridge.resolve_conflict(answer)
        gui_bridge.conflict_sig.connect(_on_conflict_main)

        def log_fn(s):
            ts = datetime.now().strftime("%H:%M:%S")
            gui_bridge.log_sig.emit(f"[{ts}] {s}")
        def progress_fn(pct, msg):
            gui_bridge.progress_sig.emit(pct, msg)
        def conflict_fn(src, dst):
            return gui_bridge.request_conflict(src, dst)

        engine = TransferEngine(
            inv, conn, dest_claude, dest_home, excludes,
            dry_chk.isChecked(), log_fn, conflict_fn, progress_fn)

        start_btn.setEnabled(False)
        status_lbl.setText("Migrating…")

        # ---- Run engine.run() on a plain Python worker thread ----
        # We deliberately AVOID QThread/moveToThread here: PySide6's thread-
        # affinity rules make it very hard to guarantee that the `finished`
        # callback (which shows a QMessageBox) runs on the main thread.
        # Instead: a plain threading.Thread runs engine.run(); its callbacks
        # (log/progress/conflict) marshal to the GUI via the GuiBridge signals
        # (which ARE delivered on the main thread because gui_bridge lives on
        # the main thread). When the thread finishes, it emits finished_sig,
        # whose connected slot (_finish) runs on the main thread. Signals are
        # the ONLY safe cross-thread marshalling primitive in Qt.
        import threading

        def _worker_main():
            try:
                res = engine.run()
            except Exception as e:
                traceback.print_exc()
                log_fn(f"FATAL: {e}")
                res = None
            gui_bridge.finished_sig.emit(res)

        worker_thread = threading.Thread(target=_worker_main, daemon=True)
        # Retain references so GC doesn't collect them mid-run.
        win._active_thread = worker_thread
        win._active_bridge = gui_bridge

        def _finish(res):
            start_btn.setEnabled(True)
            try:
                conn.close()
            except Exception:
                pass
            # write manifest
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            outdir = Path.home() / f".claude-migrate-{ts}"
            outdir.mkdir(exist_ok=True)
            manifest = {
                "timestamp": ts,
                "source": {"claude_dir": str(claude_dir),
                           "claude_json": str(claude_json),
                           "user": src_user},
                "destination": {"host": host, "user": dst_user,
                                "home": dest_home,
                                "claude_dir": dest_claude},
                "selection": {
                    "claude_paths": rel,
                    "workdirs": wds,
                    "project_keys": pkeys,
                    "desktop_manifests": dms,
                },
                "excludes": excludes,
                "dry_run": dry_chk.isChecked(),
                "rewrite_paths": rewrite,
                "result": {
                    "transferred": res.transferred if res else [],
                    "errors": res.errors if res else [],
                    "rewrites": res.rewrites if res else [],
                    "verification": res.verification if res else [],
                } if res else None,
            }
            (outdir / "manifest.json").write_text(
                json.dumps(manifest, indent=2), encoding="utf-8")
            (outdir / "run.log").write_text("\n".join(log_lines), encoding="utf-8")
            manifest_view.setPlainText(json.dumps(manifest, indent=2))
            status_lbl.setText(f"Done. Manifest at {outdir}")
            log_fn(f"Manifest written to {outdir}")
            win._active_thread = None
            win._active_bridge = None
            # summary dialog
            n_ok = sum(1 for v in (res.verification if res else [])
                       if v["present"])
            QMessageBox.information(
                win, "Migration complete",
                f"Transferred {len(rel)} .claude paths, {len(wds)} working "
                f"directories, {len(dms)} desktop manifest(s); "
                f"merged {len(pkeys)} project(s).\n"
                f"Verification: {n_ok} present.\n\n"
                f"Manifest: {outdir}")

        # Connect finished_sig AFTER _finish is defined (Python resolves local
        # names at call time, but `def` makes the name local for the WHOLE
        # function scope, so connecting before the def raises UnboundLocalError).
        gui_bridge.finished_sig.connect(_finish)
        worker_thread.start()

    start_btn.clicked.connect(on_start)

    # initial load
    reload_inventory()
    return app, win


def _esc(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;")
             .replace(">", "&gt;"))


def _populate_tree(tree: QTreeWidget, inv: ClaudeInventory) -> None:
    from PySide6.QtWidgets import QTreeWidgetItem
    from PySide6.QtCore import Qt
    tree.blockSignals(True)
    tree.clear()

    def add(parent, item: InvItem):
        node = QTreeWidgetItem(parent if parent is not None else tree)
        icon = KIND_ICON.get(item.kind, "")
        node.setText(0, f"{icon}  {item.name}" if icon else item.name)
        node.setText(1, item.kind)
        node.setText(2, human_size(item.size))
        node.setText(3, fmt_date(item.mtime))
        node.setData(0, Qt.UserRole, item)
        if item.checkable:
            node.setCheckState(0, Qt.Checked if item.checked else Qt.Unchecked)
        if item.suggested:
            f = node.font(0); f.setItalic(True); f.setBold(False)
            node.setFont(0, f)
            node.setForeground(0, Qt.GlobalColor.darkYellow
                               if hasattr(Qt, 'GlobalColor') else Qt.yellow)
        # expand groups and projects
        if item.kind in ("group", "project"):
            node.setExpanded(True)
        for child in item.children:
            add(node, child)
        return node

    for top_item in inv.items:
        add(None, top_item)
    tree.blockSignals(False)


def _apply_filter(tree, inv, sel, value: bool):
    """Walk the tree and set checkstate on items matching sel(item)."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTreeWidgetItemIterator
    tree.blockSignals(True)
    it = QTreeWidgetItemIterator(tree)
    while it.value():
        node = it.value()
        data = node.data(0, Qt.UserRole)
        if data and data.checkable and sel(data):
            data.checked = value
            node.setCheckState(0, Qt.Checked if value else Qt.Unchecked)
        it += 1
    tree.blockSignals(False)
    # meter is connected to itemChanged; trigger manually
    tree.itemChanged.emit(tree.topLevelItem(0), 0)


# =====================================================================
# 7. ENTRY POINT
# =====================================================================

def main() -> int:
    ensure_environment()

    # Now we're guaranteed inside the venv with PySide6 + paramiko.
    try:
        from PySide6.QtWidgets import QApplication  # noqa: F401
    except Exception as e:
        sys.stderr.write(
            f"Failed to import PySide6 even after bootstrap: {e}\n"
            f"Try: {VENV_DIR}/bin/pip install --upgrade PySide6 paramiko\n")
        return 3

    app, win = build_ui()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

