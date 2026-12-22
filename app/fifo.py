"""FIFO-списание себестоимости.

allocate() — чистая функция без БД. recalculate() — полный пересчёт cost_allocations
и sales.unallocated_qty в одной транзакции.

Правила: продажи обрабатываются по (date, id), партии — по (date, id);
продажа берёт только партии с receipt.date <= sale.date. Нехватка партий
не ошибка расчёта — она возвращается как unallocated.
Отменённые (cancelled_at) поступления и продажи в расчёте не участвуют.
"""
from .db import transaction


def allocate(receipts, sales):
    """receipts: [{id, date, product_id, qty, unit_cost}], sales: [{id, date, product_id, qty}].

    Возвращает (allocations, unallocated):
      allocations: [{sale_id, receipt_id, qty, unit_cost}]
      unallocated: {sale_id: qty} — только продажи, которым не хватило партий.
    """
    batches = {}  # product_id -> партии по (date, id) с остатком
    for r in sorted(receipts, key=lambda r: (r["date"], r["id"])):
        batches.setdefault(r["product_id"], []).append(
            {"id": r["id"], "date": r["date"], "left": r["qty"], "unit_cost": r["unit_cost"]}
        )

    allocations = []
    unallocated = {}
    for sale in sorted(sales, key=lambda s: (s["date"], s["id"])):
        need = sale["qty"]
        for batch in batches.get(sale["product_id"], []):
            if need == 0 or batch["date"] > sale["date"]:
                break  # партии отсортированы по дате: дальше только более поздние
            if batch["left"] == 0:
                continue
            take = min(need, batch["left"])
            batch["left"] -= take
            need -= take
            allocations.append(
                {"sale_id": sale["id"], "receipt_id": batch["id"], "qty": take, "unit_cost": batch["unit_cost"]}
            )
        if need > 0:
            unallocated[sale["id"]] = need
    return allocations, unallocated


def recalculate(conn):
    """Полный пересчёт FIFO по данным БД (в транзакции)."""
    with transaction(conn):
        receipts = [dict(r) for r in conn.execute(
            "SELECT id, date, product_id, qty, unit_cost FROM receipts WHERE cancelled_at IS NULL")]
        sales = [dict(r) for r in conn.execute(
            "SELECT id, date, product_id, qty FROM sales WHERE cancelled_at IS NULL")]
        allocations, unallocated = allocate(receipts, sales)

        conn.execute("DELETE FROM cost_allocations")
        conn.executemany(
            "INSERT INTO cost_allocations (sale_id, receipt_id, qty, unit_cost) "
            "VALUES (:sale_id, :receipt_id, :qty, :unit_cost)", allocations)
        conn.execute("UPDATE sales SET unallocated_qty = 0")
        conn.executemany("UPDATE sales SET unallocated_qty = ? WHERE id = ?",
                         [(qty, sale_id) for sale_id, qty in unallocated.items()])
