"""Dependency sync check.

Verifies that the package names in requirements.txt match REQUIRED_PACKAGES
in claude_migrate.py (which drives the first-launch venv bootstrap). The two
lists must declare the same packages — requirements.txt additionally carries
the pinned version ranges; this test compares names only.

Run standalone (any Python 3.9+, no test framework, no GUI deps needed):

    python3 tests/test_deps_sync.py

Or via pytest:

    pytest tests/

Importing claude_migrate is safe here: the module only imports the stdlib at
top level (PySide6/paramiko are imported lazily inside functions), and
ensure_environment() is only invoked by main().

===================================================================
* Module: test_deps_sync.py
* Author: Ignacio Ruiz <ignacio.ruiz@medulae.com>
* Copyright:     (c) 2026 Medulae
* License:       MIT
===================================================================
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = REPO_ROOT / "requirements.txt"
MAIN_SCRIPT = REPO_ROOT / "claude_migrate.py"


def parse_requirements(path: Path) -> set:
    """Extract package names from a requirements.txt file.

    Handles comments, blank lines, pip option lines (--index-url etc.),
    version specifiers (==, >=, <=, <, >, !=, ~=), extras (pkg[extra]),
    and path/VCS entries (ignored, since they have no PyPI name to sync).
    """
    names = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()  # strip comments
        if not line or line.startswith("-"):
            continue                          # blank or pip option
        if line.startswith(("file:", "git+", "http:", "https:", "/")):
            continue                          # path/VCS requirement
        # name is everything before the first version operator, extras, or ';'
        match = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)", line)
        if not match:
            continue
        name = match.group(1)
        # PEP 503 normalisation: lowercase, runs of -_. collapse to -
        name = re.sub(r"[-_.]+", "-", name).lower()
        names.add(name)
    return names


def required_packages() -> set:
    """Load REQUIRED_PACKAGES from claude_migrate.py without side effects."""
    spec = importlib.util.spec_from_file_location("claude_migrate", MAIN_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    # Register before exec: the @dataclass decorators resolve string
    # annotations via sys.modules[cls.__module__].
    sys.modules["claude_migrate"] = module
    spec.loader.exec_module(module)
    # PEP 503 normalisation for the same treatment as requirements names
    return {re.sub(r"[-_.]+", "-", p).lower() for p in module.REQUIRED_PACKAGES}


def check_sync() -> tuple:
    """Return (ok, message). ok is True when both declarations match."""
    req_names = parse_requirements(REQUIREMENTS)
    code_names = required_packages()
    if req_names == code_names:
        return True, (f"dependencies in sync: "
                      f"{', '.join(sorted(req_names)) or '(none)'}")
    only_in_req = sorted(req_names - code_names)
    only_in_code = sorted(code_names - req_names)
    parts = ["dependency lists have drifted:"]
    if only_in_req:
        parts.append(f"  only in requirements.txt:      {only_in_req}")
    if only_in_code:
        parts.append(f"  only in REQUIRED_PACKAGES:     {only_in_code}")
    parts.append("Update REQUIRED_PACKAGES in claude_migrate.py and "
                 "requirements.txt in the same change.")
    return False, "\n".join(parts)


# ---- pytest entry point ----
def test_dependencies_in_sync():
    ok, message = check_sync()
    assert ok, message


# ---- standalone entry point ----
if __name__ == "__main__":
    ok, message = check_sync()
    print(message)
    sys.exit(0 if ok else 1)
