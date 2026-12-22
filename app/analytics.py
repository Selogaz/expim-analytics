"""Аналитика: P&L, остатки на дату, детализация показателей."""
from pathlib import Path

PNL_SQL = (Path(__file__).resolve().parent / "sql" / "pnl_report.sql").read_text(encoding="utf-8")

SUM_FIELDS = ("qty", "unallocated_qty", "revenue", "cogs", "commission", "logistics", "ads", "expenses", "profit")


def _with_margin(row: dict) -> dict:
    row["margin"] = row["profit"] / row["revenue"] if row["revenue"] else None
    return row


def _group(rows, key_fields):
    groups = {}
    for r in rows:
        key = tuple(r[k] for k in key_fields)
        g = groups.setdefault(key, {**{k: r[k] for k in key_fields}, **{f: 0 for f in SUM_FIELDS}})
        for f in SUM_FIELDS:
            g[f] += r[f]
    return [_with_margin(g) for g in groups.values()]


def pnl(conn, date_from=None, date_to=None) -> dict:
    cur = conn.execute(PNL_SQL, {"date_from": date_from, "date_to": date_to})
    rows = [_with_margin(dict(r)) for r in cur]
    total = _with_margin({f: sum(r[f] for r in rows) for f in SUM_FIELDS})
    return {
        "date_from": date_from, "date_to": date_to,
        "rows": rows,
        "total": total,
        "by_product": _group(rows, ["product_id", "product_sku", "product_name"]),
        "by_marketplace": _group(rows, ["marketplace"]),
    }


STOCK_SQL = """
SELECT r.id AS receipt_id, r.date, r.product_id, p.sku AS product_sku, p.name AS product_name,
       r.qty AS qty_in, r.unit_cost,
       r.qty - COALESCE((SELECT SUM(ca.qty) FROM cost_allocations ca
                         JOIN sales s ON s.id = ca.sale_id
                         WHERE ca.receipt_id = r.id AND (:as_of IS NULL OR s.date <= :as_of)), 0) AS qty
FROM receipts r JOIN products p ON p.id = r.product_id
WHERE r.cancelled_at IS NULL AND (:as_of IS NULL OR r.date <= :as_of)
ORDER BY p.sku, r.date, r.id
"""


def stock(conn, as_of=None, product_id=None) -> dict:
    """Остатки по партиям на дату: поступления <= as_of минус списания продаж <= as_of."""
    batches = []
    for r in conn.execute(STOCK_SQL, {"as_of": as_of}):
        r = dict(r)
        if r["qty"] > 0 and (product_id is None or r["product_id"] == product_id):
            r["value"] = r["qty"] * r["unit_cost"]
            batches.append(r)
    by_product = {}
    for b in batches:
        g = by_product.setdefault(b["product_id"], {
            "product_id": b["product_id"], "product_sku": b["product_sku"],
            "product_name": b["product_name"], "qty": 0, "value": 0})
        g["qty"] += b["qty"]
        g["value"] += b["value"]
    return {
        "as_of": as_of,
        "batches": batches,
        "by_product": list(by_product.values()),
        "total": {"qty": sum(b["qty"] for b in batches), "value": sum(b["value"] for b in batches)},
    }


def sales_details(conn, date_from=None, date_to=None, product_id=None, marketplace=None,
                  include_cancelled=False) -> list:
    """Продажи периода с FIFO-разбивкой, расходами и прибылью (основа для /api/sales и breakdown).
    Отменённые — только при include_cancelled (для показа истории; в расчёты не входят)."""
    sales = [dict(r) for r in conn.execute(
        """SELECT s.id, s.date, s.marketplace, s.product_id, p.sku AS product_sku, p.name AS product_name,
                  s.qty, s.unit_price, s.external_id, s.unallocated_qty,
                  s.cancelled_at, s.cancel_reason, s.replaces_id
           FROM sales s JOIN products p ON p.id = s.product_id
           WHERE (:include_cancelled OR s.cancelled_at IS NULL)
             AND (:date_from IS NULL OR s.date >= :date_from) AND (:date_to IS NULL OR s.date <= :date_to)
             AND (:product_id IS NULL OR s.product_id = :product_id)
             AND (:marketplace IS NULL OR s.marketplace = :marketplace)
           ORDER BY s.date, s.id""",
        {"date_from": date_from, "date_to": date_to, "product_id": product_id, "marketplace": marketplace,
         "include_cancelled": int(include_cancelled)})]
    by_id = {s["id"]: s for s in sales}
    for s in sales:
        s.update(allocations=[], expense_items=[], commission=0, logistics=0, ads=0)
    for a in conn.execute(
            """SELECT ca.sale_id, ca.receipt_id, r.date AS receipt_date, ca.qty, ca.unit_cost
               FROM cost_allocations ca JOIN receipts r ON r.id = ca.receipt_id
               ORDER BY r.date, r.id"""):
        if a["sale_id"] in by_id:
            by_id[a["sale_id"]]["allocations"].append({**dict(a), "amount": a["qty"] * a["unit_cost"]})
    for e in conn.execute("SELECT id, sale_id, date, type, amount, external_id FROM expenses "
                          "WHERE sale_id IS NOT NULL ORDER BY id"):
        if e["sale_id"] in by_id:
            s = by_id[e["sale_id"]]
            s["expense_items"].append(dict(e))
            s[e["type"]] += e["amount"]
    for s in sales:
        s["revenue"] = s["qty"] * s["unit_price"]
        s["cogs"] = sum(a["amount"] for a in s["allocations"])
        s["expenses"] = s["commission"] + s["logistics"] + s["ads"]
        s["profit"] = s["revenue"] - s["cogs"] - s["expenses"]
        s["expenses_missing"] = not s["expense_items"]
    return sales


def breakdown(conn, metric, date_from=None, date_to=None, product_id=None, marketplace=None) -> dict:
    """Операции, из которых сложился показатель. total == соответствующий KPI."""
    if metric == "stock":
        st = stock(conn, date_to, product_id)
        items = [{**b, "amount": b["value"]} for b in st["batches"]]
        return {"metric": metric, "total": st["total"]["value"], "items": items}

    sales = sales_details(conn, date_from, date_to, product_id, marketplace)
    if metric == "expenses":
        items = [{"date": e["date"], "type": e["type"], "amount": e["amount"], "external_id": e["external_id"],
                  "sale_id": s["id"], "marketplace": s["marketplace"], "product_id": s["product_id"],
                  "product_sku": s["product_sku"], "product_name": s["product_name"]}
                 for s in sales for e in s["expense_items"]]
    elif metric in ("revenue", "cogs", "profit"):
        keep = ("id", "date", "marketplace", "product_id", "product_sku", "product_name", "qty", "unit_price",
                "unallocated_qty", "revenue", "cogs", "expenses", "profit", "allocations")
        items = [{**{k: s[k] for k in keep}, "amount": s[metric]} for s in sales]
    else:
        raise ValueError(f"unknown metric: {metric}")
    return {"metric": metric, "total": sum(i["amount"] for i in items), "items": items}
