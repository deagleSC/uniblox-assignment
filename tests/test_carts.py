import pytest

from tests.conftest import make_cart


async def test_cart_lifecycle_and_totals(client):
    cart_id = await make_cart(client)
    r = await client.post(f"/carts/{cart_id}/items", json={"product_id": "sku-mug", "quantity": 2})
    assert r.status_code == 200
    r = await client.post(f"/carts/{cart_id}/items", json={"product_id": "sku-mug", "quantity": 1})
    r = await client.post(f"/carts/{cart_id}/items",
                          json={"product_id": "sku-sticker", "quantity": 3})
    cart = r.json()
    lines = {line["product_id"]: line for line in cart["items"]}
    assert lines["sku-mug"]["quantity"] == 3  # add increments an existing line
    assert lines["sku-mug"]["line_total_cents"] == 3750
    assert cart["subtotal_cents"] == 3750 + 999
    assert cart["subtotal"] == "47.49"

    r = await client.put(f"/carts/{cart_id}/items/sku-mug", json={"quantity": 1})
    assert r.json()["subtotal_cents"] == 1250 + 999
    r = await client.delete(f"/carts/{cart_id}/items/sku-sticker")
    assert [line["product_id"] for line in r.json()["items"]] == ["sku-mug"]

    r = await client.get(f"/carts/{cart_id}")
    assert r.status_code == 200 and r.json()["subtotal_cents"] == 1250


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"product_id": "sku-nope", "quantity": 1}, 404, "PRODUCT_NOT_FOUND"),
        ({"product_id": "sku-mug", "quantity": 0}, 422, "VALIDATION_ERROR"),
        ({"product_id": "sku-mug", "quantity": -2}, 422, "VALIDATION_ERROR"),
        ({"product_id": "sku-mug", "quantity": 1.5}, 422, "VALIDATION_ERROR"),
        ({"product_id": "sku-mug", "quantity": "2"}, 422, "VALIDATION_ERROR"),
        ({"product_id": "sku-mug", "quantity": 1000}, 422, "VALIDATION_ERROR"),
        ({"product_id": "sku-mug"}, 422, "VALIDATION_ERROR"),
        ({"product_id": "sku-limited", "quantity": 4}, 409, "INSUFFICIENT_INVENTORY"),
        ({"product_id": "sku-soldout", "quantity": 1}, 409, "INSUFFICIENT_INVENTORY"),
    ],
)
async def test_invalid_items_never_enter_the_cart(client, body, status, code):
    cart_id = await make_cart(client, {"sku-tshirt": 1})
    r = await client.post(f"/carts/{cart_id}/items", json=body)
    assert r.status_code == status
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.json()["code"] == code
    cart = (await client.get(f"/carts/{cart_id}")).json()
    assert [(i["product_id"], i["quantity"]) for i in cart["items"]] == [("sku-tshirt", 1)]


async def test_incrementing_past_stock_is_rejected_and_line_unchanged(client):
    cart_id = await make_cart(client, {"sku-limited": 2})
    r = await client.post(f"/carts/{cart_id}/items",
                          json={"product_id": "sku-limited", "quantity": 2})
    assert r.status_code == 409
    assert r.json()["errors"] == [{"product_id": "sku-limited", "requested": 4, "available": 3}]
    cart = (await client.get(f"/carts/{cart_id}")).json()
    assert cart["items"][0]["quantity"] == 2


async def test_update_or_remove_missing_line_is_404(client):
    cart_id = await make_cart(client)
    r = await client.put(f"/carts/{cart_id}/items/sku-mug", json={"quantity": 1})
    assert (r.status_code, r.json()["code"]) == (404, "CART_ITEM_NOT_FOUND")
    r = await client.delete(f"/carts/{cart_id}/items/sku-mug")
    assert (r.status_code, r.json()["code"]) == (404, "CART_ITEM_NOT_FOUND")


async def test_unknown_cart_is_404(client):
    r = await client.get("/carts/00000000-0000-0000-0000-000000000000")
    assert (r.status_code, r.json()["code"]) == (404, "CART_NOT_FOUND")
    r = await client.get("/carts/not-a-uuid")
    assert (r.status_code, r.json()["code"]) == (422, "VALIDATION_ERROR")


async def test_cart_shows_live_price_and_flags_lost_stock(client, db):
    cart_id = await make_cart(client, {"sku-limited": 2})
    await db.execute("UPDATE products SET price_cents = 12000, stock = 1 WHERE id = 'sku-limited'")
    line = (await client.get(f"/carts/{cart_id}")).json()["items"][0]
    assert line["unit_price_cents"] == 12000
    assert line["line_total_cents"] == 24000
    assert (line["available"], line["insufficient_stock"]) == (1, True)

