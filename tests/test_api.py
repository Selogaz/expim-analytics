import copy

import pytest

from app.analytics import pnl
from app.fifo import recalculate
from app.ingest import DATA, _load, import_mocks, import_ozon


def _pid(client, sku):
    return next(p["id"] for p in client.get("/api/products").json()["products"] if p["sku"] == sku)


def test_pnl_matches_reference(client):
    data = client.get("/api/pnl").json()
    rows = {(r["marketplace"], r["product_sku"]): r for r in data["rows"]}
    expected = {
        ("ozon", "A"): (3000, 1800, 550, 650),
        ("wb", "A"): (1500, 1000, 300, 200),
        ("ozon", "B"): (2400, 1200, 440, 760),
    }
    assert set(rows) == set(expected)
    for key, (rev, cogs, exp, profit) in expected.items():
        r = rows[key]
        assert (r["revenue"], r["cogs"], r["expenses"], r["profit"]) == (rev, cogs, exp, profit)
    t = data["total"]
    assert (t["revenue"], t["cogs"], t["expenses"], t["profit"]) == (6900, 4000, 1290, 1610)
    assert t["margin"] == pytest.approx(0.2333, abs=1e-3)
    assert len(data["by_product"]) == 2 and len(data["by_marketplace"]) == 2


def test_pnl_empty_period_margin_null(client):
    t = client.get("/api/pnl", params={"date_from": "2030-01-01"}).json()["total"]
    assert t["revenue"] == 0 and t["margin"] is None


def test_stock(client):
    st = client.get("/api/stock").json()
    assert st["total"] == {"qty": 4, "value": 2800}
    by = {p["product_sku"]: (p["qty"], p["value"]) for p in st["by_product"]}
    assert by == {"A": (1, 1000), "B": (3, 1800)}


def test_stock_on_date(client):
    st = client.get("/api/stock", params={"date_to": "2025-12-05"}).json()
    assert st["total"]["value"] == 5000
    by = {p["product_sku"]: (p["qty"], p["value"]) for p in st["by_product"]}
    assert by == {"A": (2, 2000), "B": (5, 3000)}


def test_backdated_receipt_changes_cogs(client):
    r = client.post("/api/receipts", json={"date": "2025-11-30", "product_id": _pid(client, "A"),
                                           "qty": 1, "unit_cost": 500})
    assert r.status_code == 201
    rows = {(x["marketplace"], x["product_sku"]): x for x in client.get("/api/pnl").json()["rows"]}
    assert rows[("ozon", "A")]["cogs"] == 500 + 800
    assert rows[("wb", "A")]["cogs"] == 1000


def test_oversell_rejected_without_write(client):
    before = client.get("/api/sales").json()["sales"]
    r = client.post("/api/sales", json={"date": "2025-12-08", "marketplace": "ozon",
                                        "product_id": _pid(client, "A"), "qty": 2, "unit_price": 1500})
    assert r.status_code == 422
    assert "Недостаточно" in r.json()["detail"]
    assert len(client.get("/api/sales").json()["sales"]) == len(before) == 3
    assert client.get("/api/pnl").json()["total"]["profit"] == 1610


def test_manual_sale_with_expenses(client):
    r = client.post("/api/sales", json={"date": "2025-12-08", "marketplace": "wb", "product_id": _pid(client, "A"),
                                        "qty": 1, "unit_price": 1600, "commission": 100})
    assert r.status_code == 201
    sales = client.get("/api/sales").json()["sales"]
    new = sales[-1]
    assert new["cogs"] == 1000 and new["expenses"] == 100 and new["expenses_missing"] is False
    assert all(not s["expenses_missing"] for s in sales)
    r2 = client.post("/api/sales", json={"date": "2025-12-08", "marketplace": "wb",
                                         "product_id": _pid(client, "B"), "qty": 1, "unit_price": 900})
    assert client.get("/api/sales").json()["sales"][-1]["expenses_missing"] is True and r2.status_code == 201


def test_reimport_is_idempotent(conn):
    def counts():
        return [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("sales", "expenses")]
    before = counts()
    assert before == [3, 9]
    import_mocks(conn)
    import_mocks(conn)
    assert counts() == before


@pytest.mark.parametrize("period", [{}, {"date_from": "2025-12-06", "date_to": "2025-12-07"},
                                    {"date_from": "2025-12-01", "date_to": "2025-12-05"}])
def test_breakdown_sums_to_kpi(client, period):
    total = client.get("/api/pnl", params=period).json()["total"]
    for metric, kpi in (("revenue", total["revenue"]), ("cogs", total["cogs"]),
                        ("expenses", total["expenses"]), ("profit", total["profit"]),
                        ("stock", client.get("/api/stock", params=period).json()["total"]["value"])):
        b = client.get("/api/breakdown", params={"metric": metric, **period}).json()
        assert b["total"] == kpi == sum(i["amount"] for i in b["items"]), metric


def test_reset_restores_seed(client):
    client.post("/api/receipts", json={"date": "2025-11-30", "product_id": _pid(client, "A"),
                                       "qty": 1, "unit_cost": 500})
    assert client.post("/api/reset").status_code == 200
    assert client.get("/api/pnl").json()["total"]["cogs"] == 4000


# ---------- регрессии финального ревью (U5) ----------

def test_reimport_finance_without_postings_keeps_expense_binding(conn):
    payload = _load(DATA / "mock" / "ozon.json")
    payload["postings"] = []  # следующее окно синка: продажи уже загружены раньше
    import_ozon(conn, payload)
    recalculate(conn)
    assert pnl(conn)["total"]["expenses"] == 1290


def test_retroactive_second_sale_does_not_double_expenses(conn):
    payload = copy.deepcopy(_load(DATA / "mock" / "ozon.json"))
    payload["postings"].append({"posting_number": "0185-7703-1", "in_process_at": "2025-12-05T10:00:00Z",
                                "products": [{"sku": 1001001, "quantity": 1, "price": "1500.00"}]})
    import_ozon(conn, payload)
    import_ozon(conn, payload)
    recalculate(conn)
    rows = {(r["marketplace"], r["product_sku"]): r for r in pnl(conn)["rows"]}
    assert rows[("ozon", "A")]["expenses"] == 550  # расходы пары разнесены, а не задвоены
    assert pnl(conn)["total"]["expenses"] == 1290


def test_backdated_sale_taking_later_sales_batch_rejected(client):
    r = client.post("/api/sales", json={"date": "2025-12-05", "marketplace": "wb",
                                        "product_id": _pid(client, "B"), "qty": 4, "unit_price": 1000})
    assert r.status_code == 422
    assert len(client.get("/api/sales").json()["sales"]) == 3
    assert client.get("/api/pnl").json()["total"]["profit"] == 1610


def test_invalid_input_is_422(client):
    pid = _pid(client, "A")
    assert client.get("/api/pnl", params={"date_from": "2025-12-07", "date_to": "2025-12-01"}).status_code == 422
    for body in ({"qty": 10 ** 20}, {"unit_price": 10 ** 19}, {"qty": 0}, {"unit_price": -1},
                 {"marketplace": "OZON"}, {"product_id": 999}, {"date": "2025-13-40"}):
        sale = {"date": "2025-12-08", "marketplace": "ozon", "product_id": pid, "qty": 1, "unit_price": 1, **body}
        assert client.post("/api/sales", json=sale).status_code == 422, body
    assert client.post("/api/receipts", json={"date": "2025-12-08", "product_id": pid,
                                              "qty": 10 ** 20, "unit_cost": 1}).status_code == 422


def test_receipts_remaining_on_period_end(client):
    rows = client.get("/api/receipts", params={"date_to": "2025-12-05"}).json()["receipts"]
    assert {(r["product_sku"], r["date"]): r["remaining_qty"] for r in rows} == {
        ("A", "2025-12-01"): 0, ("A", "2025-12-03"): 2, ("B", "2025-12-04"): 5}
