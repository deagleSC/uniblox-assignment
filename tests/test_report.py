from tests.conftest import COUPON_EVERY_N, checkout, make_cart, place_orders

TABLES = ["products", "carts", "cart_items", "orders", "order_items", "coupons",
          "idempotency_keys"]


async def test_empty_report(client):
    r = (await client.get("/admin/report")).json()
    assert r["orders_placed"] == 0
    assert r["gross_revenue_cents"] == r["discounts_cents"] == r["net_revenue_cents"] == 0
    assert r["coupons"] == {"generated": 0, "available": 0, "redeemed": 0}
    assert all(p["quantity"] == 0 for p in r["items_by_product"])


async def test_report_reconciles_with_orders_and_coupons_and_is_read_only(client, db):
    await place_orders(client, COUPON_EVERY_N)                             # earns milestone 1
    code = (await client.post("/admin/coupons")).json()["code"]
    cart = await make_cart(client, {"sku-mug": 2, "sku-sticker": 1})
    assert (await checkout(client, cart, coupon_code=code)).status_code == 201
    await place_orders(client, COUPON_EVERY_N - 1, product="sku-hoodie")  # earns milestone 2
    await client.post("/admin/coupons")                                    # stays available
    failed = await make_cart(client, {"sku-limited": 3})
    await db.execute("UPDATE products SET stock = 0 WHERE id = 'sku-limited'")
    assert (await checkout(client, failed)).status_code == 409             # must not count

    before = {t: await db.count(t) for t in TABLES}
    report = (await client.get("/admin/report")).json()
    assert (await client.get("/admin/report")).json() == report   # repeatable
    assert {t: await db.count(t) for t in TABLES} == before         # no mutation

    # Reconcile against what the order API returns for every order in the system.
    order_ids = await db.scalar("SELECT array_agg(id::text) FROM orders")
    orders = [(await client.get(f"/orders/{oid}")).json() for oid in order_ids]
    assert report["orders_placed"] == len(orders) == 2 * COUPON_EVERY_N
    assert report["gross_revenue_cents"] == sum(o["subtotal_cents"] for o in orders)
    assert report["discounts_cents"] == sum(o["discount_cents"] for o in orders) > 0
    assert report["net_revenue_cents"] == sum(o["total_cents"] for o in orders)
    assert report["net_revenue_cents"] == (
        report["gross_revenue_cents"] - report["discounts_cents"]
    )
    sold: dict[str, int] = {}
    for o in orders:
        for item in o["items"]:
            sold[item["product_id"]] = sold.get(item["product_id"], 0) + item["quantity"]
    assert {p["product_id"]: p["quantity"] for p in report["items_by_product"]
            if p["quantity"]} == sold
    assert report["coupons"] == {"generated": 2, "available": 1, "redeemed": 1}
    assert report["coupons"]["redeemed"] == sum(1 for o in orders if o["coupon_code"])
    assert report["milestones"]["reached"] == 2
