"""
Правки формулировок топ-5 «спотыкаемых» заданий (решение оператора 30.11.2026,
пилот методиста). Источник точных текстов «до/после» —
reviews/2026-11-30-methodist-top5-hard-tasks.md.

Меняются ТОЛЬКО тексты условий/вариантов (stem / текст варианта) в task_content.
Эталоны и принимаемые ответы (solution_rules) НЕ затрагиваются.

Протокол /db-check (режим записи): снимок «до» → транзакция
(SELECT ... FOR UPDATE → UPDATE → проверка в транзакции → COMMIT) с
app.audit_actor='operator:methodist-top5-2026-11-30' → верификация чтением
после COMMIT.

Запуск::

    python scripts/methodist_top5_20261130.py --dry-run
    DBCHECK_OK=1 python scripts/methodist_top5_20261130.py --apply
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import sys
from pathlib import Path
from typing import Any, Callable, Dict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

from app.schemas.task_content import TaskContent  # noqa: E402
from weekly_hard_tasks import dsn  # noqa: E402

logger = logging.getLogger("methodist-top5-2026-11-30")
REPORT_DIR = Path(__file__).resolve().parents[1] / "reviews" / "methodist-top5-2026-11-30"
AUDIT_ACTOR = "operator:methodist-top5-2026-11-30"


def _replace_stem(old: str, new: str) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    def fix(tc: Dict[str, Any]) -> Dict[str, Any]:
        tc = copy.deepcopy(tc)
        stem = tc["stem"]
        if old not in stem:
            raise RuntimeError("ожидаемый фрагмент «до» не найден в stem")
        tc["stem"] = stem.replace(old, new, 1)
        return tc
    return fix


def fix_4784(tc: Dict[str, Any]) -> Dict[str, Any]:
    return _replace_stem(
        "значения — сумма поля «Сумма», тип «Продажа»). Отсортируйте по убыванию. "
        "Какой магазин занимает <strong>1-е место</strong>?",
        "значения — выручка: сумма произведений «Количество упаковок, шт.» × "
        "«Цена руб./шт.» (создайте в данных вычисляемый столбец «Сумма»), тип операции "
        "«Продажа»). Отсортируйте сводную по убыванию выручки. Какой магазин занимает "
        "<strong>1-е место (максимальная выручка)</strong>?",
    )(tc)


def fix_300(tc: Dict[str, Any]) -> Dict[str, Any]:
    tc = _replace_stem(
        "Ученик хотел найти элементы, которые встречаются РОВНО в одном из множеств "
        "`a` и `b`, но результат оказался неверным:",
        "Ученик хотел найти элементы, которые есть в `a`, но нет в `b`, ИЛИ есть в `b`, "
        "но нет в `a` (встречаются ровно в одном из двух множеств), но результат "
        "оказался неверным:",
    )(tc)
    return _replace_stem(
        "Какой вариант строки `result = a & b` даст нужный результат?",
        "Какой вариант строки `result = a & b` даст нужный результат? "
        "Проверьте свой выбор на элементах 1 и 3.",
    )(tc)


def fix_3038(tc: Dict[str, Any]) -> Dict[str, Any]:
    return _replace_stem(
        "вырученную за билеты на все комедии А.П. Чехова, проданные посетителям-детям",
        "вырученную за билеты на все спектакли, у которых в столбце «Жанр» стоит "
        "«комедия», а в столбце «Автор» — А.П.Чехов, проданные посетителям-детям",
    )(tc)


def fix_299(tc: Dict[str, Any]) -> Dict[str, Any]:
    tc = copy.deepcopy(tc)
    tc["stem"] = (
        "Создайте множество, содержащее первые 10 простых чисел (простое число делится "
        "только на 1 и на себя; 1 — не простое; отсчёт начинается с 2. Внимание: десятое "
        "простое число больше 20). Затем добавьте в него все простые числа в диапазоне "
        "от 11 до 20 включительно (используйте метод `add` или `update`; часть из них "
        "может уже быть в множестве — это нормально).\n\n"
        "Выведите результат в отсортированном виде через `print(sorted(...))` — списком "
        "в квадратных скобках, а не множеством в фигурных.\n\n"
        "Поместите вывод в поле «Ответ».\n"
    )
    return tc


def fix_4745(tc: Dict[str, Any]) -> Dict[str, Any]:
    tc = _replace_stem(
        "Выберите все верные.</p>",
        "Выберите все верные. Признак засчитывается, даже если сам по себе он сужает "
        "круг кандидатов, а не определяет вершину однозначно.</p>",
    )(tc)
    for opt in tc["options"]:
        if opt["id"] == "A":
            if opt["text"] != "Степень вершины (число связей)":
                raise RuntimeError("вариант A 4745 не совпал с ожидаемым «до»")
            opt["text"] = "Степень вершины (число связей — первый шаг сопоставления)"
    return tc


FIXES: Dict[int, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    4784: fix_4784,
    300: fix_300,
    3038: fix_3038,
    299: fix_299,
    4745: fix_4745,
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)

    conn = psycopg2.connect(dsn())
    conn.set_session(readonly=not args.apply, autocommit=False)
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    report = []
    for task_id, fix in FIXES.items():
        entry: Dict[str, Any] = {"id": task_id}
        if args.apply:
            cur.execute("SET LOCAL app.audit_actor = %s", (AUDIT_ACTOR,))
            cur.execute("SELECT task_content FROM tasks WHERE id = %s FOR UPDATE", (task_id,))
        else:
            cur.execute("SELECT task_content FROM tasks WHERE id = %s", (task_id,))
        row = cur.fetchone()
        if row is None:
            raise RuntimeError(f"задание {task_id} не найдено")
        before = row["task_content"]
        (REPORT_DIR / f"before_{task_id}.json").write_text(
            json.dumps(before, ensure_ascii=False, indent=2), encoding="utf-8")

        new_tc = fix(before)
        if new_tc == before:
            raise RuntimeError(f"{task_id}: правка не изменила task_content")
        TaskContent.model_validate(new_tc)  # валидация схемой до записи
        entry["stem_after"] = new_tc["stem"]
        entry["options_after"] = new_tc.get("options")

        if args.apply:
            cur.execute(
                "UPDATE tasks SET task_content = %s::jsonb, updated_at = now() WHERE id = %s",
                (json.dumps(new_tc, ensure_ascii=False), task_id))
            if cur.rowcount != 1:
                conn.rollback()
                raise RuntimeError(f"{task_id}: UPDATE затронул {cur.rowcount} строк, откат")
            cur.execute("SELECT task_content FROM tasks WHERE id = %s", (task_id,))
            stored = cur.fetchone()["task_content"]
            entry["in_tx_ok"] = stored == new_tc
            if not entry["in_tx_ok"]:
                conn.rollback()
                raise RuntimeError(f"{task_id}: верификация в транзакции не прошла, откат")
            conn.commit()
            # верификация чтением после COMMIT (новая транзакция)
            cur.execute("SELECT task_content FROM tasks WHERE id = %s", (task_id,))
            after_commit = cur.fetchone()["task_content"]
            entry["after_commit_ok"] = after_commit == new_tc
            if not entry["after_commit_ok"]:
                raise RuntimeError(f"{task_id}: чтение после COMMIT не совпало с записанным")
            (REPORT_DIR / f"after_{task_id}.json").write_text(
                json.dumps(after_commit, ensure_ascii=False, indent=2), encoding="utf-8")
            logger.info("id=%s: записано, проверено в транзакции и чтением после COMMIT", task_id)
        report.append(entry)

    conn.close()
    name = "apply.json" if args.apply else "dry_run.json"
    (REPORT_DIR / name).write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    logger.info("отчёт: %s", REPORT_DIR / name)


if __name__ == "__main__":
    main()
