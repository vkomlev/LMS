# LIVE_CHECK — полигон-ветка

2026-12-26 (tsk-1590, догон полигона до main 25.12 / LMS 26059d2)

Проверил: lms-spw-vds, выкат deploy-lms-poligon.sh (3 тира разом: код один,
alembic на poligon_dev/test/stage, рестарт всех сервисов). Миграции:
tsk1528_exam_attachments + склейка tsk1590_merge_poligon_20261226 на всех 3 БД.
/health 200 на 8010/8011/8012. Досев poligon_seed.py --tier <t> БЕЗ --reset на
всех 3 тирах — идемпотентно (каталог 337 заглушек, poligon-basics 12 заданий +
2 материала, poligon-api 12+2, пользователей=7). API-сверка 4 бэкенд-классов
через test-session (dev/test) и login-by-email (stage, test-endpoints там 404
by design):
- класс 1: WELCOME2026A (12 симв.) → 422 «at most 11 characters» — все 3 тира;
- класс 2: checkout poligon-basics(990) + STUDENT20: card → amount_charged 990.0,
  wallet → 792.0 (скидка 20% есть) — все 3 тира;
- класс 3: POST /poligon/enroll курс 3 → 200 {enrolled:true}, строк в
  user_courses нет (SQL-сверка) — все 3 тира;
- класс 8: STUDENT20 дважды → оба раза promo_applied:true — все 3 тира.
Фронт (dev): /poligon-login /poligon-register /poligon-catalog /poligon-checkout
— 200; кабинеты /teacher /methodist /methodist/students-dashboard /admin/people
(после 307) /marketer /marketer/leads /me — все 200.
Каталог курсов: GET /api/v1/poligon/catalog → 339 курсов (poligon-basics 990.0,
poligon-api 1490.0 + платформенные заглушки tsk-1643).
Прод-чекауты /opt/lms и /opt/spw не тронуты.

НЕ ПРОВЕРЕНО живьём: поведенческая проверка класса 4 (нужны два браузерных
пользователя в окне 60 с — механизм подтверждён кодом lib/server/get-me.ts на
сервере); кабинеты ролей на test/stage (smoke только dev).

2026-12-22 (tsk-poligon-content)

Проверил: dev-poligon (poligon_dev, lms-spw-vds:/opt/lms-poligon) → прогон
`scripts/poligon_seed.py --tier dev` БЕЗ --reset → SQL-сверка по живой БД:
курс 1 (poligon-basics) — 12 задач (SC/MC/SA, required+recommended, is_active,
solution_rules с эталонами, order_position 13–24 по триггерам) + 2 текстовых
материала head/recommended; курс 2 (poligon-api) — 12 задач + 2 материала
(итого ACTIVE_WITH_RULES=24, MATERIALS_OK=4). Повторный прогон — дублей нет
(идемпотентно). API без авторизации недоступен (GET /api/v1/courses/poligon-basics
→ 401), embed-роут требует is_public_demo — глубину подтвердил SQL-сверкой.
Дефекты-классы живы: promo_codes=2, дубль STUDENT20 у student-01 (6 строк),
аномалия negative-price=1, пользователи=7.

НЕ ПРОВЕРЕНО живьём: экран методиста в SPW (нужна авторизация, нет учётки в
чипе) — программа подтверждена на уровне БД, не UI.
