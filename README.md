# Checkout & Rewards Service

A backend for an e-commerce store: carts, idempotent checkout that can't oversell, and milestone discount coupons that can't be double-spent. Built with **FastAPI + PostgreSQL**.

- The original brief is in [`ASSIGNMENT.md`](ASSIGNMENT.md).
- The reasoning (invariants, trade-offs, concurrency strategy, what was deferred) is in **[`DECISIONS.md`](DECISIONS.md)**.
- The build plan is in [`PLAN.md`](PLAN.md).

---

## Quick start

**Prerequisites:** Docker (with Compose) and [`uv`](https://docs.astral.sh/uv/) (`brew install uv`). `uv` installs Python 3.12 itself if needed.

```bash
cp .env.example .env    # optional; the defaults already match docker-compose
uv sync                 # install dependencies
make up                 # start Postgres 16 (host port 5433) and wait until healthy
make migrate seed       # create the schema and load the seed products
make run                # API on http://localhost:8000; interactive docs at /docs
```

In another terminal:

```bash
make test               # 57 tests against the real Postgres test database
make demo               # scripted walk-through with curl (examples/demo.sh)
```

`make reset` wipes the database volume and rebuilds it from scratch. No credentials or external services are needed: the only password is the local, throwaway one in `docker-compose.yml`.

### Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://checkout:checkout@localhost:5433/checkout` | App database |
| `TEST_DATABASE_URL` | `…/checkout_test` | Used by the test suite (created by `docker/init.sql`) |
| `COUPON_EVERY_N` | `5` | Every *n*th placed order earns one coupon (`n`) |
| `COUPON_PERCENT_OFF` | `10` | Discount of each newly generated coupon (`x`, 1–100) |
| `DB_POOL_SIZE` | `20` | Connection pool size |

The tests run with `n = 3` to keep milestone scenarios short.

**Optional: running against Neon or another hosted Postgres.** Point `DATABASE_URL` at it (`postgresql+asyncpg://…`), preferably at the **direct (non-pooled)** endpoint. The service uses only transaction-scoped advisory locks, so it also works behind a transaction-mode pooler, but asyncpg then needs its prepared-statement cache disabled. See DECISIONS.md, Decision 1.

### Seed data

| id | name | price | stock |
|---|---|---|---|
| `sku-tshirt` | T-Shirt | 19.99 | 100 |
| `sku-mug` | Coffee Mug | 12.50 | 50 |
| `sku-hoodie` | Hoodie | 49.00 | 30 |
| `sku-sticker` | Sticker Pack | 3.33 | 500 |
| `sku-limited` | Limited Edition Print | 99.99 | **3** (limited) |
| `sku-soldout` | Sold-out Cap | 25.00 | **0** |

---

## API

Base URL is `http://localhost:8000/api/v1`. The OpenAPI spec is at `/openapi.json` and Swagger UI at `/docs`.

**Conventions**
- **Money:** always integer `*_cents` plus a display string (`"19.99"`), currency `USD`.
- **Admin:** endpoints under **`/admin`** are administrative. No authentication is implemented; in production they'd sit behind an auth dependency or a gateway rule on that prefix.
- **Errors:** every error is `application/problem+json` with a stable machine-readable `code`:

```json
{
  "type": "https://errors.checkout.local/insufficient-inventory",
  "title": "Insufficient inventory",
  "status": 409,
  "code": "INSUFFICIENT_INVENTORY",
  "detail": "One or more items cannot be fulfilled.",
  "errors": [{"product_id": "sku-limited", "requested": 2, "available": 1}]
}
```

### Endpoints

| Method & path | Purpose | Success | Important errors |
|---|---|---|---|
| `GET /products` | List products (price, stock) | 200 | — |
| `POST /carts` | Create an empty cart | 201 + `Location` | — |
| `GET /carts/{cart_id}` | View cart with **live** prices, line totals, subtotal, per-line stock flags, `status`, and `order_id` once checked out | 200 | 404 `CART_NOT_FOUND`, 422 `VALIDATION_ERROR` (bad UUID) |
| `POST /carts/{cart_id}/items` | Add `{product_id, quantity}`; increments an existing line | 200 (cart) | 404 `CART_NOT_FOUND` / `PRODUCT_NOT_FOUND`, 422 `VALIDATION_ERROR` (quantity not an integer in 1–999, or the resulting line quantity would exceed 999), 409 `INSUFFICIENT_INVENTORY`, 409 `CART_NOT_OPEN` |
| `PUT /carts/{cart_id}/items/{product_id}` | Set the quantity to `{quantity}` (absolute, so it's naturally idempotent) | 200 (cart) | 404 `CART_ITEM_NOT_FOUND`, 422 `VALIDATION_ERROR`, 409 `INSUFFICIENT_INVENTORY`, 409 `CART_NOT_OPEN` |
| `DELETE /carts/{cart_id}/items/{product_id}` | Remove a line | 200 (cart) | 404 `CART_ITEM_NOT_FOUND`, 409 `CART_NOT_OPEN` |
| `POST /carts/{cart_id}/checkout` | Place an order. **Requires the `Idempotency-Key` header.** Body (optional): `{coupon_code?, expected_total_cents?}` | 201 + order, `Location`, `Idempotent-Replayed: false`. A replay returns the same 201 and byte-identical body with `Idempotent-Replayed: true`. | see below |
| `GET /orders/{order_id}` | The order snapshot | 200 | 404 `ORDER_NOT_FOUND` |
| `POST /admin/coupons` | Generate the coupon for the lowest reached, unrewarded milestone | 201 + coupon | 409 `NO_ELIGIBLE_MILESTONE` (with `orders_placed`, `next_milestone_at`) |
| `GET /admin/coupons` | List coupons with status and the order that redeemed each | 200 | — |
| `GET /admin/report` | Sales, discounts and coupon summary (read-only) | 200 | — |
| `GET /health` | Liveness + DB check | 200 | — |

**Checkout errors**

| Status | `code` | When |
|---|---|---|
| 400 | `IDEMPOTENCY_KEY_MISSING` | No `Idempotency-Key` header |
| 404 | `CART_NOT_FOUND` | Unknown cart |
| 409 | `CART_ALREADY_CHECKED_OUT` | The cart already has an order (`order_id` included) and this key isn't the one that created it |
| 409 | `INSUFFICIENT_INVENTORY` | At least one line exceeds stock; `errors` lists **every** short line |
| 409 | `COUPON_ALREADY_REDEEMED` | The coupon was used by another order |
| 409 | `PRICE_CHANGED` | `expected_total_cents` was sent and doesn't match (current `total_cents` included) |
| 422 | `CART_EMPTY` | No items |
| 422 | `COUPON_NOT_FOUND` | Unknown coupon code (codes are case-insensitive) |
| 422 | `IDEMPOTENCY_KEY_REUSED` | The key was already used for a different cart or body |
| 422 | `VALIDATION_ERROR` | Malformed body (e.g. a negative `expected_total_cents`) |
| 503 | `TRY_AGAIN` | Lock or statement timeout under contention (`Retry-After: 1`). Safe to retry with the same key. |

A failed checkout changes nothing: no stock is decremented, no coupon is consumed, the cart stays `OPEN`, and the key isn't bound. The client can fix the cart and retry with the **same** key.

### Examples

```bash
API=http://localhost:8000/api/v1
CART=$(curl -s -X POST $API/carts | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

curl -s -X POST $API/carts/$CART/items -H 'content-type: application/json' \
     -d '{"product_id":"sku-mug","quantity":2}'
```
```json
{"id":"…","status":"OPEN","order_id":null,"currency":"USD",
 "items":[{"product_id":"sku-mug","name":"Coffee Mug","quantity":2,
           "unit_price_cents":1250,"unit_price":"12.50",
           "line_total_cents":2500,"line_total":"25.00",
           "available":50,"insufficient_stock":false}],
 "item_count":2,"subtotal_cents":2500,"subtotal":"25.00","created_at":"…"}
```

```bash
curl -s -X POST $API/carts/$CART/checkout -H 'content-type: application/json' \
     -H 'Idempotency-Key: 7f6c1c1e-order-1' -d '{"coupon_code":"SAVE10-2QP74C3G"}'
```
```json
{"id":"…","cart_id":"…","status":"PLACED","currency":"USD",
 "items":[{"product_id":"sku-mug","name":"Coffee Mug","quantity":2,
           "unit_price_cents":1250,"unit_price":"12.50","line_total_cents":2500,"line_total":"25.00"}],
 "subtotal_cents":2500,"subtotal":"25.00",
 "coupon_code":"SAVE10-2QP74C3G","discount_percent":10,"discount_cents":250,"discount":"2.50",
 "total_cents":2250,"total":"22.50","created_at":"…"}
```

```bash
curl -s -X POST $API/admin/coupons
```
```json
{"code":"SAVE10-2QP74C3G","milestone":1,"earned_at_order_count":5,"percent_off":10,
 "status":"AVAILABLE","redeemed_order_id":null,"created_at":"…","redeemed_at":null}
```

```bash
curl -s $API/admin/report
```
```json
{"currency":"USD","orders_placed":6,
 "items_by_product":[{"product_id":"sku-hoodie","name":"Hoodie","quantity":2}, "…"],
 "gross_revenue_cents":20296,"gross_revenue":"202.96",
 "discounts_cents":980,"discounts":"9.80",
 "net_revenue_cents":19316,"net_revenue":"193.16",
 "coupons":{"generated":1,"available":0,"redeemed":1},
 "milestones":{"every_n":5,"percent_off":10,"reached":1,"rewarded":1,"next_milestone_at_order":10}}
```

`make demo` runs the full flow: a retry, a conflict, reaching a milestone, redeeming a coupon, a reuse attempt, and the report.

---

## Tests

```bash
make test
```

The 57 tests run against a real Postgres. Nothing is mocked, because the concurrency tests depend on Postgres actually arbitrating the locks.

| File | Focus |
|---|---|
| `tests/test_concurrency.py` | Overlapping requests:<br>• oversell on limited stock<br>• coupon double-spend<br>• same-key retry storm<br>• double checkout with different keys<br>• one key raced across carts<br>• concurrent coupon generation<br>• overlapping carts (deadlock freedom)<br>• cart edit racing checkout |
| `tests/test_checkout.py` | Order snapshot, price at checkout time, idempotent replay, key misuse, all-or-nothing failure, retry after failure |
| `tests/test_coupons.py` | Milestone eligibility and catch-up, single use, failed checkout doesn't consume the coupon, 100% discount never goes negative |
| `tests/test_report.py` | Report reconciles with `GET /orders` and coupons; repeated calls don't mutate |
| `tests/test_carts.py` | Invalid products and quantities never enter a cart, live pricing, stock flags |
| `tests/test_money.py` | Rounding table and exactness |

Every concurrency test was checked against a deliberately broken implementation (lock or condition removed). DECISIONS.md, "Testing strategy", records the results.

---

## Project layout

```
app/
  main.py            app factory, routers, error handlers
  config.py          settings (n, x, DB)
  db.py              engine + lock/statement timeouts
  errors.py          DomainError catalogue → problem+json
  money.py           integer-cent money rules
  schemas.py         request/response models
  seed.py            idempotent seed
  services/
    checkout.py      ← the checkout transaction: every lock is here
    carts.py  coupons.py  orders.py  reports.py
  api/               thin HTTP layer
migrations/          Alembic (hand-written SQL with integrity constraints)
tests/               real-Postgres tests
examples/demo.sh     executable walk-through
```

---

## Requirements coverage

| Brief requirement | Where it's met |
|---|---|
| ≥ 5 seeded products, one with limited stock | `app/seed.py` (6 products; `sku-limited` has 3, `sku-soldout` has 0) |
| Invalid products/quantities never enter a cart | `services/carts.py`, strict Pydantic types, DB `CHECK`; `test_invalid_items_never_enter_the_cart` |
| Price/availability change before checkout | Live prices + optional `expected_total_cents` guard; advisory stock check, authoritative at checkout (DECISIONS §2, Decisions 4–5) |
| Cart checked out at most once | Cart row lock + `orders.cart_id UNIQUE`; `test_concurrent_checkouts_of_one_cart_with_different_keys` |
| Retries don't create a second order or charge stock twice | `Idempotency-Key` stored in the order's transaction; `test_retry_storm_with_one_key_creates_exactly_one_order` |
| Concurrent checkouts don't oversell | Ordered `FOR UPDATE` on products; `test_concurrent_checkouts_never_oversell_limited_stock` |
| Orders explain their totals after product changes | `order_items` / `orders` snapshots; `test_order_is_unaffected_by_later_product_changes` |
| Exact money | Integer cents, floored discount (`app/money.py`); `test_money.py` |
| Distinguishable errors | `problem+json` with stable `code` (`app/errors.py`, table above) |
| Payment | Commit = paid, no fake; reasoning in Decision 8 |
| Coupons: `n`/`x` config, milestone-gated, one per milestone | `COUPON_EVERY_N`, `COUPON_PERCENT_OFF`; `services/coupons.generate`; `test_coupon_only_generated_once_per_reached_milestone`, `test_concurrent_coupon_generation_…` |
| Coupons: single use, not lost on failure, no concurrent double-spend | Conditional `UPDATE` inside checkout; `test_failed_checkout_does_not_consume_coupon`, `test_concurrent_checkouts_cannot_double_spend_a_coupon` |
| Discounts deterministic, never negative | Floor + cap + `CHECK`; `test_full_discount_never_goes_negative` |
| Admin report that reconciles and doesn't mutate | `REPEATABLE READ, READ ONLY` snapshot; `test_report_reconciles_with_orders_and_coupons_and_is_read_only` |
| Admin operations identified | Everything under `/api/v1/admin` |
| Multi-instance / production evolution | DECISIONS §9 |
| Tests with competing or repeated operations | `tests/test_concurrency.py` (8 scenarios, each confirmed to fail against a broken implementation) |
| No private services or credentials | Local Postgres via `docker compose` |

---

## Status & time spent

**Time spent:** about **4 hours**, covering planning, implementation, tests and documentation.

**Status:** complete. Every requirement in the brief is implemented and tested, and nothing is partially done. Deferred items (authentication, stock reservations, payment-failure handling, coupon expiry, idempotency-key TTL, observability) were deliberate scope decisions. Each is listed in DECISIONS.md §8 with the reason and how I would build it.
