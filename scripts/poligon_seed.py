"""Идемпотентный сид/сброс учебного полигона QA (tsk-182).

Запуск на сервере полигона из /opt/lms-poligon (рабочая директория важна —
скрипт читает `.env.<tier>` из текущей директории, а не прод `.env`):

    venv/bin/python scripts/poligon_seed.py --tier dev   --reset
    venv/bin/python scripts/poligon_seed.py --tier test  --reset
    venv/bin/python scripts/poligon_seed.py --tier stage --reset

Без `--reset` — только досеивание отсутствующего (идемпотентно, ON CONFLICT
DO NOTHING по бизнес-ключам): безопасно гонять повторно.

Safety guard (пересмотрен 2026-07-25 — полигон теперь делит Postgres-инстанс
с прод, `5.42.107.253`, по решению оператора: см. docs/briefs/2026-07-25-
tsk182-poligon-timeweb.md, раздел «Изоляция — что изменилось»). Блокировка
по хосту БОЛЬШЕ НЕ РАБОТАЕТ как защита — хост теперь ЛЕГИТИМНО совпадает с
прод-хостом. Guard строится на:
  1. точном allowlist имени БД — ТОЛЬКО {poligon_dev, poligon_test, poligon_stage},
     не префиксом (префиксная проверка была бы слабее на общем инстансе:
     опечатка вроде `poligon_dev_backup_of_learn` прошла бы префиксный чек);
  2. явном блоке реальных прод-имён БД (`learn`, `content_backbone`);
  3. явном блоке реальных прод-ролей подключения (`lms_prod`, `cb_prod`).
Независим от `db_write_gate.py` (тот хук распознаёт хост+DML-сигнатуру и
будет спрашивать `DBCHECK_OK=1` на КАЖДУЮ write-команду полигона — ожидаемое
трение на общем инстансе, не баг).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from urllib.parse import urlparse

project_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(project_root))

from dotenv import load_dotenv  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

# Снимок каталога курсов платформы с прода (tsk-1643) — курсы-заглушки.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from poligon_catalog_data import CATALOG  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger(__name__)

TIERS = ("dev", "test", "stage")

# Точный allowlist — единственные 3 БД, с которыми этот скрипт вправе работать.
# НЕ префиксная проверка (см. docstring выше — общий Postgres-инстанс с прод
# требует точного совпадения, не "начинается с").
_ALLOWED_DBS = {"poligon_dev", "poligon_test", "poligon_stage"}

# Реальные прод-имена БД на том же инстансе — двойная защита сверх allowlist
# (избыточно с ним, но explicit-check дешевле, чем полагаться на одну проверку).
_FORBIDDEN_DBS = {"learn", "content_backbone"}

# Реальные прод-роли подключения (см. ~/.claude/hooks/db_write_gate.py,
# PROD_SIGNATURES) — даже если бы имя БД как-то совпало, чужой ролью скрипт
# работать отказывается.
_FORBIDDEN_ROLES = {"lms_prod", "cb_prod"}

# Роли из посевных данных (см. app/models/roles.py — свободные строки, id
# заранее неизвестен, поэтому лукап по имени, не по id).
# ID заданы явно, не auto-increment: `roles.id` — INTEGER NOT NULL БЕЗ
# sequence/serial в реальной схеме (см. baseline_pre_alembic_schema — таблица
# создана до появления Alembic, id всегда проставлялся вручную) — INSERT без
# id падает NotNullViolationError. id=4 для 'student' ОБЯЗАН совпадать с
# `STUDENT_ROLE_ID = 4`, захардкоженным в app/services/auth/
# role_assign_service.py (self-heal при /auth/test/issue-session) — иначе
# self-heal попытается вставить в user_roles ссылку на несуществующий
# role_id и упадёт FK-нарушением. teacher/methodist ничем не хардкожены —
# id выбраны произвольно, лишь бы не совпадали.
ROLES = (
    (4, "student"),
    (1, "teacher"),
    (2, "methodist"),
)

# Тестовые персоны — email на TLD `.test` (RFC 2606, никогда не резолвится в
# реальный ящик) — гарантия отсутствия ПД на уровне формата данных.
_STUDENT_COUNT = 5


def _assert_safe_target(database_url: str) -> None:
    """Защита от случайного запуска сброса на проде — на ОБЩЕМ Postgres-инстансе.

    Хост здесь НЕ проверяется (легитимно совпадает с прод-хостом, см. docstring
    модуля) — вся защита на точном имени БД + явном блоке прод-имён/ролей.
    """
    parsed = urlparse(database_url.replace("postgresql+asyncpg://", "postgresql://"))
    host = parsed.hostname or ""
    dbname = (parsed.path or "").lstrip("/")
    role = parsed.username or ""

    if role in _FORBIDDEN_ROLES:
        raise RuntimeError(
            f"ОТКАЗ: роль подключения {role!r} — реальная прод-роль. "
            "Полигон должен подключаться под своей ролью (poligon_<tier>_app)."
        )
    if dbname in _FORBIDDEN_DBS:
        raise RuntimeError(
            f"ОТКАЗ: имя БД {dbname!r} — реальная прод-БД. "
            "Проверьте DATABASE_URL в .env.<tier> — это не должно быть learn/content_backbone."
        )
    if dbname not in _ALLOWED_DBS:
        raise RuntimeError(
            f"ОТКАЗ: имя БД {dbname!r} не входит в allowlist {_ALLOWED_DBS}. "
            "Скрипт работает ТОЛЬКО с точными именами poligon_dev/poligon_test/poligon_stage."
        )
    logger.info("Safety guard пройден: host=%s db=%s role=%s", host, dbname, role)


async def _table_exists(conn, table_name: str) -> bool:
    result = await conn.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
            "WHERE table_schema='public' AND table_name=:t)"
        ),
        {"t": table_name},
    )
    return bool(result.scalar())


# Таблицы, которые сброс НИКОГДА не трогает — управляются Alembic, не сидом.
_PROTECTED_TABLES = {"alembic_version"}


async def reset_data(conn) -> None:
    """TRUNCATE всех прикладных таблиц (кроме alembic_version) с RESTART IDENTITY CASCADE.

    Схему (DDL) сброс не трогает — она обновляется отдельно `alembic upgrade
    head` в deploy-скрипте, до вызова этого сида.
    """
    result = await conn.execute(
        text(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'"
        )
    )
    tables = [row[0] for row in result.fetchall() if row[0] not in _PROTECTED_TABLES]
    if not tables:
        logger.warning("Не найдено ни одной прикладной таблицы — схема ещё не мигрирована?")
        return
    quoted = ", ".join(f'"{t}"' for t in tables)
    logger.info("TRUNCATE %d таблиц (RESTART IDENTITY CASCADE)", len(tables))
    await conn.execute(text(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE"))


async def seed_roles(conn) -> None:
    for role_id, name in ROLES:
        await conn.execute(
            text(
                "INSERT INTO roles (id, name) VALUES (:id, :name) "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {"id": role_id, "name": name},
        )


async def seed_users(conn) -> dict[str, int]:
    """Создаёт тестовых персон, возвращает {персона: user_id}."""
    ids: dict[str, int] = {}

    async def _upsert_user(email: str, full_name: str) -> int:
        result = await conn.execute(
            text(
                "INSERT INTO users (email, full_name) VALUES (:email, :name) "
                "ON CONFLICT (email) WHERE email IS NOT NULL DO UPDATE SET full_name = EXCLUDED.full_name "
                "RETURNING id"
            ),
            {"email": email, "name": full_name},
        )
        return result.scalar_one()

    for i in range(1, _STUDENT_COUNT + 1):
        key = f"student-{i:02d}"
        email = f"poligon-{key}@example.com"
        uid = await _upsert_user(email, f"Тестовый ученик {i}")
        ids[key] = uid
        await _assign_role(conn, uid, "student")

    teacher_id = await _upsert_user("poligon-teacher-01@example.com", "Тестовый преподаватель")
    ids["teacher-01"] = teacher_id
    await _assign_role(conn, teacher_id, "teacher")

    methodist_id = await _upsert_user("poligon-methodist-01@example.com", "Тестовый методист")
    ids["methodist-01"] = methodist_id
    await _assign_role(conn, methodist_id, "methodist")

    return ids


async def _assign_role(conn, user_id: int, role_name: str) -> None:
    role_id_result = await conn.execute(
        text("SELECT id FROM roles WHERE name = :name"), {"name": role_name}
    )
    role_id = role_id_result.scalar_one()
    await conn.execute(
        text(
            "INSERT INTO user_roles (user_id, role_id) VALUES (:u, :r) "
            "ON CONFLICT DO NOTHING"
        ),
        {"u": user_id, "r": role_id},
    )
    await conn.execute(
        text(
            "INSERT INTO identity_link (user_id, kind, value) VALUES (:u, 'email', "
            "(SELECT email FROM users WHERE id = :u)) ON CONFLICT DO NOTHING"
        ),
        {"u": user_id},
    )


async def seed_courses(conn) -> dict[str, int]:
    """2 курса минимального объёма — под сами дефекты + Г9 SQL-практику.

    Не пытается воспроизвести реальный курс «Тестировщик ПО» целиком — тот
    живёт на проде (WP+LMS), полигон лишь даёт объект тестирования.
    """
    ids: dict[str, int] = {}
    courses = [
        ("poligon-basics", "Полигон: Основы веб-тестирования", 990),
        ("poligon-api", "Полигон: API и SQL для тестировщика", 1490),
    ]
    for uid_str, title, price in courses:
        result = await conn.execute(
            text(
                "INSERT INTO courses (course_uid, title, price, access_level) "
                "VALUES (:uid, :title, :price, 'self_guided') "
                "ON CONFLICT (course_uid) DO UPDATE SET title = EXCLUDED.title "
                "RETURNING id"
            ),
            {"uid": uid_str, "title": title, "price": price},
        )
        ids[uid_str] = result.scalar_one()
    return ids


async def seed_catalog(conn) -> None:
    """Полный каталог курсов платформы — заглушки + граф course_parents (tsk-1643).

    Контент не копируется: курсы-заглушки (price=0, access_level=self_guided)
    с реальными названиями корней и подкурсов, чтобы в кабинете методиста/
    ученика был виден список курсов как на проде, а агрегация подкурсов по
    course_parents (resolve_top_roots) тренировалась на полном графе.
    Идемпотентно: ON CONFLICT (course_uid) + PK (course_id, parent_course_id)
    у course_parents — повторный прогон без --reset безопасен.
    """
    uid_to_id: dict[str, int] = {}
    for uid_str, title, children in CATALOG:
        result = await conn.execute(
            text(
                "INSERT INTO courses (course_uid, title, price, access_level) "
                "VALUES (:uid, :title, 0, 'self_guided') "
                "ON CONFLICT (course_uid) DO UPDATE SET title = EXCLUDED.title "
                "RETURNING id"
            ),
            {"uid": uid_str, "title": title},
        )
        parent_id = result.scalar_one()
        uid_to_id[uid_str] = parent_id
        for child_uid, child_title, order, transparent in children:
            result = await conn.execute(
                text(
                    "INSERT INTO courses (course_uid, title, price, access_level) "
                    "VALUES (:uid, :title, 0, 'self_guided') "
                    "ON CONFLICT (course_uid) DO UPDATE SET title = EXCLUDED.title "
                    "RETURNING id"
                ),
                {"uid": child_uid, "title": child_title},
            )
            uid_to_id[child_uid] = result.scalar_one()
            await conn.execute(
                text(
                    "INSERT INTO course_parents (course_id, parent_course_id, order_number, is_transparent) "
                    "VALUES (:cid, :pid, :ord, :tr) ON CONFLICT DO NOTHING"
                ),
                {"cid": uid_to_id[child_uid], "pid": parent_id,
                 "ord": order, "tr": transparent},
            )
    logger.info("Каталог платформы засеян: курсов-заглушек=%d", len(uid_to_id))


# Зачисления на корни каталога — чтобы у методиста/учеников «Мои курсы»
# показывали агрегацию корней, а не единичные подкурсы (tsk-1643).
_CATALOG_ENROLLMENTS = (
    ("methodist-01", ("poligon-cat:wp:ruchnoe-testirovanie",
                      "poligon-cat:wp:osnovy-sql",
                      "poligon-cat:wp:ege-informatika")),
    ("student-01", ("poligon-cat:wp:ruchnoe-testirovanie",
                    "poligon-cat:wp:osnovy-sql")),
    ("student-02", ("poligon-cat:wp:ege-informatika",)),
    ("student-03", ("poligon-cat:wp:chat-boty-tg-vk-max",)),
)


async def seed_catalog_enrollments(conn, user_ids: dict[str, int]) -> None:
    """Зачисляет персон полигона на корневые курсы каталога (идемпотентно)."""
    for person, uids in _CATALOG_ENROLLMENTS:
        user_id = user_ids.get(person)
        if user_id is None:
            logger.warning("Персона %s не найдена — зачисление пропущено", person)
            continue
        for course_uid in uids:
            await conn.execute(
                text(
                    "INSERT INTO user_courses (user_id, course_id, is_active) "
                    "SELECT :u, c.id, TRUE FROM courses c WHERE c.course_uid = :uid "
                    "ON CONFLICT DO NOTHING"
                ),
                {"u": user_id, "uid": course_uid},
            )
    logger.info("Зачисления на каталог созданы: %d персон", len(_CATALOG_ENROLLMENTS))


# Уровни сложности — совпадают с scripts/seed_difficulties.py. Лукап по uid:
# difficulty_id в tasks — NOT NULL + FK, поэтому сид заданий обязан гарантировать
# наличие строк (на чистой БД полигона их ещё нет).
_DIFFICULTIES = (
    ("theory", "THEORY", "Теория", 1),
    ("easy", "EASY", "Легко", 2),
    ("normal", "NORMAL", "Средняя", 3),
    ("hard", "HARD", "Сложно", 4),
    ("project", "PROJECT", "Проект", 5),
)


async def _seed_difficulties(conn) -> dict[str, int]:
    """Гарантирует базовые уровни сложности, возвращает {uid: id}."""
    for uid_str, code, name_ru, weight in _DIFFICULTIES:
        await conn.execute(
            text(
                "INSERT INTO difficulties (uid, code, name_ru, weight) "
                "VALUES (:uid, :code, :name, :weight) ON CONFLICT (uid) DO NOTHING"
            ),
            {"uid": uid_str, "code": code, "name": name_ru, "weight": weight},
        )
    result = await conn.execute(text("SELECT id, uid FROM difficulties"))
    return {row[1]: row[0] for row in result.fetchall()}


def _sc_rules(correct: str, max_score: int) -> dict:
    """Правила для SC (один верный вариант)."""
    return {
        "max_score": max_score,
        "scoring_mode": "all_or_nothing",
        "auto_check": True,
        "correct_options": [correct],
        "penalties": {"wrong_answer": 0, "missing_answer": 0, "extra_wrong_mc": 0},
    }


def _mc_rules(correct: list[str], max_score: int) -> dict:
    """Правила для MC (несколько верных вариантов)."""
    return {
        "max_score": max_score,
        "scoring_mode": "all_or_nothing",
        "auto_check": True,
        "correct_options": correct,
        "penalties": {"wrong_answer": 0, "missing_answer": 0, "extra_wrong_mc": 0},
    }


def _sa_rules(answers: list[str], max_score: int) -> dict:
    """Правила для SA (короткий ответ, нормализация trim+lower)."""
    return {
        "max_score": max_score,
        "scoring_mode": "all_or_nothing",
        "auto_check": True,
        "short_answer": {
            "normalization": ["trim", "lower"],
            "accepted_answers": [{"value": a, "score": max_score} for a in answers],
        },
    }


def _opts(*texts: str) -> list[dict]:
    """Варианты ответа с ID A, B, C, ..."""
    letters = "ABCDEFGH"
    return [
        {"id": letters[i], "text": t, "is_active": True}
        for i, t in enumerate(texts)
    ]


# Контент курса 1 — «Основы веб-тестирования».
# Кортежи: (suffix external_uid, type, difficulty_uid, requirement_level, stem, options|None, rules)
_BASICS_TASKS = [
    ("q01", "SC", "easy", "required",
     "Что такое баг?",
     ["Ошибка в программе, из-за которой она ведёт себя не так, как ожидалось",
      "Любая кнопка на сайте",
      "Название браузера",
      "Файл с картинками для сайта"],
     _sc_rules("A", 10)),
    ("q02", "SC", "easy", "required",
     "Что обязательно должно быть в хорошем баг-репорте?",
     ["Только скриншот, тексты не нужны",
      "Номер телефона разработчика",
      "Шаги, по которым ошибку можно повторить, и что именно пошло не так",
      "Мнение тестировщика о том, кто виноват"],
     _sc_rules("C", 10)),
    ("q03", "SA", "easy", "required",
     "Как называют проверку, когда программу прогоняют по короткому списку самых важных сценариев, чтобы быстро понять: она вообще работает?",
     None,
     _sa_rules(["смоук", "smoke", "смоук-тест", "дымовой тест", "дымовое тестирование"], 10)),
    ("q04", "SC", "normal", "required",
     "Что такое регрессионное тестирование?",
     ["Проверка, что после изменений в коде старые рабочие функции не сломались",
      "Проверка только новых кнопок",
      "Нагрузочное тестирование сервера",
      "Проверка орфографии на сайте"],
     _sc_rules("A", 10)),
    ("q05", "SC", "normal", "required",
     "Сайт принимает возраст от 18 до 65 лет. Какие граничные значения обязательно надо проверить?",
     ["Только 30",
      "17, 18, 65, 66",
      "0 и 100",
      "18 и 65, промежуточные не важны"],
     _sc_rules("B", 10)),
    ("q06", "MC", "normal", "required",
     "Что из перечисленного относится к технике эквивалентного разбиения (разбиение на классы)?",
     ["Делим все входные данные на группы, где программа должна вести себя одинаково",
      "Проверяем каждое значение подряд от 1 до 1000000",
      "Из каждой группы берём по одному-два значения вместо всех",
      "Тестируем только самые крайние значения диапазона"],
     _mc_rules(["A", "C"], 15)),
    ("q07", "MC", "normal", "recommended",
     "Что можно посмотреть во вкладке Elements инструментов разработчика (DevTools)?",
     ["HTML-код страницы и его структуру",
      "Статистику продаж магазина",
      "Применённые к элементу CSS-стили",
      "Пароли пользователей сайта"],
     _mc_rules(["A", "C"], 15)),
    ("q08", "SA", "easy", "required",
     "Как называется пошаговое описание проверки: шаг — что сделать, ожидаемый результат — что должно получиться?",
     None,
     _sa_rules(["тест-кейс", "тест кейс", "test case", "testcase"], 10)),
    ("q09", "SC", "normal", "recommended",
     "В чём главное отличие чек-листа от тест-кейса?",
     ["Чек-лист — короткий список того, что проверить, без подробных шагов и ожидаемых результатов",
      "Чек-лист длиннее тест-кейса",
      "Чек-лист пишет программист, а тест-кейс — только менеджер",
      "Никакого отличия нет"],
     _sc_rules("A", 10)),
    ("q10", "SC", "normal", "recommended",
     "Приложение принимает промокод из ровно 6 букв. К какому классу эквивалентности относится строка «ABC» (3 буквы)?",
     ["К корректному: главное, что это буквы",
      "К некорректному: промокод должен быть из 6 символов",
      "К граничному значению",
      "Ни к какому, такие данные не вводят"],
     _sc_rules("B", 10)),
    ("q11", "MC", "normal", "recommended",
     "Когда имеет смысл запускать смоук-тесты?",
     ["После каждого крупного изменения сборки, перед более глубокой проверкой",
      "Только перед выпуском продукта, один раз за проект",
      "Каждый день вместо всех остальных проверок",
      "Когда нужно быстро понять, стоит ли вообще тратить время на полное тестирование"],
     _mc_rules(["A", "D"], 15)),
    ("q12", "SA", "normal", "recommended",
     "Какой статус ставят баг-репорту, если разработчик исправил ошибку и тестировщик проверил исправление?",
     None,
     _sa_rules(["closed", "закрыт", "закрыто", "fixed", "закрытый"], 10)),
]

_BASICS_MATERIALS = [
    ("mat01", "Зачем нужен этот курс",
     "Этот курс — тренировочный полигон для начинающих тестировщиков. Здесь нет сложной теории: только самые базовые понятия, без которых невозможно тестировать веб-приложения.\n\n"
     "Вы узнаете, что такое баг и как его описать так, чтобы разработчик понял проблему с первого раза. Разберётесь, чем отличается быстрая «дымовая» проверка от полного регрессионного тестирования.\n\n"
     "Второй блок — техники тест-дизайна. Эквивалентное разбиение и граничные значения позволяют проверять поля и формы не тысячами вводов, а умным набором проверок.\n\n"
     "Третий блок — практические инструменты: вкладка Elements в DevTools, чек-листы и тест-кейсы. Всё это вы будете использовать каждый рабочий день.\n\n"
     "Проходите задания по порядке: каждое следующее опирается на предыдущее. Если что-то непонятно — вернитесь к материалам и перечитайте нужный абзац."),
    ("mat02", "Чек-лист первого тестировщика",
     "Прежде чем приступать к заданиям, соберите свой минимальный инструментарий.\n\n"
     "Откройте любой сайт, нажмите F12 — это инструменты разработчика. Во вкладке Elements вы можете посмотреть HTML-код страницы и подсветить любой элемент. Потренируйтесь найти заголовок страницы в коде.\n\n"
     "Заведите текстовый файл и напишите свой первый чек-лист проверки любого сайта: открывается главная страница, работают ссылки меню, форма отправляется, появляется сообщение об ошибке при пустом поле.\n\n"
     "Теперь превратите один пункт чек-листа в тест-кейс: распишите шаги и ожидаемый результат. Сравните по времени: чек-лист написался за минуту, тест-кейс — дольше. Оба инструмента нужны: чек-лист для широкой быстрой проверки, тест-кейс — для важных детальных сценариев.\n\n"
     "С этим набором можно переходить к заданиям курса."),
]

# Контент курса 2 — «API и SQL для тестировщика».
_API_TASKS = [
    ("q01", "SC", "easy", "required",
     "Какой HTTP-метод обычно используют, чтобы ПОЛУЧИТЬ данные с сервера?",
     ["GET", "POST", "DELETE", "PAINT"],
     _sc_rules("A", 10)),
    ("q02", "SC", "easy", "required",
     "Какой HTTP-метод обычно используют, чтобы ОТПРАВИТЬ новые данные на сервер (например, заполнить форму заказа)?",
     ["GET", "POST", "HEAD", "COPY"],
     _sc_rules("B", 10)),
    ("q03", "MC", "normal", "required",
     "Какие HTTP-статус-коды означают, что запрос выполнен успешно?",
     ["200", "301", "404", "204"],
     _mc_rules(["A", "D"], 15)),
    ("q04", "SC", "normal", "required",
     "Что означает статус-код 404?",
     ["Сервер упал и не отвечает",
      "Запрошенный ресурс не найден",
      "Доступ запрещён, нужна авторизация",
      "Запрос успешно обработан"],
     _sc_rules("B", 10)),
    ("q05", "SC", "normal", "required",
     "Что означает статус-код 500?",
     ["Ресурс переехал на новый адрес",
      "Страница не найдена",
      "Внутренняя ошибка сервера",
      "Запрос принят, но ещё обрабатывается"],
     _sc_rules("C", 10)),
    ("q06", "SA", "easy", "required",
     "Каким будет HTTP-метод запроса, если форма регистрации отправляет логин и пароль на сервер для создания нового пользователя: GET или POST?",
     None,
     _sa_rules(["post"], 10)),
    ("q07", "MC", "normal", "recommended",
     "Чем GET обычно отличается от POST?",
     ["GET читает данные, не меняя состояние сервера",
      "POST отправляет данные, которые что-то создают или меняют на сервере",
      "GET всегда быстрее, поэтому логин отправляют через GET",
      "POST нельзя использовать для форм"],
     _mc_rules(["A", "B"], 15)),
    ("q08", "SC", "normal", "required",
     "Что вернёт запрос: SELECT title FROM books; ?",
     ["Все строки таблицы books со всеми колонками",
      "Значения только из колонки title для всех строк таблицы books",
      "Одну случайную строку таблицы books",
      "Список всех таблиц базы данных"],
     _sc_rules("B", 10)),
    ("q09", "SC", "normal", "required",
     "Что вернёт запрос: SELECT * FROM books WHERE price > 500; ?",
     ["Все строки таблицы books",
      "Строки таблицы books, где значение price больше 500",
      "Только колонку price",
      "Первые 500 строк таблицы books"],
     _sc_rules("B", 10)),
    ("q10", "SA", "normal", "required",
     "Какое ключевое слово SQL добавляют в запрос, чтобы отсортировать результат по колонке title по алфавиту?",
     None,
     _sa_rules(["order by"], 10)),
    ("q11", "SC", "hard", "recommended",
     "Есть таблицы orders (заказы) и customers (покупатели), связанные колонкой customer_id. Что вернёт запрос: SELECT * FROM orders JOIN customers ON orders.customer_id = customers.id; ?",
     ["Все заказы вместе с данными их покупателей",
      "Только заказы без покупателей",
      "Только покупателей без заказов",
      "Ошибку: JOIN нельзя писать с ON"],
     _sc_rules("A", 10)),
    ("q12", "SA", "normal", "recommended",
     "Запрос: SELECT * FROM users WHERE email = 'ivan@test.com' вернёт ровно одну строку с Иваном из таблицы users, в которой 10 тысяч строк. Какой фильтр в запросе позволил найти именно его?",
     None,
     _sa_rules(["where", "where email = 'ivan@test.com'", "email = 'ivan@test.com'"], 10)),
]

_API_MATERIALS = [
    ("mat01", "Как общаются программы: HTTP за 10 минут",
     "Когда вы нажимаете кнопку на сайте, браузер отправляет на сервер HTTP-запрос. Запрос состоит из метода (что хотим сделать), адреса (где это лежит) и данных.\n\n"
     "Два метода, которые нужно знать наизусть: GET — «дай мне данные» (открыть страницу, получить список товаров) и POST — «вот данные, сохрани/обработай» (отправить форму, создать заказ). GET ничего не меняет на сервере, POST — меняет.\n\n"
     "Сервер отвечает трёхзначным статус-кодом. 200 — всё хорошо, 301 — ресурс переехал, 404 — не найдено, 403 — доступ запрещён, 500 — сервер сам сломался. Тестировщик по коду ответа сразу понимает, куда копать.\n\n"
     "Проверять API удобно в специальных программах или во вкладке Network DevTools: там видно каждый запрос браузера — метод, код ответа, время.\n\n"
     "В заданиях курса вам предстоит угадывать, что вернёт сервер и что значит каждый код."),
    ("mat02", "SQL: первые запросы глазами тестировщика",
     "SQL — язык, которым общаются с базами данных. Тестировщику нужно читать данные, чтобы проверить, что приложение сохранило их правильно.\n\n"
     "Первый запрос: SELECT * FROM users; — «дай все колонки всех строк таблицы users». Звёздочка означает «все колонки», её обычно заменяют списком нужных: SELECT email, name FROM users;.\n\n"
     "Второй запрос добавляет фильтр: SELECT * FROM users WHERE age >= 18; — «только строки, где возраст не меньше 18». WHERE — это рычаг тестировщика: он позволяет находить конкретного пользователя и проверять, что именно записалось в базу.\n\n"
     "Третья деталь — сортировка: ORDER BY email сортирует результат по алфавиту, LIMIT 10 оставляет первые 10 строк.\n\n"
     "Когда данных в нескольких таблицах (заказы и покупатели), их соединяют через JOIN: SELECT * FROM orders JOIN customers ON orders.customer_id = customers.id; — в результате каждая строка заказа дополнена данными её покупателя. В заданиях курса вы тренируетесь читать такие запросы и предсказывать, что они вернут."),
]


async def seed_course_content(conn) -> None:
    """Наполняет курсы 1 и 2 минимальной программой: 12 заданий + 2 материала.

    Идемпотентно: задания — ON CONFLICT (external_uid) DO NOTHING, материалы —
    ON CONFLICT (course_id, external_uid) DO NOTHING (оба бизнес-ключа unique
    в схеме). Только досев отсутствующего, существующие строки не трогает.
    """
    diff_ids = await _seed_difficulties(conn)
    course_rows = await conn.execute(
        text("SELECT id, course_uid FROM courses WHERE course_uid IN ('poligon-basics', 'poligon-api')")
    )
    course_map = {row[1]: row[0] for row in course_rows.fetchall()}
    if len(course_map) < 2:
        raise RuntimeError(
            f"seed_course_content: не найдены оба полигон-курса (есть {sorted(course_map)}) — "
            "сначала должен отработать seed_courses"
        )

    provenance_task = {"source": "manual_script", "edited_by": "tsk-poligon-content"}
    provenance_mat = {"source": "manual_script", "edited_by": "tsk-poligon-content"}

    for course_uid, uid_prefix, tasks, materials in (
        ("poligon-basics", "poligon:basics", _BASICS_TASKS, _BASICS_MATERIALS),
        ("poligon-api", "poligon:api", _API_TASKS, _API_MATERIALS),
    ):
        course_id = course_map[course_uid]
        for pos, (suffix, task_type, diff_uid, req_level, stem, options, rules) in enumerate(tasks, start=1):
            task_content: dict = {"type": task_type, "stem": stem}
            if options is not None:
                task_content["options"] = _opts(*options)
            await conn.execute(
                text(
                    "INSERT INTO tasks (external_uid, task_content, course_id, difficulty_id, "
                    "solution_rules, max_score, order_position, is_active, requirement_level, "
                    "content_provenance) "
                    "VALUES (:uid, CAST(:content AS jsonb), :course, :diff, CAST(:rules AS jsonb), "
                    ":max_score, :pos, true, :req, CAST(:prov AS jsonb)) "
                    "ON CONFLICT (external_uid) DO NOTHING"
                ),
                {
                    "uid": f"{uid_prefix}:{suffix}",
                    # asyncpg-кодек jsonb требует строку: драйвер применяет JSONB-энкодер
                    # к параметру ещё до серверного CAST, поэтому dict не пройдёт (tsk-полigon-content).
                    "content": json.dumps(task_content, ensure_ascii=False),
                    "course": course_id,
                    "diff": diff_ids[diff_uid],
                    "rules": json.dumps(rules, ensure_ascii=False),
                    "max_score": rules["max_score"],
                    "pos": pos,
                    "req": req_level,
                    "prov": json.dumps(provenance_task, ensure_ascii=False),
                },
            )
        for pos, (suffix, title, text_body) in enumerate(materials, start=1):
            await conn.execute(
                text(
                    "INSERT INTO materials (course_id, title, type, content, order_position, "
                    "is_active, requirement_level, placement, external_uid, content_provenance) "
                    "VALUES (:course, :title, 'text', CAST(:content AS jsonb), :pos, true, "
                    "'recommended', 'head', :uid, CAST(:prov AS jsonb)) "
                    "ON CONFLICT (course_id, external_uid) DO NOTHING"
                ),
                {
                    "course": course_id,
                    "title": title,
                    "content": json.dumps({"text": text_body}, ensure_ascii=False),
                    "pos": pos,
                    "uid": f"{uid_prefix}:{suffix}",
                    "prov": json.dumps(provenance_mat, ensure_ascii=False),
                },
            )
        logger.info(
            "Курс %s (id=%s): досеяно заданий=%d материалов=%d",
            course_uid, course_id, len(tasks), len(materials),
        )


async def seed_sql_practice_inconsistencies(conn) -> None:
    """Намеренно противоречивая строка для упражнений Г9 (SQL).

    Курс с отрицательной ценой (в каталоге НЕ виден — API-роутер явно исключает
    `course_uid LIKE 'poligon-sql-anomaly-%'`, коллизии с UI-дефектами нет,
    только прямой SQL-запрос `SELECT * FROM courses WHERE price < 0` находит
    аномалию) — соответствует разделу «Тестовая БД с предсказуемыми данными»
    из tsk-182.

    Изначальный план (осиротевшая запись `user_courses` на несуществующий
    `course_id`) оказался невыполним: `user_courses.course_id` — FK ON DELETE
    CASCADE на `courses.id`, Postgres физически не даст вставить строку на
    несуществующий курс (и не оставляет сирот при удалении — сам смысл
    CASCADE). Второй анти-пример дан ниже, в `seed_promo_codes` — дубль
    редемпшна STUDENT20 (та же аномалия, что и класс 8 дефект-реестра,
    предсказуемая и валидная относительно реальных FK-ограничений).
    """
    await conn.execute(
        text(
            "INSERT INTO courses (course_uid, title, price, access_level) VALUES "
            "('poligon-sql-anomaly-negative-price', 'Полигон: аномалия (не публиковать)', -500, 'self_guided') "
            "ON CONFLICT (course_uid) DO NOTHING"
        )
    )


async def seed_promo_codes(conn) -> None:
    """Промокоды SUMMER2026/STUDENT20 — точное соответствие урокам 6.4/6.7.

    Таблица `poligon_promo_codes` — часть нового кода `poligon`-ветки (см.
    deploy/poligon/new-code/ в LMS и SPW репозиториях), создаётся собственной
    Alembic-миграцией. Если миграция ещё не применена — сид пропускает этот
    шаг с явным предупреждением, а не падает.

    Дубль-редемпшн STUDENT20 для student-01 идемпотентен: сначала удаляются
    существующие редемпшны (user_id, 'STUDENT20'), затем вставляется ровно 2
    строки — повторные прогоны не накапливают дубли.
    """
    if not await _table_exists(conn, "poligon_promo_codes"):
        logger.warning(
            "Таблица poligon_promo_codes отсутствует — миграция new-code ещё не "
            "применена. Промокоды не засеяны (не блокирует остальной сид)."
        )
        return
    await conn.execute(
        text(
            "INSERT INTO poligon_promo_codes (code, discount_percent, max_uses_per_account) "
            "VALUES (:code, :pct, :max_uses) ON CONFLICT (code) DO NOTHING"
        ),
        [
            {"code": "SUMMER2026", "pct": 15, "max_uses": 1},
            {"code": "STUDENT20", "pct": 20, "max_uses": 1},
        ],
    )

    # Г9 SQL-аномалия (замена невыполнимой "осиротевшей" user_courses, см.
    # seed_sql_practice_inconsistencies) — предсказуемый дубль редемпшна
    # STUDENT20 для student-01, ровно демонстрирующий класс 8 дефект-реестра
    # прямым SQL: `SELECT user_id, promo_code, COUNT(*) FROM
    # poligon_promo_redemptions GROUP BY 1,2 HAVING COUNT(*) > 1`.
    student_row = await conn.execute(
        text("SELECT id FROM users WHERE email = 'poligon-student-01@example.com'")
    )
    student_id = student_row.scalar_one_or_none()
    if student_id is not None:
        # Идемпотентность: сначала удаляем дубли от прошлых прогонов,
        # затем вставляем ровно 2 строки независимо от текущего состояния.
        await conn.execute(
            text(
                "DELETE FROM poligon_promo_redemptions "
                "WHERE user_id = :u AND promo_code = 'STUDENT20'"
            ),
            {"u": student_id},
        )
        await conn.execute(
            text(
                "INSERT INTO poligon_promo_redemptions (user_id, promo_code) "
                "VALUES (:u, 'STUDENT20'), (:u, 'STUDENT20')"
            ),
            {"u": student_id},
        )


async def run(tier: str, do_reset: bool) -> None:
    env_file = project_root / f".env.{tier}"
    if not env_file.exists():
        raise RuntimeError(
            f"Не найден {env_file} — первичная настройка сервера не завершена (см. deploy/poligon/README.md)"
        )
    load_dotenv(dotenv_path=env_file, encoding="utf-8-sig", override=True)

    import os

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError(f"DATABASE_URL не задан в {env_file}")

    _assert_safe_target(database_url)

    engine = create_async_engine(database_url)
    async with engine.begin() as conn:
        if do_reset:
            await reset_data(conn)

        await seed_roles(conn)
        user_ids = await seed_users(conn)
        course_ids = await seed_courses(conn)
        await seed_catalog(conn)
        await seed_catalog_enrollments(conn, user_ids)
        await seed_course_content(conn)
        await seed_sql_practice_inconsistencies(conn)
        await seed_promo_codes(conn)

        logger.info(
            "Сид завершён: tier=%s пользователей=%d курсов=%d",
            tier, len(user_ids), len(course_ids),
        )
    await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tier", required=True, choices=TIERS)
    parser.add_argument(
        "--reset", action="store_true",
        help="TRUNCATE всех прикладных таблиц перед сидом (деструктивно для текущей песочницы)",
    )
    args = parser.parse_args()

    try:
        asyncio.run(run(args.tier, args.reset))
        return 0
    except Exception:
        logger.exception("poligon_seed.py упал")
        return 1


if __name__ == "__main__":
    sys.exit(main())
