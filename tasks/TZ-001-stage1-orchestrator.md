# ТЗ-001 — Этап 1: Минимальный оркестратор (ATM-Lite)

**Репозиторий:** https://github.com/2255845/atm2  
**Исполнитель:** Claude  
**Ревьюер:** Codex  
**Координатор:** Grok  
**Дата:** 30.12.2026

## Правило отчётности

- Все ТЗ и отчёты кладутся **только** в папку `tasks/` этого репозитория.
- Владельцу в чат писать **только**: `ГОТОВО` + ссылка на файл отчёта в `tasks/`.
- Не дублировать полный текст ТЗ/отчёта в чат.

## 1. Цель

Сделать минимальный рабочий оркестратор, которым уже можно пользоваться для постановки задач Claude и Codex.

## 2. Что реализовать

### 2.1. Модель данных (SQLite)
- Задачи: id, title, description, role, status, pause_reason, result, review_verdict, cycle_count, created_at, updated_at
- Event log каждого изменения статуса
- Роли: `claude`, `codex`
- Статусы: `queued`, `running`, `paused`, `completed`, `failed`, `cancelled`
- Причины паузы: `OWNER`, `CONFIRMED_EXHAUSTED`, `SUSPECTED_EXHAUSTED`, `WAITING_FOR_QUOTA_POLICY`

### 2.2. Жёсткие переходы статусов
- `queued` → `running` / `paused` / `cancelled`
- `running` → `paused` / `completed` / `failed` / `cancelled`
- `paused` → `queued` / `cancelled`
- `completed`, `failed`, `cancelled` — конечные

### 2.3. Квоты
- Наблюдение квоты по роли
- Если не `available` — задача уходит в `paused`

### 2.4. Обмен между агентами (автоматический)
- Результат Claude автоматически доступен Codex
- Вердикт Codex автоматически возвращается в задачу

### 2.5. Лимит цикла
- Макс. 3 задания Claude + 3 ревью Codex
- После лимита — остановка, статус `needs_owner_decision`

### 2.6. Управляемый Apply
- Запись только указанных файлов
- Точка отката перед записью
- Команда rollback

### 2.7. Commit / Push
- **Не реализовывать** на этом этапе

### 2.8. CLI (минимум)
- `create`, `list`/`status`, `assign`, `dispatch`, `result`, `review`, `apply`, `rollback`, `pause`/`resume`/`cancel`

## 3. Основа

Можно брать идеи из старого `atm/prototype/`.  
Не копировать WSL-изоляцию, systemd, журнал доверия, Stage 0A.

## 4. Ограничения

- Python 3.11+
- Только стандартная библиотека
- Один SQLite-файл
- Никаких commit/push/merge

## 5. Критерии приёмки

1. Создание задачи + назначение роли
2. Корректные переходы статусов
3. Квота блокирует запуск
4. Автообмен Claude ↔ Codex
5. Лимит 3/3 работает
6. Apply + rollback
7. Файл `HOW_TO_USE.md`

## 6. Отчёт

После выполнения положи отчёт в `tasks/REPORT-TZ-001-claude.md`  
В чат владельцу: **ГОТОВО** + ссылка на файл.
