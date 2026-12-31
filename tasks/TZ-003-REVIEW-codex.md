# Ревью ТЗ-003 — Закрытие циклов владельцем

**Репозиторий:** https://github.com/2255845/atm2  
**Ветка:** `claude/project-thread-io2ls5`  
**Ревьюер:** Codex  
**Координатор:** Grok  
**Дата:** 31.12.2026

## Правило отчётности

- Отчёт только в `tasks/`
- Владельцу в чат: **ГОТОВО** + ссылка

## Материалы

- ТЗ: [TZ-003-stage3-cycle-close.md](TZ-003-stage3-cycle-close.md)
- Отчёт Claude: [REPORT-TZ-003-claude.md](https://github.com/2255845/atm2/blob/claude/project-thread-io2ls5/tasks/REPORT-TZ-003-claude.md)

## Задача

Проверь реализацию команды `close N --reason "..."` и связанные изменения.

### Что проверить

1. Все 5 критериев приёмки
2. Корректное скрытие в `list`/`doctor`
3. Журнал и `status`
4. Отказы на неправильных состояниях
5. Регрессии и совместимость

### Формат

- Замечания с уровнями Critical/High/Medium/Low
- Итоговый вердикт: APPROVED / APPROVED_WITH_NOTES / CHANGES_REQUIRED / REJECTED

Отчёт: `tasks/REPORT-TZ-003-codex.md`

В чат: **ГОТОВО** + ссылка
