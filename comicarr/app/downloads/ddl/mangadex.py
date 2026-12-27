#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#  It is free software: you can redistribute it and/or modify it under the
#  terms of the GNU General Public License, version 3 or later.

"""MangaDex chapter direct-download provider."""

import os
import tempfile
import time
import zipfile

import requests
from sqlalchemy import select

from comicarr.app.common import series_kind
from comicarr.app.common.remote_artifacts import cbz_download_filename, resolve_remote_artifact_path
from comicarr.app.common.user_agent import app_user_agent
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import comics
from comicarr.app.downloads.ddl_commands import DDLCommand, DDLCommandError
from comicarr.app.downloads.service import queue_ddl_download
from comicarr.app.search import progress

_API = "https://api.mangadex.org"
_PROVIDER = "DDL(External)"


class MangaDex:
    def __init__(self, query=None, provider_stat=None):
        self.query = query
        self.provider_stat = provider_stat

    def ddl_search(self, is_info):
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
        if not manga_id or not issue:
            return "no results"
        languages = [
            item.strip().lower()
            for item in str(getattr(runtime.current().config, "MANGADEX_LANGUAGES", "en")).split(",")
            if item.strip()
        ] or ["en"]
        try:
            response = requests.get(
                f"{_API}/chapter",
                params={"manga": manga_id, "translatedLanguage[]": languages, "limit": 100, "order[createdAt]": "asc"},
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
        title = "%s c%s" % (self.query or is_info.get("ComicName"), issue)
        entry = {
            "id": chapter["id"],
            "link": chapter["id"],
            "title": title,
            "series": self.query or is_info.get("ComicName"),
            "year": str(is_info.get("ComicYear") or ""),
            "size": "0",
            "site": _PROVIDER,
            "pubdate": chapter.get("attributes", {}).get("publishAt") or "",
        }
        # ``verification`` predates direct chapter sources and accepts the
        # evaluated-release handoff shape, rather than a provider's raw entry.
        # MangaDex has already matched an exact, local chapter, so make that
        # handoff directly instead of passing it through comic-release rules.
        return [
            {
                **entry,
                "downloadit": True,
                "chkit": None,
                "ComicTitle": title,
                "ComicName": is_info.get("ComicName"),
                "IssueNumber": issue,
                "IssueID": is_info.get("IssueID"),
                "ComicID": is_info.get("ComicID"),
                "nzbtitle": title,
                "nzbid": chapter["id"],
                "comyear": str(is_info.get("ComicYear") or ""),
                "nzbprov": _PROVIDER,
                "tmpprov": _PROVIDER,
                "newznab": None,
                "torznab": None,
                "provider_stat": self.provider_stat,
                "oneoff": is_info.get("oneoff", False),
                "IssueDate": is_info.get("IssueDate"),
                "pack": False,
                "pack_numbers": None,
                "pack_issuelist": None,
                "entry": entry,
            }
        ]

    def queue_the_download(self, cinfo, comicinfo=None, pack_info=None):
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


def download_chapter(item):
    """Fetch one MangaDex@Home chapter into a zero-padded CBZ without host auth."""
    try:
        response = requests.get(
            f"{_API}/at-home/server/{item['link']}", headers={"User-Agent": app_user_agent()}, timeout=30
        )
        response.raise_for_status()
        server = response.json()
        base, chapter = server["baseUrl"], server["chapter"]
        pages = [f"{base}/data/{chapter['hash']}/{name}" for name in chapter.get("data", [])]
        if not pages:
            return {"success": False, "filename": item["filename"], "path": None, "link_type_failure": "MD-Home"}
        filename = cbz_download_filename(item["filename"])
        target = resolve_remote_artifact_path(runtime.current().config.DDL_LOCATION, filename)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with tempfile.TemporaryDirectory(dir=os.path.dirname(target)) as staging:
            for index, url in enumerate(pages, 1):
                for attempt in range(3):
                    image = requests.get(url, timeout=30)
                    if image.status_code != 429:
                        image.raise_for_status()
                        break
                    time.sleep(int(image.headers.get("Retry-After", "1")) * (attempt + 1))
                else:
                    return {"success": False, "filename": filename, "path": None, "link_type_failure": "MD-Home"}
                with open(
                    os.path.join(staging, "%04d%s" % (index, os.path.splitext(url)[1] or ".jpg")), "wb"
                ) as handle:
                    handle.write(image.content)
            temporary = target.with_name(target.name + ".part")
            with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
                for name in sorted(os.listdir(staging)):
                    archive.write(os.path.join(staging, name), name)
            os.replace(temporary, target)
        return {"success": True, "filename": filename, "path": str(target)}
    except (KeyError, TypeError, ValueError, requests.RequestException, OSError, zipfile.BadZipFile) as e:
        logger.warn("[MANGADEX-DDL] chapter download failed: %s" % type(e).__name__)
        return {"success": False, "filename": item.get("filename"), "path": None, "link_type_failure": "MD-Home"}
