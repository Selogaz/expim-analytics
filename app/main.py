"""FastAPI: REST для дашборда + статика."""
import uuid
from contextlib import asynccontextmanager
from datetime import date as Date
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import analytics
from .db import connect, db_path, schema_outdated, transaction
from .fifo import recalculate
from .ingest import seed

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
METRICS = ("revenue", "cogs", "expenses", "profit", "stock")


@asynccontextmanager
async def lifespan(app):
    fresh = not db_path().exists()
    conn = connect()
    try:
        # Прототип без миграций: БД со старой схемой пересоздаётся и пересидируется.
        if fresh or schema_outdated(conn):
            seed(conn)
    finally:
        conn.close()
    yield


app = FastAPI(title="EXPIM", lifespan=lifespan)


def get_conn():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def _iso(d: Optional[Date]) -> Optional[str]:
    return d.isoformat() if d else None


def _check_period(date_from: Optional[Date], date_to: Optional[Date]):
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "Дата начала периода позже даты окончания")


# ---------- чтение ----------

@app.get("/api/products")
def get_products(conn=Depends(get_conn)):
    products = [dict(r) for r in conn.execute("SELECT id, sku, name FROM products ORDER BY sku")]
    for p in products:
        p["external_ids"] = {r["marketplace"]: r["external_sku"] for r in conn.execute(
            "SELECT marketplace, external_sku FROM product_marketplace_ids WHERE product_id = ?", (p["id"],))}
    return {"products": products,
            "marketplaces": [dict(r) for r in conn.execute("SELECT code, name FROM marketplaces ORDER BY code")]}


@app.get("/api/pnl")
def get_pnl(date_from: Optional[Date] = None, date_to: Optional[Date] = None, conn=Depends(get_conn)):
    _check_period(date_from, date_to)
    return analytics.pnl(conn, _iso(date_from), _iso(date_to))


@app.get("/api/stock")
def get_stock(date_from: Optional[Date] = None, date_to: Optional[Date] = None, conn=Depends(get_conn)):
    """Остатки на конец периода (date_to); date_from принимается для единообразия фильтров."""
    _check_period(date_from, date_to)
    return analytics.stock(conn, _iso(date_to))


@app.get("/api/breakdown")
def get_breakdown(metric: str = Query(..., pattern="^(revenue|cogs|expenses|profit|stock)$"),
                  date_from: Optional[Date] = None, date_to: Optional[Date] = None,
                  product_id: Optional[int] = None, marketplace: Optional[str] = None,
                  conn=Depends(get_conn)):
    _check_period(date_from, date_to)
    return analytics.breakdown(conn, metric, _iso(date_from), _iso(date_to), product_id, marketplace)


@app.get("/api/receipts")
def get_receipts(date_from: Optional[Date] = None, date_to: Optional[Date] = None,
                 include_cancelled: bool = False, conn=Depends(get_conn)):
    """Поступления периода; remaining_qty — остаток партии на date_to (как в /api/stock)."""
    _check_period(date_from, date_to)
    rows = conn.execute(
        """SELECT r.id, r.date, r.product_id, p.sku AS product_sku, p.name AS product_name,
                  r.qty, r.unit_cost, r.qty * r.unit_cost AS amount, r.source,
                  r.cancelled_at, r.cancel_reason, r.replaces_id,
                  r.qty - COALESCE((SELECT SUM(ca.qty) FROM cost_allocations ca JOIN sales s ON s.id = ca.sale_id
                                    WHERE ca.receipt_id = r.id AND (:t IS NULL OR s.date <= :t)), 0) AS remaining_qty
           FROM receipts r JOIN products p ON p.id = r.product_id
           WHERE (:f IS NULL OR r.date >= :f) AND (:t IS NULL OR r.date <= :t)
             AND (:inc OR r.cancelled_at IS NULL)
           ORDER BY r.date, r.id""", {"f": _iso(date_from), "t": _iso(date_to), "inc": int(include_cancelled)})
    return {"receipts": [dict(r) for r in rows]}


@app.get("/api/sales")
def get_sales(date_from: Optional[Date] = None, date_to: Optional[Date] = None,
              include_cancelled: bool = False, conn=Depends(get_conn)):
    _check_period(date_from, date_to)
    sales = analytics.sales_details(conn, _iso(date_from), _iso(date_to), include_cancelled=include_cancelled)
    for s in sales:
        s["expenses_by_type"] = {"commission": s.pop("commission"), "logistics": s.pop("logistics"),
                                 "ads": s.pop("ads")}
    return {"sales": sales}


# ---------- запись ----------

# Верхние границы: защита от переполнения INTEGER в SQLite (иначе 500 вместо 422).
MAX_QTY = 1_000_000
MAX_RUB = 1_000_000_000


class ReceiptIn(BaseModel):
    date: Date
    product_id: int
    qty: int = Field(gt=0, le=MAX_QTY)
    unit_cost: int = Field(ge=0, le=MAX_RUB)


class SaleIn(BaseModel):
    date: Date
    marketplace: str
    product_id: int
    qty: int = Field(gt=0, le=MAX_QTY)
    unit_price: int = Field(ge=0, le=MAX_RUB)
    commission: int = Field(0, ge=0, le=MAX_RUB)
    logistics: int = Field(0, ge=0, le=MAX_RUB)
    ads: int = Field(0, ge=0, le=MAX_RUB)


def _check_product(conn, product_id):
    if not conn.execute("SELECT 1 FROM products WHERE id = ?", (product_id,)).fetchone():
        raise HTTPException(422, f"Товар с id={product_id} не найден")


class CancelIn(BaseModel):
    reason: str

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("Причина обязательна")
        return v


class ReceiptCorrectIn(ReceiptIn, CancelIn):
    """Полное тело нового поступления + причина исправления."""


class SaleCorrectIn(SaleIn, CancelIn):
    """Полное тело новой продажи + причина исправления."""


def _unallocated_before(conn) -> dict:
    return {r["id"]: r["unallocated_qty"]
            for r in conn.execute("SELECT id, unallocated_qty FROM sales WHERE cancelled_at IS NULL")}


def _unallocated_rows(conn):
    return conn.execute(
        """SELECT s.id, s.date, m.name AS mp_name, s.unallocated_qty, p.name AS product_name
           FROM sales s JOIN products p ON p.id = s.product_id
           JOIN marketplaces m ON m.code = s.marketplace
           WHERE s.cancelled_at IS NULL AND s.unallocated_qty > 0 ORDER BY s.date, s.id""").fetchall()


def _warnings(rows, before: dict) -> list:
    """Предупреждения по продажам, которым после изменения не хватило партий больше, чем раньше."""
    return [
        f"Продажа #{r['id']} от {r['date']} ({r['product_name']}, {r['mp_name']}): "
        f"не покрыто партиями {r['unallocated_qty'] - before.get(r['id'], 0)} шт — "
        f"проверьте, все ли поступления внесены"
        for r in rows if r["unallocated_qty"] > before.get(r["id"], 0)]


def _cancel(conn, table: str, id_: int, reason: str):
    """Сторно: помечает запись отменённой (в транзакции вызывающего). 404 — нет, 409 — уже отменена."""
    row = conn.execute(f"SELECT cancelled_at FROM {table} WHERE id = ?", (id_,)).fetchone()
    if not row:
        raise HTTPException(404, "Запись не найдена")
    if row["cancelled_at"]:
        raise HTTPException(409, "Запись уже отменена")
    conn.execute(f"UPDATE {table} SET cancelled_at = datetime('now'), cancel_reason = ? WHERE id = ?",
                 (reason, id_))


def _save_receipt(conn, body: ReceiptIn, cancel_id=None, reason=None):
    """Новое поступление; при cancel_id — в той же транзакции сначала отменяет исправляемое."""
    _check_product(conn, body.product_id)
    with transaction(conn):
        before = _unallocated_before(conn)
        if cancel_id is not None:
            _cancel(conn, "receipts", cancel_id, reason)
        cur = conn.execute(
            "INSERT INTO receipts (date, product_id, qty, unit_cost, source, replaces_id) "
            "VALUES (?, ?, ?, ?, 'manual', ?)",
            (body.date.isoformat(), body.product_id, body.qty, body.unit_cost, cancel_id))
        recalculate(conn)
        warnings = _warnings(_unallocated_rows(conn), before)
    return {"id": cur.lastrowid, "warnings": warnings}


def _save_sale(conn, body: SaleIn, cancel_id=None, reason=None):
    """Новая продажа; при cancel_id — в той же транзакции сначала отменяет исправляемую."""
    _check_product(conn, body.product_id)
    if not conn.execute("SELECT 1 FROM marketplaces WHERE code = ?", (body.marketplace,)).fetchone():
        raise HTTPException(422, f"Неизвестная площадка: {body.marketplace}")
    with transaction(conn):
        before = _unallocated_before(conn)
        if cancel_id is not None:
            _cancel(conn, "sales", cancel_id, reason)
        cur = conn.execute(
            "INSERT INTO sales (date, marketplace, product_id, qty, unit_price, external_id, replaces_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (body.date.isoformat(), body.marketplace, body.product_id, body.qty, body.unit_price,
             f"manual-{uuid.uuid4().hex[:12]}", cancel_id))
        sale_id = cur.lastrowid
        for type_ in ("commission", "logistics", "ads"):
            amount = getattr(body, type_)
            if amount:
                conn.execute(
                    "INSERT INTO expenses (date, marketplace, product_id, sale_id, type, amount, external_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (body.date.isoformat(), body.marketplace, body.product_id, sale_id, type_, amount,
                     f"manual-{sale_id}-{type_}"))
        recalculate(conn)
        after = _unallocated_rows(conn)
        mine = next((r for r in after if r["id"] == sale_id), None)
        if mine:  # (а) вероятная ошибка ввода: саму новую продажу нечем покрыть -> откат
            available = body.qty - mine["unallocated_qty"]
            raise HTTPException(422, f"Недостаточно остатка на {body.date.isoformat()}: "
                                     f"запрошено {body.qty} шт, доступно {available} шт. Продажа не сохранена.")
        # (б) продажа задним числом забрала партии у более поздних: сохраняем, но предупреждаем
        warnings = _warnings(after, before)
    return {"id": sale_id, "warnings": warnings}


def _cancel_only(conn, table: str, id_: int, reason: str):
    """Отмена без замены. Нехватка партий у других продаж не блокирует отмену — только warnings."""
    with transaction(conn):
        before = _unallocated_before(conn)
        _cancel(conn, table, id_, reason)
        recalculate(conn)
        warnings = _warnings(_unallocated_rows(conn), before)
    return {"id": id_, "warnings": warnings}


@app.post("/api/receipts", status_code=201)
def add_receipt(body: ReceiptIn, conn=Depends(get_conn)):
    return _save_receipt(conn, body)


@app.post("/api/sales", status_code=201)
def add_sale(body: SaleIn, conn=Depends(get_conn)):
    return _save_sale(conn, body)


@app.post("/api/receipts/{id}/cancel")
def cancel_receipt(id: int, body: CancelIn, conn=Depends(get_conn)):
    return _cancel_only(conn, "receipts", id, body.reason)


@app.post("/api/sales/{id}/cancel")
def cancel_sale(id: int, body: CancelIn, conn=Depends(get_conn)):
    return _cancel_only(conn, "sales", id, body.reason)


@app.post("/api/receipts/{id}/correct", status_code=201)
def correct_receipt(id: int, body: ReceiptCorrectIn, conn=Depends(get_conn)):
    return _save_receipt(conn, body, id, body.reason)


@app.post("/api/sales/{id}/correct", status_code=201)
def correct_sale(id: int, body: SaleCorrectIn, conn=Depends(get_conn)):
    return _save_sale(conn, body, id, body.reason)


@app.post("/api/reset")
def reset(conn=Depends(get_conn)):
    seed(conn)
    return {"status": "ok"}


if STATIC_DIR.is_dir():
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
