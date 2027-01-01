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
import subprocess
import tempfile

from comicarr.app.core import logger, runtime

MODULE = "[KCC]"

# Official KCC device profile for Kindle Colorsoft (2024), 1272x1696.
DEFAULT_PROFILE = "KCS"
DEFAULT_FORMAT = "CBZ"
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
        _install_converted(converted, destination)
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


def _install_converted(converted: str, destination: str) -> None:
    """Move the converted CBZ onto ``destination`` without leaving a partial file."""
    directory = os.path.dirname(destination) or "."
    fd, staged = tempfile.mkstemp(prefix=".comicarr-kcc-", suffix=".cbz", dir=directory)
    os.close(fd)
    try:
        shutil.copy2(converted, staged)
        os.replace(staged, destination)
    except Exception:
        try:
            os.remove(staged)
        except OSError:
            pass
        raise


def _cleanup_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)
