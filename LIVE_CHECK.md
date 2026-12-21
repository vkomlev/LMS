# LIVE_CHECK — 2026-12-21 (tsk-1645, tsk-1646)

Проверил: фиксы grace_ahead и яруса extra ДЗ прогнаны по живой тестовой БД
(fixture `db`, реальный PostgreSQL через conftest) — интеграционные тесты
`tests/test_tsk1261_grace_by_position.py`, `tests/test_tsk1361_requirement_override.py`,
`tests/test_tsk1646_homework_extra_tier.py` + регрессия
`test_tsk692_content_grace.py`, `test_tsk741_homework.py`, `test_tsk1005_homework_history.py`,
`test_homework_minutes_tsk867.py`, `test_tsk1177_reengage_nudge.py`:
158 passed, 4 предсуществующих дата-зависимых падения
(test_tsk741_homework: test_full_program_does_not_ask_for_more,
test_missed_lesson_increases_the_volume, test_catch_up_has_a_ceiling,
test_unreachable_norm_is_shown_honestly) воспроизводятся на чистом HEAD.

Выкат НЕ выполнялся: рестарт lms.service оператор согласует отдельно.
Проверил: прод learn.victor-komlev.ru → выкат tsk-1645 (7e89ca8) + tsk-1646 (02343ca) + tsk-1643-LMS (f1b37d2) рестартом 13:21 UTC → is-active, 0 ERROR, /auth 200, requirement_override_sync работает (students=4, inserted=0)
