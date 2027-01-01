#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Kindle Comic Converter runs on new files when the setting is on."""

from __future__ import annotations

import io
import os
import stat as stat_mod
import zipfile
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest
from PIL import Image

from comicarr.app.config.registry import REGISTRY, readable_keys, writable_keys
from comicarr.app.metadata import kcc

SERIES = "Secret Wars"
NUMBER = "1"
TITLE = "Secret Wars"
COMICINFO = """<?xml version="1.0"?>
<ComicInfo>
  <Series>%s</Series>
  <Number>%s</Number>
  <Title>%s</Title>
</ComicInfo>
""" % (SERIES, NUMBER, TITLE)


def _jpeg_bytes(size=(800, 1000)):
    image = Image.new("RGB", size, (200, 10, 10))
    buf = io.BytesIO()
    image.save(buf, format="JPEG")
    return buf.getvalue()


def _cbz(path, *, comicinfo=COMICINFO, pages=2, page_names=None, page_size=(800, 1000)):
    jpeg = _jpeg_bytes(page_size)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("ComicInfo.xml", comicinfo)
        for i in range(pages):
            name = page_names[i] if page_names else "page%02d.jpg" % (i + 1)
            archive.writestr(name, jpeg)


def _comicinfo(path):
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("ComicInfo.xml"))
    return {child.tag: child.text for child in root}


def test_kcc_settings_are_off_by_default_and_writable():
    assert REGISTRY["ENABLE_KCC"].default is False
    assert REGISTRY["KCC_PROFILE"].default == "KCS"
    assert "ENABLE_KCC" in readable_keys()
    assert "ENABLE_KCC" in writable_keys()
    assert "KCC_PROFILE" in writable_keys()


def test_conversion_enabled_requires_an_explicit_true():
    assert kcc.conversion_enabled(SimpleNamespace(ENABLE_KCC=True)) is True
    assert kcc.conversion_enabled(SimpleNamespace(ENABLE_KCC=False)) is False
    assert kcc.conversion_enabled(SimpleNamespace()) is False


def test_conversion_is_a_no_op_when_the_setting_is_off(tmp_path, monkeypatch):
    source = tmp_path / "Secret Wars 001.cbz"
    _cbz(source)
    monkeypatch.setattr(kcc, "c2e_command", lambda: "/usr/bin/kcc-c2e")

    result = kcc.convert_library_file(str(source), config=SimpleNamespace(ENABLE_KCC=False))

    assert result == str(source)
    assert source.exists()


def test_conversion_leaves_the_original_when_kcc_is_missing(tmp_path, monkeypatch):
    source = tmp_path / "Secret Wars 001.cbz"
    _cbz(source)
    monkeypatch.setattr(kcc, "c2e_command", lambda: None)

    result = kcc.convert_library_file(str(source), config=SimpleNamespace(ENABLE_KCC=True, KCC_PROFILE="KCS"))

    assert result == str(source)
    assert _comicinfo(source)["Series"] == SERIES
    assert _comicinfo(source)["Number"] == NUMBER


def test_conversion_command_uses_colorsoft_profile_and_keeps_comicinfo():
    args = kcc.kcc_c2e_args("/comics/a.cbz", "/tmp/out", "a", profile="KCS")

    assert args[args.index("--profile") + 1] == "KCS"
    assert args[args.index("--format") + 1] == "CBZ"
    assert "--forcecolor" in args
    assert args[args.index("--keepcomicinfo") + 1] == "1"
    assert args[args.index("--metadatatitle") + 1] == "1"
    assert args[-1] == "/comics/a.cbz"


def test_conversion_replaces_the_file_and_keeps_series_and_issue(tmp_path, monkeypatch):
    source = tmp_path / "Secret Wars 001.cbz"
    _cbz(source)

    def fake_run(command, **kwargs):
        output_dir = command[command.index("--output") + 1]
        stem = command[command.index("--filename") + 1]
        converted = os.path.join(output_dir, stem + ".cbz")
        _cbz(converted, comicinfo=COMICINFO, pages=2)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(kcc, "c2e_command", lambda: "kcc-c2e")
    monkeypatch.setattr(kcc.subprocess, "run", fake_run)

    result = kcc.convert_library_file(str(source), config=SimpleNamespace(ENABLE_KCC=True, KCC_PROFILE="KCS"))

    assert result == str(source)
    assert source.exists()
    info = _comicinfo(source)
    assert info["Series"] == SERIES
    assert info["Number"] == NUMBER
    assert info["Title"] == TITLE


def test_conversion_failure_leaves_the_original(tmp_path, monkeypatch):
    source = tmp_path / "Secret Wars 001.cbz"
    _cbz(source)
    original = source.read_bytes()

    monkeypatch.setattr(kcc, "c2e_command", lambda: "kcc-c2e")
    monkeypatch.setattr(
        kcc.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="boom"),
    )

    result = kcc.convert_library_file(str(source), config=SimpleNamespace(ENABLE_KCC=True))

    assert result == str(source)
    assert source.read_bytes() == original


def test_cbr_is_replaced_with_a_cbz(tmp_path, monkeypatch):
    source = tmp_path / "Secret Wars 001.cbr"
    source.write_bytes(b"rar")

    def fake_run(command, **kwargs):
        output_dir = command[command.index("--output") + 1]
        converted = os.path.join(output_dir, "Secret Wars 001.cbz")
        _cbz(converted)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(kcc, "c2e_command", lambda: "kcc-c2e")
    monkeypatch.setattr(kcc.subprocess, "run", fake_run)

    result = kcc.convert_library_file(str(source), config=SimpleNamespace(ENABLE_KCC=True, KCC_PROFILE="KCS"))

    assert result.endswith(".cbz")
    assert os.path.isfile(result)
    assert not source.exists()
    assert _comicinfo(result)["Series"] == SERIES
    assert _comicinfo(result)["Number"] == NUMBER


def test_import_converts_a_new_file_when_the_setting_is_on(tmp_path, monkeypatch):
    from comicarr.app.imports import finalization

    library_file = tmp_path / "issue 1.cbz"
    _cbz(library_file)
    converted = []
    monkeypatch.setattr(
        "comicarr.app.metadata.kcc.convert_library_file",
        lambda path, **_kwargs: converted.append(path) or path,
    )

    pending = finalization._PendingTagging(
        rows=[{"ComicLocation": str(library_file), "_ResolvedIssueID": "issue-1"}],
        placed=[],
        series={},
        series_id="cv-1",
        config=SimpleNamespace(IMP_METADATA=False, ENABLE_META=False, CBR2CBZ_ONLY=False, ENABLE_KCC=True),
    )
    finalization._tag_imported_files(pending)

    assert converted == [str(library_file)]


def test_import_does_not_convert_when_the_setting_is_off(tmp_path, monkeypatch):
    from comicarr.app.imports import finalization

    library_file = tmp_path / "issue 1.cbz"
    _cbz(library_file)
    monkeypatch.setattr(
        "comicarr.app.metadata.kcc.convert_library_file",
        lambda path, **_kwargs: (_ for _ in ()).throw(AssertionError("must not convert")),
    )

    pending = finalization._PendingTagging(
        rows=[{"ComicLocation": str(library_file), "_ResolvedIssueID": "issue-1"}],
        placed=[],
        series={},
        series_id="cv-1",
        config=SimpleNamespace(IMP_METADATA=False, ENABLE_META=False, CBR2CBZ_ONLY=False, ENABLE_KCC=False),
    )
    finalization._tag_imported_files(pending)


def test_conversion_restores_mode_from_the_original(tmp_path, monkeypatch):
    source = tmp_path / "Secret Wars 001.cbz"
    _cbz(source)
    os.chmod(source, 0o644)

    def fake_run(command, **kwargs):
        output_dir = command[command.index("--output") + 1]
        stem = command[command.index("--filename") + 1]
        converted = os.path.join(output_dir, stem + ".cbz")
        _cbz(converted)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(kcc, "c2e_command", lambda: "kcc-c2e")
    monkeypatch.setattr(kcc.subprocess, "run", fake_run)

    result = kcc.convert_library_file(str(source), config=SimpleNamespace(ENABLE_KCC=True, KCC_PROFILE="KCS"))

    assert stat_mod.S_IMODE(os.stat(result).st_mode) == 0o644


def test_leftover_cbr_always_needs_conversion(tmp_path):
    source = tmp_path / "DoomSW_0002.cbr"
    source.write_bytes(b"rar")
    assert kcc.leftover_needs_conversion(str(source)) is True


def test_leftover_cbz_with_kcc_pages_is_already_done(tmp_path):
    source = tmp_path / "already.cbz"
    _cbz(source, page_names=["kcc-0001-kcc-x.jpg", "kcc-0002-kcc-x.jpg"], page_size=(2000, 3000))
    assert kcc.leftover_needs_conversion(str(source)) is False


def test_leftover_cbz_already_colorsoft_sized_is_skipped(tmp_path):
    source = tmp_path / "small.cbz"
    _cbz(source, page_size=(1055, 1600))
    assert kcc.leftover_needs_conversion(str(source)) is False


def test_leftover_oversized_cbz_still_needs_conversion(tmp_path):
    source = tmp_path / "huge.cbz"
    _cbz(source, page_size=(2000, 3000))
    assert kcc.leftover_needs_conversion(str(source)) is True


@pytest.mark.parametrize("name", ["notes.txt", "cover.jpg"])
def test_non_archives_are_not_converted(tmp_path, monkeypatch, name):
    source = tmp_path / name
    source.write_bytes(b"nope")
    monkeypatch.setattr(kcc, "c2e_command", lambda: "kcc-c2e")

    result = kcc.convert_library_file(str(source), config=SimpleNamespace(ENABLE_KCC=True))

    assert result == str(source)
