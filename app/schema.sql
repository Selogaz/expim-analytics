-- Схема учёта EXPIM (SQLite; по смыслу переносима на PostgreSQL:
-- INTEGER PRIMARY KEY AUTOINCREMENT -> BIGINT GENERATED ... AS IDENTITY, TEXT-даты -> DATE).
-- Деньги: целые рубли (INTEGER). Даты: ISO 'YYYY-MM-DD'.
-- Файл пересоздаёт БД целиком (DROP + CREATE) — используется сид-сбросом.
-- Подключение должно выполнять PRAGMA foreign_keys = ON (см. app/db.py).
-- Версия схемы (PRAGMA user_version в конце файла): при старте app/db.py сравнивает её с версией БД;
-- БД старее -> пересоздание и пересидирование (прототип, миграций нет).
-- Исправления — сторно: receipts/sales не удаляются, а помечаются cancelled_at (см. docs/architecture.md).

PRAGMA foreign_keys = OFF;

-- Порядок DROP: от зависимых таблиц к базовым.
DROP TABLE IF EXISTS cost_allocations;
DROP TABLE IF EXISTS expenses;
DROP TABLE IF EXISTS returns;
DROP TABLE IF EXISTS sales;
DROP TABLE IF EXISTS receipts;
DROP TABLE IF EXISTS raw_api_payloads;
DROP TABLE IF EXISTS sync_runs;
DROP TABLE IF EXISTS product_marketplace_ids;
DROP TABLE IF EXISTS marketplaces;
DROP TABLE IF EXISTS products;

PRAGMA foreign_keys = ON;

-- ---------- Справочники ----------

CREATE TABLE products (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    sku  TEXT NOT NULL UNIQUE,            -- внутренний артикул
    name TEXT NOT NULL
);

CREATE TABLE marketplaces (
    code TEXT PRIMARY KEY,                -- 'ozon' / 'wb'
    name TEXT NOT NULL
);

-- Один товар имеет разные идентификаторы на площадках (маппинг внешних SKU).
CREATE TABLE product_marketplace_ids (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id   INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    marketplace  TEXT    NOT NULL REFERENCES marketplaces(code),
    external_sku TEXT    NOT NULL,
    UNIQUE (marketplace, external_sku)    -- внешний SKU однозначно определяет товар
);
CREATE INDEX idx_pmi_product ON product_marketplace_ids(product_id);

-- ---------- Операции ----------

-- Поступления = партии FIFO: каждая строка — отдельная партия со своей ценой.
CREATE TABLE receipts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    date        TEXT    NOT NULL,
    product_id  INTEGER NOT NULL REFERENCES products(id),
    qty         INTEGER NOT NULL CHECK (qty > 0),
    unit_cost   INTEGER NOT NULL CHECK (unit_cost >= 0),   -- рубли за единицу
    source      TEXT    NOT NULL DEFAULT 'manual',         -- 'seed' / 'manual' / 'purchasing'
    external_id TEXT,                                      -- id документа в источнике (NULL для ручных)
    cancelled_at  TEXT,                                    -- сторно: момент отмены (NULL = действует)
    cancel_reason TEXT,
    replaces_id   INTEGER REFERENCES receipts(id),         -- какую отменённую запись исправляет эта
    UNIQUE (source, external_id)          -- NULL-ы в UNIQUE не конфликтуют
);
CREATE INDEX idx_receipts_fifo ON receipts(product_id, date, id);  -- порядок выбора партий

CREATE TABLE sales (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    date            TEXT    NOT NULL,
    marketplace     TEXT    NOT NULL REFERENCES marketplaces(code),
    product_id      INTEGER NOT NULL REFERENCES products(id),
    qty             INTEGER NOT NULL CHECK (qty > 0),
    unit_price      INTEGER NOT NULL CHECK (unit_price >= 0),  -- рубли за единицу
    external_id     TEXT    NOT NULL,                          -- id операции на площадке
    -- Часть qty, на которую не хватило партий (импорт задним числом); FIFO её не покрывает.
    unallocated_qty INTEGER NOT NULL DEFAULT 0
                    CHECK (unallocated_qty >= 0 AND unallocated_qty <= qty),
    -- Сторно: отменённая продажа не участвует в расчётах; её расходы следуют её статусу.
    cancelled_at    TEXT,                                      -- NULL = действует
    cancel_reason   TEXT,
    replaces_id     INTEGER REFERENCES sales(id),              -- какую отменённую продажу исправляет эта
    UNIQUE (marketplace, external_id)     -- идемпотентный upsert при повторном синке
);
CREATE INDEX idx_sales_date    ON sales(date);                       -- фильтр отчёта по периоду
CREATE INDEX idx_sales_product ON sales(product_id, marketplace, date, id);

-- Только модель данных (в прототипе не реализовано).
-- Выручка уменьшается датой возврата; qty возвращается в исходную партию обратной аллокацией.
CREATE TABLE returns (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id     INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    marketplace TEXT    NOT NULL REFERENCES marketplaces(code),
    date        TEXT    NOT NULL,
    qty         INTEGER NOT NULL CHECK (qty > 0),
    external_id TEXT    NOT NULL,
    UNIQUE (marketplace, external_id)
);
CREATE INDEX idx_returns_sale ON returns(sale_id);
CREATE INDEX idx_returns_date ON returns(date);

-- Финансовые операции площадки. sale_id NULL — расход ещё не привязан к продаже.
CREATE TABLE expenses (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    date        TEXT    NOT NULL,
    marketplace TEXT    NOT NULL REFERENCES marketplaces(code),
    product_id  INTEGER NOT NULL REFERENCES products(id),
    sale_id     INTEGER REFERENCES sales(id) ON DELETE SET NULL,
    type        TEXT    NOT NULL CHECK (type IN ('commission', 'logistics', 'ads')),
    amount      INTEGER NOT NULL CHECK (amount >= 0),
    external_id TEXT    NOT NULL,
    UNIQUE (marketplace, external_id)
);
CREATE INDEX idx_expenses_sale    ON expenses(sale_id);               -- join в отчёте
CREATE INDEX idx_expenses_pair    ON expenses(marketplace, product_id, date);
CREATE INDEX idx_expenses_date    ON expenses(date);

-- Результат FIFO: из какой партии сколько единиц списано на продажу и по какой цене.
-- Полностью пересчитывается (DELETE + INSERT) в одной транзакции.
CREATE TABLE cost_allocations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id    INTEGER NOT NULL REFERENCES sales(id)    ON DELETE CASCADE,
    receipt_id INTEGER NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
    qty        INTEGER NOT NULL CHECK (qty > 0),
    unit_cost  INTEGER NOT NULL CHECK (unit_cost >= 0),  -- цена партии на момент расчёта (снимок)
    UNIQUE (sale_id, receipt_id)
);
CREATE INDEX idx_alloc_sale    ON cost_allocations(sale_id);
CREATE INDEX idx_alloc_receipt ON cost_allocations(receipt_id);   -- остаток партии = qty - SUM(alloc)

-- ---------- Интеграции (в прототипе только DDL) ----------

-- Журнал запусков синка: контроль полноты (окно, число строк, статус).
CREATE TABLE sync_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    marketplace   TEXT NOT NULL REFERENCES marketplaces(code),
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    window_from   TEXT NOT NULL,          -- окно перезагрузки задним числом
    window_to     TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'running'
                  CHECK (status IN ('running', 'success', 'partial', 'failed')),
    rows_fetched  INTEGER NOT NULL DEFAULT 0,
    rows_upserted INTEGER NOT NULL DEFAULT 0,
    error         TEXT
);
CREATE INDEX idx_sync_runs_mp ON sync_runs(marketplace, started_at);

-- Сырые ответы API как есть: повторная нормализация без повторного запроса, аудит.
CREATE TABLE raw_api_payloads (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_run_id  INTEGER REFERENCES sync_runs(id) ON DELETE SET NULL,
    marketplace  TEXT NOT NULL REFERENCES marketplaces(code),
    endpoint     TEXT NOT NULL,
    fetched_at   TEXT NOT NULL,
    payload_hash TEXT NOT NULL,           -- sha256 тела; повтор того же ответа не дублируется
    payload      TEXT NOT NULL,           -- JSON-строка (в PostgreSQL — JSONB)
    UNIQUE (marketplace, endpoint, payload_hash)
);
CREATE INDEX idx_raw_run ON raw_api_payloads(sync_run_id);

PRAGMA user_version = 2;
