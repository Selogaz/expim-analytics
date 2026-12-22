"""FastAPI: REST для дашборда + статика."""
import uuid
from contextlib import asynccontextmanager
from datetime import date as Date
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import analytics
from .db import connect, db_path, transaction
from .fifo import recalculate
from .ingest import seed

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
METRICS = ("revenue", "cogs", "expenses", "profit", "stock")


@asynccontextmanager
async def lifespan(app):
    if not db_path().exists():
        conn = connect()
        try:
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
def get_receipts(date_from: Optional[Date] = None, date_to: Optional[Date] = None, conn=Depends(get_conn)):
    """Поступления периода; remaining_qty — остаток партии на date_to (как в /api/stock)."""
    _check_period(date_from, date_to)
    rows = conn.execute(
        """SELECT r.id, r.date, r.product_id, p.sku AS product_sku, p.name AS product_name,
                  r.qty, r.unit_cost, r.qty * r.unit_cost AS amount, r.source,
                  r.qty - COALESCE((SELECT SUM(ca.qty) FROM cost_allocations ca JOIN sales s ON s.id = ca.sale_id
                                    WHERE ca.receipt_id = r.id AND (:t IS NULL OR s.date <= :t)), 0) AS remaining_qty
           FROM receipts r JOIN products p ON p.id = r.product_id
           WHERE (:f IS NULL OR r.date >= :f) AND (:t IS NULL OR r.date <= :t)
           ORDER BY r.date, r.id""", {"f": _iso(date_from), "t": _iso(date_to)})
    return {"receipts": [dict(r) for r in rows]}


@app.get("/api/sales")
def get_sales(date_from: Optional[Date] = None, date_to: Optional[Date] = None, conn=Depends(get_conn)):
    _check_period(date_from, date_to)
    sales = analytics.sales_details(conn, _iso(date_from), _iso(date_to))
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


@app.post("/api/receipts", status_code=201)
def add_receipt(body: ReceiptIn, conn=Depends(get_conn)):
    _check_product(conn, body.product_id)
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO receipts (date, product_id, qty, unit_cost, source) VALUES (?, ?, ?, ?, 'manual')",
            (body.date.isoformat(), body.product_id, body.qty, body.unit_cost))
        recalculate(conn)
    return {"id": cur.lastrowid}


@app.post("/api/sales", status_code=201)
def add_sale(body: SaleIn, conn=Depends(get_conn)):
    _check_product(conn, body.product_id)
    if not conn.execute("SELECT 1 FROM marketplaces WHERE code = ?", (body.marketplace,)).fetchone():
        raise HTTPException(422, f"Неизвестная площадка: {body.marketplace}")
    with transaction(conn):
        unalloc_before = conn.execute("SELECT COALESCE(SUM(unallocated_qty), 0) FROM sales").fetchone()[0]
        cur = conn.execute(
            "INSERT INTO sales (date, marketplace, product_id, qty, unit_price, external_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (body.date.isoformat(), body.marketplace, body.product_id, body.qty, body.unit_price,
             f"manual-{uuid.uuid4().hex[:12]}"))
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
        row = conn.execute("SELECT unallocated_qty FROM sales WHERE id = ?", (sale_id,)).fetchone()
        unalloc_after = conn.execute("SELECT COALESCE(SUM(unallocated_qty), 0) FROM sales").fetchone()[0]
        if row["unallocated_qty"] > 0:
            available = body.qty - row["unallocated_qty"]
            raise HTTPException(422, f"Недостаточно остатка на {body.date.isoformat()}: "
                                     f"запрошено {body.qty} шт, доступно {available} шт. Продажа не сохранена.")
        if unalloc_after > unalloc_before:
            raise HTTPException(422, "Продажа заберёт партии у более поздних продаж, и им не хватит остатка. "
                                     "Продажа не сохранена.")
    return {"id": sale_id}


@app.post("/api/reset")
def reset(conn=Depends(get_conn)):
    seed(conn)
    return {"status": "ok"}


if STATIC_DIR.is_dir():
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
