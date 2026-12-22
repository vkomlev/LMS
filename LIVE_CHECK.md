# LIVE_CHECK — полигон-ветка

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
