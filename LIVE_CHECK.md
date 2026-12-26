# LIVE_CHECK — tsk-1664 (телеметрия стража в llm_usage_event.meta)

Дата: 2026-12-26, выкат `fd95477` (main → lms-spw-vds, deploy-lms.ps1, exit 0).

- LMS → deploy-lms.ps1 → smoke `/health` → HTTP 200 с попытки 1
  (`{"status":"ok"}`), на проде ровно коммит `fd95477`.
- Лог прод-сервиса после рестарта: `journalctl -u lms` → 0 строк ERROR.
- Живой guard-hit на проде НЕ воспроизводился: для него нужен реальный
  слив наставника в диалоге ученика (расход подписки + реальная сессия).
  Покрытие: 7 unit/wiring-тестов (`tests/test_tsk1664_guard_hit_usage_meta.py`),
  включая проводку через настоящий `role_gate.run_sample` с записью события
  учёта; следующий боевой guard-hit появится в `llm_usage_event.meta.guard_hit`
  сам (проверка — SQL из docs/qa/2026-12-26-gate-serial-runs-reglament.md).
