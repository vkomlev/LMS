# LIVE_CHECK — tsk-1637 + tsk-1638

Проверил: 2026-12-19, локальный uvicorn (dev-режим) против клона `lms_test_template`
(временная БД `lms_live_tsk16378`, поднята и убрана скриптом `scratchpad/live_check_tsk16378.py`):

- POST /api/v1/attempts → 201 (создана попытка для тестового ученика).
- POST /api/v1/attempts/{id}/attachments с `presentation.odp`
  (application/vnd.oasis.opendocument.presentation) → 201, расширение сохранилось в ключе.
- POST /api/v1/attempts/{id}/attachments с `document.odt`
  (application/vnd.oasis.opendocument.text) → 201.
- GET /api/v1/methodist/students-without-messenger (сервисный ключ) → 200,
  `total: 304` — список учеников без мессенджера на данных шаблона.
- cron-фильтр `messenger_connect_reminder_service.list_due_reminders` на живой БД:
  due=304 == полный список 304 (ни одного напоминания ещё не отправлено — окно не режет).

Вывод: приём .odp/.odt при сдаче и бэкенд-часть tsk-1637 работают на живом сервере.
Отказ .odp/.odt, который видят ученики ОГЭ, живёт на клиенте (accept-атрибут формы) —
правится отдельной задачей во фронт. Unit: 6+14 новых тестов, регрессия смежных 45 passed.

## Дописка 2026-12-19 (после ужесточения фильтра по прод-проверке)

Проверил: прод-БД LMS (lms-spw-vds, sudo -u app, asyncpg, read-only, скрипт через /tmp):
read-only подсчёт фильтра крона → DUE_PAID=25 (ровно как замер оператора),
полный список без требования подписки FULL_WITH_UNPAID=50, лишний аккаунт 4633
(full_name=NULL, email=NULL, без подписки) новым условием EXISTS платной подписки отсечён.
Локально: 7 тестов tsk-1637 (в т.ч. «крон не трогает без подписки» и
«include_unpaid=true возвращает») + регрессия reengage/messenger channels — 39 passed.
Проверил: lesson_occurrence_generator_tick → ученик с перерывом, охватывающим дату будущего занятия, получает статус on_break, без перерыва — scheduled → тесты 2/2 новых зелёные (test_lesson_calendar_tsk428 -k on_break/break_outside); 3 падения operating_hours предсуществующие на чистом main (проверено stash)
Проверил: прод → pull 47ec132 + рестарт lms.service → is-active, логи без ERROR; media-zip 4782: filename="3.zip"; бэкфилл on_break: 11 записей scheduled→on_break (все будущие занятия Зайцева 4628 погашены, проверено выборкой)
