#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License, version 3 or later.

"""Unit tests for direct MangaDex chapter download support."""

import zipfile
from types import SimpleNamespace

from comicarr.app.downloads.ddl import mangadex


class _Response:
    def __init__(self, payload=None, content=b"", status_code=200):
        self._payload = payload
        self.content = content
        self.status_code = status_code
        self.headers = {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise mangadex.requests.HTTPError("request failed")


def test_search_prefers_configured_language(monkeypatch):
    chapters = {
        "data": [
            {
                "id": "english",
                "attributes": {"chapter": "5", "pages": 20, "translatedLanguage": "en", "publishAt": "2026-01-02"},
            },
            {
                "id": "spanish",
                "attributes": {"chapter": "5", "pages": 20, "translatedLanguage": "es", "publishAt": "2026-01-01"},
            },
        ]
    }
    monkeypatch.setattr(
        mangadex.runtime.current(), "config", SimpleNamespace(MANGADEX_LANGUAGES="es,en"), raising=False
    )
    monkeypatch.setattr(mangadex.requests, "get", lambda *args, **kwargs: _Response(chapters))

    result = mangadex.MangaDex(query="Example Manga").ddl_search(
        {"ComicID": "md-series-id", "IssueNumber": "5", "ComicYear": "2026"}
    )

    assert result[0]["id"] == "spanish"
    assert result[0]["link"] == "spanish"
    assert result[0]["site"] == "DDL(External)"
    assert result[0]["downloadit"] is True
    assert result[0]["entry"]["id"] == "spanish"
    assert result[0]["nzbprov"] == "DDL(External)"
    assert result[0]["tmpprov"] == "DDL(External)"


def test_download_chapter_writes_ordered_cbz(monkeypatch, tmp_path):
    monkeypatch.setattr(mangadex.runtime.current(), "config", SimpleNamespace(DDL_LOCATION=str(tmp_path)), raising=False)

    def request(url, **_kwargs):
        if url == "https://api.mangadex.org/at-home/server/chapter-id":
            return _Response(
                {
                    "baseUrl": "https://home.example",
                    "chapter": {"hash": "chapter-hash", "data": ["page-2.jpg", "page-1.png"]},
                }
            )
        return _Response(content=url.rsplit("/", 1)[-1].encode())

    monkeypatch.setattr(mangadex.requests, "get", request)

    result = mangadex.download_chapter({"link": "chapter-id", "filename": "Example Manga c5.nzb"})

    assert result == {"success": True, "filename": "Example Manga c5.cbz", "path": str(tmp_path / "Example Manga c5.cbz")}
    with zipfile.ZipFile(result["path"]) as archive:
        assert archive.namelist() == ["0001.jpg", "0002.png"]
        assert archive.read("0001.jpg") == b"page-2.jpg"
        assert archive.read("0002.png") == b"page-1.png"


def test_download_chapter_keeps_decimal_chapter_in_filename(monkeypatch, tmp_path):
    monkeypatch.setattr(mangadex.runtime.current(), "config", SimpleNamespace(DDL_LOCATION=str(tmp_path)), raising=False)

    def request(url, **_kwargs):
        if url == "https://api.mangadex.org/at-home/server/chapter-id":
            return _Response(
                {
                    "baseUrl": "https://home.example",
                    "chapter": {"hash": "chapter-hash", "data": ["page-1.jpg"]},
                }
            )
        return _Response(content=b"page")

    monkeypatch.setattr(mangadex.requests, "get", request)

    result = mangadex.download_chapter({"link": "chapter-id", "filename": "Berserk.c99.5"})

    assert result["filename"] == "Berserk.c99.5.cbz"
    assert result["path"] == str(tmp_path / "Berserk.c99.5.cbz")
