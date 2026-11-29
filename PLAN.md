# Implementation Plan: Reliable Checkout & Rewards Service

> **Status: FINAL (2026-11-29).** This is the build plan for the take-home brief (`README.md`, moved to `ASSIGNMENT.md` in Phase 0).
> Timebox: **4–6 hours**, budgeted at **≈5h45m**. Grading puts the most weight on **correctness under concurrency and retries**, **reasoning in `DECISIONS.md`**, and **tests that can catch a wrong implementation**. CRUD gets little credit, and the time allocation reflects that.

---

## 0. Final Decisions at a Glance

| Area | Decision |
|---|---|
| Stack | Python 3.12 · FastAPI · Pydantic v2 · SQLAlchemy 2.0 (async) + asyncpg · Alembic · pytest · `uv` |
| Database | **PostgreSQL 16 in `docker compose`** (no credentials needed). Neon is an optional deploy target through `DATABASE_URL` only. |
| Concurrency model | One DB transaction per checkout, at READ COMMITTED with **explicit row locks taken in a fixed order** (cart → products by id → coupon) |
| Idempotency | `Idempotency-Key` header is **required** on checkout. The stored response is written **in the same transaction** as the order. |
| Pricing | Prices stay live until checkout, then are snapshotted into the order. An optional `expected_total_cents` guard is available. |
| Inventory | No reservation in the cart. Checkout is the authoritative, all-or-nothing check. |
| Money | Integer cents (`BIGINT`). Discount = `floor(subtotal × pct / 100)`, capped at subtotal. |
| Coupons | One per milestone (`k·n` orders), issued for the lowest unrewarded milestone first. Single use, percent snapshotted at generation, no expiry. |
| Payment | No gateway abstraction: a committed checkout counts as paid. How real payment would change things is documented. |
| Errors | `application/problem+json` with a stable machine-readable `code` |
| Admin | Lives under `/api/v1/admin/*`. No auth, documented as administrative. |

---

## 1. Stack Evaluation & Final Choice

### 1.1 FastAPI: **Use it**

| Criterion | Assessment |
|---|---|
| Fit for an HTTP API with documented contracts | Excellent. OpenAPI/Swagger is generated from Pydantic models, which covers the "document each endpoint" deliverable at almost no cost. |
| Validation | Pydantic v2 rejects bad input (non-positive quantities, wrong types) before it reaches domain code, which handles "invalid quantities must not silently enter a cart" by default. |
| Error contracts | Custom exception handlers make one consistent error envelope easy. |
| Concurrency testing | `httpx.AsyncClient` + `ASGITransport` + `asyncio.gather` can fire many requests at once inside pytest. Each request gets its own pooled DB connection, so the transactions really do overlap. |
| Risk | Async SQLAlchemy has sharp edges: implicit lazy loading raises errors, and the engine is tied to an event loop. Mitigation: load explicitly, keep the ORM thin, and use one session-scoped event loop in tests (see §8). |

**Verdict:** a good fit. It's proportionate to the timebox and leaves the hours for invariants rather than plumbing.

### 1.2 Database: **PostgreSQL 16 in Docker. Neon optional, SQLite rejected.**

Postgres has exactly what this problem needs: row locks (`SELECT … FOR UPDATE`), conditional `UPDATE … WHERE … RETURNING`, unique and check constraints, transaction-scoped advisory locks, and snapshot isolation. It also gives an honest answer to the multi-instance question, because the database is the coordination point.

**Why not Neon as the *required* runtime:**

1. **It breaks a hard requirement.** The brief says *"No dependency on private services or credentials."* Neon needs an account and a password-bearing connection string.
2. **Its pooler has gotchas.** Neon's pooled endpoint is PgBouncer in transaction mode. asyncpg's prepared-statement cache breaks behind it (`statement_cache_size=0` is needed), and session-level advisory locks and `SET` statements don't persist across transactions.
3. **Scale-to-zero cold starts** make a concurrency suite flaky, and a flaky concurrency test reads as a correctness bug.
4. **Network latency** stretches lock hold times and slows a test suite that will run dozens of times.

**Why not SQLite:**
- **Writes are serialized at the database level.** There's no `FOR UPDATE` and no advisory locks, so there's no concurrency design to show.
- **Tests lose their power.** Naive check-then-act code doesn't oversell, it just fails with `SQLITE_BUSY`. A race test therefore can't tell a correct implementation from a naive one.
- **The failure modes are the wrong ones.** Read-to-write lock upgrades fail with `database is locked`, and the async driver needs `BEGIN IMMEDIATE`, WAL mode and a busy timeout. Time goes into database quirks instead of the domain.
- **It has no multi-instance story.** Scaling out means replacing the database.

**Why not in-memory with locks:** the invariants would hold only inside one process, which leaves nothing to say about multiple instances.

**Neon as an optional extra:** the app reads only `DATABASE_URL`. Deploying to Neon is a stretch goal. If you do it, use the **direct (non-pooled) endpoint**, or pass `statement_cache_size=0`. Only transaction-scoped advisory locks are used, so the design is pooler-safe.

### 1.3 Final stack

| Layer | Choice | Notes |
|---|---|---|
| Language | Python 3.12 | Pinned via `.python-version` |
| Dependency mgmt | `uv` (`pyproject.toml` + `uv.lock`) | Reproducible installs |
| Web framework | FastAPI + uvicorn | |
| Validation / schemas | Pydantic v2, pydantic-settings | |
| DB | PostgreSQL 16 (`docker compose`) | App DB `checkout`, test DB `checkout_test` |
| DB access | SQLAlchemy 2.0 async + asyncpg | Critical checkout statements in explicit SQL/Core so every lock is visible |
| Migrations | Alembic | One initial migration + an idempotent seed script |
| Tests | pytest + pytest-asyncio + httpx | Against real Postgres, never mocked |
| Lint/format | ruff | |
| Task runner | `Makefile` | `up`, `migrate`, `seed`, `run`, `test`, `reset`, `demo` |

---

## 2. Domain Model & Invariants

### 2.1 Invariants and where they are enforced

| # | Invariant | Enforcement mechanism |
|---|---|---|
| I1 | Inventory is never oversold or negative | Product rows locked `FOR UPDATE ORDER BY id` in checkout, plus `CHECK (stock >= 0)` as a backstop |
| I2 | A cart produces at most one order | Cart row `FOR UPDATE` + `OPEN → CHECKED_OUT` transition + `orders.cart_id UNIQUE` |
| I3 | A retried checkout (same key) creates no second order and no second inventory charge | `idempotency_keys` row written in the same transaction as the order. A unique conflict triggers a replay. |
| I4 | A coupon is redeemed at most once | Conditional `UPDATE coupons … WHERE status='AVAILABLE' RETURNING` + `orders.coupon_id UNIQUE` |
| I5 | A failed checkout consumes neither coupon nor inventory | All effects happen in a single transaction, so any error rolls back everything |
| I6 | At most one coupon per milestone, and only for reached milestones | `pg_advisory_xact_lock` serializes generation. `coupons.milestone UNIQUE` is the backstop. |
| I7 | Orders explain themselves after product data changes | `order_items` snapshots name, unit price, qty and line total. `orders` snapshots subtotal, discount, total, coupon code and percent. |
| I8 | Money is exact | Integer cents everywhere, integer arithmetic for percentages, `float` never used |
| I9 | `0 ≤ discount ≤ subtotal` and `total = subtotal − discount` | Pure function in `money.py` + `CHECK` constraints on `orders` |
| I10 | The report reconciles and never mutates | A single `REPEATABLE READ, READ ONLY` transaction over the same tables the order API reads |
| I11 | Cart contents change only while the cart is `OPEN` | Every cart mutation locks the cart row and checks its status, so it serializes against checkout |
| I12 | Coupon status agrees with orders | Redemption sets `status` in the same transaction that inserts the order with `coupon_id`. The report test asserts `redeemed == count(orders with coupon)`. |

### 2.2 Ambiguities and the semantics chosen (all go into `DECISIONS.md`)

| Ambiguity | Choice | Rationale |
|---|---|---|
| Price changes between add-to-cart and checkout | The cart stores only product + quantity, so prices are live. Checkout prices at checkout time and snapshots them into the order. Optional `expected_total_cents`: if it's present and doesn't match, return `409 PRICE_CHANGED` with the current total. | Honouring stale prices needs a price-lock/expiry model. The guard means the customer is never silently charged more. |
| Availability changes after adding | No reservation. Add/update rejects quantity > *current* stock as a soft check (`409 INSUFFICIENT_INVENTORY`). Cart view flags short lines. **Checkout is authoritative.** | Reservations need TTL/expiry jobs, so they're deferred. |
| Partial fulfilment | No. Checkout is all-or-nothing, and the error lists every short line. | Predictable for clients |
| Quantity bounds | Integer in `[1, 999]` per line. `PUT` with 0 is a validation error; use `DELETE` to remove a line. | One way to remove keeps the semantics explicit |
| What counts toward a milestone | Every successfully placed order, including ones that used a coupon | The brief says "every *n*th successfully placed order" without exclusions |
| Milestone semantics | Milestone *k* is reached when `order_count ≥ k·n`. Each admin call issues the coupon for the **lowest unrewarded reached milestone**. If milestones were skipped, repeated calls catch up. | Deterministic and auditable (`coupon.milestone = k`) |
| Who may use a coupon | Anyone holding the code (there are no user accounts). The admin distributes codes. | No identity model exists |
| Coupon expiry | None (deferred) | Not specified |
| Coupons per order | At most one | Simplest stacking rule |
| `n`/`x` config changes | Read from env at startup. `x` is **copied onto the coupon at generation**. Changing `n` on a live system isn't supported (documented). | Issued coupons stay deterministic |
| Discount rounding | `discount = subtotal × pct // 100` (floor to the cent), capped at subtotal | Integer-only, never over-discounts |
| Same key, different request | `422 IDEMPOTENCY_KEY_REUSED`. The hash covers the cart id + canonical body. | Stripe / IETF draft convention |
| Retry of a *failed* checkout | Not stored (the transaction rolled back), so a retry re-executes | Failures have no side effects. The client can fix the cart and retry with the same key. |
| Checked-out cart, new key | `409 CART_ALREADY_CHECKED_OUT` with `order_id` in the details | Helps a client that lost both the response and the key |
| Empty cart checkout | `422 CART_EMPTY` | |
| Viewing a checked-out cart | Allowed. Returns `status: CHECKED_OUT` and `order_id`. | Useful for clients recovering state |
| Payment | **No payment abstraction.** A committed checkout means paid. `DECISIONS.md` explains that a real gateway is an external call that can't sit inside a DB transaction, so the design would move to a `PENDING` order + held stock → charge → confirm/compensate (with an outbox). | An always-succeeding fake adds code that proves nothing. *Stretch goal: a `PaymentGateway` protocol with a failing fake, to test "coupon not consumed on payment failure".* |

---

## 3. Data Model (migration `0001_initial`)

```sql
products (
  id            TEXT PRIMARY KEY,                   -- 'sku-mug': readable in seed/tests
  name          TEXT NOT NULL,
  price_cents   BIGINT  NOT NULL CHECK (price_cents >= 0),
  stock         INTEGER NOT NULL CHECK (stock >= 0),
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
)

carts (
  id            UUID PRIMARY KEY,
  status        TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','CHECKED_OUT')),
  created_at, updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
)

cart_items (
  cart_id       UUID NOT NULL REFERENCES carts(id) ON DELETE CASCADE,
  product_id    TEXT NOT NULL REFERENCES products(id),
  quantity      INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 999),
  added_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (cart_id, product_id)                 -- one line per product; "add" increments
)

coupons (
  id            UUID PRIMARY KEY,
  code          TEXT UNIQUE NOT NULL,               -- e.g. 'SAVE10-7KQ2M9' (secrets-based)
  milestone     INTEGER UNIQUE NOT NULL CHECK (milestone >= 1),  -- k, earned at order #k·n
  percent_off   INTEGER NOT NULL CHECK (percent_off BETWEEN 1 AND 100),
  status        TEXT NOT NULL DEFAULT 'AVAILABLE' CHECK (status IN ('AVAILABLE','REDEEMED')),
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  redeemed_at   TIMESTAMPTZ NULL,
  CHECK ((status = 'REDEEMED') = (redeemed_at IS NOT NULL))
)
-- The redeeming order is found through orders.coupon_id (UNIQUE). There is no back-pointer,
-- which avoids a circular FK.

orders (
  id               UUID PRIMARY KEY,
  cart_id          UUID UNIQUE NOT NULL REFERENCES carts(id),
  subtotal_cents   BIGINT NOT NULL CHECK (subtotal_cents >= 0),
  discount_cents   BIGINT NOT NULL CHECK (discount_cents BETWEEN 0 AND subtotal_cents),
  total_cents      BIGINT NOT NULL CHECK (total_cents = subtotal_cents - discount_cents),
  coupon_id        UUID UNIQUE NULL REFERENCES coupons(id),
  coupon_code      TEXT NULL,                       -- snapshot
  discount_percent INTEGER NULL,                    -- snapshot
  status           TEXT NOT NULL DEFAULT 'PLACED',
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
)

order_items (
  order_id          UUID NOT NULL REFERENCES orders(id),
  product_id        TEXT NOT NULL REFERENCES products(id),  -- products are never deleted
  product_name      TEXT NOT NULL,                  -- snapshot
  unit_price_cents  BIGINT NOT NULL CHECK (unit_price_cents >= 0),  -- snapshot
  quantity          INTEGER NOT NULL CHECK (quantity > 0),
  line_total_cents  BIGINT NOT NULL CHECK (line_total_cents = unit_price_cents * quantity),
  PRIMARY KEY (order_id, product_id)
)

idempotency_keys (
  key             TEXT PRIMARY KEY,                 -- client-supplied, 1–255 chars
  request_hash    TEXT NOT NULL,                    -- sha256(cart_id + canonical JSON body)
  response_status INTEGER NOT NULL,
  response_body   JSONB NOT NULL,
  order_id        UUID NOT NULL REFERENCES orders(id),
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
)
```

**Seed data** (`INSERT … ON CONFLICT DO NOTHING`, safe to re-run):

| id | name | price | stock | purpose |
|---|---|---|---|---|
| `sku-tshirt` | T-Shirt | 19.99 | 100 | |
| `sku-mug` | Coffee Mug | 12.50 | 50 | |
| `sku-hoodie` | Hoodie | 49.00 | 30 | |
| `sku-sticker` | Sticker Pack | 3.33 | 500 | odd price for rounding cases |
| `sku-limited` | Limited Edition Print | 99.99 | **3** | limited inventory, used in race tests |
| `sku-soldout` | Sold-out Cap | 25.00 | **0** | rejection path |

**Config (env, via pydantic-settings):** `DATABASE_URL`, `COUPON_EVERY_N=5`, `COUPON_PERCENT_OFF=10`, `DB_POOL_SIZE=20`. Startup validates `n ≥ 1` and `1 ≤ x ≤ 100`.

---

## 4. API Design

Base path `/api/v1`. Money fields are integer `*_cents` plus a display string (`"19.99"`) and `currency: "USD"`. **Admin operations live under `/api/v1/admin/*`.** They have no auth, but the prefix makes it trivial to add an auth dependency or put them behind a gateway rule.

| Method & Path | Purpose | Success | Notable errors |
|---|---|---|---|
| `GET /products` | List products with price & stock | 200 | — |
| `POST /carts` | Create an empty cart | 201 + `Location` | — |
| `GET /carts/{cart_id}` | Lines with current unit price, line totals, subtotal, per-line `available` / `insufficient_stock`, `status`, and `order_id` if checked out | 200 | 404 `CART_NOT_FOUND` |
| `POST /carts/{cart_id}/items` `{product_id, quantity}` | Add (increments an existing line) | 200 (cart) | 404 `CART_NOT_FOUND`, 404 `PRODUCT_NOT_FOUND`, 422 `VALIDATION_ERROR`, 409 `INSUFFICIENT_INVENTORY`, 409 `CART_NOT_OPEN` |
| `PUT /carts/{cart_id}/items/{product_id}` `{quantity}` | Set an absolute quantity (naturally idempotent) | 200 (cart) | 404 `CART_ITEM_NOT_FOUND`, 422 `VALIDATION_ERROR`, 409 `INSUFFICIENT_INVENTORY`, 409 `CART_NOT_OPEN` |
| `DELETE /carts/{cart_id}/items/{product_id}` | Remove a line | 200 (cart) | 404 `CART_ITEM_NOT_FOUND`, 409 `CART_NOT_OPEN` |
| `POST /carts/{cart_id}/checkout`, header `Idempotency-Key` (required), body `{coupon_code?, expected_total_cents?}` | Place an order | 201 + order. **A replay returns the identical 201 body** with `Idempotent-Replayed: true`. | 400 `IDEMPOTENCY_KEY_MISSING`, 422 `IDEMPOTENCY_KEY_REUSED`, 404 `CART_NOT_FOUND`, 409 `CART_ALREADY_CHECKED_OUT`, 422 `CART_EMPTY`, 409 `INSUFFICIENT_INVENTORY`, 422 `COUPON_NOT_FOUND`, 409 `COUPON_ALREADY_REDEEMED`, 409 `PRICE_CHANGED` |
| `GET /orders/{order_id}` | Order snapshot: lines, subtotal, discount, coupon, total | 200 | 404 `ORDER_NOT_FOUND` |
| `POST /admin/coupons` | Generate a coupon for the lowest unrewarded reached milestone | 201 + coupon | 409 `NO_ELIGIBLE_MILESTONE` (details: `orders_placed`, `next_milestone_at`) |
| `GET /admin/coupons` | List coupons with status and redeeming order | 200 | — |
| `GET /admin/report` | Summary (§5.5) | 200 | — |

**Status-code policy:**
- **400**: the request itself is malformed (for example, a missing required header).
- **404**: the resource in the URL doesn't exist.
- **422**: the request is well-formed but semantically invalid. An unknown coupon code is 422, not 404, so it can't be confused with a missing cart.
- **409**: a conflict with the current state (stock, cart status, coupon already used, price changed).
- **503 `TRY_AGAIN`**: lock or statement timeout, with `Retry-After`.
- **500 `INTERNAL_ERROR`**: anything unexpected. No stack traces in the response.

### Error envelope (RFC 9457 style, `application/problem+json`)

```json
{
  "type": "https://errors.example/insufficient-inventory",
  "title": "Insufficient inventory",
  "status": 409,
  "code": "INSUFFICIENT_INVENTORY",
  "detail": "One or more items cannot be fulfilled.",
  "errors": [{"product_id": "sku-limited", "requested": 2, "available": 1}]
}
```

Clients branch on the stable `code`, and `status` gives the coarse class. FastAPI's `RequestValidationError` is remapped into the same envelope (`code: VALIDATION_ERROR`, with field-level `errors`).

---

## 5. Core Algorithms

### 5.1 Checkout transaction

Isolation is **READ COMMITTED + explicit row locks**, Postgres's default. The result is predictable blocking with no serialization-failure retry loops. Every checkout takes locks in the same global order (**cart → products sorted by id → coupon**), so checkouts can't deadlock each other. Session settings: `lock_timeout = 5s`, `statement_timeout = 10s`, with timeouts mapped to `503 TRY_AGAIN`.

```
BEGIN
 1. SELECT … FROM idempotency_keys WHERE key = :k
      found & hash matches → return stored response (replay)
      found & hash differs → 422 IDEMPOTENCY_KEY_REUSED
 2. SELECT … FROM carts WHERE id = :cart_id FOR UPDATE           -- serializes all work on this cart
      missing → 404 CART_NOT_FOUND
      CHECKED_OUT → re-run step 1 (a same-key request may have committed while we waited):
                    found → replay;  else → 409 CART_ALREADY_CHECKED_OUT {order_id}
 3. SELECT cart_items; none → 422 CART_EMPTY
 4. SELECT … FROM products WHERE id = ANY(:ids) ORDER BY id FOR UPDATE
 5. Check every line: stock ≥ qty; collect ALL shortfalls → 409 INSUFFICIENT_INVENTORY
 6. subtotal = Σ price_cents × qty   (current prices)
 7. expected_total_cents given? compute final total (after step 8/9) and compare → 409 PRICE_CHANGED
 8. coupon_code given?
      UPDATE coupons SET status='REDEEMED', redeemed_at=now()
       WHERE code = :code AND status = 'AVAILABLE'
       RETURNING id, percent_off
      0 rows → SELECT by code: absent → 422 COUPON_NOT_FOUND; present → 409 COUPON_ALREADY_REDEEMED
      (A concurrent redeemer blocks on the row lock. When it wakes, Postgres re-evaluates the WHERE
       clause against the committed row, finds status = 'REDEEMED', and matches 0 rows → 409.
       If the first transaction rolled back, the second redeems the coupon instead. Nothing is lost.)
 9. discount = min(subtotal, subtotal × pct // 100); total = subtotal − discount
10. UPDATE products SET stock = stock − :qty WHERE id = :id      (rows already locked; CHECK is the backstop)
11. INSERT orders (+ coupon snapshot), INSERT order_items (name/price snapshot)
12. UPDATE carts SET status = 'CHECKED_OUT'
13. INSERT idempotency_keys (key, hash, 201, response_json, order_id)
COMMIT
On a UniqueViolation for idempotency_keys.key (same key raced on a different cart):
  ROLLBACK → re-read the key → replay or 422 according to the hash
```

Step 7 needs the post-discount total, so the implementation runs it after step 9 and raises before any writes are flushed. Ordering matters less than it looks: any raise rolls back the whole transaction anyway.

**Why concurrent duplicates are safe:**
- **Same key, same cart:** the second request blocks at step 2 until the first commits. It then sees `CHECKED_OUT`, re-reads the now-visible key under READ COMMITTED, and replays. If the first one failed instead, the second simply executes.
- **Different key, same cart:** after waiting, the second request gets `409 CART_ALREADY_CHECKED_OUT`. That's correct, because a genuine retry should reuse its key.
- **Same coupon, different carts:** they serialize on the coupon row, and exactly one wins.
- **Same product, different carts:** they serialize on the product row. Each re-reads stock after acquiring the lock, so the remaining buyers get 409 once stock runs out.

**Failure atomicity (I5):** any exception before COMMIT rolls back stock, coupon, cart status, order and idempotency row together.

### 5.2 Cart mutations
- `SELECT … FROM carts WHERE id = :id FOR UPDATE`, then require `OPEN`. This serializes the mutation against checkout (I11).
- Validate that the product exists, that the quantity is in `[1, 999]` (Pydantic + DB `CHECK`), and that the resulting quantity ≤ current stock (soft check, no product lock).
- Add uses `INSERT … ON CONFLICT (cart_id, product_id) DO UPDATE SET quantity = cart_items.quantity + EXCLUDED.quantity RETURNING quantity`. If the new quantity exceeds stock or 999, raise and the transaction rolls back.

### 5.3 Coupon generation
```
BEGIN
  SELECT pg_advisory_xact_lock(hashtext('coupon-generation'))   -- serialize generators (pooler-safe)
  order_count  = SELECT count(*) FROM orders
  reached      = order_count // n
  max_rewarded = SELECT coalesce(max(milestone), 0) FROM coupons
  max_rewarded >= reached → 409 NO_ELIGIBLE_MILESTONE {orders_placed, next_milestone_at = (max_rewarded+1)·n}
  INSERT coupons (milestone = max_rewarded + 1, percent_off = x, code = random)
COMMIT
```
- **Backstop:** `milestone UNIQUE` holds the invariant even if the lock is removed. The race would then surface as a `409` rather than a duplicate coupon.
- **Counts only grow:** orders are never deleted, so a milestone that has been reached stays reached.
- **Only committed orders count:** generation sees committed orders only, so an in-flight checkout that later rolls back can never earn a coupon.

### 5.4 Money (`app/money.py`, pure functions)
- **Storage:** store and compute in integer cents. Format with `Decimal(cents) / Decimal(100)` only at the serialization edge.
- **Totals:** `line_total = unit_price_cents × qty`, and `subtotal = Σ line_total`.
- **Discount:** `discount = min(subtotal, subtotal × percent // 100)`.
- **Rounding table to unit-test:**

  | subtotal | percent | discount |
  |---|---|---|
  | 333 | 10% | 33 |
  | 5 | 10% | 0 |
  | 9999 | 15% | 1499 |
  | 0 | any | 0 |
  | any | 100% | subtotal, so total = 0 |

  The test asserts `total ≥ 0` in every case.

### 5.5 Report
One transaction with `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY`. All aggregates come from one snapshot, so they reconcile even while checkouts are running, and the database itself rejects any write.

```jsonc
{
  "orders_placed": 12,
  "items_by_product": [{"product_id": "sku-mug", "name": "Coffee Mug", "quantity": 7}],
  "gross_revenue_cents": 123400,   // Σ orders.subtotal_cents
  "discounts_cents": 4100,         // Σ orders.discount_cents
  "net_revenue_cents": 119300,     // Σ orders.total_cents  (== gross − discounts)
  "coupons": {"generated": 2, "available": 1, "redeemed": 1},
  "coupon_milestones": {"every_n": 5, "reached": 2, "next_at_order": 15}
}
```
Quantities come from `order_items` and coupon counts from `coupons`. Products with zero sales are listed with 0, so the report always covers the whole catalogue.

---

## 6. Project Layout

```
.
├── ASSIGNMENT.md             # original brief (moved from README.md)
├── README.md                 # setup, run, API docs, examples, time spent
├── DECISIONS.md
├── PLAN.md
├── docker-compose.yml        # postgres:16 + healthcheck; init script creates checkout + checkout_test
├── docker/init.sql
├── Makefile
├── .env.example
├── pyproject.toml / uv.lock / .python-version
├── alembic.ini
├── migrations/
│   ├── env.py
│   └── versions/0001_initial.py
├── app/
│   ├── main.py               # app factory, routers, exception handlers
│   ├── config.py             # Settings (DATABASE_URL, COUPON_EVERY_N, COUPON_PERCENT_OFF, DB_POOL_SIZE)
│   ├── db.py                 # async engine, session dependency, timeouts
│   ├── errors.py             # DomainError(code, status, detail, errors) + problem+json handlers
│   ├── money.py              # pure money functions
│   ├── models.py             # SQLAlchemy tables
│   ├── schemas.py            # Pydantic request/response models
│   ├── seed.py
│   ├── services/
│   │   ├── carts.py
│   │   ├── checkout.py       # §5.1, one function with numbered steps
│   │   ├── coupons.py
│   │   └── reports.py
│   └── api/
│       ├── products.py
│       ├── carts.py
│       ├── orders.py
│       └── admin.py
├── tests/
│   ├── conftest.py           # migrate test DB once; TRUNCATE + seed per test; ASGI client; helpers
│   ├── test_money.py
│   ├── test_carts.py
│   ├── test_checkout.py
│   ├── test_coupons.py
│   ├── test_report.py
│   └── test_concurrency.py
└── examples/demo.sh          # curl walk-through: cart → checkout → retry → coupon → report
```

Services stay thin and SQL-explicit. A reviewer should be able to open `services/checkout.py` and see every lock.

---

## 7. Phase-wise Implementation Plan

Commit at the end of every phase, and mid-phase whenever a meaningful unit works. The commit messages are written to tell the story of the build.

### Phase 0: Scaffolding (≈25 min)
- [ ] `git init`. `git mv README.md ASSIGNMENT.md`. Add `.gitignore`.
- [ ] `uv init`. Deps: `fastapi uvicorn[standard] sqlalchemy[asyncio] asyncpg alembic pydantic-settings`. Dev deps: `pytest pytest-asyncio httpx ruff`.
- [ ] `docker-compose.yml` (Postgres 16, healthcheck, port 5432) + `docker/init.sql` creating `checkout_test`.
- [ ] `Makefile`: `up`, `down`, `migrate`, `seed`, `run`, `test`, `reset`, `demo`.
- [ ] `config.py`, `db.py`, `main.py` with `GET /health` (runs `SELECT 1`).
- [ ] `DECISIONS.md` skeleton + a running **AI usage log**: one bullet each time AI output is accepted, rejected or redirected.
- **Commit:** `chore: scaffold FastAPI service with dockerized Postgres`
- **Exit:** `make up && make run`, then `GET /health` → 200.

### Phase 1: Schema, money, errors (≈40 min)
- [ ] Alembic `0001_initial` with every constraint in §3.
- [ ] `seed.py` (idempotent) and `GET /products`.
- [ ] `money.py` + `test_money.py` covering the rounding table in §5.4.
- [ ] `errors.py`: `DomainError` subclasses, a problem+json handler, a `RequestValidationError` remap, and a catch-all 500.
- [ ] `tests/conftest.py`: migrate the test DB once per session, then `TRUNCATE … RESTART IDENTITY CASCADE` + seed per test.
- **Commits:** `feat: initial schema with integrity constraints and seed data`, `feat: integer-cent money rules and problem+json error model`

### Phase 2: Carts (≈40 min)
- [ ] Create and view a cart, with live pricing, line totals, subtotal and per-line availability flags.
- [ ] Add (increment), set quantity and remove. Each locks the cart and requires `OPEN`.
- [ ] Validation exactly as listed in §4.
- [ ] Tests:
  - an unknown product or an invalid quantity is rejected **and the cart is unchanged**
  - qty > stock → 409
  - a price change made directly in the DB shows up in the cart view
- **Commit:** `feat: cart lifecycle with validation and live pricing`

### Phase 3: Checkout, orders, idempotency (≈75 min). **The core**
- [ ] Implement §5.1 as one function in `services/checkout.py` with numbered comments.
- [ ] Order snapshot + `GET /orders/{id}`. Once checked out, the cart view exposes `order_id`.
- [ ] Idempotency: required header, request hash, replay header, mismatch → 422, unique-violation race → replay.
- [ ] `expected_total_cents` → `PRICE_CHANGED`.
- [ ] Sequential tests:
  - happy path: stock decremented, snapshot correct, cart `CHECKED_OUT`
  - retry with the same key → identical body and order id, stock decremented once
  - same key with a different body → 422
  - new key on a checked-out cart → 409 with `order_id`
  - insufficient stock → 409 **with nothing changed**: stock, cart status and order count all intact
  - mutating a checked-out cart → 409 `CART_NOT_OPEN`
  - a product price changes after the order → `GET /orders/{id}` still shows the original price and total
- **Commits:** `feat: atomic checkout with ordered inventory locks and order snapshots`, `feat: idempotent checkout via Idempotency-Key`

### Phase 4: Coupons (≈40 min)
- [ ] `POST /admin/coupons` (§5.3) and `GET /admin/coupons`.
- [ ] Redemption inside checkout (step 8), with the discount applied and snapshotted.
- [ ] Tests:
  - generation milestones:
    - fewer than n orders → 409 `NO_ELIGIBLE_MILESTONE`
    - after n orders → 201
    - calling again → 409
    - after 2n orders → milestone 2
  - redeeming a coupon a second time → 409 `COUPON_ALREADY_REDEEMED`
  - **a checkout with a valid coupon that fails on inventory leaves the coupon `AVAILABLE`, and it can then be used successfully** (I5)
  - unknown code → 422 `COUPON_NOT_FOUND`
  - the discount amount is correct and snapshotted on the order
- **Commit:** `feat: milestone-based coupon generation and single-use redemption`

### Phase 5: Report (≈20 min)
- [ ] `GET /admin/report` (§5.5).
- [ ] Test setup: a scripted mix of orders (some with coupons) plus one failed checkout. Assertions:
  - the report equals totals recomputed from the `GET /orders/{id}` responses
  - `gross − discounts == net`
  - `redeemed == number of orders with a coupon`
  - two calls return identical results, and table row counts are unchanged
- **Commit:** `feat: read-only reconciling admin report`

### Phase 6: Concurrency & adversarial tests (≈50 min). **Heavily weighted**
Use `asyncio.gather` over the ASGI client with `DB_POOL_SIZE` ≥ the concurrency level. A barrier or `asyncio.Event` releases all tasks together. **Each test must fail against a naive implementation.** Prove it by temporarily removing the relevant lock or condition, watching the test go red, and recording that in `DECISIONS.md`.

| Test | Setup | Assertion |
|---|---|---|
| **Oversell race** | `sku-limited` stock 3. 10 carts with qty 1 check out concurrently. | Exactly 3 × 201 and 7 × 409 `INSUFFICIENT_INVENTORY`. Stock 0. 3 orders. |
| **Coupon double-spend** | 1 coupon, 5 carts check out concurrently with it | Exactly 1 × 201 with a discount and 4 × 409 `COUPON_ALREADY_REDEEMED`. Coupon `REDEEMED` and linked to that order. |
| **Retry storm** | 1 cart, 10 concurrent checkouts with the same key | 1 order. All 10 return 201 with identical bodies. Stock decremented once. |
| **Double checkout, different keys** | 1 cart, 5 concurrent checkouts with distinct keys | 1 × 201 and 4 × 409 `CART_ALREADY_CHECKED_OUT` |
| **Coupon generation race** | n orders placed, 5 concurrent `POST /admin/coupons` | 1 × 201, 4 × 409, 1 coupon row |
| **Overlapping carts (deadlock check)** | Carts sharing products that were added in opposite orders, checked out concurrently | No 500s. Final stock equals initial stock minus what successful orders bought. |
| *Stretch:* add-item vs checkout | Concurrent add and checkout on one cart | Either the item ends up in the order, or the add gets 409 `CART_NOT_OPEN`. It is never silently lost. |

- **Commit:** `test: concurrency and retry scenarios for inventory, coupons and idempotency`

> Write the sequential tests in Phases 2–5 alongside the code. Phase 6 adds only the concurrency suite.

### Phase 7: Documentation (≈45 min). **Heavily weighted, protect this time**
- [ ] **README.md** should cover:
  - overview and prerequisites (Docker, `uv`)
  - quick start: `make up migrate seed run`, `make test`, `make demo`
  - environment variables
  - optional Neon setup (direct endpoint)
  - the endpoint table with example requests and responses, plus the error-code catalogue
  - a link to `/docs`, and which endpoints are admin
  - time spent, and anything incomplete
- [ ] `examples/demo.sh`: a curl walk-through covering a cart, a checkout, a replayed retry, reaching a milestone, generating and using a coupon, and the report.
- [ ] **DECISIONS.md** (every required section):
  1. **Invariants:** the §2.1 table with the file/function enforcing each one.
  2. **Ambiguities & semantics:** the §2.2 table.
  3. **Material decisions** (≥5, in Context / Options / Choice / Why / Consequences form):
     1. Postgres in Docker vs Neon vs SQLite vs in-memory
     2. Ordered pessimistic row locks vs optimistic versioning vs bare conditional decrement vs SERIALIZABLE + retry
     3. Idempotency table in the same transaction vs cart-id natural idempotency only vs Redis
     4. Live pricing + `expected_total` guard vs price lock at add-to-cart
     5. No reservation vs TTL reservations
     6. Integer cents + floor rounding vs `NUMERIC`/`Decimal` vs banker's rounding
     7. Coupon milestone model: lowest unrewarded first, one per call, percent snapshotted
     8. No payment abstraction, and how real payment moves the transaction boundary
     9. problem+json with stable codes, and the 404-vs-422 policy
  4. **Transaction, concurrency and idempotency strategy:** walk through §5.1, including each race.
  5. **Money and rounding rules.**
  6. **Error model.**
  7. **Implemented vs deferred:** auth, reservations/TTL, coupon expiry, idempotency-key expiry, pagination, rate limiting, payment, observability, product admin.
  8. **Multi-instance and scale:**
     - It already works with N instances: the app is stateless and Postgres coordinates.
     - Pooler-safe, because no session-level state is used.
     - Hot-SKU contention → atomic conditional decrement or a reservation service.
     - An outbox for events, TTL cleanup for idempotency keys, and report rollups or a read replica.
     - A payment saga.
  9. **AI usage**, with at least one concrete correction drawn from the running log. For example, pushing back on Neon as the default database (it breaks the no-credentials rule), or rejecting check-then-act stock validation without locks.
  10. **The next two hours:**
      - reservations with TTL
      - a failing-payment fake and its tests
      - a load test on a hot SKU
      - idempotency-key expiry
      - property-based concurrency tests
- **Commit:** `docs: decisions, API documentation and executable examples`

### Phase 8: Final verification (≈10 min)
- [ ] Fresh clone → follow the README exactly → the service runs and `make test` passes.
- [ ] Run the concurrency suite 10× in a loop (`for i in $(seq 10); do make test || break; done`) to check it isn't flaky.
- [ ] `ruff check`, remove dead code, and check that the error codes in the README match the code.
- **Commit:** `chore: final polish`

### Time budget

| Phase | Est. |
|---|---|
| 0 Scaffolding | 0:25 |
| 1 Schema / money / errors | 0:40 |
| 2 Carts | 0:40 |
| 3 Checkout + idempotency | 1:15 |
| 4 Coupons | 0:40 |
| 5 Report | 0:20 |
| 6 Concurrency tests | 0:50 |
| 7 Docs | 0:45 |
| 8 Verification | 0:10 |
| **Total** | **≈5:45** (15 min buffer under the 6h cap) |

**If you're behind, cut in this order:**
1. the add-vs-checkout race test
2. the `expected_total_cents` guard
3. `GET /admin/coupons`
4. `examples/demo.sh` (Swagger at `/docs` is enough)
5. `GET /products`

**Never cut:** the checkout transaction, idempotency, coupon atomicity, the core concurrency tests, or `DECISIONS.md`.

---

## 8. Known Risks & Mitigations

| Risk | Mitigation |
|---|---|
| The async engine is bound to the event loop, so pytest-asyncio raises "attached to a different loop" errors | Use a session-scoped event loop (`asyncio_default_fixture_loop_scope = "session"`), create the engine once in a fixture, and dispose it at teardown |
| Pool exhaustion makes concurrency tests time out instead of showing races | Set `DB_POOL_SIZE` ≥ max concurrency in tests (20) and use `pool_timeout` well below the test timeout |
| The ASGI transport doesn't run requests truly in parallel | Each request awaits DB I/O on its own connection, so the transactions genuinely interleave in Postgres. Confirm by removing a lock and seeing the test fail. |
| `TRUNCATE` between tests is slow or deadlocks with leftover connections | Truncate in one statement, after the test's requests have completed |
| A replayed response drifts from the original | Replay the exact stored `response_body` and never re-render it from current data |

---

## 9. Interview Readiness Checklist

Be ready to answer these by pointing at specific lines:
- **"Where is overselling prevented?"** → `services/checkout.py` step 4 (`FOR UPDATE ORDER BY id`), step 5's check, and `CHECK (stock >= 0)`.
- **"Two identical requests (same key) arrive 1 ms apart. What happens?"** → both miss step 1, and the cart lock serializes them at step 2. The second re-reads the key and replays. If the first failed, the second executes normally.
- **"Two different carts use the same coupon at the same moment?"** → they serialize on the coupon row. The loser's `WHERE status='AVAILABLE'` is re-evaluated, matches 0 rows, and it gets a 409. If the winner rolls back, the loser redeems the coupon instead.
- **"The process crashes after the stock decrement but before responding?"** → the transaction either committed (a retry replays the stored response) or it didn't (nothing happened, and a retry executes). There is no in-between.
- **"Change a rule":**
  - *coupons expire in 7 days* → `expires_at` column + a condition in step 8
  - *fixed-amount discounts* → `money.discount` + a coupon `kind`
  - *coupon orders don't count toward milestones* → the count query in §5.3
- **"What's the weakness?"** →
  - hot-SKU lock contention
  - an unbounded idempotency table
  - no reservations, so an item can vanish from stock before checkout
  - unauthenticated admin endpoints
  - a single database as the point of coordination

---

## 10. Implementation Notes (deviations from this plan, recorded after the build)

- **No `models.py`.** Services use explicit SQLAlchemy Core `text()` SQL so every lock is visible where it's taken (DECISIONS.md, Decision 10).
- **Idempotent responses are stored as TEXT, not JSONB** (migration `0002`). The retry-storm test showed JSONB reorders keys, so replays weren't byte-identical.
- **Transactions are opened explicitly in endpoints** (`async with engine.begin()`), not through a yield-dependency, so the commit always finishes before the response is built.
- **Tests run with `COUPON_EVERY_N=3`** to keep milestone scenarios short. The default is still 5.
- **Extra concurrency test:** one key raced across *different* carts, which exercises the idempotency PK-conflict path.
