"""tsk-1634: Content-Disposition отдаёт читаемое имя, а не sha256-хеш.

- оригинальное имя из anchor-текста ссылки в stem задания (кириллица по
  RFC 5987 через filename*=UTF-8''… с ascii-fallback, подход tsk-1597);
- нейтральный fallback «file.<ext>», если оригинальное имя неизвестно;
- имени-хеша в заголовке быть не должно никогда.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.api.v1 import media as media_module

SHA = "b" * 64


def _run(coro):
    return asyncio.run(coro)


def test_content_disposition_rfc5987_cyrillic():
    header = media_module._content_disposition("Данные задачи.zip", "zip")
    assert header.startswith('attachment; filename="')
    # ascii-fallback без кириллицы
    assert 'filename="_.zip"' in header or 'filename="file.zip"' in header
    # RFC 5987 для кириллицы
    assert "filename*=UTF-8''" in header
    assert "%D0" in header  # UTF-8-encoded кириллица
    # исходного имени в открытом виде в fallback-части нет
    assert "Данные задачи" not in header.split("filename*=")[0]


def test_content_disposition_latin_name_kept():
    header = media_module._content_disposition("data_task.zip", "zip")
    assert 'filename="data_task.zip"' in header
    assert "filename*=UTF-8''data_task.zip" in header


def test_normalize_display_name_strips_cb_prefix():
    name = media_module._normalize_display_name("Скачать файл: Шаблон.odp", "odp")
    assert name == "Шаблон.odp"


def test_normalize_display_name_rejects_non_filename_text():
    assert media_module._normalize_display_name("Скачать архив", "zip") is None
    assert media_module._normalize_display_name("открыть файл с данными", "xls") is None
    assert media_module._normalize_display_name("a" * 200 + ".zip", "zip") is None
    # расширение не совпадает — не имя файла
    assert media_module._normalize_display_name("readme.txt", "zip") is None


def test_anchor_text_extracted_from_stem():
    stem = (
        '<p>Файл:</p><a href="/api/v1/media/{sha}.zip">'
        "Скачать файл: данные.zip</a>".format(sha=SHA)
    )
    text = media_module._anchor_text_for_url(stem, f"/api/v1/media/{SHA}.zip")
    assert text == "Скачать файл: данные.zip"


@pytest.fixture()
def s3_settings(monkeypatch):
    monkeypatch.setattr(
        media_module, "settings",
        SimpleNamespace(
            s3_media_bucket_url="https://s3.example.test/bucket",
            cas_media_root=media_module.settings.cas_media_root,
        ),
    )


class _FakeResponse:
    status_code = 200

    async def aiter_bytes(self, _size: int = 65536):
        yield b"PK"

    async def aclose(self):
        pass


class _FakeClient:
    async def aclose(self):
        pass


def test_streaming_uses_original_name(s3_settings, monkeypatch):
    async def fake_open(url):
        return _FakeResponse(), _FakeClient()

    async def fake_lookup(sha_ext, ext):
        return "Данные варианта.zip"

    monkeypatch.setattr(media_module, "_open_bucket_stream", fake_open)
    monkeypatch.setattr(media_module, "_lookup_original_name", fake_lookup)

    response = _run(media_module.get_cas_media(f"{SHA}.zip"))

    header = response.headers["content-disposition"]
    assert SHA not in header
    assert "filename*=UTF-8''" in header
    assert "%D0" in header  # кириллица закодирована
    assert 'filename="_.zip"' in header or 'filename="file.zip"' in header


def test_streaming_falls_back_to_file_ext(s3_settings, monkeypatch):
    async def fake_open(url):
        return _FakeResponse(), _FakeClient()

    async def fake_lookup(sha_ext, ext):
        return None

    monkeypatch.setattr(media_module, "_open_bucket_stream", fake_open)
    monkeypatch.setattr(media_module, "_lookup_original_name", fake_lookup)

    response = _run(media_module.get_cas_media(f"{SHA}.zip"))

    header = response.headers["content-disposition"]
    assert header == 'attachment; filename="file.zip"; filename*=UTF-8\'\'file.zip'
    assert SHA not in header
