# app/api/v1/media.py
"""
CAS media endpoint (ADR-0040, tsk-110; ADR-0047, tsk-160).

Публичный endpoint для отдачи медиафайлов и файлов-вложений внешних задач,
загруженных ContentBackbone в S3-совместимое хранилище (или в dev-режиме —
в общий CAS-каталог на локальном диске, если S3 не настроен).

Маршрут: GET /api/v1/media/{sha_ext}
    sha_ext = {sha256hex}.{ext}  (64 hex-символа + точка + разрешённое расширение)

Режимы (ADR-0047):
- **S3-режим** (`settings.s3_media_bucket_url` задан, prod): 307-редирект на
  публичный S3 URL. LMS не хранит S3-credentials и не обращается к S3 API —
  только детерминированно строит URL и валидирует формат sha_ext. Существование
  файла в S3 не проверяется — при отсутствии клиент получит ответ самого S3.
- **Dev-режим** (S3 не настроен): старое поведение ADR-0040 — FileResponse из
  локального `cas_media_root`.

Безопасность:
- Regex-валидация sha_ext исключает path traversal на уровне параметра (оба режима).
- Dev-режим: путь строится детерминированно + root-jail через Path.is_relative_to().
- Нет аутентификации: stem-изображения уже публичны через guest-endpoint (Y-5).

Структура CAS (совпадает в S3 и на локальном диске):
    <root>/<sha256[:2]>/<sha256hex>.<ext>
    Пример: ab/abc123...0000.png
"""

import logging
import re
from html import unescape as html_unescape
from pathlib import Path
from typing import AsyncIterator, Optional
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from sqlalchemy import or_, select

from app.core.config import Settings
from app.models.tasks import Tasks
from app.services.attachment_storage import _UNSAFE_NAME_RE

logger = logging.getLogger("api.media")
settings = Settings()
router = APIRouter(tags=["media"])

# Разрешённые расширения и их content-type (allowlist, не mimetypes.guess_type).
# Только типы, ожидаемые от внешних задач CB: изображения + учебные файлы.
_EXT_CONTENT_TYPE: dict[str, str] = {
    "png":  "image/png",
    "jpg":  "image/jpeg",
    "jpeg": "image/jpeg",
    "gif":  "image/gif",
    "webp": "image/webp",
    "svg":  "image/svg+xml",
    "pdf":  "application/pdf",
    "txt":  "text/plain; charset=utf-8",
    "ods":  "application/vnd.oasis.opendocument.spreadsheet",
    "odt":  "application/vnd.oasis.opendocument.text",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls":  "application/vnd.ms-excel",
    "csv":  "text/csv; charset=utf-8",
    # tsk-164 (CB ADR-0049): файлы-вложения ОГЭ №13 — шаблоны презентаций и архивы
    # (sdamgia отдаёт «Хорек.rar»). Зеркалит allowlist CB cas_downloader.py, иначе
    # LMS отвергает sha_ext с этими расширениями (400) и файл недоступен студенту.
    "rar":  "application/vnd.rar",
    "zip":  "application/zip",
    "doc":  "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "ppt":  "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "odp":  "application/vnd.oasis.opendocument.presentation",
}

# Regex для валидации sha_ext:
#   - ровно 64 hex-символа (sha256)
#   - точка
#   - одно из разрешённых расширений
_SHA_EXT_RE = re.compile(
    r"^[0-9a-f]{64}\.(" + "|".join(re.escape(e) for e in _EXT_CONTENT_TYPE) + r")$"
)

# tsk-1599: файлы-документы и архивы отдаём ЧЕРЕЗ наш домен, а не редиректом на
# S3. У части учеников браузер валит TLS именно на чужом хосте хранилища
# (антивирус с перехватом HTTPS, старый корень сертификатов) — задание с
# архивом становится нерешаемым, хотя сервер и S3 исправны. Картинки остаются
# редиректом: их много, они лёгкие и в кэше браузера.
_DOWNLOAD_EXTS = frozenset({
    "zip", "rar", "doc", "docx", "ppt", "pptx", "odp", "odt", "ods",
    "xls", "xlsx", "pdf",
})

#: Таймауты: соединение 10 с, чтение 60 с — файл задания не должен держать
#: воркер, но и рвать скачивание 10-мегабайтного архива нельзя.
_BUCKET_TIMEOUT = (10.0, 60.0, 60.0, 10.0)

# tsk-1634: Content-Disposition отдавал sha256-имя («dfb085…zip») — ученики
# не понимали, что скачали. Имя для сохранения берём из оригинального
# anchor-текста ссылки в stem задания (CB ставит туда исходное имя файла,
# см. pdf_attachments_enricher «Скачать файл: <basename>»); если имени нет —
# нейтральное «file.<ext>». Кириллица кодируется по RFC 5987 (filename*),
# ascii-fallback для старых клиентов — как подход tsk-1597.

#: Кэш sha_ext → display_name (None = имени не нашли). Файлы иммутабельны,
#: поэтому кэш бесконечный: одна DB-проверка на уникальный файл за процесс.
_NAME_CACHE: dict[str, Optional[str]] = {}


#: anchor-теги в stem: href в двойных/одинарных кавычках + внутренний текст.
_ANCHOR_RE = re.compile(
    r"<a\b[^>]*?href=(?:\"([^\"]*)\"|'([^']*)')[^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
#: Теги внутри anchor-текста («Скачать <b>файл</b>: x.zip») снимаем.
_INNER_TAG_RE = re.compile(r"<[^>]+>")


def _content_disposition(display_name: str, ext: str) -> str:
    """Построить Content-Disposition по RFC 5987.

    Кириллица уходит в ``filename*=UTF-8''…``, в обычный ``filename=`` —
    только латинский fallback (иначе старые клиенты ломаются, см. tsk-1597).

    :param display_name: человекочитаемое имя файла (может быть кириллицей).
    :param ext: расширение из allowlist (уже валидировано regex'ом sha_ext).
    """
    stem = display_name.rsplit(".", 1)[0]
    latin_stem = _UNSAFE_NAME_RE.sub("_", stem).strip("._")
    fallback = f"{latin_stem or 'file'}.{ext}"
    quoted = quote(display_name, safe="")
    return (
        f'attachment; filename="{fallback}"; '
        f"filename*=UTF-8''{quoted}"
    )


def _anchor_text_for_url(stem_html: str, media_url: str) -> Optional[str]:
    """Извлечь текст ссылки (anchor text) на media_url из stem_html задания.

    Regex вместо HTML-парсера намеренно: зависимость beautifulsoup в LMS
    не заявлена, а stem — доверенный HTML собственного импорта.
    """
    for match in _ANCHOR_RE.finditer(stem_html):
        href = match.group(1) or match.group(2) or ""
        if media_url not in html_unescape(href):
            continue
        inner = _INNER_TAG_RE.sub(" ", match.group(3))
        text = " ".join(html_unescape(inner).split())
        if text:
            return text
    return None


def _normalize_display_name(anchor_text: str, ext: str) -> Optional[str]:
    """Превратить anchor-текст в безопасное имя файла; None — не подходит.

    Принимаем только текст, заканчивающийся на нужное расширение: «Скачать
    файл», «Шаблон» и прочая обвязка ссылок именем файла не являются.
    """
    text = anchor_text.strip()
    # CB pdf_attachments_enricher ставит текст «Скачать файл: <basename>»
    for prefix in ("Скачать файл:", "Скачать файл", "Download:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    # basename, если в тексте затесался путь
    text = re.split(r"[/\\]", text)[-1].strip()
    # символы, запрещённые в именах файлов Windows
    text = re.sub(r'[<>"|?*]', "", text).strip(" .")
    if not text or len(text) > 120:
        return None
    if not text.lower().endswith("." + ext.lower()):
        return None
    return text


async def _lookup_original_name(sha_ext: str, ext: str) -> Optional[str]:
    """Найти оригинальное имя файла в метаданных заданий (tsk-1634).

    Ищем задания, чей ``task_content`` ссылается на ``/api/v1/media/{sha_ext}``,
    и берём anchor-текст ссылки из stem. Best-effort: любая ошибка БД/парсинга
    → None (нейтральное имя), скачивание файла не блокируем.

    Результат кэшируется в процессе по sha_ext.
    """
    if sha_ext in _NAME_CACHE:
        return _NAME_CACHE[sha_ext]

    name: Optional[str] = None
    try:
        from app.db.session import async_session_factory

        media_url = f"/api/v1/media/{sha_ext}"
        stmt = (
            select(Tasks.task_content)
            .where(
                or_(
                    Tasks.task_content["attached_file_paths"].contains([media_url]),
                    Tasks.task_content["stem"].astext.contains(sha_ext),
                )
            )
            .limit(10)
        )
        async with async_session_factory() as session:
            rows = (await session.execute(stmt)).all()

        candidates: list[str] = []
        for (content,) in rows:
            stem_html = (content or {}).get("stem") or ""
            if not stem_html:
                continue
            anchor = _anchor_text_for_url(stem_html, media_url)
            if anchor:
                normalized = _normalize_display_name(anchor, ext)
                if normalized:
                    candidates.append(normalized)
        if candidates:
            # один файл может быть у нескольких заданий с разным текстом ссылки —
            # берём самый частый вариант
            from collections import Counter

            name = Counter(candidates).most_common(1)[0][0]
            logger.info("media: оригинальное имя sha_ext=%r -> %r", sha_ext, name)
    except Exception:  # noqa: BLE001 — best-effort, скачивание важнее имени
        logger.warning(
            "media: не удалось найти оригинальное имя sha_ext=%r",
            sha_ext, exc_info=True,
        )

    _NAME_CACHE[sha_ext] = name
    return name


async def _display_name(sha_ext: str, ext: str) -> str:
    """Человекочитаемое имя для Content-Disposition: оригинальное или «file.<ext>»."""
    original = await _lookup_original_name(sha_ext, ext)
    if original:
        return original
    return f"file.{ext}"


async def _open_bucket_stream(url: str):
    """Открыть объект публичного бакета потоком (без S3-credentials).

    Возвращает (httpx.Response, client). Отдельной функцией — чтобы тесты
    подменяли сеть, не поднимая HTTP-клиент.
    """
    import httpx

    client = httpx.AsyncClient(timeout=_BUCKET_TIMEOUT)
    request = client.build_request("GET", url)
    response = await client.send(request, stream=True)
    return response, client


async def _stream_bytes(response, client) -> AsyncIterator[bytes]:
    try:
        async for chunk in response.aiter_bytes(65536):
            yield chunk
    finally:
        await response.aclose()
        await client.aclose()


@router.get(
    "/media/{sha_ext}",
    summary="Получить CAS-медиафайл по sha256-имени",
)
async def get_cas_media(sha_ext: str):
    """
    Отдаёт файл из CAS-хранилища ContentBackbone (S3 в prod, локальный диск в dev).

    sha_ext: строка вида ``<sha256hex>.<ext>`` (64 hex-символа + расширение).
    Endpoint публичный — не требует аутентификации (изображения задач доступны
    через guest-mode, sha256-имена не поддаются перебору).

    HTTP 400 — неверный формат sha_ext.
    HTTP 404 — файл отсутствует в CAS (только dev-режим; в S3-режиме 404 отдаёт сам S3).
    HTTP 307 — редирект на S3 (prod-режим).
    HTTP 200 — FileResponse с корректным content-type из allowlist (dev-режим).
    """
    # 1. Validate формат — защита от traversal до построения пути (оба режима)
    if not _SHA_EXT_RE.match(sha_ext):
        logger.warning("media: неверный sha_ext=%r (не соответствует regex)", sha_ext)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Неверный формат sha_ext. Ожидается: <64 hex-символа>.<расширение>",
        )

    sha256_hex = sha_ext[:64]
    ext = sha_ext[65:]  # after the dot at position 64
    shard = sha256_hex[:2]

    # S3-режим (ADR-0047): детерминированный редирект, без обращения к S3 API.
    if settings.s3_media_bucket_url:
        redirect_url = f"{settings.s3_media_bucket_url}/{shard}/{sha_ext}"
        # tsk-1599: документы и архивы — потоком через наш домен, см. _DOWNLOAD_EXTS.
        if ext in _DOWNLOAD_EXTS:
            try:
                response, client = await _open_bucket_stream(redirect_url)
            except Exception:  # noqa: BLE001 — сеть хранилища, ответ должен быть честным
                logger.warning(
                    "media: хранилище недоступно sha_ext=%r", sha_ext, exc_info=True
                )
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Хранилище файлов недоступно, попробуйте позже",
                )
            if response.status_code != 200:
                await response.aclose()
                await client.aclose()
                if response.status_code == 404:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Файл отсутствует в хранилище",
                    )
                logger.warning(
                    "media: хранилище ответило %s sha_ext=%r",
                    response.status_code, sha_ext,
                )
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Хранилище файлов недоступно, попробуйте позже",
                )
            logger.info("media: поток через сервер sha_ext=%r", sha_ext)
            display_name = await _display_name(sha_ext, ext)
            return StreamingResponse(
                _stream_bytes(response, client),
                media_type=_EXT_CONTENT_TYPE[ext],
                headers={
                    "Content-Disposition": _content_disposition(display_name, ext)
                },
            )
        logger.info("media: редирект на S3 sha_ext=%r", sha_ext)
        return RedirectResponse(url=redirect_url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)

    # 2. Dev-режим (ADR-0040): построить путь (детерминированно, не из user-input напрямую)
    file_path = settings.cas_media_root / shard / sha_ext

    # 3. Root-jail: убедиться что resolved path внутри cas_media_root
    try:
        resolved = file_path.resolve()
        cas_root_resolved = settings.cas_media_root.resolve()
        if not resolved.is_relative_to(cas_root_resolved):
            logger.error(
                "media: path traversal attempt sha_ext=%r resolved=%s root=%s",
                sha_ext, resolved, cas_root_resolved,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Недопустимый путь",
            )
    except ValueError:
        # is_relative_to может бросить ValueError на Windows при разных дисках
        logger.error("media: root-jail ValueError sha_ext=%r", sha_ext)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Недопустимый путь",
        )

    # 4. Проверить существование файла
    if not resolved.exists() or not resolved.is_file():
        logger.info("media: файл не найден в CAS sha_ext=%r path=%s", sha_ext, resolved)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Медиафайл не найден",
        )

    # 5. Content-type из allowlist (не mimetypes — защита от MIME-sniffing)
    media_type = _EXT_CONTENT_TYPE[ext]

    logger.info("media: отдаём файл sha_ext=%r size=%d", sha_ext, resolved.stat().st_size)
    display_name = await _display_name(sha_ext, ext)
    return FileResponse(
        path=str(resolved),
        media_type=media_type,
        headers={"Content-Disposition": _content_disposition(display_name, ext)},
    )
