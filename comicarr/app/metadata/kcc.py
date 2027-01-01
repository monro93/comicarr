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

"""Convert newly ingested comics with Kindle Comic Converter (kcc-c2e).

KOReader on a Kindle Colorsoft crashes on huge source CBZs. KCC downscales
pages to the Colorsoft panel (profile ``KCS``) and writes a CBZ, which is
what KOReader reads best. ``--keepcomicinfo 1`` puts the original
``ComicInfo.xml`` back in that CBZ so series and issue survive.

Existing library files are never walked. Callers run this only on a file
that just landed from download post-processing or import.
"""

from __future__ import annotations

import os
import shutil
import stat as stat_mod
import subprocess
import tempfile
import zipfile

from comicarr.app.core import logger, runtime

MODULE = "[KCC]"

# Official KCC device profile for Kindle Colorsoft (2024), 1272x1696.
DEFAULT_PROFILE = "KCS"
DEFAULT_FORMAT = "CBZ"
COLORSOFT_SIZE = (1272, 1696)
CONVERTIBLE_EXTENSIONS = (".cbz", ".cbr", ".cb7", ".zip", ".rar", ".pdf")
# Large issues can take several minutes; this is a ceiling, not a target.
CONVERT_TIMEOUT_SECONDS = 1800


def conversion_enabled(config=None) -> bool:
    """True when Settings has Kindle Comic Converter on."""
    cfg = config if config is not None else getattr(runtime.current(), "config", None)
    return getattr(cfg, "ENABLE_KCC", False) is True


def profile_for(config=None) -> str:
    """KCC ``-p`` value. Defaults to Colorsoft (``KCS``)."""
    cfg = config if config is not None else getattr(runtime.current(), "config", None)
    value = getattr(cfg, "KCC_PROFILE", None) if cfg is not None else None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return DEFAULT_PROFILE


def c2e_command() -> str | None:
    """Path to ``kcc-c2e``, or None when the image/host does not have KCC."""
    override = os.environ.get("COMICARR_KCC_C2E")
    if override:
        return override if os.path.isfile(override) or shutil.which(override) else None
    return shutil.which("kcc-c2e")


def kcc_c2e_args(input_path: str, output_dir: str, stem: str, *, profile: str = DEFAULT_PROFILE) -> list[str]:
    """CLI flags Comicarr always uses for Colorsoft / KOReader."""
    return [
        "--profile",
        profile,
        "--format",
        DEFAULT_FORMAT,
        "--forcecolor",
        "--keepcomicinfo",
        "1",
        "--metadatatitle",
        "1",
        "--output",
        output_dir,
        "--filename",
        stem,
        input_path,
    ]


def convert_library_file(path: str, *, config=None, narrate=None) -> str:
    """Convert ``path`` in place when the KCC setting is on.

    Returns the library path to keep using: the converted CBZ on success,
    or ``path`` unchanged when the setting is off, KCC is missing, the
    file is not convertible, or conversion fails. Failures never delete
    the original.
    """
    if not path or not conversion_enabled(config):
        return path
    if not os.path.isfile(path):
        logger.warn("%s Skipping conversion; not a file: %s" % (MODULE, path))
        return path

    extension = os.path.splitext(path)[1].lower()
    if extension not in CONVERTIBLE_EXTENSIONS:
        logger.fdebug("%s Skipping conversion; unsupported type %s" % (MODULE, extension))
        return path

    binary = c2e_command()
    if binary is None:
        logger.warn(
            "%s Kindle conversion is on, but kcc-c2e is not on PATH. "
            "Use the Comicarr Docker image, or install Kindle Comic Converter." % MODULE
        )
        return path

    profile = profile_for(config)
    stem = os.path.splitext(os.path.basename(path))[0]
    try:
        source_stat = os.stat(path)
    except OSError:
        source_stat = None
    output_dir = tempfile.mkdtemp(prefix="comicarr-kcc-")
    command = [binary, *kcc_c2e_args(path, output_dir, stem, profile=profile)]
    logger.info("%s Converting %s for Kindle Colorsoft (%s, CBZ)" % (MODULE, os.path.basename(path), profile))
    if narrate is not None:
        narrate("Kindle Colorsoft conversion (KCC %s) of %s..." % (profile, os.path.basename(path)))

    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=CONVERT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        logger.error("%s Conversion timed out for %s" % (MODULE, path))
        _cleanup_dir(output_dir)
        return path
    except OSError as e:
        logger.error("%s Could not run kcc-c2e for %s [%s]" % (MODULE, path, e))
        _cleanup_dir(output_dir)
        return path

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        logger.error(
            "%s kcc-c2e failed for %s (exit %s)%s"
            % (MODULE, path, completed.returncode, (": " + detail) if detail else "")
        )
        _cleanup_dir(output_dir)
        return path

    converted = _find_output_cbz(output_dir, stem)
    if converted is None:
        logger.error("%s kcc-c2e produced no CBZ for %s" % (MODULE, path))
        _cleanup_dir(output_dir)
        return path

    destination = os.path.splitext(path)[0] + ".cbz"
    try:
        _install_converted(converted, destination, source_stat=source_stat)
    except OSError as e:
        logger.error("%s Could not replace %s with the converted CBZ [%s]" % (MODULE, path, e))
        _cleanup_dir(output_dir)
        return path

    if os.path.abspath(path) != os.path.abspath(destination) and os.path.lexists(path):
        try:
            os.remove(path)
        except OSError as e:
            logger.warn("%s Converted %s but could not remove the original [%s]" % (MODULE, path, e))

    _cleanup_dir(output_dir)
    logger.info("%s Wrote Kindle Colorsoft CBZ: %s" % (MODULE, os.path.basename(destination)))
    if narrate is not None:
        narrate("Kindle Colorsoft conversion wrote %s" % os.path.basename(destination))
    return destination


def leftover_needs_conversion(path: str) -> bool:
    """True when a library archive still needs a Colorsoft pass.

    Leftover ``.cbr`` files always need conversion: a previous run could not
    unpack RAR5 with ``unrar-free``, and page names inside a RAR cannot be
    inspected without extracting. A ``.cbz`` is already done when it has KCC
    page names (``kcc-*``) or its pages already fit the Colorsoft panel.
    """
    if not path or not os.path.isfile(path):
        return False
    extension = os.path.splitext(path)[1].lower()
    if extension == ".cbr" or extension == ".rar":
        return True
    if extension not in (".cbz", ".zip", ".cb7"):
        return False
    return not _cbz_already_colorsoft(path)


def _cbz_already_colorsoft(path: str) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            names = [info.filename for info in archive.infolist() if not info.is_dir()]
            if any(os.path.basename(name).lower().startswith("kcc-") for name in names):
                return True
            sizes = [_zip_image_size(archive, name) for name in names]
    except (OSError, zipfile.BadZipFile):
        return False
    measured = [size for size in sizes if size is not None]
    if not measured:
        return False
    limit_w, limit_h = COLORSOFT_SIZE
    return all(min(w, h) <= min(limit_w, limit_h) and max(w, h) <= max(limit_w, limit_h) for w, h in measured)


def _zip_image_size(archive: zipfile.ZipFile, name: str) -> tuple[int, int] | None:
    lowered = name.lower()
    if not lowered.endswith((".jpg", ".jpeg", ".png", ".webp")):
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with archive.open(name) as handle:
            with Image.open(handle) as image:
                return image.size
    except (OSError, ValueError):
        return None


def _find_output_cbz(output_dir: str, stem: str) -> str | None:
    preferred = os.path.join(output_dir, stem + ".cbz")
    if os.path.isfile(preferred):
        return preferred
    found = [
        os.path.join(output_dir, name)
        for name in os.listdir(output_dir)
        if name.lower().endswith(".cbz") and os.path.isfile(os.path.join(output_dir, name))
    ]
    if len(found) == 1:
        return found[0]
    return None


def _install_converted(converted: str, destination: str, *, source_stat=None) -> None:
    """Move the converted CBZ onto ``destination`` without leaving a partial file."""
    directory = os.path.dirname(destination) or "."
    fd, staged = tempfile.mkstemp(prefix=".comicarr-kcc-", suffix=".cbz", dir=directory)
    os.close(fd)
    try:
        shutil.copy2(converted, staged)
        os.replace(staged, destination)
        _restore_stat(destination, source_stat)
    except Exception:
        try:
            os.remove(staged)
        except OSError:
            pass
        raise


def _restore_stat(path: str, source_stat) -> None:
    """Put uid/gid/mode from the original archive onto the converted CBZ.

    ``mkstemp`` stages as 0600 owned by the converting process. Library files
    are often 82:82 with a world-readable mode; keep that after in-place replace.
    """
    if source_stat is None:
        return
    try:
        os.chmod(path, stat_mod.S_IMODE(source_stat.st_mode))
    except OSError as e:
        logger.warn("%s Could not restore mode on %s [%s]" % (MODULE, path, e))
    try:
        os.chown(path, source_stat.st_uid, source_stat.st_gid)
    except OSError as e:
        logger.warn("%s Could not restore ownership on %s [%s]" % (MODULE, path, e))


def _cleanup_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)
