#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License, version 3 or later.

"""Unit tests for the Suwayomi DDL sidecar client."""

import io
import zipfile
from types import SimpleNamespace

from comicarr.app.downloads.ddl import suwayomi
from comicarr.app.downloads.ddl_commands import DDLCommand
from comicarr.app.search.providers import effective_provider_plan


def _config(**overrides):
    values = dict(
        ENABLE_DDL=True,
        ENABLE_GETCOMICS=False,
        ENABLE_EXTERNAL_SERVER=False,
        ENABLE_SUWAYOMI=True,
        SUWAYOMI_URL="http://suwayomi:4567",
        SUWAYOMI_USERNAME="",
        SUWAYOMI_PASSWORD="",
        SUWAYOMI_SOURCE_IDS="11",
        SUWAYOMI_LANGUAGES="en",
        SUWAYOMI_SCANLATORS="",
        SUWAYOMI_TIMEOUT=30,
        SUWAYOMI_AUTO_BIND=True,
        DDL_LOCATION="/tmp",
        PROVIDER_ORDER={},
        NEWZNAB=False,
        EXTRA_NEWZNABS=[],
        ENABLE_TORRENT_SEARCH=False,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_provider_plan_includes_suwayomi_when_enabled():
    plan = effective_provider_plan(_config())
    assert [candidate.name for candidate in plan] == ["DDL(Suwayomi)"]


def test_suwayomi_has_a_fixed_provider_search_identity():
    from comicarr.app.config.ini import Config

    assert Config._provider_search_identity("DDL(Suwayomi)", [], []) == ("DDL(Suwayomi)", "DDL(Suwayomi)", 204)


def test_chapter_match_and_title_score():
    assert suwayomi.chapter_matches(1191.0, "1191")
    assert suwayomi.chapter_matches(10.5, "10.5")
    assert not suwayomi.chapter_matches(12, "11")
    assert suwayomi.title_score("One Piece", "One Piece") == 1.0
    assert suwayomi.title_score("One Piece", "Naruto") < 0.5


def test_pick_chapter_prefers_downloaded_scanlator():
    chapters = [
        {"id": 1, "chapterNumber": 5, "scanlator": "Other", "pageCount": 20, "isDownloaded": False},
        {"id": 2, "chapterNumber": 5, "scanlator": "Official", "pageCount": 18, "isDownloaded": True},
        {"id": 3, "chapterNumber": 6, "scanlator": "Official", "pageCount": 18, "isDownloaded": True},
    ]
    picked = suwayomi.pick_chapter(chapters, "5")
    assert picked["id"] == 2


def test_ddl_search_auto_binds_and_returns_handoff(monkeypatch):
    stored = {}

    def fake_select(stmt):
        table_names = [getattr(table, "name", "") for table in stmt.get_final_froms()]
        if "suwayomi_map" in table_names:
            return stored.get("map")
        return {"ComicID": "mal-13", "ContentType": "manga", "ComicName": "One Piece"}

    def fake_upsert(table, values, keys):
        assert table == "suwayomi_map"
        stored["map"] = values

    calls = []
    search_variables = []

    def fake_graphql(query, variables=None, timeout=30):
        calls.append(query)
        if "fetchSourceManga" in query:
            search_variables.append(variables)
            return {"fetchSourceManga": {"mangas": [{"id": 99, "title": "One Piece", "sourceId": 11}]}}
        if "fetchMangaAndChapters" in query:
            return {
                "fetchMangaAndChapters": {
                    "manga": {"id": 99, "title": "One Piece"},
                    "chapters": [
                        {
                            "id": 501,
                            "chapterNumber": 1191,
                            "name": "Chapter 1191",
                            "scanlator": None,
                            "pageCount": 17,
                            "isDownloaded": False,
                        }
                    ],
                }
            }
        raise AssertionError(query)

    monkeypatch.setattr(suwayomi.runtime.current(), "config", _config(), raising=False)
    monkeypatch.setattr(suwayomi.db, "select_one", fake_select)
    monkeypatch.setattr(suwayomi.db, "upsert", fake_upsert)
    monkeypatch.setattr(suwayomi, "graphql", fake_graphql)
    monkeypatch.setattr(suwayomi.series_kind, "is_manga", lambda _row: True)

    result = suwayomi.Suwayomi(query="One Piece").ddl_search(
        {
            "ComicID": "mal-13",
            "ComicName": "One Piece",
            "IssueNumber": "1191",
            "IssueID": "issue-1191",
            "ComicYear": "1997",
        }
    )

    assert stored["map"]["MangaID"] == 99
    assert result[0]["id"] == "501"
    assert result[0]["site"] == "DDL(Suwayomi)"
    assert result[0]["downloadit"] is True
    assert result[0]["nzbprov"] == "DDL(Suwayomi)"
    assert any("fetchSourceManga" in query for query in calls)
    assert any("LongString" in query for query in calls)
    assert search_variables == [{"source": "11", "query": "One Piece"}]
    assert all("user {" not in query for query in calls)


def test_ddl_search_skips_weak_title_match(monkeypatch):
    monkeypatch.setattr(suwayomi.runtime.current(), "config", _config(), raising=False)
    monkeypatch.setattr(suwayomi.db, "select_one", lambda _stmt: None)
    monkeypatch.setattr(
        suwayomi,
        "graphql",
        lambda query, variables=None, timeout=30: {
            "fetchSourceManga": {"mangas": [{"id": 1, "title": "Completely Different", "sourceId": 11}]}
        },
    )

    result = suwayomi.Suwayomi(query="One Piece").ddl_search(
        {"ComicID": "mal-13", "ComicName": "One Piece", "IssueNumber": "1"}
    )
    assert result == "no results"


def test_queue_uses_suwayomi_link_type(monkeypatch):
    queued = {}

    def fake_queue(item):
        queued.update(item)
        return {"success": True}

    monkeypatch.setattr(suwayomi, "queue_ddl_download", fake_queue)
    result = suwayomi.Suwayomi().queue_the_download(
        {
            "id": "501",
            "link": "501",
            "site": "DDL(Suwayomi)",
            "series": "One Piece",
            "year": "1997",
            "size": "0",
            "comicid": "mal-13",
            "issueid": "issue-1191",
            "filename": "One Piece c1191",
            "oneoff": False,
            "issues": "1191",
        }
    )
    assert result == {"success": True}
    assert queued["link_type"] == "SUWAYOMI"
    assert queued["site"] == "DDL(Suwayomi)"
    DDLCommand.from_mapping(queued)


def test_download_chapter_pulls_cbz(monkeypatch, tmp_path):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("001.jpg", b"page")
    payload = archive.getvalue()

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size=0):
            yield payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Session:
        def get(self, url, timeout=0, stream=False):
            assert url.endswith("/api/v1/chapter/501/download")
            return _Resp()

    monkeypatch.setattr(
        suwayomi.runtime.current(),
        "config",
        _config(DDL_LOCATION=str(tmp_path)),
        raising=False,
    )
    monkeypatch.setattr(suwayomi, "_chapter_downloaded", lambda _id: True)
    monkeypatch.setattr(suwayomi, "_session", lambda: _Session())

    result = suwayomi.download_chapter({"link": "501", "filename": "One Piece c1191.nzb"})
    assert result["success"] is True
    with zipfile.ZipFile(result["path"]) as zf:
        assert zf.read("001.jpg") == b"page"


def test_download_chapter_keeps_decimal_chapter_in_filename(monkeypatch, tmp_path):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("001.jpg", b"page")
    payload = archive.getvalue()

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size=0):
            yield payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Session:
        def get(self, url, timeout=0, stream=False):
            return _Resp()

    monkeypatch.setattr(
        suwayomi.runtime.current(),
        "config",
        _config(DDL_LOCATION=str(tmp_path)),
        raising=False,
    )
    monkeypatch.setattr(suwayomi, "_chapter_downloaded", lambda _id: True)
    monkeypatch.setattr(suwayomi, "_session", lambda: _Session())

    result = suwayomi.download_chapter({"link": "501", "filename": "Berserk.c356.1"})
    assert result["success"] is True
    assert result["filename"] == "Berserk.c356.1.cbz"
    assert result["path"] == str(tmp_path / "Berserk.c356.1.cbz")


def test_download_chapter_falls_back_when_v1_path_is_missing(monkeypatch, tmp_path):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("001.jpg", b"page")
    payload = archive.getvalue()
    seen = []

    class _Resp:
        def __init__(self, status_code):
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise AssertionError(self.status_code)

        def iter_content(self, chunk_size=0):
            yield payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Session:
        def get(self, url, timeout=0, stream=False):
            seen.append(url)
            if url.endswith("/api/v1/chapter/501/download"):
                return _Resp(404)
            assert url.endswith("/api/chapter/501/download")
            return _Resp(200)

    monkeypatch.setattr(
        suwayomi.runtime.current(),
        "config",
        _config(DDL_LOCATION=str(tmp_path)),
        raising=False,
    )
    monkeypatch.setattr(suwayomi, "_chapter_downloaded", lambda _id: True)
    monkeypatch.setattr(suwayomi, "_session", lambda: _Session())

    result = suwayomi.download_chapter({"link": "501", "filename": "One Piece c1191.nzb"})
    assert result["success"] is True
    assert seen[0].endswith("/api/v1/chapter/501/download")
    assert seen[1].endswith("/api/chapter/501/download")
