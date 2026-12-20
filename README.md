# Async Homework Tracker API

Асинхронное взаимодействие микросервисов через брокер сообщений RabbitMQ на примере трекера домашних заданий.

## Как запустить?

В корне проекта выполните:

```bash
docker compose up --build
```

---

## Сага, outbox, идемпотентность (Пара 12)

### 1. Сквозная операция

**Сценарий:** студент `POST /jobs` → сервис A сохраняет задачу (`JOBS[job_id] = {status: "ACCEPTED"}`) и пишет событие в outbox (`TaskSubmitted`) → релей отправляет его в очередь `tasks` → сервис B (`worker.py`) забирает сообщение, выполняет `process_deadline()`, пишет `JobCompleted` в outbox → релей отправляет его в `results` → сервис A (`consume_results()`) обновляет статус на `DONE` и сохраняет `result`, `completedAt`.

Участники: **Сервис A** (`main.py`), **Сервис B** (`worker.py`), **RabbitMQ** (очереди `tasks`, `results`).

### 2. Сага: таблица шагов

| Шаг | Локальная транзакция | Событие-факт | Компенсация | Видимое промежуточное состояние |
|---|---|---|---|---|
| 1. Приём задачи | A: `JOBS[job_id] = ACCEPTED` + `INSERT outbox(TaskSubmitted)` в одной транзакции | `TaskSubmitted` (очередь `tasks`) | `TaskCancelled` (A: `JOBS[job_id]["status"] = "CANCELLED"`) | Задача в `JOBS` со статусом `ACCEPTED`, студент получил `202` |
| 2. Выполнение | B: `process_deadline()` + `INSERT outbox(JobCompleted)` в одной транзакции | `JobCompleted` (очередь `results`) | `JobReverted` (B: удалить результат; иначе компенсация на уровне A: `status = FAILED`) | Результат вычислен в B, но A ещё не знает |
| 3. Финализация в A | A: `consume_event()` (идемпотентно) переводит `status` в `DONE` | `TaskFinalized` (опционально) | Нет (финальный шаг) | Статус `DONE`, студент видит результат через `GET /jobs/{id}` |

**Компенсации есть у шагов 1 и 2** — они изменили состояние. Шаг 3 — финальный.

### 3. Хореография или оркестрация

**Выбор: хореография.**

Участников двое (A и B), ветвлений минимум (только успех/провал B). Центральный оркестратор — лишняя точка отказа. A публикует в `tasks`, B слушает и публикует в `results`, A слушает и обновляет `JOBS`.

**Схема (Mermaid):**

```markdown
**Схема:**
![Схема саги](saga.png)

### 4. Transactional Outbox

**Точка dual write в ДЗ-10:**

- **Сервис A** (`main.py`, `create_job`): `JOBS[job_id] = {...}` и `basic_publish(routing_key='tasks')` — два разных действия. Падение между ними теряет событие.
- **Сервис B** (`worker.py`, `callback`): `process_deadline()` и `basic_publish(routing_key='results')` — аналогично.

**Таблица outbox:**

| Колонка | Тип | Назначение |
|---|---|---|
| `id` | UUID / BIGSERIAL | PK |
| `event_type` | VARCHAR | `TaskSubmitted`, `JobCompleted`, `JobFailed` |
| `payload` | JSONB | тело события |
| `created_at` | TIMESTAMPTZ | время создания |
| `published_at` | TIMESTAMPTZ NULL | NULL = ещё не опубликовано |

**Транзакция:**
- В A: `INSERT JOBS` + `INSERT outbox(TaskSubmitted)` — **одна транзакция**.
- В B: `INSERT results` (или фиксация факта) + `INSERT outbox(JobCompleted)` — **одна транзакция**.
Если транзакция откатилась — нет ни факта, ни события. Если закоммитилась — событие гарантированно в outbox.

**Релей (поллер):**

1. `SELECT * FROM outbox WHERE published_at IS NULL ORDER BY created_at LIMIT 100 FOR UPDATE SKIP LOCKED`.
2. Для каждой строки: `basic_publish(..., properties=BasicProperties(delivery_mode=2))` с publisher confirms.
3. После подтверждения от RabbitMQ: `UPDATE outbox SET published_at = now() WHERE id = ?`.
4. Ошибка publish → строка остаётся `published_at IS NULL`, релей повторит на следующем тике.

**Гарантия:** at-least-once. Релей может упасть после publish, но до `UPDATE` — при перезапуске событие уйдёт повторно. Поэтому консюмеры обязаны быть идемпотентными.

### 5. Идемпотентность

#### Что будет при повторной доставке `JobCompleted` в сервис A

**Без защиты:** `JOBS[job_id]["status"] = "DONE"` повторно (статус не изменится, но побочные эффекты — уведомления, аудит — продублируются).

**С защитой:** функция `consume_event(event)` проверяет `JOBS[job_id]["status"] != "DONE"`. Если уже `DONE` — ничего не делает, возвращает `basic_ack`. Ключ — `job_id` (или `event_id` в таблице `processed_events` при наличии БД).

#### Что будет при повторной доставке `TaskSubmitted` в сервис B

B получает `TaskSubmitted` дважды. Защита: `INSERT results(job_id, ...) ON CONFLICT (job_id) DO NOTHING` + `INSERT outbox(JobCompleted) ON CONFLICT (event_id) DO NOTHING`.

#### Механизм идемпотентности

| Уровень | Ключ | Механизм |
|---|---|---|
| Входящее событие в A (`results`) | `job_id` (или `event_id`) | Проверка `status != "DONE"` / `processed_events(event_id PK)` + `ON CONFLICT DO NOTHING` |
| Входящее событие в B (`tasks`) | `job_id` | `results(job_id PK)` + `ON CONFLICT DO NOTHING` |
| Исходящее событие | `event_id` | `outbox(event_id UNIQUE)` |

**Ключевой принцип:** сначала «захват» ключа через `INSERT ... ON CONFLICT DO NOTHING` в транзакции, затем сайд-эффект. Конфликт → эффект уже был, выходим.

### Тест на идемпотентность

```python
# service_a/test_idempotency.py
def test_duplicate_job_completed_does_not_change_state():
    JOBS.clear()
    JOBS["job-1"] = {"status": "ACCEPTED", "result": None, "title": "test"}

    event = {"id": "job-1", "result": "done", "completedAt": "2026-01-01T00:00:00"}

    consume_event(event)
    first = dict(JOBS["job-1"])

    consume_event(event)
    second = dict(JOBS["job-1"])

    assert first == second
    assert second["status"] == "DONE"
```