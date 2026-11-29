"""Competing and repeated operations.

Requests are fired together with asyncio.gather. Each one runs on its own pooled Postgres
connection, so the transactions genuinely overlap and Postgres arbitrates the locks: these
tests exercise the real concurrency control, not a simulation of it.

Each test was checked against a deliberately broken implementation (lock or condition
removed) to confirm it fails — see DECISIONS.md, "Testing strategy".
"""

import asyncio
import uuid
from collections import Counter

from tests.conftest import COUPON_EVERY_N, checkout, make_cart, place_orders


def outcomes(responses) -> Counter:
    return Counter(
        (r.status_code, r.json().get("code") if r.status_code >= 400 else None) for r in responses
    )


async def test_concurrent_checkouts_never_oversell_limited_stock(client, db):
    carts = [await make_cart(client, {"sku-limited": 1}) for _ in range(10)]  # stock is 3
    responses = await asyncio.gather(*(checkout(client, c) for c in carts))

    assert outcomes(responses) == {(201, None): 3, (409, "INSUFFICIENT_INVENTORY"): 7}
    assert await db.stock("sku-limited") == 0
    assert await db.scalar(
        "SELECT coalesce(sum(quantity), 0) FROM order_items WHERE product_id = 'sku-limited'"
    ) == 3
    # Losers are left intact and can be retried later.
    losers = [c for c, r in zip(carts, responses, strict=True) if r.status_code == 409]
    statuses = {(await client.get(f"/carts/{c}")).json()["status"] for c in losers}
    assert statuses == {"OPEN"}


async def test_concurrent_checkouts_cannot_double_spend_a_coupon(client, db):
    await place_orders(client, COUPON_EVERY_N)
    code = (await client.post("/admin/coupons")).json()["code"]
    carts = [await make_cart(client, {"sku-mug": 1}) for _ in range(5)]

    responses = await asyncio.gather(*(checkout(client, c, coupon_code=code) for c in carts))

    assert outcomes(responses) == {(201, None): 1, (409, "COUPON_ALREADY_REDEEMED"): 4}
    winner = next(r.json() for r in responses if r.status_code == 201)
    assert winner["discount_cents"] == 125
    assert await db.scalar("SELECT count(*) FROM orders WHERE coupon_id IS NOT NULL") == 1
    coupon = (await client.get("/admin/coupons")).json()[0]
    assert (coupon["status"], coupon["redeemed_order_id"]) == ("REDEEMED", winner["id"])


async def test_retry_storm_with_one_key_creates_exactly_one_order(client, db):
    cart_id = await make_cart(client, {"sku-limited": 2, "sku-mug": 1})
    responses = await asyncio.gather(*(checkout(client, cart_id, key="same") for _ in range(10)))

    assert {r.status_code for r in responses} == {201}
    assert len({r.content for r in responses}) == 1  # byte-identical bodies
    assert sum(r.headers["Idempotent-Replayed"] == "false" for r in responses) == 1
    assert await db.count("orders") == 1
    assert await db.stock("sku-limited") == 1  # decremented once, not ten times
    assert await db.stock("sku-mug") == 49


async def test_concurrent_checkouts_of_one_cart_with_different_keys(client, db):
    cart_id = await make_cart(client, {"sku-mug": 1})
    responses = await asyncio.gather(*(checkout(client, cart_id) for _ in range(5)))

    assert outcomes(responses) == {(201, None): 1, (409, "CART_ALREADY_CHECKED_OUT"): 4}
    order_id = next(r.json()["id"] for r in responses if r.status_code == 201)
    assert {r.json()["order_id"] for r in responses if r.status_code == 409} == {order_id}
    assert await db.stock("sku-mug") == 49


async def test_one_key_raced_across_different_carts_binds_to_one(client, db):
    carts = [await make_cart(client, {"sku-mug": 1}) for _ in range(5)]
    responses = await asyncio.gather(*(checkout(client, c, key="shared") for c in carts))

    assert outcomes(responses) == {(201, None): 1, (422, "IDEMPOTENCY_KEY_REUSED"): 4}
    assert await db.count("orders") == 1
    assert await db.stock("sku-mug") == 49  # losers' decrements were rolled back


async def test_concurrent_coupon_generation_issues_one_coupon_per_milestone(client, db):
    await place_orders(client, 2 * COUPON_EVERY_N)  # two milestones reached
    responses = await asyncio.gather(*(client.post("/admin/coupons") for _ in range(6)))

    assert outcomes(responses) == {(201, None): 2, (409, "NO_ELIGIBLE_MILESTONE"): 4}
    assert sorted(r.json()["milestone"] for r in responses if r.status_code == 201) == [1, 2]
    assert await db.count("coupons") == 2


async def test_overlapping_carts_do_not_deadlock_or_lose_stock(client, db):
    # Lines are added in opposite orders; checkout locks products sorted by id regardless.
    products = ["sku-hoodie", "sku-mug", "sku-sticker", "sku-tshirt"]
    carts = []
    for i in range(16):
        order = products if i % 2 else list(reversed(products))
        carts.append(await make_cart(client, {p: 1 for p in order[: 2 + i % 3]}))
    before = {p: await db.stock(p) for p in products}

    responses = await asyncio.gather(*(checkout(client, c) for c in carts))

    assert {r.status_code for r in responses} == {201}
    sold = Counter(i["product_id"] for r in responses for i in r.json()["items"])
    for p in products:
        assert await db.stock(p) == before[p] - sold[p]


async def test_cart_edit_racing_checkout_is_never_silently_dropped(client, db):
    for _ in range(10):
        cart_id = await make_cart(client, {"sku-mug": 1})
        add, placed = await asyncio.gather(
            client.post(f"/carts/{cart_id}/items",
                        json={"product_id": "sku-tshirt", "quantity": 1}),
            checkout(client, cart_id, key=str(uuid.uuid4())),
        )
        assert placed.status_code == 201
        ordered = {i["product_id"] for i in placed.json()["items"]}
        if add.status_code == 200:
            assert "sku-tshirt" in ordered  # edit committed first, so checkout saw it
        else:
            assert (add.status_code, add.json()["code"]) == (409, "CART_NOT_OPEN")
            assert ordered == {"sku-mug"}
