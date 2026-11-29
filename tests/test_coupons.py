"""Coupon generation milestones and redemption rules (n = 3, x = 10 in tests)."""

from tests.conftest import COUPON_EVERY_N, checkout, make_cart, place_orders


async def generate(client):
    return await client.post("/admin/coupons")


async def test_coupon_only_generated_once_per_reached_milestone(client):
    r = await generate(client)
    assert (r.status_code, r.json()["code"]) == (409, "NO_ELIGIBLE_MILESTONE")
    assert r.json()["next_milestone_at"] == COUPON_EVERY_N

    await place_orders(client, COUPON_EVERY_N - 1)
    assert (await generate(client)).status_code == 409

    await place_orders(client, 1)  # milestone 1 reached
    r = await generate(client)
    assert r.status_code == 201
    coupon = r.json()
    assert (coupon["milestone"], coupon["percent_off"], coupon["status"]) == (1, 10, "AVAILABLE")
    assert (await generate(client)).status_code == 409  # already rewarded

    await place_orders(client, 2 * COUPON_EVERY_N)  # milestones 2 and 3 reached, unrewarded
    assert (await generate(client)).json()["milestone"] == 2
    assert (await generate(client)).json()["milestone"] == 3
    assert (await generate(client)).status_code == 409

    listed = (await client.get("/admin/coupons")).json()
    assert [c["milestone"] for c in listed] == [1, 2, 3]


async def test_coupon_applies_discount_and_is_single_use(client, db):
    await place_orders(client, COUPON_EVERY_N)
    code = (await generate(client)).json()["code"]

    cart_id = await make_cart(client, {"sku-sticker": 1, "sku-mug": 1})  # 333 + 1250
    r = await checkout(client, cart_id, key="c1", coupon_code=code.lower())  # case-insensitive
    assert r.status_code == 201, r.text
    order = r.json()
    retry = await checkout(client, cart_id, key="c1", coupon_code=code)  # same request, new case
    assert (retry.status_code, retry.headers["Idempotent-Replayed"]) == (201, "true")
    assert order["subtotal_cents"] == 1583
    assert order["discount_cents"] == 158  # 158.3 floored
    assert order["total_cents"] == 1425
    assert (order["coupon_code"], order["discount_percent"]) == (code, 10)

    coupon = (await client.get("/admin/coupons")).json()[0]
    assert (coupon["status"], coupon["redeemed_order_id"]) == ("REDEEMED", order["id"])

    other = await make_cart(client, {"sku-mug": 1})
    r = await checkout(client, other, coupon_code=code)
    assert (r.status_code, r.json()["code"]) == (409, "COUPON_ALREADY_REDEEMED")
    assert (await client.get(f"/carts/{other}")).json()["status"] == "OPEN"


async def test_unknown_coupon_is_rejected_without_side_effects(client, db):
    cart_id = await make_cart(client, {"sku-mug": 1})
    r = await checkout(client, cart_id, coupon_code="NOPE")
    assert (r.status_code, r.json()["code"]) == (422, "COUPON_NOT_FOUND")
    assert await db.stock("sku-mug") == 50
    assert await db.count("orders") == 0


async def test_failed_checkout_does_not_consume_coupon(client, db):
    await place_orders(client, COUPON_EVERY_N)
    code = (await generate(client)).json()["code"]

    cart_id = await make_cart(client, {"sku-limited": 2})
    await db.execute("UPDATE products SET stock = 1 WHERE id = 'sku-limited'")
    r = await checkout(client, cart_id, coupon_code=code)
    assert (r.status_code, r.json()["code"]) == (409, "INSUFFICIENT_INVENTORY")
    assert await db.scalar("SELECT status FROM coupons WHERE code = :c", c=code) == "AVAILABLE"

    # The same coupon still works for a checkout that succeeds.
    ok = await make_cart(client, {"sku-mug": 1})
    assert (await checkout(client, ok, coupon_code=code)).status_code == 201


async def test_coupon_orders_count_toward_next_milestone(client):
    await place_orders(client, COUPON_EVERY_N)
    code = (await generate(client)).json()["code"]
    cart_id = await make_cart(client, {"sku-mug": 1})
    assert (await checkout(client, cart_id, coupon_code=code)).status_code == 201
    await place_orders(client, COUPON_EVERY_N - 1)  # total = 2n, incl. the coupon order
    assert (await generate(client)).json()["milestone"] == 2


async def test_full_discount_never_goes_negative(client, db):
    await db.execute(
        "INSERT INTO coupons (id, code, milestone, percent_off) "
        "VALUES (gen_random_uuid(), 'FREE100', 99, 100)"
    )
    cart_id = await make_cart(client, {"sku-sticker": 1})
    order = (await checkout(client, cart_id, coupon_code="FREE100")).json()
    assert (order["discount_cents"], order["total_cents"]) == (333, 0)
