-- Отчёт P&L по товару x площадке за период.
-- Параметры: :date_from, :date_to (ISO 'YYYY-MM-DD', NULL = без ограничения).
-- Период фильтруется по дате ПРОДАЖИ; расходы и себестоимость берутся по тем же продажам.
-- Деньги — целые рубли. Прибыль = выручка - себестоимость - расходы.
-- Расходы без привязки к продаже (sale_id IS NULL) в отчёт не попадают.

SELECT
    p.id                                          AS product_id,
    p.sku                                         AS product_sku,
    p.name                                        AS product_name,
    s.marketplace                                 AS marketplace,
    SUM(s.qty)                                    AS qty,
    SUM(s.unallocated_qty)                        AS unallocated_qty,   -- не покрыто партиями
    SUM(s.qty * s.unit_price)                     AS revenue,           -- выручка
    COALESCE(SUM(c.cogs), 0)                      AS cogs,              -- себестоимость FIFO
    COALESCE(SUM(e.commission), 0)                AS commission,        -- расходы по типам
    COALESCE(SUM(e.logistics), 0)                 AS logistics,
    COALESCE(SUM(e.ads), 0)                       AS ads,
    COALESCE(SUM(e.total), 0)                     AS expenses,          -- расходы итого
    SUM(s.qty * s.unit_price)
        - COALESCE(SUM(c.cogs), 0)
        - COALESCE(SUM(e.total), 0)               AS profit             -- прибыль
FROM sales s
JOIN products p ON p.id = s.product_id
-- Агрегаты по продаже считаем отдельно, чтобы join не размножал строки продаж.
LEFT JOIN (
    SELECT sale_id, SUM(qty * unit_cost) AS cogs
    FROM cost_allocations
    GROUP BY sale_id
) c ON c.sale_id = s.id
LEFT JOIN (
    SELECT sale_id,
           SUM(CASE WHEN type = 'commission' THEN amount ELSE 0 END) AS commission,
           SUM(CASE WHEN type = 'logistics'  THEN amount ELSE 0 END) AS logistics,
           SUM(CASE WHEN type = 'ads'        THEN amount ELSE 0 END) AS ads,
           SUM(amount)                                               AS total
    FROM expenses
    WHERE sale_id IS NOT NULL
    GROUP BY sale_id
) e ON e.sale_id = s.id
WHERE s.cancelled_at IS NULL          -- отменённые (сторно) продажи не учитываются
  AND (:date_from IS NULL OR s.date >= :date_from)
  AND (:date_to   IS NULL OR s.date <= :date_to)
GROUP BY p.id, s.marketplace
ORDER BY p.sku, s.marketplace;
