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


def test_backdated_sale_taking_later_sales_batch_saved_with_warning(client):
    r = client.post("/api/sales", json={"date": "2025-12-05", "marketplace": "wb",
                                        "product_id": _pid(client, "B"), "qty": 4, "unit_price": 1000})
    assert r.status_code == 201
    body = r.json()
    assert body["warnings"] and "не покрыто партиями" in body["warnings"][0]
    sales = client.get("/api/sales").json()["sales"]
    assert len(sales) == 4
    new = next(s for s in sales if s["id"] == body["id"])
    assert new["unallocated_qty"] == 0
    later = [s for s in sales if s["unallocated_qty"] > 0]
    assert later and all(s["date"] > "2025-12-05" for s in later)
    assert f"#{later[0]['id']}" in body["warnings"][0]
    # себестоимость только по аллоцированной части: ничего не списано «из воздуха»
    total = client.get("/api/pnl").json()["total"]
    assert total["unallocated_qty"] == sum(s["unallocated_qty"] for s in sales) > 0
    assert total["cogs"] == sum(a["qty"] * a["unit_cost"] for s in sales for a in s["allocations"])
    assert total["profit"] == total["revenue"] - total["cogs"] - total["expenses"]


def test_sale_without_warnings_has_empty_list(client):
    r = client.post("/api/sales", json={"date": "2025-12-08", "marketplace": "wb",
                                        "product_id": _pid(client, "A"), "qty": 1, "unit_price": 1600})
    assert r.status_code == 201 and r.json()["warnings"] == []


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


# ---------- сторно: отмена и исправление ----------

def _sale_id(client, mp, sku):
    return next(s["id"] for s in client.get("/api/sales").json()["sales"]
                if s["marketplace"] == mp and s["product_sku"] == sku)


def _cancel(client, kind, id_, reason="ошибка ввода"):
    return client.post(f"/api/{kind}/{id_}/cancel", json={"reason": reason})


def test_cancel_sale_restores_state_and_frees_batches(client):
    sid = _sale_id(client, "wb", "A")
    stock_before = client.get("/api/stock").json()["total"]
    r = _cancel(client, "sales", sid)
    assert r.status_code == 200 and r.json()["warnings"] == []
    t = client.get("/api/pnl").json()["total"]
    assert (t["revenue"], t["cogs"], t["expenses"], t["profit"]) == (5400, 3000, 990, 1410)
    assert client.get("/api/stock").json()["total"]["qty"] == stock_before["qty"] + 1  # партия освобождена
    assert len(client.get("/api/sales").json()["sales"]) == 2
    # расходы отменённой продажи не попадают в breakdown
    assert client.get("/api/breakdown", params={"metric": "expenses"}).json()["total"] == 990
    # освобождённую партию можно продать снова
    ok = client.post("/api/sales", json={"date": "2025-12-08", "marketplace": "wb",
                                         "product_id": _pid(client, "A"), "qty": 2, "unit_price": 1500})
    assert ok.status_code == 201


def test_cancel_requires_reason_404_and_409(client):
    sid = _sale_id(client, "wb", "A")
    assert client.post(f"/api/sales/{sid}/cancel", json={"reason": "   "}).status_code == 422
    assert client.post(f"/api/sales/{sid}/cancel", json={}).status_code == 422
    assert _cancel(client, "sales", 9999).status_code == 404
    assert _cancel(client, "receipts", 9999).status_code == 404
    assert _cancel(client, "sales", sid).status_code == 200
    assert _cancel(client, "sales", sid).status_code == 409
    rid = client.get("/api/receipts").json()["receipts"][0]["id"]
    assert _cancel(client, "receipts", rid).status_code == 200
    assert _cancel(client, "receipts", rid).status_code == 409


def test_cancel_receipt_with_consumed_batches_warns(client):
    # партия A 3 x 1000: после её отмены продажам A (3 шт) хватает только партии на 1 шт
    consumed = next(r for r in client.get("/api/receipts").json()["receipts"] if r["unit_cost"] == 1000)
    r = _cancel(client, "receipts", consumed["id"])
    assert r.status_code == 200  # не отклоняется
    assert r.json()["warnings"] and all("не покрыто партиями" in w for w in r.json()["warnings"])
    sales = client.get("/api/sales").json()["sales"]
    assert sum(s["unallocated_qty"] for s in sales) == 2
    assert consumed["id"] not in {x["id"] for x in client.get("/api/receipts").json()["receipts"]}
    assert all(b["receipt_id"] != consumed["id"] for b in client.get("/api/stock").json()["batches"])


def test_correct_sale_changes_numbers_and_links(client):
    sid = _sale_id(client, "wb", "A")
    r = client.post(f"/api/sales/{sid}/correct", json={
        "date": "2025-12-07", "marketplace": "wb", "product_id": _pid(client, "A"), "qty": 1,
        "unit_price": 1800, "commission": 50, "reason": "неверная цена"})
    assert r.status_code == 201
    new_id = r.json()["id"]
    t = client.get("/api/pnl").json()["total"]
    assert t["revenue"] == 6900 - 1500 + 1800 and t["expenses"] == 1290 - 300 + 50
    allv = {s["id"]: s for s in client.get("/api/sales", params={"include_cancelled": "true"}).json()["sales"]}
    assert allv[sid]["cancelled_at"] and allv[sid]["cancel_reason"] == "неверная цена"
    assert allv[new_id]["replaces_id"] == sid and allv[new_id]["cancelled_at"] is None
    assert sid not in {s["id"] for s in client.get("/api/sales").json()["sales"]}


def test_correct_impossible_sale_rolls_back(client):
    sid = _sale_id(client, "wb", "A")
    before = client.get("/api/pnl").json()["total"]
    r = client.post(f"/api/sales/{sid}/correct", json={
        "date": "2025-12-07", "marketplace": "wb", "product_id": _pid(client, "A"), "qty": 50,
        "unit_price": 1500, "reason": "опечатка"})
    assert r.status_code == 422
    assert client.get("/api/pnl").json()["total"] == before
    sales = client.get("/api/sales", params={"include_cancelled": "true"}).json()["sales"]
    assert len(sales) == 3 and all(s["cancelled_at"] is None for s in sales)


def test_correct_receipt_replaces_and_warns(client):
    consumed = next(r for r in client.get("/api/receipts").json()["receipts"] if r["remaining_qty"] < r["qty"])
    r = client.post(f"/api/receipts/{consumed['id']}/correct", json={
        "date": consumed["date"], "product_id": consumed["product_id"], "qty": consumed["qty"],
        "unit_cost": consumed["unit_cost"] + 100, "reason": "цена закупки"})
    assert r.status_code == 201 and r.json()["warnings"] == []
    allr = {x["id"]: x for x in client.get("/api/receipts", params={"include_cancelled": "true"}).json()["receipts"]}
    assert allr[consumed["id"]]["cancelled_at"] and allr[r.json()["id"]]["replaces_id"] == consumed["id"]
    assert client.get("/api/pnl").json()["total"]["cogs"] > 4000


def test_reimport_does_not_resurrect_cancelled_sale(conn):
    sid = conn.execute("SELECT id FROM sales WHERE marketplace = 'wb' LIMIT 1").fetchone()["id"]
    conn.execute("UPDATE sales SET cancelled_at = datetime('now'), cancel_reason = 'x' WHERE id = ?", (sid,))
    recalculate(conn)
    before = pnl(conn)["total"]
    import_mocks(conn)
    row = conn.execute("SELECT cancelled_at, cancel_reason FROM sales WHERE id = ?", (sid,)).fetchone()
    assert row["cancelled_at"] and row["cancel_reason"] == "x"
    assert pnl(conn)["total"] == before


def test_outdated_schema_is_recreated(tmp_path, monkeypatch):
    monkeypatch.setenv("EXPIM_DB", str(tmp_path / "old.db"))
    from fastapi.testclient import TestClient
    from app.db import connect
    c = connect()
    c.execute("CREATE TABLE legacy (x)")  # user_version = 0
    c.close()
    from app.main import app
    with TestClient(app) as tc:
        assert tc.get("/api/pnl").json()["total"]["revenue"] == 6900
