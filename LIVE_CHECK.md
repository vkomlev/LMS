# LIVE_CHECK — 2026-12-26 (tsk-1666, фикс 422 дашборда методиста)

Проверил: прод learn.victor-komlev.ru (выкат `2d4f92a`, рестарт lms.service 15:2x МСК) →
эндпоинт `GET /api/v1/methodist/students-dashboard?from=2026-12-01&to=2026-12-26` под
тестовым методистом (создан/удалён в этом же прогоне): HTTP 200, students=104,
with_program=103, у всех 103 программных учеников `computed_at` теперь доходит в ответе
(раньше response_model его отрезал — с этого поля SPW различает «расчёт ещё не прошёл»).
Окно инцидента (записан на программу, строки в methodist_readiness_cache нет) на проде
прямо сейчас пустое (`enrolled_without_cache=[]`, кэш свежий) — null-kind путь живьём
не воспроизводится, он покрыт тестом `test_endpoint_pending_without_cache_row_no_422`
(ред на старом коде подтверждён до выката). Схема ответа продовой OpenAPI
(/docs → ProgramPaceRead) — kind/deadline nullable, computed_at в required.
Тестовый методист зачищён (users/user_roles/user_session/identity_link, leftover=0).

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

# LIVE_CHECK — 2026-12-23 (tsk-1589, гейт личности LLM + закреп Terra)

Проверил: стенд-проба CloseRouter (прод-ключ, ~90 вызовов) живьём: provider-7
для openai/gpt-6.1-terra — 25/25, вход ровно 2 056 токенов на промпт 7 231
символ (чисто, 0 отказов); кандидаты luna (provider-16/28/53/58) мертвы 502/503,
provider-40 нестабилен 6/10. Формат конверта chatcmpl-crp<base36>-<24 цифры>
подтверждён реальными id из прод-БД llm_usage_event. Регекс сверен с ними,
юнит-тесты 88/88 (test_tsk1259_llm_identity, test_tsk1453_model_routes,
test_tsk1376_*) против актуального main.

Выкат НЕ выполнялся: рестарт lms.service оператор согласует окном 20:00 МСК;
послевыкатные проверки — в C:\Temp\chip-tsk1589\deploy-note.md.

# LIVE_CHECK — 2026-12-23 выкат tsk-1589 (acbe95b)

Проверил: прод lms-spw-vds → выкат acbe95b рестартом ~17:10 UTC → is-active lms,
/health HTTP 200 (с 1-й попытки), в app.log после рестарта 0 ERROR; свежие
code_review в llm_usage_event — ok на deepseek (1 065 tok in); 0 LLM_CHAIN_ALERT.
Тестовый прогон судьи terra → 5/5 HTTP 502/503 provider_unavailable, при этом
auto/stable тоже 6/6 503 — весь upstream terra у CloseRouter временно лежит,
закреп не при чём, цепочка судьи переживает переходом на следующую модель.

# LIVE_CHECK — 2026-12-24 (tsk-1657/1658, usage kimi-direct + заглушка стража)

Живая проверка выполняется СРАЗУ ПОСЛЕ ВЫКАТА в окне 24.12 (оператор выделил окно):
(а) health 200, в app.log нет свежих ERROR после рестарта lms.service;
(б) 1–2 живых tutor-хода: у kimi-direct в llm_usage_event tokens_in > 0 и в meta
нет usage_missing; если usage-кадр не придёт — флаг usage_missing подтвердит,
гейт входа для цепочки честно помечен неработающим;
(в) guard-hit «итоговый ответ к заданию» — живое событие за окно не гарантировано,
проверяется unit-прогоном tests/test_tsk1657_1658_tutor_guard.py на сервере
(294 passed в dev-регрессии контура);
(г) прогон новых тестов на сервере в venv.

## Результаты живой проверки (2026-12-24, сразу после выката ff04831)

- (а) `systemctl is-active lms` → active; `journalctl -u lms -p err --since 10 min` → пусто;
  ERROR в /var/log/lms/app.log → 0. /health → 200 ({"status":"ok"}).
- (б) Живой tutor-вызов kimi-direct (stream, purpose=tutor, прод-конфиг): модель
  `kimi-direct/kimi-for-coding`, tokens_in=130, tokens_out=68, first_ms=3183.
  Запись учёта id=37246 (10:15:32 UTC): tokens_in=130, tokens_out=68, outcome=ok,
  meta {'chars': 118, 'first_ms': 3183, 'response_id': 'chatcmpl-iicADLoC…'} —
  usage_missing ОТСУТСТВУЕТ. Записи до выката (id 37137/37141) — tokens_in=0, как
  в диагностике. Гейт раздутого входа по входу для цепочки теперь видит реальный
  размер.
- (в) Живого guard-hit «итоговый ответ к заданию» за окно не случилось (не
  проверялось на живом ученике — событие редкое); сценарий покрыт unit-прогоном
  на сервере (см. г).
- (г) Сервер: `ALLOW_PROD_TESTS=1 venv/bin/python -m pytest tests/test_tsk1657_1658_tutor_guard.py`
  → 11 passed (прод-venv, после pip install pytest; тесты БД не пишут).

# LIVE_CHECK — 2026-12-24 (выкат: tsk-1611 + tsk-1651 + tsk-1588)

Мерж в main: tsk-1611 (78a1d94, io comment/value), tsk-1651 (1c5ce65,
issue-login-link NULL issued_by для сервисного ключа), tsk-1588 (9a32aec,
гейт teacher на students-dashboard own_only). Конфликтов нет.

Тесты по свежему дереву (main после мержа):
- test_io_tests_tsk953.py — 35 passed
- test_tsk930_admin_login_link.py — 7 passed
- test_methodist_students_dashboard_tsk1588.py + tsk1516 — 29 passed

Послевыкатные live-проверки — ниже по тексту.

## Послевыкатные live-проверки (выполнено 2026-12-24 ~17:10–17:25 UTC, прод 54d2fb4)

- Деплой: deploy.sh под app, restart 17:08 UTC, is-active, /health 200.
  0 свежих ERROR в app.log (единственный ERROR — Telegram ConnectTimeout
  13:33 UTC, до выката).
- Цепочка судьи: LLM_JUDGE_MODELS без terra → deepseek first, gpt-6-luna
  fallback; рестарт 17:11 UTC; LLMConfigError нет; code_review cron после
  рестарта отрабатывает успешно (17:08:39, 17:11:22).
- POST /api/v1/admin/students/2/issue-login-link с сервисным X-API-Key → 201,
  issued_by_user_id=null (tsk-1651 подтверждён; ссылка не использована).
- GET /api/v1/methodist/students-dashboard с сервисным ключом → 200 (bypass).
- Teacher ACL (tsk-1588): создан тестовый преподаватель (user 4703) со связью
  только к ученику 4501 → 200, students=[4501] (только свой). Тестовый
  пользователь и связь удалены (по 1 строке из user_session, user_roles,
  student_teacher_links, identity_link, users).

# LIVE_CHECK — 2026-12-25 (выкат tsk-1576, стабилизация тестов + tsk-1565 прицепом)

Дата: 2026-12-25
Чип: deploy-gigiena-25-12

что смотрел: LMS прод (ssh lms-spw-vds) → деплой 1e84368 → systemctl restart lms →
curl http://127.0.0.1:8000/health → {"status":"ok"}; journalctl -u lms -p err за
окно выката — пусто; tail /var/log/lms/app.log — error/exception/traceback не найдены.
Изменения выката — ТОЛЬКО тесты (tests/run_redis.py, test_attempt_attachments,
test_methodist_students_dashboard_tsk1536) + чужой коммит tsk-1565 (авторазбор
чеков, его тесты test_analyze_weekly_checks.py прошли в полном прогоне «после»).
Рестарт в день без занятий (разрешение оператора), учеников в моменте не трогает.

## Тесты до/после (полный прогон, одинаковое окружение)
- До (main a4e165e): 112 failed / 5272 passed / 15 skipped.
- После (1e84368): 97 failed / 5303 passed / 15 skipped; новых падений 0.
- Исчезли 15 тестов: 12 целевых tsk-1576 (3 cron tsk-1536, 2 Y-5 guest, 7
  attempt attachments) + 3 смежных redis-зависимых (test_guest_inactive_task_tsk702,
  test_session_refresh_http_race_tsk235, test_tsk929_website_lead rate-limit).
- Остаток 97 — пре-существующий drift вне скоупа чипа (schedule booking,
  attention summary, reminders, grace и др.), отдельной задачей.

## ЖИВАЯ ПРОВЕРКА
что смотрел: прод LMS → /health после рестарта → 200 ok; логи чистые.

# LIVE_CHECK — 2026-12-26 (выкат tsk-1665, фильтр ЕГЭ-контента для 8–9 классов)

Мерж в main: 44d5173 (фильтр) + e5dac3c (merge). Review-gate: PASS
(.release-gate.stamp, codex_review techlead: 5 находок — 3 ложные, 2 исправлены,
feedback записан). Регрессия: 137 passed, 5 предсуществующих дата-зависимых
падений (воспроизводятся на чистом origin/main).

## ЖИВАЯ ПРОВЕРКА
что смотрел: прод lms-spw-vds → deploy.sh (под app) → restart → /health HTTP 200
("status":"ok", готов со 2-й попытки); journalctl -u lms -p err за окно — пусто;
grep ERROR/Traceback по app.log — 0 (весь лог, не только хвост).
Пост-выкатная проверка фильтра на прод-БД (read-only, эмуляция правила кода
для ученика 4594 Евстигнеева, 8 кл, ЕГЭ-программа): из непройденного пула
программы разрешено 543 задания / 23 курса (№1/№4/№7 без Python/Excel-признаков),
скрыто 1331 / 59 курсов (Python-курсы 88, Excel-номера, прочие номера ЕГЭ).
До выката (снимок 26.12, до деплоя): выдача ДЗ за 14 дней содержала 32
Python-задания («Рекурсия», «Множества set») — после выката в выдачу и next-item
они не попадут. Автовыдача ДЗ сработает на следующем занятии ученика;
кабинет через API с логином ученика не проверялся (нет сессии) — покрыто
unit-тестами движка (effective rows = [] по запрещённому курсу) + SQL-эмулцией.
