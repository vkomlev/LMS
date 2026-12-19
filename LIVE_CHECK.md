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
