"""Адаптеры Ozon / Wildberries: «родной» ответ API -> общие таблицы.

Идемпотентность: upsert по (marketplace, external_id). Внешние SKU
маппятся на внутренние товары через product_marketplace_ids.

Привязка расходов: расход пары площадка x товар относится к единственной
продаже пары из этой же загрузки; если продаж несколько — делится
пропорционально qty (целые рубли, остаток последней). Расход без продажи
сохраняется с sale_id = NULL. Повторная загрузка: уже имеющаяся привязка не
сбрасывается, прежняя разбивка расхода заменяется новой (без задвоения).
"""
import json

from .db import ROOT, init_db, transaction
from .fifo import recalculate

DATA = ROOT / "data"

# Типы финансовых операций Ozon -> наш тип расхода.
OZON_EXPENSE_TYPES = {
    "OperationMarketplaceServiceItemCommission": "commission",
    "OperationMarketplaceServiceItemDelivToCustomer": "logistics",
    "OperationMarketplaceCostPerClick": "ads",
}


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _rub(value) -> int:
    return int(round(abs(float(value))))


def _product_by_external(conn, marketplace, external_sku):
    row = conn.execute(
        "SELECT product_id FROM product_marketplace_ids WHERE marketplace = ? AND external_sku = ?",
        (marketplace, str(external_sku))).fetchone()
    return row["product_id"] if row else None


def _upsert_sale(conn, marketplace, external_id, date, product_id, qty, price):
    # cancelled_at / cancel_reason / replaces_id в DO UPDATE намеренно не трогаем:
    # повторный импорт не «воскрешает» продажу, отменённую сторно.
    conn.execute(
        """INSERT INTO sales (date, marketplace, product_id, qty, unit_price, external_id)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT (marketplace, external_id) DO UPDATE SET
               date = excluded.date, product_id = excluded.product_id,
               qty = excluded.qty, unit_price = excluded.unit_price""",
        (date, marketplace, product_id, qty, price, external_id))
    return conn.execute("SELECT id FROM sales WHERE marketplace = ? AND external_id = ?",
                        (marketplace, external_id)).fetchone()["id"]


def _upsert_expense(conn, marketplace, external_id, date, product_id, sale_id, type_, amount):
    conn.execute(
        """INSERT INTO expenses (date, marketplace, product_id, sale_id, type, amount, external_id)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (marketplace, external_id) DO UPDATE SET
               date = excluded.date, product_id = excluded.product_id,
               -- повторная загрузка без продажи (другое окно) не отвязывает расход
               sale_id = COALESCE(excluded.sale_id, expenses.sale_id),
               type = excluded.type, amount = excluded.amount""",
        (date, marketplace, product_id, sale_id, type_, amount, external_id))


def _attach_expenses(conn, marketplace, batch_sales, expenses):
    """batch_sales: [{id, external_id, product_id, qty}] этой загрузки;
    expenses: [{external_id, date, product_id, type, amount}]."""
    def drop(where, value):
        conn.execute(f"DELETE FROM expenses WHERE marketplace = ? AND {where}", (marketplace, value))

    for e in expenses:
        sales = [s for s in batch_sales if s["product_id"] == e["product_id"]]
        base, split_prefix = e["external_id"], e["external_id"] + "#"
        split_where = f"substr(external_id, 1, {len(split_prefix)}) = ?"
        if not sales and conn.execute(f"SELECT 1 FROM expenses WHERE marketplace = ? AND {split_where}",
                                      (marketplace, split_prefix)).fetchone():
            continue  # уже разнесён по продажам прошлой загрузкой — не дублируем и не отвязываем
        # Состав продаж пары мог измениться задним числом: убираем прежнюю разбивку,
        # иначе старые и новые строки одного расхода суммируются.
        drop(split_where, split_prefix)
        if len(sales) > 1:
            drop("external_id = ?", base)
        if len(sales) <= 1:
            sale_id = sales[0]["id"] if sales else None
            _upsert_expense(conn, marketplace, e["external_id"], e["date"], e["product_id"],
                            sale_id, e["type"], e["amount"])
            continue
        total_qty = sum(s["qty"] for s in sales)
        left = e["amount"]
        for i, s in enumerate(sales):
            share = left if i == len(sales) - 1 else e["amount"] * s["qty"] // total_qty
            left -= share
            _upsert_expense(conn, marketplace, f"{e['external_id']}#{s['external_id']}", e["date"],
                            e["product_id"], s["id"], e["type"], share)


def import_ozon(conn, payload) -> dict:
    stats = {"sales": 0, "expenses": 0, "skipped": 0}
    batch_sales, expenses = [], []
    with transaction(conn):
        for posting in payload.get("postings", []):
            for item in posting["products"]:
                product_id = _product_by_external(conn, "ozon", item["sku"])
                if product_id is None:
                    stats["skipped"] += 1
                    continue
                external_id = f"{posting['posting_number']}/{item['sku']}"
                sale_id = _upsert_sale(conn, "ozon", external_id, posting["in_process_at"][:10],
                                       product_id, item["quantity"], _rub(item["price"]))
                batch_sales.append({"id": sale_id, "external_id": external_id,
                                    "product_id": product_id, "qty": item["quantity"]})
                stats["sales"] += 1
        for op in payload.get("finance_operations", []):
            type_ = OZON_EXPENSE_TYPES.get(op["operation_type"])
            product_id = _product_by_external(conn, "ozon", op["items"][0]["sku"]) if op.get("items") else None
            if type_ is None or product_id is None:
                stats["skipped"] += 1
                continue
            expenses.append({"external_id": f"op-{op['operation_id']}", "date": op["operation_date"][:10],
                             "product_id": product_id, "type": type_, "amount": _rub(op["amount"])})
        _attach_expenses(conn, "ozon", batch_sales, expenses)
        stats["expenses"] = len(expenses)
    return stats


def import_wb(conn, payload) -> dict:
    stats = {"sales": 0, "expenses": 0, "skipped": 0}
    batch_sales, expenses = [], []
    with transaction(conn):
        for row in payload.get("sales", []):
            product_id = _product_by_external(conn, "wb", row["nmId"])
            if product_id is None:
                stats["skipped"] += 1
                continue
            sale_id = _upsert_sale(conn, "wb", row["srid"], row["date"][:10], product_id,
                                   row["quantity"], _rub(row["priceWithDisc"]))
            batch_sales.append({"id": sale_id, "external_id": row["srid"],
                                "product_id": product_id, "qty": row["quantity"]})
            stats["sales"] += 1
        # Комиссия и логистика — из отчёта о реализации, реклама — отдельный API.
        for row in payload.get("report_detail", []):
            product_id = _product_by_external(conn, "wb", row["nm_id"])
            if product_id is None:
                stats["skipped"] += 1
                continue
            for field, type_ in (("ppvz_sales_commission", "commission"), ("delivery_rub", "logistics")):
                if row.get(field):
                    expenses.append({"external_id": f"rrd-{row['rrd_id']}-{type_}", "date": row["rr_dt"],
                                     "product_id": product_id, "type": type_, "amount": _rub(row[field])})
        for row in payload.get("advert_costs", []):
            product_id = _product_by_external(conn, "wb", row["nmId"])
            if product_id is None:
                stats["skipped"] += 1
                continue
            expenses.append({"external_id": f"adv-{row['advertId']}-{row['updNum']}", "date": row["updTime"][:10],
                             "product_id": product_id, "type": "ads", "amount": _rub(row["updSum"])})
        _attach_expenses(conn, "wb", batch_sales, expenses)
        stats["expenses"] = len(expenses)
    return stats


def import_mocks(conn) -> dict:
    """Импорт моков Ozon и WB (повторный вызов не создаёт дублей) + пересчёт FIFO."""
    result = {
        "ozon": import_ozon(conn, _load(DATA / "mock" / "ozon.json")),
        "wb": import_wb(conn, _load(DATA / "mock" / "wb.json")),
    }
    recalculate(conn)
    return result


def load_seed_catalog(conn) -> None:
    """Товары, маппинг внешних SKU и поступления из data/seed_receipts.json."""
    seed = _load(DATA / "seed_receipts.json")
    with transaction(conn):
        conn.executemany("INSERT OR IGNORE INTO marketplaces (code, name) VALUES (?, ?)",
                         [("ozon", "Ozon"), ("wb", "Wildberries")])
        for p in seed["products"]:
            conn.execute("INSERT INTO products (sku, name) VALUES (?, ?) "
                         "ON CONFLICT (sku) DO UPDATE SET name = excluded.name", (p["sku"], p["name"]))
            product_id = conn.execute("SELECT id FROM products WHERE sku = ?", (p["sku"],)).fetchone()["id"]
            for marketplace, ext_sku in p["external_ids"].items():
                conn.execute("INSERT OR IGNORE INTO product_marketplace_ids "
                             "(product_id, marketplace, external_sku) VALUES (?, ?, ?)",
                             (product_id, marketplace, str(ext_sku)))
        for r in seed["receipts"]:
            conn.execute(
                """INSERT INTO receipts (date, product_id, qty, unit_cost, source, external_id)
                   VALUES (?, (SELECT id FROM products WHERE sku = ?), ?, ?, 'seed', ?)
                   -- cancelled_at не трогаем: повторный сид не воскрешает отменённое поступление
                   ON CONFLICT (source, external_id) DO UPDATE SET
                       date = excluded.date, qty = excluded.qty, unit_cost = excluded.unit_cost""",
                (r["date"], r["product_sku"], r["qty"], r["unit_cost"], r["external_id"]))


def seed(conn) -> None:
    """Полный сброс: схема + справочники + поступления + моки + пересчёт FIFO."""
    init_db(conn)
    load_seed_catalog(conn)
    import_mocks(conn)
