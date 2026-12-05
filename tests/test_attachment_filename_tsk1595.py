"""tsk-1595: имя вложения не теряет расширение при кириллице в названии.

На проде 5 презентаций ОГЭ (задание 13) легли с именем `odp` без точки:
`safe_name` заменял кириллицу на `_`, получалось `_.odp`, а `strip("._")`
съедал и подчёркивание, и точку.
"""
from __future__ import annotations

import pytest

from app.services import attachment_storage as storage


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Презентация.odp", "attachment.odp"),
        ("Презентация ОГЭ.odp", "attachment.odp"),
        ("Отчёт.docx", "attachment.docx"),
        ("Моя работа 13.odp", "13.odp"),
        ("фото.png", "attachment.png"),
    ],
)
def test_safe_name_keeps_extension_for_cyrillic(raw, expected):
    assert storage.safe_name(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("presentation.odp", "presentation.odp"),
        ("report_2026.pdf", "report_2026.pdf"),
        ("archive.tar.gz", "archive.tar.gz"),
        ("../../etc/passwd", "passwd"),
    ],
)
def test_safe_name_keeps_latin_names(raw, expected):
    assert storage.safe_name(raw) == expected


def test_safe_name_without_extension_and_empty():
    assert storage.safe_name("Презентация") == "attachment"
    assert storage.safe_name("") == "attachment"
    assert storage.safe_name(None) == "attachment"


@pytest.mark.parametrize(
    ("name", "media_type", "expected"),
    [
        ("19166_t7179_abc_odp", "application/vnd.oasis.opendocument.presentation",
         "19166_t7179_abc_odp.odp"),
        ("19166_t7179_abc_odp", "application/vnd.oasis.opendocument.presentation; charset=binary",
         "19166_t7179_abc_odp.odp"),
        ("19166_t7179_abc_ods", "application/vnd.oasis.opendocument.spreadsheet",
         "19166_t7179_abc_ods.ods"),
        ("already.odp", "application/vnd.oasis.opendocument.presentation", "already.odp"),
        ("unknown_key", "application/x-unknown", "unknown_key"),
        ("unknown_key", None, "unknown_key"),
    ],
)
def test_ensure_extension(name, media_type, expected):
    assert storage.ensure_extension(name, media_type) == expected
