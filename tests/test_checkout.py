"""Sequential checkout behaviour: snapshots, idempotent retries, and all-or-nothing failure."""

from tests.conftest import checkout, make_cart


async def test_checkout_places_order_snapshot_and_decrements_stock(client, db):
    cart_id = await make_cart(client, {"sku-mug": 2, "sku-sticker": 3})
    r = await checkout(client, cart_id, key="k-1")
    assert r.status_code == 201, r.text
    assert r.headers["Idempotent-Replayed"] == "false"
    order = r.json()
    assert order["cart_id"] == cart_id
    assert order["subtotal_cents"] == 2 * 1250 + 3 * 333
    assert order["discount_cents"] == 0
    assert order["total_cents"] == order["subtotal_cents"]
    assert {i["product_id"]: i["quantity"] for i in order["items"]} == {
        "sku-mug": 2, "sku-sticker": 3,
    }
    assert await db.stock("sku-mug") == 48
    assert await db.stock("sku-sticker") == 497

    cart = (await client.get(f"/carts/{cart_id}")).json()
    assert (cart["status"], cart["order_id"]) == ("CHECKED_OUT", order["id"])
    assert (await client.get(f"/orders/{order['id']}")).json() == order


async def test_order_is_unaffected_by_later_product_changes(client, db):
    cart_id = await make_cart(client, {"sku-hoodie": 1})
    order = (await checkout(client, cart_id)).json()
    await db.execute(
        "UPDATE products SET price_cents = 1, name = 'Renamed' WHERE id = 'sku-hoodie'"
    )
    again = (await client.get(f"/orders/{order['id']}")).json()
    assert again["items"][0]["unit_price_cents"] == 4900
    assert again["items"][0]["name"] == "Hoodie"
    assert again["total_cents"] == 4900


async def test_checkout_uses_price_at_checkout_time(client, db):
    cart_id = await make_cart(client, {"sku-mug": 1})
    await db.execute("UPDATE products SET price_cents = 1500 WHERE id = 'sku-mug'")
    assert (await checkout(client, cart_id)).json()["total_cents"] == 1500


async def test_expected_total_guard_rejects_a_changed_price(client, db):
    cart_id = await make_cart(client, {"sku-mug": 1})
    seen = (await client.get(f"/carts/{cart_id}")).json()["subtotal_cents"]
    await db.execute("UPDATE products SET price_cents = 1500 WHERE id = 'sku-mug'")
    r = await checkout(client, cart_id, key="k", expected_total_cents=seen)
    assert (r.status_code, r.json()["code"]) == (409, "PRICE_CHANGED")
    assert r.json()["total_cents"] == 1500
    assert await db.count("orders") == 0
    # The failure was not recorded against the key, so the client can accept the new
    # total and retry with the same key.
    r = await checkout(client, cart_id, key="k", expected_total_cents=1500)
    assert r.status_code == 201


async def test_retry_with_same_key_replays_without_side_effects(client, db):
    cart_id = await make_cart(client, {"sku-limited": 2})
    first = await checkout(client, cart_id, key="retry-me")
    second = await checkout(client, cart_id, key="retry-me")
    assert second.status_code == 201
    assert second.headers["Idempotent-Replayed"] == "true"
    assert second.json() == first.json()
    assert await db.count("orders") == 1
    assert await db.stock("sku-limited") == 1  # charged once


async def test_same_key_with_different_request_is_rejected(client):
    cart_a = await make_cart(client, {"sku-mug": 1})
    cart_b = await make_cart(client, {"sku-mug": 1})
    assert (await checkout(client, cart_a, key="shared")).status_code == 201
    r = await checkout(client, cart_b, key="shared")
    assert (r.status_code, r.json()["code"]) == (422, "IDEMPOTENCY_KEY_REUSED")
    r = await checkout(client, cart_a, key="shared", coupon_code="X")
    assert (r.status_code, r.json()["code"]) == (422, "IDEMPOTENCY_KEY_REUSED")


async def test_second_checkout_with_new_key_is_a_conflict(client, db):
    cart_id = await make_cart(client, {"sku-mug": 1})
    order = (await checkout(client, cart_id, key="a")).json()
    r = await checkout(client, cart_id, key="b")
    assert (r.status_code, r.json()["code"]) == (409, "CART_ALREADY_CHECKED_OUT")
    assert r.json()["order_id"] == order["id"]
    assert await db.count("orders") == 1


async def test_insufficient_stock_fails_atomically_and_lists_every_short_line(client, db):
    cart_id = await make_cart(client, {"sku-limited": 3, "sku-hoodie": 2, "sku-mug": 1})
    await db.execute("UPDATE products SET stock = 1 WHERE id IN ('sku-limited', 'sku-hoodie')")
    r = await checkout(client, cart_id, key="k")
    assert (r.status_code, r.json()["code"]) == (409, "INSUFFICIENT_INVENTORY")
    assert r.json()["errors"] == [
        {"product_id": "sku-hoodie", "requested": 2, "available": 1},
        {"product_id": "sku-limited", "requested": 3, "available": 1},
    ]
    # Nothing moved: stock, cart status, orders, idempotency record.
    assert (await db.stock("sku-mug"), await db.stock("sku-limited")) == (50, 1)
    assert (await client.get(f"/carts/{cart_id}")).json()["status"] == "OPEN"
    assert await db.count("orders") == 0
    assert await db.count("idempotency_keys") == 0
    # After the customer fixes the cart, the same key may be retried.
    await client.put(f"/carts/{cart_id}/items/sku-limited", json={"quantity": 1})
    await client.put(f"/carts/{cart_id}/items/sku-hoodie", json={"quantity": 1})
    assert (await checkout(client, cart_id, key="k")).status_code == 201


async def test_checkout_input_errors(client):
    empty = await make_cart(client)
    r = await checkout(client, empty)
    assert (r.status_code, r.json()["code"]) == (422, "CART_EMPTY")

    r = await client.post(f"/carts/{empty}/checkout", json={})
    assert (r.status_code, r.json()["code"]) == (400, "IDEMPOTENCY_KEY_MISSING")

    r = await checkout(client, "00000000-0000-0000-0000-000000000000")
    assert (r.status_code, r.json()["code"]) == (404, "CART_NOT_FOUND")

    r = await client.get("/orders/00000000-0000-0000-0000-000000000000")
    assert (r.status_code, r.json()["code"]) == (404, "ORDER_NOT_FOUND")


async def test_checked_out_cart_cannot_be_modified(client):
    cart_id = await make_cart(client, {"sku-mug": 1})
    assert (await checkout(client, cart_id)).status_code == 201
    for r in [
        await client.post(f"/carts/{cart_id}/items", json={"product_id": "sku-mug", "quantity": 1}),
        await client.put(f"/carts/{cart_id}/items/sku-mug", json={"quantity": 2}),
        await client.delete(f"/carts/{cart_id}/items/sku-mug"),
    ]:
        assert (r.status_code, r.json()["code"]) == (409, "CART_NOT_OPEN")
