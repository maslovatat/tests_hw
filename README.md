# Async Homework Tracker API
Асинхронное взаимодействие микросервисов через брокер сообщений RabbitMQ на примере трекера домашних заданий (из прошлой домашки).

## Как запустить?

В корне проекта выполните:

```bash
docker compose up --build
```

---

## Сага, outbox, идемпотентность (Пара 12)

### 1. Сквозная операция

**Сценарий:** клиент `POST /jobs` → сервис A сохраняет задачу (`JOBS[job_id] = {status: "ACCEPTED"}`) и публикует сообщение в очередь `tasks` → сервис B (`worker.py`) забирает сообщение, выполняет `process_deadline()`, публикует результат в очередь `results` → сервис A (`consume_results()`) обновляет статус на `DONE` и сохраняет `result`, `completedAt`.

Участники: **Сервис A** (`main.py`), **Сервис B** (`worker.py`), **RabbitMQ** (очереди `tasks`, `results`).

### 2. Сага: таблица шагов

| Шаг | Локальная транзакция | Событие-факт | Компенсация | Видимое промежуточное состояние |
|---|---|---|---|---|
| 1. Приём задачи | A: `JOBS[job_id] = {status: "ACCEPTED"}` + `INSERT outbox(TaskSubmitted)` в одной транзакции (`JOBS` in-memory) | `TaskSubmitted` (очередь `tasks`) | `TaskCancelled` (A: `JOBS[job_id]["status"] = "CANCELLED"`) | Задача в `JOBS` со статусом `ACCEPTED`, клиент получил `202` |
| 2. Выполнение | B: `process_deadline()` + `INSERT outbox(JobCompleted)` в одной транзакции | `JobCompleted` (очередь `results`) | `JobReverted` (B: удалить результат, если он сохранён; иначе — компенсация на уровне A: `status = "FAILED"`) | Результат вычислен в B, но A ещё не знает |
| 3. Финализация в A | A: `JOBS[job_id]["status"] = "DONE"` (идемпотентно) | `TaskFinalized` (опционально) | Нет (финальный шаг) | Статус `DONE`, клиент видит результат через `GET /jobs/{id}` |

**Компенсации есть у шагов 1 и 2** — они изменили состояние. Шаг 3 — финальный.


### 3. Хореография или оркестрация

**Выбор: хореография.**

Участников двое (A и B), ветвлений минимум (только успех/провал B). A публикует в `tasks`, B слушает и публикует в `results`, A слушает и обновляет `JOBS`. 

**Схема (Mermaid):**

```mermaid
sequenceDiagram
    participant Client
    participant A as Сервис A (main.py)
    participant MQ as RabbitMQ
    participant B as Сервис B (worker.py)

    Client->>A: POST /jobs
    A->>A: JOBS[job_id] = ACCEPTED + outbox(TaskSubmitted)
    A-->>Client: 202 Accepted {id, status: ACCEPTED}
    A->>MQ: relay публикует в очередь tasks
    MQ->>B: TaskSubmitted
    B->>B: process_deadline() + outbox(JobCompleted)
    B->>MQ: relay публикует в очередь results
    MQ->>A: JobCompleted
    A->>A: JOBS[job_id].status = DONE (идемпотентно)
    Client->>A: GET /jobs/{id}
    A-->>Client: {status: DONE, result, completedAt}

    alt B упал
        B->>MQ: JobFailed (в results с полем error)
        MQ->>A: JobFailed
        A->>A: JOBS[job_id].status = FAILED
        A->>MQ: TaskCancelled (компенсация)
    end
```

### 4. Transactional Outbox

**Точка dual write в ДЗ 10:**

- **Сервис A** (`main.py`, `create_job`): сначала `JOBS[job_id] = {...}` (в памяти), потом `channel.basic_publish(routing_key='tasks', ...)`. Если RabbitMQ недоступен или процесс упал между этими шагами — задача в `JOBS` есть, а сообщения в `tasks` нет. Задача навсегда останется `ACCEPTED`.
- **Сервис B** (`worker.py`, `callback`): сначала `process_deadline()`, потом `channel.basic_publish(routing_key='results', ...)`. Если publish упал — результат потерян, A не узнает о завершении.

**Таблица outbox:**

| Колонка | Тип | Назначение |
|---|---|---|
| `id` | UUID / BIGSERIAL | PK |
| `event_type` | VARCHAR | `TaskSubmitted`, `JobCompleted`, `JobFailed` |
| `payload` | JSONB | тело события |
| `created_at` | TIMESTAMPTZ | время создания |
| `published_at` | TIMESTAMPTZ NULL | NULL = ещё не опубликовано |

**Транзакция:** `INSERT JOBS` (или `INSERT results`) и `INSERT outbox` — если транзакция откатилась, то нет ни задачи, ни события. Если закоммитилась — событие в outbox.

**Релей (поллер):**

1. `SELECT * FROM outbox WHERE published_at IS NULL ORDER BY created_at LIMIT 100 FOR UPDATE SKIP LOCKED` (на PostgreSQL — чтобы несколько релеев не брали одни строки).
2. Для каждой строки: `channel.basic_publish(exchange='', routing_key=event_type_to_queue(event_type), body=payload, properties=BasicProperties(delivery_mode=2))` с publisher confirms.
3. После подтверждения от RabbitMQ: `UPDATE outbox SET published_at = now() WHERE id = ?`.
4. При ошибке publish — строка остаётся `published_at IS NULL`, релей повторит на следующем тике.

Гарантия: at-least-once. Релей может упасть после publish, но до `UPDATE` — при перезапуске событие уйдёт повторно. Поэтому консюмеры обязаны быть идемпотентными.

### 5. Идемпотентность

#### Что будет при повторной доставке `JobCompleted` в сервис A????

**Без защиты:** `consume_results()` в `main.py` выполнит `JOBS[job_id]["status"] = "DONE"` повторно. Статус не изменится, но если добавить побочные эффекты (уведомление клиента, запись в audit-log) — они выполнятся дважды.

**С защитой:** A проверяет `event_id` (или `job_id` + `event_type`) в таблице `processed_events` с уникальным ограничением. Если запись уже есть — событие игнорируется, возвращается `basic_ack`. Если нет — в той же транзакции: `INSERT processed_events(event_id) ON CONFLICT DO NOTHING` + `UPDATE JOBS`.

#### Что будет при повторной доставке `TaskSubmitted` в сервис B???

Повторная доставка в B означает, что B получил `TaskSubmitted` дважды. Защита: `INSERT results(job_id, ...) ON CONFLICT (job_id) DO NOTHING` + `INSERT outbox(JobCompleted) ON CONFLICT (event_id) DO NOTHING`. Уникальный ключ — `job_id` (бизнес-ключ) или `event_id` входящего сообщения.

#### Механизм идемпотентности

| Уровень | Ключ | Механизм |
|---|---|---|
| Входящее событие в A (`results`) | `event_id` из сообщения (или `job_id` + `completedAt`) | `processed_events(event_id PK)` + `ON CONFLICT DO NOTHING` |
| Входящее событие в B (`tasks`) | `job_id` (бизнес-ключ) | `results(job_id PK)` + `ON CONFLICT DO NOTHING` |
| Исходящее событие | `event_id` (генерируется при создании outbox-строки) | `outbox(event_id UNIQUE)` |

**Ключевой принцип:** сначала «захват» ключа через `INSERT ... ON CONFLICT DO NOTHING` в транзакции, затем сайд-эффект. Если `INSERT` не вставил строку (конфликт) — эффект уже был, выходим.

