#  Copyright (C) 2012–2024 Mylar3 contributors
#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#  Originally based on Mylar3 (https://github.com/mylar3/mylar3).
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

"""MangaDex-backed DDL search seam used by ``comicarr.app.search.engine``.

Mylar3 shipped this module as a placeholder (``EXT_SERVER = False``) for an
optional drop-in that defined ``MegaNZ``. The compatibility name remains
because persisted provider settings use ``DDL(External)``. For manga it now
selects a MangaDex chapter and hands it to MangaDex@Home; comics still fall
through without claiming a result.

``comicarr.app.downloads.ddl.mega.MegaNZ`` is a different class: it downloads
Mega.nz links (GetComics GC-Mega) and is not a search client.
"""

import os
import tempfile
import time
import zipfile

import requests
from sqlalchemy import select

from comicarr.app.common import series_kind
from comicarr.app.common.remote_artifacts import resolve_remote_artifact_path, safe_remote_filename
from comicarr.app.common.user_agent import app_user_agent
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import comics
from comicarr.app.downloads.ddl_commands import DDLCommand, DDLCommandError
from comicarr.app.downloads.service import queue_ddl_download
from comicarr.app.search import progress

EXT_SERVER = False

_PROVIDER = "DDL(External)"
_UNAVAILABLE = "MangaDex chapter is unavailable"
_warned = False
_API = "https://api.mangadex.org"


def _note_unavailable(consequence):
    """Say once per process, at warn, that the client is missing; fdebug after that.

    The stub runs once per alternate name per Wanted issue on every search
    cycle, so a warn on every call fills a quiet log with one static line.
    """
    global _warned
    message = "[%s] %s; %s" % (_PROVIDER, _UNAVAILABLE, consequence)
    if _warned:
        logger.fdebug(message)
        return
    logger.warn(message)
    _warned = True


class MegaNZ(object):
    def __init__(self, query=None, provider_stat=None):
        self.query = query
        self.provider_stat = provider_stat

    def ddl_search(self, is_info=None):
        if not is_info:
            _note_unavailable("returning no results")
            progress.report_provider_failure(_PROVIDER, "provider_unavailable", "External search server client is not installed")
            return "no results"
        comic_id = is_info.get("ComicID")
        manga_id = series_kind.strip_prefix(comic_id)
        if str(comic_id or "").startswith("mal-"):
            try:
                manga_id = series_kind.chapter_source_id(
                    db.select_one(select(comics).where(comics.c.ComicID == comic_id))
                )
            except Exception:
                manga_id = None
        issue = str(is_info.get("IssueNumber") or "").strip()
        if not manga_id or not issue or not (
            str(comic_id or "").startswith("md-") or str(comic_id or "").startswith("mal-")
        ):
            progress.report_provider_failure(_PROVIDER, "provider_unavailable", "External search server client is not installed")
            return "no results"
        languages = [
            item.strip().lower()
            for item in str(getattr(runtime.current().config, "MANGADEX_LANGUAGES", "en")).split(",")
            if item.strip()
        ] or ["en"]
        try:
            response = requests.get(
                f"{_API}/chapter",
                params={
                    "manga": manga_id,
                    "translatedLanguage[]": languages,
                    "limit": 100,
                    "order[createdAt]": "asc",
                },
                headers={"User-Agent": app_user_agent()},
                timeout=30,
            )
            response.raise_for_status()
            chapters = response.json().get("data", [])
        except requests.RequestException as e:
            logger.warn("[MANGADEX-DDL] chapter lookup failed: %s" % type(e).__name__)
            progress.report_provider_failure(_PROVIDER, "provider_unavailable", "MangaDex API unavailable")
            return "no results"
        candidates = [
            chapter
            for chapter in chapters
            if str(chapter.get("attributes", {}).get("chapter") or "") == issue
            and not chapter.get("attributes", {}).get("externalUrl")
            and int(chapter.get("attributes", {}).get("pages") or 0) > 0
        ]
        if not candidates:
            return "no results"
        # MangaDex returns duplicate scanlations. The configured language order
        # is primary, then the earliest published usable upload is deterministic.
        candidates.sort(
            key=lambda chapter: (
                languages.index(chapter.get("attributes", {}).get("translatedLanguage"))
                if chapter.get("attributes", {}).get("translatedLanguage") in languages
                else len(languages),
                chapter.get("attributes", {}).get("publishAt") or "",
                chapter.get("id") or "",
            )
        )
        chapter = candidates[0]
        return [
            {
                "id": chapter["id"],
                "link": chapter["id"],
                "title": "%s c%s" % (self.query or is_info.get("ComicName"), issue),
                "series": self.query or is_info.get("ComicName"),
                "year": str(is_info.get("ComicYear") or ""),
                "size": "0",
                "site": _PROVIDER,
                "pubdate": chapter.get("attributes", {}).get("publishAt") or "",
            }
        ]

    def queue_the_download(self, cinfo, comicinfo=None, pack_info=None):
        required = ("id", "link", "series", "comicid", "issueid", "filename")
        if not isinstance(cinfo, dict) or any(not cinfo.get(key) for key in required):
            _note_unavailable("cannot queue a download")
            return {"success": False}
        values = {
            "id": cinfo["id"],
            "link": cinfo["link"],
            "site": _PROVIDER,
            "series": cinfo["series"],
            "year": cinfo.get("year"),
            "size": cinfo.get("size"),
            "comicid": cinfo["comicid"],
            "issueid": cinfo["issueid"],
            "oneoff": cinfo.get("oneoff", False),
            "link_type": "MD-Home",
            "filename": cinfo["filename"],
            "mainlink": None,
            "comicinfo": comicinfo,
            "packinfo": pack_info,
            "remote_filesize": 0,
            "resume": None,
            "issues": cinfo.get("issues"),
            "pack": False,
        }
        try:
            return queue_ddl_download(DDLCommand.from_mapping(values).to_queue_item())
        except (KeyError, DDLCommandError) as e:
            logger.warn("[MANGADEX-DDL] refusing chapter handoff: %s" % e)
            return {"success": False}


def download_mangadex_chapter(item):
    """Fetch one MangaDex@Home chapter into a zero-padded CBZ without host auth."""
    chapter_id = item["link"]
    try:
        response = requests.get(f"{_API}/at-home/server/{chapter_id}", headers={"User-Agent": app_user_agent()}, timeout=30)
        response.raise_for_status()
        server = response.json()
        base = server["baseUrl"]
        chapter = server["chapter"]
        page_urls = [f"{base}/data/{chapter['hash']}/{name}" for name in chapter.get("data", [])]
        if not page_urls:
            return {"success": False, "filename": item["filename"], "path": None, "link_type_failure": "MD-Home"}
        filename = safe_remote_filename(
            "%s.cbz" % os.path.splitext(item["filename"])[0]
        )
        target = resolve_remote_artifact_path(runtime.current().config.DDL_LOCATION, filename)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with tempfile.TemporaryDirectory(dir=os.path.dirname(target)) as staging:
            for index, url in enumerate(page_urls, 1):
                for attempt in range(3):
                    image = requests.get(url, timeout=30)  # MangaDex@Home image hosts require no authentication.
                    if image.status_code != 429:
                        image.raise_for_status()
                        break
                    time.sleep(int(image.headers.get("Retry-After", "1")) * (attempt + 1))
                else:
                    return {"success": False, "filename": filename, "path": None, "link_type_failure": "MD-Home"}
                extension = os.path.splitext(url)[1] or ".jpg"
                with open(os.path.join(staging, "%04d%s" % (index, extension)), "wb") as handle:
                    handle.write(image.content)
            temporary = target + ".part"
            with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
                for name in sorted(os.listdir(staging)):
                    archive.write(os.path.join(staging, name), name)
            os.replace(temporary, target)
        return {"success": True, "filename": filename, "path": target}
    except (KeyError, requests.RequestException, OSError, zipfile.BadZipFile) as e:
        logger.warn("[MANGADEX-DDL] chapter download failed: %s" % type(e).__name__)
        return {"success": False, "filename": item.get("filename"), "path": None, "link_type_failure": "MD-Home"}
