from app.fifo import allocate


def _receipts():
    return [
        {"id": 1, "date": "2025-12-01", "product_id": 1, "qty": 1, "unit_cost": 800},
        {"id": 2, "date": "2025-12-03", "product_id": 1, "qty": 3, "unit_cost": 1000},
        {"id": 3, "date": "2025-12-04", "product_id": 2, "qty": 5, "unit_cost": 600},
    ]


def _sales():
    return [
        {"id": 10, "date": "2025-12-05", "product_id": 1, "qty": 2},
        {"id": 11, "date": "2025-12-06", "product_id": 1, "qty": 1},
        {"id": 12, "date": "2025-12-07", "product_id": 2, "qty": 2},
    ]


def _cogs(allocs):
    out = {}
    for a in allocs:
        out[a["sale_id"]] = out.get(a["sale_id"], 0) + a["qty"] * a["unit_cost"]
    return out


def test_reference_fifo():
    allocs, unalloc = allocate(_receipts(), _sales())
    assert _cogs(allocs) == {10: 1800, 11: 1000, 12: 1200}
    assert unalloc == {}


def test_sale_cannot_use_future_batch():
    allocs, unalloc = allocate(_receipts(), [{"id": 1, "date": "2025-12-02", "product_id": 1, "qty": 2}])
    assert _cogs(allocs) == {1: 800}
    assert unalloc == {1: 1}
