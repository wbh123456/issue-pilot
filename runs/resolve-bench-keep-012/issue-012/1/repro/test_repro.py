from app import audit, orders


def _make_order() -> dict:
    return orders.create_order(
        user_id=1,
        items=[{"sku": "widget", "price": 10.0, "qty": 1}],
    )


def test_new_purchase_is_an_open_sale():
    order = _make_order()
    open_ids = [row["order_id"] for row in audit.open_sales()]
    assert order["id"] in open_ids, "new order should be listed as an open sale"


def test_refunded_purchase_is_not_an_open_sale():
    order = _make_order()
    orders.refund_order(order["id"])
    open_ids = [row["order_id"] for row in audit.open_sales()]
    assert order["id"] not in open_ids, "cancelled order remains an open sale"
