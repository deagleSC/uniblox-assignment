async def test_seeded_products_include_limited_inventory(client):
    r = await client.get("/products")
    assert r.status_code == 200
    products = {p["id"]: p for p in r.json()}
    assert len(products) >= 5
    assert products["sku-limited"]["stock"] == 3
    assert products["sku-tshirt"]["price_cents"] == 1999
    assert products["sku-tshirt"]["price"] == "19.99"


async def test_unknown_route_uses_problem_json(client):
    r = await client.get("/nope")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.json()["code"] == "NOT_FOUND"
