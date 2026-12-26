#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#  It is free software: you can redistribute it and/or modify it under the
#  terms of the GNU General Public License, version 3 or later.

"""Suwayomi sidecar client used as the ``DDL(Suwayomi)`` search provider.

Suwayomi stays in its own container. Comicarr talks GraphQL for search,
chapter listing and enqueue, then pulls the finished CBZ over HTTP. Mapping
from a Comicarr Series to a Suwayomi manga id is stored in ``suwayomi_map``.
"""

from __future__ import annotations

import os
import re
import time
import zipfile
from difflib import SequenceMatcher
from urllib.parse import urljoin, urlparse

import requests
from sqlalchemy import select

from comicarr.app.common import series_kind
from comicarr.app.common.remote_artifacts import resolve_remote_artifact_path, safe_remote_filename
from comicarr.app.common.user_agent import app_user_agent
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import comics, suwayomi_map
from comicarr.app.downloads.ddl_commands import DDLCommand, DDLCommandError
from comicarr.app.downloads.service import queue_ddl_download
from comicarr.app.search import progress

_PROVIDER = "DDL(Suwayomi)"
_LINK_TYPE = "SUWAYOMI"
_AUTO_BIND_SCORE = 0.92
_MAX_SOURCES = 8
_PUNCT = re.compile(r"[^a-z0-9]+")


def _config():
    return runtime.current().config


def _timeout():
    try:
        value = int(getattr(_config(), "SUWAYOMI_TIMEOUT", 300) or 300)
    except (TypeError, ValueError):
        value = 300
    return max(30, value)


def _base_url():
    raw = str(getattr(_config(), "SUWAYOMI_URL", "") or "").strip().rstrip("/")
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return raw


def _auth():
    username = str(getattr(_config(), "SUWAYOMI_USERNAME", "") or "").strip()
    password = str(getattr(_config(), "SUWAYOMI_PASSWORD", "") or "")
    if username:
        return (username, password)
    return None


def _headers():
    return {"User-Agent": app_user_agent(), "Accept": "application/json"}


def _session():
    session = requests.Session()
    session.headers.update(_headers())
    auth = _auth()
    if auth:
        session.auth = auth
    return session


def graphql(query, variables=None, timeout=30):
    """POST one GraphQL operation to the configured Suwayomi server."""
    base = _base_url()
    if not base:
        raise requests.RequestException("Suwayomi URL is not configured")
    response = _session().post(
        urljoin(base + "/", "api/graphql"),
        json={"query": query, "variables": variables or {}},
        timeout=timeout,
    )
    response.raise_for_status()
    payload = response.json()
    errors = payload.get("errors") or []
    if errors:
        message = errors[0].get("message") if isinstance(errors[0], dict) else str(errors[0])
        raise requests.RequestException(message or "Suwayomi GraphQL error")
    return payload.get("data") or {}


def ping():
    """Return True when the sidecar answers GraphQL."""
    data = graphql("{ aboutServer { name version } }", timeout=10)
    about = data.get("aboutServer") or {}
    return bool(about.get("name") or about.get("version"))


def _normalize_title(value):
    return _PUNCT.sub(" ", str(value or "").casefold()).strip()


def title_score(wanted, candidate):
    left = _normalize_title(wanted)
    right = _normalize_title(candidate)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    return SequenceMatcher(None, left, right).ratio()


def chapter_matches(chapter_number, issue):
    try:
        return abs(float(chapter_number) - float(str(issue).strip())) < 0.001
    except (TypeError, ValueError):
        return str(chapter_number).strip() == str(issue).strip()


def _source_ids():
    configured = [
        item.strip() for item in str(getattr(_config(), "SUWAYOMI_SOURCE_IDS", "") or "").split(",") if item.strip()
    ]
    if configured:
        ids = []
        for item in configured:
            try:
                ids.append(int(item))
            except ValueError:
                continue
        return ids[:_MAX_SOURCES]
    languages = {
        item.strip().casefold()
        for item in str(getattr(_config(), "SUWAYOMI_LANGUAGES", "en") or "en").split(",")
        if item.strip()
    } or {"en"}
    data = graphql(
        """
        query Sources {
          sources {
            nodes { id lang isNsfw }
          }
        }
        """
    )
    nodes = ((data.get("sources") or {}).get("nodes")) or []
    ids = []
    for node in nodes:
        lang = str(node.get("lang") or "").casefold()
        if languages and lang not in languages and lang != "all":
            continue
        try:
            ids.append(int(node["id"]))
        except (KeyError, TypeError, ValueError):
            continue
        if len(ids) >= _MAX_SOURCES:
            break
    return ids


def _load_map(comic_id):
    try:
        return db.select_one(select(suwayomi_map).where(suwayomi_map.c.ComicID == comic_id))
    except Exception:
        return None


def _save_map(comic_id, source_id, manga_id, title):
    db.upsert(
        "suwayomi_map",
        {
            "ComicID": comic_id,
            "SourceID": str(source_id),
            "MangaID": int(manga_id),
            "Title": title,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
        {"ComicID": comic_id},
    )


def _series_row(comic_id):
    try:
        return db.select_one(select(comics).where(comics.c.ComicID == comic_id))
    except Exception:
        return None


def _is_manga_series(is_info):
    comic_id = is_info.get("ComicID")
    row = _series_row(comic_id)
    if row is not None:
        return series_kind.is_manga(row)
    return str(comic_id or "").startswith(("md-", "mal-"))


def _search_source(source_id, query):
    data = graphql(
        """
        mutation Search($source: LongString!, $query: String!) {
          fetchSourceManga(input: {source: $source, type: SEARCH, page: 1, query: $query}) {
            mangas { id title sourceId }
          }
        }
        """,
        {"source": str(int(source_id)), "query": query},
        timeout=45,
    )
    return ((data.get("fetchSourceManga") or {}).get("mangas")) or []


def bind_series(comic_id, title):
    """Return a stored or newly auto-bound Suwayomi mapping, or None."""
    stored = _load_map(comic_id)
    if stored and stored.get("MangaID") is not None:
        return stored
    if not getattr(_config(), "SUWAYOMI_AUTO_BIND", True):
        return None
    best = None
    best_score = 0.0
    for source_id in _source_ids():
        try:
            mangas = _search_source(source_id, title)
        except requests.RequestException as e:
            logger.warn("[SUWAYOMI-DDL] source %s search failed: %s" % (source_id, type(e).__name__))
            continue
        for manga in mangas:
            score = title_score(title, manga.get("title"))
            if score > best_score:
                best_score = score
                best = (source_id, manga, score)
        if best_score >= 1.0:
            break
    if best is None or best_score < _AUTO_BIND_SCORE:
        return None
    source_id, manga, _score = best
    _save_map(comic_id, source_id, manga["id"], manga.get("title") or title)
    return _load_map(comic_id) or {
        "ComicID": comic_id,
        "SourceID": str(source_id),
        "MangaID": int(manga["id"]),
        "Title": manga.get("title") or title,
    }


def _chapters_for(manga_id):
    data = graphql(
        """
        mutation Chapters($id: Int!) {
          fetchMangaAndChapters(input: {id: $id, fetchManga: true, fetchChapters: true}) {
            manga { id title }
            chapters { id chapterNumber name scanlator pageCount isDownloaded }
          }
        }
        """,
        {"id": int(manga_id)},
        timeout=60,
    )
    payload = data.get("fetchMangaAndChapters") or {}
    return payload.get("chapters") or []


def pick_chapter(chapters, issue):
    matches = [chapter for chapter in chapters if chapter_matches(chapter.get("chapterNumber"), issue)]
    if not matches:
        return None
    scanlators = [
        item.strip().casefold()
        for item in str(getattr(_config(), "SUWAYOMI_SCANLATORS", "") or "").split(",")
        if item.strip()
    ]

    def rank(chapter):
        downloaded = 0 if chapter.get("isDownloaded") else 1
        scanlator = str(chapter.get("scanlator") or "").strip().casefold()
        if scanlators:
            pref = scanlators.index(scanlator) if scanlator in scanlators else len(scanlators)
        else:
            pref = 0
        pages = -int(chapter.get("pageCount") or 0)
        return (downloaded, pref, pages, int(chapter.get("id") or 0))

    matches.sort(key=rank)
    return matches[0]


def _handoff(entry, is_info, provider_stat, query):
    title = entry["title"]
    return {
        **entry,
        "downloadit": True,
        "chkit": None,
        "ComicTitle": title,
        "ComicName": is_info.get("ComicName"),
        "IssueNumber": str(is_info.get("IssueNumber") or "").strip(),
        "IssueID": is_info.get("IssueID"),
        "ComicID": is_info.get("ComicID"),
        "nzbtitle": title,
        "nzbid": entry["id"],
        "comyear": str(is_info.get("ComicYear") or ""),
        "nzbprov": _PROVIDER,
        "tmpprov": _PROVIDER,
        "newznab": None,
        "torznab": None,
        "provider_stat": provider_stat,
        "oneoff": is_info.get("oneoff", False),
        "IssueDate": is_info.get("IssueDate"),
        "pack": False,
        "pack_numbers": None,
        "pack_issuelist": None,
        "entry": entry,
        "query": query,
    }


class Suwayomi:
    def __init__(self, query=None, provider_stat=None):
        self.query = query
        self.provider_stat = provider_stat

    def ddl_search(self, is_info):
        if not getattr(_config(), "ENABLE_SUWAYOMI", False) or not _base_url():
            return "no results"
        if not _is_manga_series(is_info or {}):
            return "no results"
        comic_id = is_info.get("ComicID")
        issue = str(is_info.get("IssueNumber") or "").strip()
        title = self.query or is_info.get("ComicName")
        if not comic_id or not issue or not title:
            return "no results"
        try:
            mapping = bind_series(comic_id, title)
            if not mapping:
                return "no results"
            chapter = pick_chapter(_chapters_for(mapping["MangaID"]), issue)
        except requests.RequestException as e:
            logger.warn("[SUWAYOMI-DDL] search failed: %s" % type(e).__name__)
            progress.report_provider_failure(_PROVIDER, "provider_unavailable", "Suwayomi unavailable")
            return "no results"
        if not chapter:
            return "no results"
        entry = {
            "id": str(chapter["id"]),
            "link": str(chapter["id"]),
            "title": "%s c%s" % (title, issue),
            "series": title,
            "year": str(is_info.get("ComicYear") or ""),
            "size": "0",
            "site": _PROVIDER,
            "pubdate": "",
        }
        return [_handoff(entry, is_info, self.provider_stat, title)]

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
            "link_type": _LINK_TYPE,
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
            logger.warn("[SUWAYOMI-DDL] refusing chapter handoff: %s" % e)
            return {"success": False}


def _chapter_downloaded(chapter_id):
    data = graphql(
        """
        query Chapter($id: Int!) {
          chapter(id: $id) { id isDownloaded }
        }
        """,
        {"id": int(chapter_id)},
        timeout=20,
    )
    chapter = data.get("chapter") or {}
    return bool(chapter.get("isDownloaded"))


def _enqueue(chapter_id):
    graphql(
        """
        mutation Enqueue($id: Int!) {
          enqueueChapterDownload(input: {id: $id}) {
            downloadStatus { state }
          }
        }
        """,
        {"id": int(chapter_id)},
        timeout=45,
    )


def _wait_until_downloaded(chapter_id):
    deadline = time.time() + _timeout()
    while time.time() < deadline:
        if _chapter_downloaded(chapter_id):
            return True
        time.sleep(2)
    return _chapter_downloaded(chapter_id)


def _valid_cbz(path):
    try:
        with zipfile.ZipFile(path) as archive:
            names = [name for name in archive.namelist() if not name.endswith("/")]
            return bool(names)
    except (OSError, zipfile.BadZipFile):
        return False


def download_chapter(item):
    """Enqueue the Suwayomi chapter if needed and save its CBZ into DDL_LOCATION."""
    chapter_id = item.get("link") or item.get("id")
    filename = safe_remote_filename("%s.cbz" % os.path.splitext(item.get("filename") or "chapter")[0])
    fail = {"success": False, "filename": filename, "path": None, "link_type_failure": _LINK_TYPE}
    try:
        if not _chapter_downloaded(chapter_id):
            _enqueue(chapter_id)
            if not _wait_until_downloaded(chapter_id):
                logger.warn("[SUWAYOMI-DDL] chapter %s did not finish downloading" % chapter_id)
                return fail
        base = _base_url()
        target = resolve_remote_artifact_path(runtime.current().config.DDL_LOCATION, filename)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        temporary = str(target) + ".part"
        downloaded = False
        # Suwayomi stable still serves the CBZ from the v1 REST path. Newer
        # builds may drop that route, so fall back to the unversioned path.
        for path in (
            "api/v1/chapter/%s/download" % chapter_id,
            "api/chapter/%s/download" % chapter_id,
        ):
            with _session().get(
                urljoin(base + "/", path),
                timeout=_timeout(),
                stream=True,
            ) as response:
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                with open(temporary, "wb") as handle:
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if chunk:
                            handle.write(chunk)
                downloaded = True
                break
        if not downloaded or not _valid_cbz(temporary):
            if os.path.exists(temporary):
                os.remove(temporary)
            return fail
        os.replace(temporary, target)
        return {"success": True, "filename": filename, "path": str(target)}
    except (KeyError, TypeError, ValueError, requests.RequestException, OSError) as e:
        logger.warn("[SUWAYOMI-DDL] chapter download failed: %s" % type(e).__name__)
        return fail
