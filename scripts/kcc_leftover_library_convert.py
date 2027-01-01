#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

"""Convert leftover library CBR/CBZ that KCC has not already converted.

Walks a library root and runs ``convert_library_file`` on remaining ``.cbr``
and still-unconverted ``.cbz`` files. Already-converted archives (KCC page
names ``kcc-*``, or pages that already fit the Colorsoft panel) are skipped.
Leftover ``.cbr`` files are always treated as still needing conversion, even
if an older state file marked a failed extract as done.

Does not pack from GetComics. Originals are replaced in place by
``convert_library_file`` (no ``.original`` sidecar). uid/gid/mode of the
source archive are restored onto the converted CBZ.

Usage::

    python3 /opt/comicarr/scripts/kcc_leftover_library_convert.py /internal-disk/comics
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from comicarr.app.metadata import kcc  # noqa: E402

ARCHIVE_EXTENSIONS = (".cbr", ".cbz")
DEFAULT_ROOT = "/internal-disk/comics"
DEFAULT_STATE = "/config/kcc-leftover-cbr-convert-state.json"
# Do not reuse this older file: it marked failed CBR extracts as done.
LEGACY_STATE = "/config/kcc-library-convert-state.json"


def log(message: str) -> None:
    print("%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message), flush=True)


def discover(root: str) -> list[str]:
    found = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.startswith("."):
                continue
            extension = os.path.splitext(name)[1].lower()
            if extension in ARCHIVE_EXTENSIONS:
                found.append(os.path.join(dirpath, name))
    found.sort()
    return found


def load_state(path: str) -> dict:
    if not os.path.isfile(path):
        return {"files": {}, "counts": {"converted": 0, "skipped": 0, "failed": 0}}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {"files": {}, "counts": {"converted": 0, "skipped": 0, "failed": 0}}
    if not isinstance(data, dict):
        return {"files": {}, "counts": {"converted": 0, "skipped": 0, "failed": 0}}
    data.setdefault("files", {})
    data.setdefault("counts", {"converted": 0, "skipped": 0, "failed": 0})
    return data


def save_state(path: str, data: dict) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, staged = tempfile.mkstemp(prefix=".kcc-leftover-state-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(staged, path)
    except Exception:
        try:
            os.remove(staged)
        except OSError:
            pass
        raise


def _still_done(path: str, record: dict) -> bool:
    """Resume skip only when the file is actually converted, never for leftover CBR."""
    if not record or record.get("status") not in ("converted", "skipped"):
        return False
    extension = os.path.splitext(path)[1].lower()
    if extension == ".cbr":
        return False
    result = record.get("result") or path
    if not os.path.isfile(result):
        return False
    return not kcc.leftover_needs_conversion(result)


def convert_one(path: str, *, dry_run: bool) -> tuple[str, str]:
    """Return (status, detail) where status is converted, skipped, or failed."""
    if not kcc.leftover_needs_conversion(path):
        return "skipped", "already Colorsoft or KCC pages"
    if dry_run:
        return "converted", "dry-run"
    config = SimpleNamespace(ENABLE_KCC=True, KCC_PROFILE="KCS")
    result = kcc.convert_library_file(path, config=config)
    if not result or not os.path.isfile(result):
        return "failed", "kcc-c2e produced no CBZ"
    if kcc.leftover_needs_conversion(result):
        return "failed", "still needs conversion after kcc-c2e"
    return "converted", result


def recount(files: dict) -> dict:
    counts = {"converted": 0, "skipped": 0, "failed": 0}
    for record in files.values():
        status = record.get("status")
        if status in counts:
            counts[status] += 1
    return counts


def run(root: str, state_path: str, *, dry_run: bool) -> int:
    if not os.path.isdir(root):
        log("library root is not a directory: %s" % root)
        return 2
    log("scanning %s (legacy state %s is ignored)" % (root, LEGACY_STATE))
    archives = discover(root)
    log("found %s archives under %s" % (len(archives), root))
    state = load_state(state_path)
    files = state["files"]

    for index, path in enumerate(archives, start=1):
        record = files.get(path) or files.get(os.path.abspath(path))
        if _still_done(path, record or {}):
            log("[%s/%s] resume-skip %s" % (index, len(archives), path))
            continue
        log("[%s/%s] convert %s" % (index, len(archives), path))
        try:
            status, detail = convert_one(path, dry_run=dry_run)
        except Exception as e:
            status, detail = "failed", str(e)
        files[path] = {
            "status": status,
            "detail": detail,
            "result": detail if status == "converted" and not dry_run else path,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        state["files"] = files
        state["counts"] = recount(files)
        if not dry_run:
            save_state(state_path, state)
        log("[%s/%s] %s %s" % (index, len(archives), status, detail))

    state["counts"] = recount(files)
    if not dry_run:
        save_state(state_path, state)
    counts = state["counts"]
    remaining = sum(1 for path in archives if kcc.leftover_needs_conversion(path))
    log(
        "finished converted=%s skipped=%s failed=%s remaining=%s total=%s"
        % (counts["converted"], counts["skipped"], counts["failed"], remaining, len(archives))
    )
    return 1 if counts["failed"] else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", nargs="?", default=DEFAULT_ROOT, help="library directory to walk")
    parser.add_argument("--state", default=DEFAULT_STATE, help="resume-safe JSON state path")
    parser.add_argument("--dry-run", action="store_true", help="log what would convert without writing")
    args = parser.parse_args()
    return run(os.path.abspath(args.root), os.path.abspath(args.state), dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
