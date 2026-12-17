# LIVE_CHECK — tsk-1634

Проверил: 2026-12-17, локальный uvicorn (dev-режим, S3_MEDIA_BUCKET_URL не задан,
CAS_MEDIA_ROOT=D:/Work/ContentBackbone/data/media_store), тестовый .zip в CAS.

Команда: `curl -s -D - http://127.0.0.1:8134/api/v1/media/<sha256>.zip`

Результат (фактический ответ сервера):

```
HTTP/1.1 200 OK
content-disposition: attachment; filename="file.zip"; filename*=UTF-8''file.zip
content-type: application/zip
```

До правки в этом заголовке было `filename="<sha256>.zip"`. Тестовый файл из CAS
удалён, сервер остановлен. Кириллическое оригинальное имя (filename*=UTF-8''…)
покрыто юнит-тестами tests/test_media_filename_tsk1634.py.
Проверил: прод learn.victor-komlev.ru → выкат 71baa25 (tsk-1634) → curl -D - на media-zip задания 4782: content-disposition filename="3.zip" (не sha256), HTTP 200; логи без ERROR после рестарта
