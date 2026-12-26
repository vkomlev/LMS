"""tsk-1599: документы и архивы заданий отдаются через наш домен, не редиректом.

Причина: у части учеников браузер валит TLS на чужом хосте хранилища
(s3.twcstorage.ru), и задание с архивом становится нерешаемым. Картинки
остаются редиректом — их много, они лёгкие.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.api.v1 import media as media_module

SHA = "a" * 64


class _FakeResponse:
    def __init__(self, status_code: int = 200, chunks: tuple[bytes, ...] = (b"data",)):
        self.status_code = status_code
        self._chunks = chunks
        self.closed = False

    async def aiter_bytes(self, _size: int = 65536):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class _FakeClient:
    def __init__(self):
        self.closed = False

    async def aclose(self):
        self.closed = True


@pytest.fixture()
def s3_settings(monkeypatch):
    monkeypatch.setattr(
        media_module, "settings",
        SimpleNamespace(
            s3_media_bucket_url="https://s3.example.test/bucket",
            cas_media_root=media_module.settings.cas_media_root,
        ),
    )


@pytest.fixture(autouse=True)
def _no_db_name_lookup(monkeypatch):
    """Без подмены lookup ходил бы в реальную БД тестового окружения."""
    async def fake_lookup(sha_ext, ext):
        return None

    monkeypatch.setattr(media_module, "_lookup_original_name", fake_lookup)


def _run(coro):
    return asyncio.run(coro)


def test_zip_is_streamed_through_our_domain(s3_settings, monkeypatch):
    opened: dict[str, str] = {}

    async def fake_open(url):
        opened["url"] = url
        return _FakeResponse(200, (b"PK\x03\x04", b"payload")), _FakeClient()

    monkeypatch.setattr(media_module, "_open_bucket_stream", fake_open)

    response = _run(media_module.get_cas_media(f"{SHA}.zip"))

    assert opened["url"] == f"https://s3.example.test/bucket/aa/{SHA}.zip"
    assert response.status_code == 200
    assert response.media_type == "application/zip"
    # tsk-1634: имя-хеш не отдаём — нейтральный fallback, не sha_ext
    assert response.headers["content-disposition"] == (
        'attachment; filename="file.zip"; filename*=UTF-8\'\'file.zip'
    )

    async def read_body():
        return b"".join([chunk async for chunk in response.body_iterator])

    assert _run(read_body()) == b"PK\x03\x04payload"


def test_odp_is_streamed_too(s3_settings, monkeypatch):
    async def fake_open(url):
        return _FakeResponse(200, (b"odp",)), _FakeClient()

    monkeypatch.setattr(media_module, "_open_bucket_stream", fake_open)

    response = _run(media_module.get_cas_media(f"{SHA}.odp"))

    assert response.status_code == 200
    assert response.media_type == "application/vnd.oasis.opendocument.presentation"


def test_image_still_redirects(s3_settings, monkeypatch):
    async def fake_open(url):  # не должен вызваться
        raise AssertionError("для картинок поток не открываем")

    monkeypatch.setattr(media_module, "_open_bucket_stream", fake_open)

    response = _run(media_module.get_cas_media(f"{SHA}.png"))

    assert response.status_code == 307
    assert response.headers["location"] == f"https://s3.example.test/bucket/aa/{SHA}.png"


def test_missing_file_gives_404(s3_settings, monkeypatch):
    async def fake_open(url):
        return _FakeResponse(404), _FakeClient()

    monkeypatch.setattr(media_module, "_open_bucket_stream", fake_open)

    with pytest.raises(media_module.HTTPException) as exc:
        _run(media_module.get_cas_media(f"{SHA}.zip"))
    assert exc.value.status_code == 404


def test_bucket_failure_gives_502(s3_settings, monkeypatch):
    async def fake_open(url):
        raise OSError("network down")

    monkeypatch.setattr(media_module, "_open_bucket_stream", fake_open)

    with pytest.raises(media_module.HTTPException) as exc:
        _run(media_module.get_cas_media(f"{SHA}.zip"))
    assert exc.value.status_code == 502
