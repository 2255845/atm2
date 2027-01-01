# Ревью ТЗ-005 — Этап 5: Надёжность

**Репозиторий:** https://github.com/2255845/atm2  
**Ветка:** `claude/project-thread-4ltv0z`  
**Ревьюер:** Codex  
**Координатор:** Grok  
**Дата:** 01.01.2027

## Правило отчётности

- Отчёт только в `tasks/`
- Владельцу в чат: **ГОТОВО** + ссылка

## Материалы

- ТЗ: [TZ-005-stage5-reliability.md](TZ-005-stage5-reliability.md)
- Отчёт Claude: [REPORT-TZ-005-claude.md](https://github.com/2255845/atm2/blob/claude/project-thread-4ltv0z/tasks/REPORT-TZ-005-claude.md)

## Задача

Проверь реализацию:

1. Усиленный `doctor` (рассинхрон статусов/журнала, незавершённые apply/rollback, обязательные поля, битые ссылки, `needs_owner_decision`)
2. Автобэкап `atm.db` перед необратимыми командами (`apply`, `rollback`, `import`, `close`, `cancel`, `result`, `review`)
3. Механизм копирования (sqlite3.backup + quick_check), ротация (5 последних), отключение через `ATM_NO_BACKUP=1`
4. Тесты (новые + регрессия), совместимость со старыми базами
5. Документация (HOW_TO_USE.md)

Обрати внимание на решения исполнителя по списку команд с бэкапом и на заявленные ограничения.

### Формат

- Замечания Critical / High / Medium / Low
- Итог: APPROVED / APPROVED_WITH_NOTES / CHANGES_REQUIRED / REJECTED

Отчёт: `tasks/REPORT-TZ-005-codex.md`

В чат: **ГОТОВО** + ссылка
