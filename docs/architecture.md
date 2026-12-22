# Архитектура и структура данных (Задание 1)

Реализация схемы: [`app/schema.sql`](../app/schema.sql). Решения прототипа и эталонные цифры: [`PLAN.md`](PLAN.md).

## 1. Схема архитектуры

```mermaid
flowchart LR
    subgraph EXT[Внешние источники]
        OZ[API Ozon<br/>в прототипе: JSON-мок]
        WB[API Wildberries<br/>в прототипе: JSON-мок]
    end

    subgraph ING[Слой интеграции]
        SCH[Планировщик синка]
        AD[Адаптеры Ozon / WB<br/>raw payload → нормализация<br/>→ upsert по external_id]
        RAW[(raw_api_payloads<br/>sync_runs)]
    end

    subgraph CORE[Ядро учёта: SQLite → PostgreSQL]
        REF[Справочники<br/>products, marketplaces,<br/>product_marketplace_ids]
        OPS[Операции<br/>receipts, sales, returns, expenses]
        ALLOC[cost_allocations]
    end

    subgraph CALC[Сервис расчётов]
        FIFO[FIFO-пересчёт<br/>чистая функция]
        PNL[P&L и остатки<br/>SQL-отчёты]
    end

    API[REST API<br/>FastAPI]
    UI[Веб-UI<br/>дашборд собственника]

    subgraph FUT[Будущие модули]
        PUR[Закупки]
        WH[Склад]
        AI[ИИ-агенты и ассистенты]
    end

    OZ --> AD
    WB --> AD
    SCH --> AD
    AD --> RAW
    AD --> OPS
    REF --- OPS
    OPS --> FIFO --> ALLOC
    OPS --> PNL
    ALLOC --> PNL
    PNL --> API --> UI
    FIFO --> API
    PUR -. REST / события .-> API
    WH -. REST / события .-> API
    AI -. REST, чтение отчётов .-> API
    PUR -. запись поступлений .-> OPS
```

Принцип: **источники правды — операции** (поступления, продажи, возвраты, расходы). Всё производное (аллокации FIFO, P&L, остатки) вычисляется из них и может быть пересчитано в любой момент.

## 2. ER-диаграмма

Соответствует `app/schema.sql`.

```mermaid
erDiagram
    products ||--o{ product_marketplace_ids : "внешние SKU"
    marketplaces ||--o{ product_marketplace_ids : ""
    products ||--o{ receipts : "партии"
    products ||--o{ sales : ""
    marketplaces ||--o{ sales : ""
    sales ||--o{ returns : ""
    sales ||--o{ expenses : "sale_id, nullable"
    products ||--o{ expenses : ""
    marketplaces ||--o{ expenses : ""
    sales ||--o{ cost_allocations : "FIFO"
    receipts ||--o{ cost_allocations : "FIFO"
    sync_runs ||--o{ raw_api_payloads : ""
    marketplaces ||--o{ sync_runs : ""

    products {
        int id PK
        text sku UK
        text name
    }
    marketplaces {
        text code PK "ozon / wb"
        text name
    }
    product_marketplace_ids {
        int id PK
        int product_id FK
        text marketplace FK
        text external_sku "UK(marketplace, external_sku)"
    }
    receipts {
        int id PK
        text date
        int product_id FK
        int qty "CHECK > 0"
        int unit_cost "рубли"
        text source
        text external_id "UK(source, external_id)"
    }
    sales {
        int id PK
        text date
        text marketplace FK
        int product_id FK
        int qty "CHECK > 0"
        int unit_price "рубли"
        text external_id "UK(marketplace, external_id)"
        int unallocated_qty "нехватка партий"
    }
    returns {
        int id PK
        int sale_id FK
        text marketplace FK
        text date
        int qty
        text external_id "UK(marketplace, external_id)"
    }
    expenses {
        int id PK
        text date
        text marketplace FK
        int product_id FK
        int sale_id FK "nullable"
        text type "commission / logistics / ads"
        int amount
        text external_id "UK(marketplace, external_id)"
    }
    cost_allocations {
        int id PK
        int sale_id FK "CASCADE"
        int receipt_id FK "CASCADE"
        int qty
        int unit_cost "снимок цены партии"
    }
    sync_runs {
        int id PK
        text marketplace FK
        text started_at
        text window_from
        text window_to
        text status
        int rows_fetched
        int rows_upserted
    }
    raw_api_payloads {
        int id PK
        int sync_run_id FK
        text marketplace FK
        text endpoint
        text payload_hash "UK(marketplace, endpoint, hash)"
        text payload "сырой JSON"
    }
```

## 3. Как связаны поступления, партии, продажи и финансовые операции

- **Поступление = партия.** Каждая строка `receipts` — отдельная партия со своей `unit_cost`; один товар закупается много раз по разным ценам.
- **Продажа** (`sales`) относится к товару и площадке; один и тот же `product_id` продаётся и на Ozon, и на WB. Внешние идентификаторы хранятся отдельно в `product_marketplace_ids`, поэтому ядро оперирует только внутренним `product_id`.
- **FIFO-связка** — таблица `cost_allocations`: «продажа X забрала N единиц из партии Y по цене Z». Себестоимость продажи = `SUM(qty × unit_cost)` по её аллокациям. Остаток партии = `receipts.qty − SUM(allocations.qty)`; остатки на дату и их стоимость считаются из тех же данных.
- **Финансовые операции** (`expenses`: комиссия, логистика, реклама) ссылаются на продажу через `sale_id` и дублируют `marketplace` + `product_id`, чтобы расход можно было принять до привязки к продаже (`sale_id` = NULL) и привязать позже.
- **Отчёт P&L** = выручка (`sales`) − себестоимость (`cost_allocations`) − расходы (`expenses`) в разрезе товар × площадка за период по дате продажи. Индексы `sales(date)`, `expenses(sale_id)`, `cost_allocations(sale_id)` обслуживают этот join.

### Пример трассировки одной продажи

Продажа Ozon 05.12, Товар А, 2 шт × 1500 ₽ (эталон из [`PLAN.md`](PLAN.md)):

| Шаг | Данные |
|---|---|
| `sales` | id=1, 2025-12-05, ozon, А, qty=2, unit_price=1500 → выручка 3000 |
| `cost_allocations` | (sale 1, партия 01.12, qty 1, 800) + (sale 1, партия 03.12, qty 1, 1000) → себестоимость 1800 |
| `expenses` | sale_id=1: commission 300, logistics 100, ads 150 → расходы 550 |
| Результат | прибыль = 3000 − 1800 − 550 = **650 ₽**, маржа 21,7% |
| Остаток партии 03.12 | 3 − 1 (эта продажа) − 1 (WB 06.12) = 1 шт |

Детализация в UI («из чего сложилось число») — это обход тех же связей в обратную сторону: показатель → продажи → аллокации/партии → расходы.

## 4. Интеграция с Ozon и Wildberries

Поток: **планировщик → адаптер площадки → сырой ответ → нормализация → upsert → пересчёт FIFO**. В прототипе API заменены файлами `data/mock/*.json` в «родных» форматах; адаптер тот же.

| Аспект | Решение |
|---|---|
| Расписание | Инкрементальный синк по cron (напр. каждые 1–3 часа) + ночной полный синк окна |
| Окно перезагрузки | Каждый запуск запрашивает последние **N дней** (напр. 30–60; у площадок финотчёты корректируются задним числом), а не «с последнего раза» |
| Идемпотентность | `INSERT … ON CONFLICT (marketplace, external_id) DO UPDATE` для `sales`, `expenses`, `returns`; повторная загрузка тех же операций не плодит дубли, изменённые — обновляются |
| Маппинг SKU | Адаптер ищет внутренний товар по `(marketplace, external_sku)` в `product_marketplace_ids`; неизвестный SKU не теряется — строка уходит в очередь «не сопоставлено» (ошибка в `sync_runs`) |
| Сырой ответ | Тело ответа сохраняется в `raw_api_payloads` (хеш → без дублей): можно перенормализовать при исправлении багов и разбирать спорные цифры |
| Контроль полноты | `sync_runs`: окно, `rows_fetched` vs `rows_upserted`, статус `success / partial / failed`; сверка итогов за день с контрольными суммами отчёта площадки; алерт на пропущенные дни и `failed` |
| Устойчивость | Пагинация/ретраи с backoff, учёт rate limit; нормализация и upsert в одной транзакции на страницу/окно |
| Пересчёт | После upsert, затронувшего период, — **полный пересчёт FIFO** в одной транзакции: `DELETE cost_allocations` + `INSERT` результата `fifo.allocate()` |

Почему полный пересчёт: изменение продажи или партии «задним числом» сдвигает аллокации всех последующих продаж товара. Инкрементальные правки хрупки; полный пересчёт детерминирован, а на объёмах компании (десятки тысяч операций) занимает секунды; при росте — пересчёт только по затронутым `product_id`, начиная с самой ранней изменённой даты.

Нехватка партий (продажа раньше поступления, неполные данные закупок): для импорта продажа сохраняется, непокрытая часть фиксируется в `sales.unallocated_qty` и подсвечивается в UI; прибыль по ней не завышается молча.

## 5. Возвраты

> **В прототипе не реализовано** — только модель данных (`returns`).

- `returns` ссылается на исходную `sales` (`sale_id`), содержит `date`, `qty` и `external_id` (upsert как у продаж).
- **Выручка**: возврат уменьшает выручку периода **по дате возврата**, а не по дате продажи (в отчёте — отдельная строка/вычитаемое), что соответствует управленческому учёту.
- **Склад и себестоимость**: количество возвращается в **исходную партию** через обратную аллокацию — `qty` возврата вычитается из `cost_allocations` продажи в порядке, обратном списанию (LIFO по аллокациям продажи); себестоимость возвращённых единиц уходит из себестоимости, остаток партии растёт. Брак и невозвратный товар — отдельное решение (списание), здесь не моделируется.
- Расходы площадки по возвращённой продаже (обратная логистика, комиссия) приходят как обычные `expenses` с привязкой к `sale_id`.
- FIFO-пересчёт учитывает возвраты как события на временной шкале, поэтому результат остаётся детерминированным.

## 6. Расширяемость

- **Общее ядро**: справочники (`products`, `marketplaces`) и операции (`receipts`, `sales`, `expenses`) — единый источник данных; модули не заводят свои копии товаров.
- **Модули как отдельные пакеты/схемы**: закупки (заказы поставщикам, поставщики), склад (локации, перемещения, инвентаризация), аналитика, ИИ-агенты. Каждый модуль владеет своими таблицами (отдельная схема в PostgreSQL / префикс), ссылается на ядро по внешним ключам `product_id`, а в ядро пишет через узкий контракт.
- **Точки подключения**: (1) REST API ядра — чтение отчётов и запись операций; (2) события (`receipt.created`, `sale.upserted`, `sync.finished`) через outbox-таблицу → очередь; модули подписываются, не меняя ядро.
- **Примеры без переработки основы**: закупки создают `receipts` с `source='purchasing'`; склад добавляет `warehouse_id` в отдельную таблицу остатков, не меняя `receipts`; ИИ-агенты читают P&L/остатки через REST и предлагают действия (аномалии, закупка), но не пишут в ядро напрямую.
- **Новые источники** (ещё одна площадка, 1С) = новая строка в `marketplaces` + новый адаптер; ядро и отчёты не меняются.
- **Миграция на PostgreSQL**: схема использует только переносимые конструкции; добавляются `DATE`/`NUMERIC`/`JSONB`, секционирование `sales`/`expenses` по месяцам, Alembic-миграции.

## 7. Обоснование решений

| Решение | Альтернатива | Почему |
|---|---|---|
| Партии = строки `receipts`, FIFO-связь в `cost_allocations` | Хранить себестоимость прямо в `sales`; остаток партии как изменяемое поле | Результат FIFO — производный; отдельная таблица даёт трассировку «продажа → партия» и пересчёт без потери истории |
| Полный пересчёт FIFO в транзакции | Инкрементальное обновление аллокаций | Корректно при данных задним числом, детерминированно, легко тестировать; оптимизируем позже по затронутым товарам |
| Идемпотентный upsert по `UNIQUE(marketplace, external_id)` | Удалять и перезаливать окно; дедуп в коде | Повторы и корректировки площадки безопасны; ограничение гарантируется БД, а не дисциплиной кода |
| Внешние SKU в `product_marketplace_ids` | Колонки `ozon_sku`, `wb_sku` в `products` | Новая площадка — строка, а не миграция; один SKU площадки уникален |
| Хранение сырых ответов (`raw_api_payloads`) | Хранить только нормализованное | Перенормализация, аудит, разбор спорных цифр |
| `sync_runs` | Логи в файле | Полнота данных проверяется запросом; видны пропуски и ошибки по окнам |
| `expenses` с `sale_id` nullable + `marketplace` + `product_id` | Колонки комиссий в `sales` | Расходы приходят отдельными операциями, могут опережать продажу; типы расширяемы |
| Целые рубли (`INTEGER`) | `REAL` / копейки / `NUMERIC` | Нет ошибок float; в прототипе все суммы целые; в продакшене — `NUMERIC(14,2)` или копейки |
| `unallocated_qty` в `sales` | Отклонять импорт при нехватке | Данные площадки нельзя «не принять»; проблема видна, а не скрыта |
| SQLite для прототипа, схема без специфики | Сразу PostgreSQL | Допускается ТЗ, запуск без инфраструктуры; перенос — смена типов и миграции |
| Возвраты как отдельная сущность | Отрицательные продажи | Своя дата, своя обратная аллокация, корректная выручка по периодам |
