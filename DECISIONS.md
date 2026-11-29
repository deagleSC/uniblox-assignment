# DECISIONS

How the service keeps its promises when requests are retried, overlap, or compete. Each claim is backed by a specific line of code and, where it matters, a test that fails without it.

*Approximate time spent: 4 hours.*

**Contents**
1. [System invariants](#1-system-invariants)
2. [Ambiguities and the semantics I chose](#2-ambiguities-and-the-semantics-i-chose)
3. [Material decisions](#3-material-decisions)
4. [Transaction, concurrency and idempotency strategy](#4-transaction-concurrency-and-idempotency-strategy)
5. [Money and rounding](#5-money-and-rounding)
6. [Error model](#6-error-model)
7. [Testing strategy](#7-testing-strategy)
8. [Implemented vs intentionally deferred](#8-implemented-vs-intentionally-deferred)
9. [Multiple instances and production scale](#9-multiple-instances-and-production-scale)
10. [How I used AI tools](#10-how-i-used-ai-tools)
11. [If I had two more hours](#11-if-i-had-two-more-hours)

---

## 1. System invariants

| # | Invariant | Primary enforcement | Backstop | Test |
|---|---|---|---|---|
| I1 | Stock is never oversold or negative | `checkout.py` step 4: `SELECT … FOR UPDATE ORDER BY id` on product rows, then check every line | `CHECK (stock >= 0)` | `test_concurrent_checkouts_never_oversell_limited_stock` |
| I2 | A cart produces at most one order | `carts.lock_cart` (`FOR UPDATE`) + the `OPEN → CHECKED_OUT` transition | `orders.cart_id UNIQUE` | `test_concurrent_checkouts_of_one_cart_with_different_keys` |
| I3 | A retry with the same `Idempotency-Key` creates no second order or stock charge, and returns the original response | `idempotency_keys` row inserted in the **same transaction** as the order. Lookup before and after taking the cart lock. | `idempotency_keys.key` PK | `test_retry_storm_with_one_key_creates_exactly_one_order`, `test_one_key_raced_across_different_carts_binds_to_one` |
| I4 | A coupon is redeemed at most once | `coupons.redeem`: `UPDATE … WHERE code = :c AND status = 'AVAILABLE' RETURNING` | `orders.coupon_id UNIQUE` | `test_concurrent_checkouts_cannot_double_spend_a_coupon` |
| I5 | A failed checkout consumes no stock or coupon and leaves the cart `OPEN` | Everything happens in one transaction, so any raise rolls it all back | — | `test_failed_checkout_does_not_consume_coupon`, `test_insufficient_stock_fails_atomically_…` |
| I6 | One coupon per milestone, and only for milestones actually reached | `coupons.generate` under `pg_advisory_xact_lock`, counting committed orders | `coupons.milestone UNIQUE` | `test_concurrent_coupon_generation_issues_one_coupon_per_milestone` |
| I7 | An order explains itself after product data changes | `order_items` snapshots name, unit price, qty and line total. `orders` snapshots subtotal, coupon code, percent, discount and total. `get_order` reads only those rows. | `CHECK (line_total = price × qty)` | `test_order_is_unaffected_by_later_product_changes` |
| I8 | Money is exact | Integer cents end to end. `float` never touches an amount. | `BIGINT` columns | `test_money.py` |
| I9 | `0 ≤ discount ≤ subtotal` and `total = subtotal − discount` | `money.percent_discount` (floor + cap) | `CHECK` constraints on `orders` | `test_full_discount_never_goes_negative` |
| I10 | The report is internally consistent, reconciles with orders and coupons, and never mutates | One `REPEATABLE READ, READ ONLY` transaction over the same tables the order API reads | DB rejects writes in a read-only transaction | `test_report_reconciles_…_is_read_only` |
| I11 | Cart contents change only while `OPEN`, and an edit is never silently dropped by a concurrent checkout | Every mutation takes the same cart row lock as checkout | `cart_items` FK + `CHECK` | `test_cart_edit_racing_checkout_is_never_silently_dropped` |

I treat the database constraints as part of the design, not decoration. In the mutation experiments (§7), removing the product lock *still* didn't oversell, because the `CHECK` rejected the write. The client got a 500 instead of a clean 409, though, so the constraint is a backstop and not the mechanism.

---

## 2. Ambiguities and the semantics I chose

| Question the brief leaves open | My choice | Why |
|---|---|---|
| Price changes after add-to-cart | The cart stores product + quantity only, so **prices are live**. The cart view shows current prices. Checkout prices at commit time and snapshots them. A client may send `expected_total_cents`; on a mismatch it gets `409 PRICE_CHANGED` with the new total. | Honouring the price at add time needs a price-lock + expiry model the brief doesn't ask for. The optional guard means a customer is never *silently* charged a different amount. |
| Availability changes after add-to-cart | No reservation. Add/update does an advisory check against *current* stock (`409`). The cart view flags `insufficient_stock`. **Checkout is authoritative.** | Reservations need TTLs and a sweeper. They're deferred (§8). |
| Partial fulfilment | None. Checkout is all-or-nothing, and the error lists **every** short line. | Predictable, and the client can fix everything in one pass. |
| Quantity rules | An integer in 1–999 per line, strictly typed (`"2"` and `1.5` are rejected). `PUT` with 0 is invalid; use `DELETE`. | One way to remove a line. A bound stops absurd inputs. |
| Which orders count toward the milestone | **Every** successfully placed order, including orders that used a coupon | The brief says "every *n*th successfully placed order" with no exclusions |
| Milestone mechanics | Milestone *k* is reached when `order_count ≥ k·n`. Each `POST /admin/coupons` issues the coupon for the **lowest reached, unrewarded** milestone. If the admin skipped several, repeated calls catch up one at a time, then `409`. | Deterministic and auditable: each coupon records its `milestone` |
| Who can use a coupon | Anyone who has the code. There are no customer accounts; the admin hands codes out. Codes are case-insensitive. | No identity model exists |
| Coupon expiry, stacking | No expiry. At most one coupon per order. | Not specified; the simplest defensible rule |
| Changing `n` / `x` | `x` is **copied onto each coupon when it's generated**, so a config change doesn't alter issued coupons. Changing `n` on a live system isn't supported: the milestone arithmetic assumes a fixed `n`. | Issued discounts stay deterministic |
| Discount rounding | Floor to the cent, capped at subtotal | §5 |
| Same key, different request | `422 IDEMPOTENCY_KEY_REUSED`. The fingerprint is the cart id + canonical body, with the coupon code normalized so a change of case counts as the same request. | Same convention as Stripe and the IETF idempotency-key draft |
| Retry of a **failed** checkout | Not recorded, so a retry re-executes | A failure has no side effects. Recording it would lock the client into the failure even after they fix the cart. |
| Checked-out cart, new key | `409 CART_ALREADY_CHECKED_OUT` with the `order_id` | A client that lost both the response and the key can still find its order |
| Payment | A committed checkout means paid. There's no gateway fake. | Decision 8 |

---

## 3. Material decisions

### Decision 1: PostgreSQL in Docker (not Neon, SQLite or in-memory)

**Context:** The invariants are about competing writers, and the brief asks how the design behaves across multiple instances. The service also has to run with "no dependency on private services or credentials".

**Options considered:**
- Neon (hosted Postgres; my initial preference)
- SQLite
- An in-memory store with Python locks
- Local Postgres in Docker

**Choice:** PostgreSQL 16 via `docker compose`. Neon remains possible by setting `DATABASE_URL`.

**Why:**
- **Neon as the required runtime fails three ways:**
  - **Credentials:** it needs an account and a password-bearing URL.
  - **Pooler compatibility:** its pooled endpoint (PgBouncer in transaction mode) breaks asyncpg's prepared-statement cache and session-level state.
  - **Flaky tests:** scale-to-zero cold starts would make a concurrency suite flaky.
- **SQLite fails three ways:**
  - **Nothing to demonstrate:** it serializes all writers at the database level, with no `FOR UPDATE` and no advisory locks.
  - **Tests can't tell right from wrong:** a naive check-then-act implementation doesn't oversell, it gets `SQLITE_BUSY`.
  - **No path to scale:** going to multiple instances means replacing the database.
- **In-memory** invariants hold only inside one process.

**Consequences:**
- Evaluators need Docker.
- The coordination point is the database, so N stateless app instances work unchanged.
- I only use transaction-scoped advisory locks, so the design is pooler-safe if it's moved to Neon later.

### Decision 2: Pessimistic row locks in a fixed order, at READ COMMITTED

**Context:** Concurrent checkouts compete for product stock, coupons and the cart itself.

**Options considered:**
1. A bare atomic conditional decrement (`UPDATE … SET stock = stock - q WHERE stock >= q`) per line
2. Optimistic version columns + retry
3. `SERIALIZABLE` + retry on `40001`
4. `SELECT … FOR UPDATE` on cart, products and coupon in a global order

**Choice:** Option 4. READ COMMITTED, with locks taken in the order **cart → products (sorted by id) → coupon**.

**Why:**
- **Clean outcomes:** after locking all product rows, the code can validate *every* line and report *all* shortfalls at once, then apply the changes. Losers get deterministic 409s instead of serialization failures.
- **Why not option 1:** it's good for a single line, but across several lines it either needs compensation or leaves a partial decrement to roll back, and it can't list every short line.
- **Why not options 2 and 3:** they push retry loops into every write path, and they turn contention into 500/503 noise unless retries are carefully bounded.
- **The global lock order is what prevents deadlocks.** With products locked in random order, the overlapping-carts test produced real Postgres deadlocks (§7).

**Consequences:**
- A hot SKU serializes its checkouts, since each holds the row lock for a few milliseconds. That's fine at this scale; §9 covers the high-contention evolution.
- `lock_timeout = 5s` bounds the waiting, and a timeout maps to `503 TRY_AGAIN`.

### Decision 3: Required `Idempotency-Key`, stored in the same transaction as the order

**Context:** A client that times out will retry. The retry must not create a second order or a second stock charge, and should get the original answer back.

**Options considered:**
- (a) Natural idempotency on the cart alone ("this cart already has an order")
- (b) An idempotency table written in a separate transaction, before or after the order
- (c) Redis or another external store
- (d) A key table written **inside** the checkout transaction

**Choice:** (d). The header is required. The key row holds a request fingerprint (cart id + canonical body), the status, and the exact serialized response body.

**Why:**
- **Why not (a):** it already prevents double orders (I2), but it can't tell a *retry* from a *second attempt*, and it can't return the original response.
- **Why not (b) or (c):** they open a crash window. The order commits but the key doesn't, or the reverse.
- **Why (d):** the key and the order commit or vanish together. So a key exists if and only if its order exists.
- **Why not an "in progress" row:** I avoided one because concurrent same-key requests are already serialized by the cart row lock. The second waits, then re-reads the committed key and replays. The only case that reaches the PK conflict is one key raced across *different* carts. That's handled by catching the unique violation, rolling back, and answering `422`.

**Consequences:**
- **Failures aren't recorded**, by design: the client can fix the cart and retry with the same key.
- **The key table grows without bound.** It needs a TTL in production (§8).
- **Replays are byte-for-byte.** The body is stored as TEXT; see §10 for how a test caught JSONB reordering keys.

### Decision 4: Live prices until checkout, with an optional `expected_total_cents` guard

**Context:** Prices can change between add-to-cart and checkout, and the brief asks me to decide what happens.

**Options considered:**
- Lock the price at add time (store it on the cart line)
- Live prices, silently charging the current one
- Live prices with an optional client-side guard

**Choice:** Live prices, snapshotted into the order at checkout, plus an optional `expected_total_cents`. On a mismatch the checkout fails with `409 PRICE_CHANGED` and the current total.

**Why:**
- **Locking prices at add time** means honouring stale prices indefinitely, or adding an expiry and refresh flow.
- **Live pricing with the guard** gives clients that care, such as a UI showing a total, a way to refuse a surprise, while the server stays simple.
- **Order snapshots** keep historical orders explainable whatever happens to prices later (I7).

**Consequences:**
- Clients that omit the guard pay the current price, and the cart view always shows that price.
- The guard compares the **post-discount** total, which is what the customer actually pays.

### Decision 5: No inventory reservation in the cart

**Context:** Stock can disappear between add-to-cart and checkout.

**Options considered:**
- Reserve stock on add, with a TTL
- Reserve at a "begin checkout" step
- No reservation; checkout is authoritative

**Choice:** No reservation. Add/update does an advisory check, the cart view flags short lines, and checkout validates under lock.

**Why:** reservations need expiry, a sweeper, and rules for abandoned carts. They also make the "available" number harder to explain. For this scope, a clean all-or-nothing `409` at checkout that lists every short line is predictable and honest.

**Consequences:** a customer can see an item in their cart that is gone by checkout. This is the main UX weakness and is deferred (§8, §11).

### Decision 6: Integer cents, with discounts floored and capped

**Context:** "Calculate money without floating-point rounding errors", and discounts must be deterministic and never make a total negative.

**Options considered:**
- `NUMERIC` / `Decimal` amounts
- Integer minor units
- Floor, half-up or banker's rounding for the percentage

**Choice:** `BIGINT` cents everywhere. `discount = min(subtotal, subtotal × pct // 100)`.

**Why:**
- **Integers are exact** and have no context or precision settings to get wrong. Every amount in this domain is a whole number of cents.
- **Flooring** is deterministic and never over-discounts. Any rounding must favour one party, and flooring favours the store by under one cent.
- **The cap** plus `CHECK` constraints make a negative total impossible even at 100%.

**Consequences:**
- Single currency (USD).
- Multi-currency would need a currency column and per-currency minor units.
- `Decimal` is used only to format display strings.

### Decision 7: The coupon milestone model

**Context:** "A coupon is generated only if the configured order milestone has been reached and a coupon has not already been generated for that milestone." It isn't specified what happens if the admin waits several milestones, or calls the endpoint concurrently.

**Options considered:**
- Auto-generate on the *n*th order, inside checkout
- One coupon per admin call, for the lowest unrewarded reached milestone
- One call generates all outstanding coupons

**Choice:** One per call, lowest unrewarded first. Milestone *k* is recorded on the coupon, and `x` is snapshotted onto it.

**Why:**
- **The brief makes generation an admin request.** Auto-generating inside checkout would couple the checkout's critical section to rewards.
- **One per call** makes each request's effect obvious and makes the concurrency test crisp: with 2 milestones and 6 concurrent calls, there are exactly 2 × 201.
- **Counting only committed orders** means a checkout that later rolls back can never earn a coupon.

**Consequences:**
- Generation is serialized by an advisory lock. That's fine, because it's a rare admin action.
- `milestone UNIQUE` keeps I6 even if the lock is removed (§7, M4).

### Decision 8: No payment abstraction

**Context:** "Treat successful checkout as payment success, or introduce a small payment abstraction/fake if it supports your design."

**Options considered:**
- A `PaymentGateway` protocol with an always-succeeding fake
- One with a failure-injecting fake
- None

**Choice:** None. A committed checkout means paid.

**Why:**
- **An always-succeeding fake** adds code and proves nothing.
- **A real gateway is an external side effect that can't live inside a DB transaction**, so adding one honestly changes the design. The order would become `PENDING` with stock held, then the charge (with its own idempotency key to the provider), then `PLACED`, or a compensating release on failure, coordinated by an outbox.
- **Faking that half-way** would suggest guarantees the code doesn't have.

**Consequences:** "a coupon must not be consumed by a checkout that ultimately fails" currently covers validation and stock failures. Payment failure is the main item on the two-hours list (§11).

### Decision 9: `problem+json` with stable codes, and an explicit status policy

**Context:** "Return errors that are distinguishable and useful to an API client."

**Options considered:**
- Ad-hoc `{"error": "…"}`
- FastAPI's default `{"detail": …}`
- RFC 9457 problem details with a stable `code`

**Choice:** RFC 9457 with a `code` extension, plus structured `errors` and context fields such as `order_id` and `total_cents`.

**Why:**
- **Clients branch on `code`, not on English text.** The status code gives the coarse class:
  - **400**: malformed request
  - **404**: the URL's resource is missing
  - **422**: well-formed but invalid
  - **409**: conflicts with current state
  - **503**: transient
- **An unknown coupon is 422, not 404**, so it can't be confused with a missing cart.
- **Pydantic validation errors** are remapped into the same envelope.

**Consequences:**
- The code catalogue is part of the API contract (README).
- DB contention SQLSTATEs (`55P03` lock timeout, `57014` statement timeout, `40P01` deadlock, `40001` serialization failure) map to `503 TRY_AGAIN` with `Retry-After`.
- Anything else is a `500 INTERNAL_ERROR` with no internals leaked.

### Decision 10 (smaller): explicit SQL and explicit transaction boundaries

The service layer uses SQLAlchemy Core `text()` SQL rather than an ORM. Endpoints open transactions with `async with engine.begin()` rather than a yield-dependency.
- **Explicit SQL:** every lock is visible where it's taken (`grep "FOR UPDATE"`).
- **Explicit transactions:** the commit has completed before the response is built. A yield-dependency would make that ordering depend on framework internals.

**Trade-off:** more verbose SQL and no ORM conveniences.

---

## 4. Transaction, concurrency and idempotency strategy

### Checkout (`app/services/checkout.py`)

The whole checkout is one transaction at READ COMMITTED:

```
1. key lookup ─ found: same fingerprint → replay stored bytes; different → 422
2. SELECT cart FOR UPDATE ─ CHECKED_OUT? → re-check key (a same-key request may
                           have committed while we waited) → replay, else 409 + order_id
3. read cart lines (stable: every cart mutation takes the same lock)
4. SELECT products … ORDER BY id FOR UPDATE      ← global lock order, no deadlocks
5. validate every line against locked stock      → 409 listing all shortfalls
6. subtotal at current prices
7. coupon: conditional UPDATE … WHERE status='AVAILABLE' RETURNING
8. discount (floor, cap) → total; optional expected_total guard → 409
9. decrement stock, insert order + item snapshots, cart → CHECKED_OUT
10. insert idempotency key with the exact response body
COMMIT  (any raise anywhere → ROLLBACK of everything)
```

### Race-by-race behaviour

| Race | What happens | Outcome |
|---|---|---|
| 10 carts, 3 units in stock | Serialized on the product row. Each checkout re-reads stock after acquiring the lock. | 3 × 201, 7 × 409 `INSUFFICIENT_INVENTORY`; losers' carts stay `OPEN` |
| 5 carts, 1 coupon | Serialized on the coupon row. When a waiter wakes, Postgres re-evaluates `status='AVAILABLE'` against the committed row and matches nothing. If the winner had rolled back, the waiter would take the coupon instead. | 1 × 201, 4 × 409 `COUPON_ALREADY_REDEEMED` |
| 10 retries, same key, same cart | All miss step 1 and queue on the cart lock. The first commits; the rest see `CHECKED_OUT`, find the committed key and replay. | 10 × 201 with byte-identical bodies; one stock decrement |
| Same cart, different keys | Queue on the cart lock | 1 × 201, 4 × 409 `CART_ALREADY_CHECKED_OUT` (+ `order_id`) |
| Same key, different carts | They proceed in parallel. The second insert of the key blocks on the uncommitted PK entry, then fails with a unique violation. That transaction rolls back (stock restored) and the key is re-read. | 1 × 201, 4 × 422 `IDEMPOTENCY_KEY_REUSED` |
| Add-item racing checkout | Both take the cart lock | Either the item is in the order, or the add gets 409 `CART_NOT_OPEN`. It's never silently dropped. |
| Concurrent coupon generation | Serialized by `pg_advisory_xact_lock` | One coupon per reached milestone |
| Report during checkouts | A REPEATABLE READ snapshot | All figures come from one instant, so they reconcile |
| Process crashes mid-checkout | The transaction either committed (key + order exist, so a retry replays) or it didn't (nothing exists, so a retry executes) | No partial state |

**Timeouts:** each connection sets `lock_timeout = 5s` and `statement_timeout = 10s`. A request stuck behind contention fails fast with `503 TRY_AGAIN`. Because a failure records nothing, retrying with the same key is safe.

---

## 5. Money and rounding

- **Storage:** all amounts are integer cents (`BIGINT`). The API returns `*_cents` plus a display string formatted with `Decimal`, never `float`.
- **Totals:** `line_total = unit_price_cents × quantity`, and `subtotal = Σ line_total`. The DB checks `line_total_cents = unit_price_cents × quantity`.
- **Discount:** `discount = min(subtotal, subtotal × percent_off // 100)`, i.e. floored to the cent. It's applied to the order subtotal, not per line, so it's deterministic and independent of line order.
- **Total:** `total = subtotal − discount`. The DB enforces `0 ≤ discount ≤ subtotal` and `total = subtotal − discount`.
- **Examples (in `test_money.py`):**

  | subtotal | percent | discount |
  |---|---|---|
  | 333 | 10% | 33 |
  | 5 | 10% | 0 |
  | 9999 | 15% | 1499 |
  | 1234 | 100% | 1234, so total 0 |

- **Single currency:** USD.

---

## 6. Error model

- **Format:** every non-2xx response is `application/problem+json`. It carries `type`, `title`, `status`, `detail`, a stable **`code`**, and where useful `errors[]` (per-field or per-line detail) and context fields (`order_id`, `total_cents`, `next_milestone_at`).
- **Catalogue:** the full code list, mapped to endpoints, is in the README.
- **Status classes:**
  - **400**: malformed request
  - **404**: path resource missing
  - **422**: valid shape, invalid meaning (validation, empty cart, unknown coupon, idempotency-key misuse)
  - **409**: state conflict (stock, cart already checked out, coupon used, price changed, no eligible milestone)
  - **503**: retryable contention
  - **500**: bug
- **Retries:** conflicts are **not** retryable as-is: the client must change something. A 503 *is* retryable with the same key.

---

## 7. Testing strategy

57 tests, all against a real Postgres (each test truncates and re-seeds). Nothing is mocked: the concurrency tests only mean something if Postgres is actually arbitrating locks. `asyncio.gather` fires requests through the ASGI app, and each request uses its own pooled connection, so the transactions truly interleave.

**Do the tests catch broken implementations?** I removed one safeguard at a time and ran `tests/test_concurrency.py`:

| Mutation | Detected by | Observed failure |
|---|---|---|
| M1: no `FOR UPDATE` on products | oversell test | Stock still never went negative, because `CHECK (stock >= 0)` rejected the writes. Clients got **500s** instead of 409s. Shows the constraint is a backstop, not the mechanism. |
| M2: coupon `UPDATE` without `status = 'AVAILABLE'` | double-spend test | Every waiter re-claimed the coupon. `orders.coupon_id UNIQUE` stopped a second discounted order, but losers got 500s instead of 409s. |
| M3: no cart `FOR UPDATE` | retry-storm, different-keys, and edit-vs-checkout tests | Same-key retries got 409 instead of a replay. Different keys hit `orders.cart_id UNIQUE` (500). An add-item returned **200 while its item was missing from the order**: the silent-loss case. |
| M4: no advisory lock on generation | generation race test | Concurrent generators collided on `milestone UNIQUE` (500s) |
| M5: products locked in random order | overlapping-carts test | Real Postgres deadlocks (40P01) surfaced as 503s |

I also ran the full suite 10× in a row to check for flakiness: 57/57 every time.

**Not tested:**
- Lock-timeout behaviour under sustained load
- Multi-process deployment (the same database guarantees apply, but this isn't exercised)

---

## 8. Implemented vs intentionally deferred

**Implemented:** everything in the brief's minimum API, plus:
- `GET /products`
- `GET /admin/coupons`
- the `expected_total_cents` price guard
- per-line stock flags in the cart view
- lock and statement timeouts mapped to 503
- migrations, seed data and an executable demo

**Deferred:**

| Item | Why deferred | How I'd do it |
|---|---|---|
| Authentication / authorization | Out of scope per the brief | An auth dependency on the `/admin` router; customer identity to scope carts |
| Stock reservations | TTL and sweeper complexity (Decision 5) | A `reservations` table with `expires_at`; `available = stock − active reservations`; a sweeper or lazy expiry |
| Payment | Decision 8 | `PENDING` order + held stock → charge with a provider idempotency key → confirm or compensate, via an outbox |
| Idempotency-key expiry | Not needed at this scale | A `created_at` index + a periodic delete older than 24h. Keys are also scoped per client once there's auth. |
| Coupon expiry, per-customer coupons | Not specified | An `expires_at` column + a condition in the redeem `UPDATE`; an `owner_id` once identity exists |
| Changing `n` at runtime | Milestone arithmetic assumes a fixed `n` | Store `n` on each coupon and compute milestones over periods of constant `n` |
| Pagination, rate limiting, observability | Proportionate to the timebox | Cursor pagination; per-client limits at the gateway; structured logs with request ids and metrics on lock waits and 409/503 rates |
| Product admin CRUD | Not required; prices and stock are changed directly in SQL in tests | Admin endpoints; price changes are already handled by live pricing and order snapshots |

---

## 9. Multiple instances and production scale

**What already works with N app instances:** the app is stateless. Every invariant is enforced by Postgres (row locks, conditional updates, unique and check constraints, a transaction-scoped advisory lock), so running more uvicorn workers or pods behind a load balancer needs no changes. Nothing relies on in-process locks or session-level DB state, so it also works behind PgBouncer in transaction mode.

**What changes as load grows:**
1. **Connection management:** use PgBouncer/RDS Proxy (or Neon's pooler) and keep transactions short. Checkout holds locks for only a few statements and makes no external calls inside the transaction.
2. **Hot SKUs:** a flash sale on one product serializes on its row. Options, in order:
   - per-line atomic conditional decrements (shorter lock hold)
   - splitting the stock row into N buckets
   - a dedicated inventory/reservation service with a queue
3. **Payment and side effects:** a saga with an outbox table written in the checkout transaction, so emails, analytics and fulfilment are delivered at-least-once by a relay, with idempotent consumers.
4. **Idempotency at the edge:** scope keys per client, add a TTL, and possibly cache recent responses at the gateway. The database stays the source of truth.
5. **Reporting:** the live aggregate query is fine at this size. At scale, use incrementally maintained counters (updated in the checkout transaction) or a read replica / warehouse, and say which: a replica lags, so "reconciles" becomes "reconciles as of the replica's timestamp".
6. **Coupon generation:** already serialized and rare. It could be triggered automatically from the outbox when `order_count` crosses a milestone.
7. **Data growth:** partition `orders`/`order_items` by time, and archive idempotency keys.

---

## 10. How I used AI tools

I used Claude (via Claude Code) as a pair programmer throughout. I had it analyse the brief and draft a phase-wise plan (`PLAN.md`), which I reviewed and finalized. It then implemented each phase while I made the design calls and reviewed the changes.

My rule was that nothing counted as done until I had seen it behave correctly. That meant three things:
- the test suite against a real Postgres
- the demo script against a live server
- deliberately breaking the code to prove the tests could catch it

**Where I corrected, rejected or redirected AI output:**
- **Database choice.** I went in planning to use Neon Postgres. When I had the AI evaluate the stack, it flagged that Neon conflicts with the brief's "no private services or credentials" rule, and that its transaction-mode pooler breaks asyncpg's prepared statements. I agreed, then challenged it on SQLite as the zero-setup alternative. We rejected that too, because SQLite serializes every writer: the concurrency tests would pass even against a naive implementation and so prove nothing. *Outcome:* Postgres in Docker, with Neon kept as an optional `DATABASE_URL` target (Decision 1).
- **A generated test that contradicted my own semantics.** One AI-written test asserted that after a `PRICE_CHANGED` failure, retrying with the same key and a corrected body should be rejected as key reuse. It failed, and the *implementation* was the correct one: I had decided failures are not recorded, so the key is still unbound. I kept the code and rewrote the test to assert the documented rule. This is exactly why I don't take generated tests on trust. A test that encodes the wrong rule is worse than no test.
- **A real bug the first implementation shipped.** The initial code stored replay responses in a `JSONB` column. I wanted the retry-storm test to assert **byte-identical** replays, not just equal data, and it failed. JSONB normalizes key order, so a replay wasn't indistinguishable from the original response. *Outcome:* migration `0002` stores the exact body as TEXT, kept as its own commit (`fix: replay idempotent checkout responses byte-for-byte`) so the history shows the finding.
- **Rejecting a too-clever implementation.** An early `add_item` used `LEAST(quantity + n, 1000)` inside the upsert, so a DB `CHECK` wouldn't fire before the friendly 422. I replaced it with a plain read-check-write. That's safe because the cart row lock already serializes mutations of a cart, and it's far easier to explain and change.
- **Testing the tests.** Green concurrency tests aren't evidence on their own, so I removed each safeguard in turn and re-ran the suite (§7). All five mutations were caught. The first one changed how I describe the schema: without the product lock, the `CHECK` constraint still prevented overselling, but the losers got 500s. So the constraint is a backstop, not the mechanism.
- **A final audit against the brief** turned up a small inconsistency. Coupon codes are case-insensitive, but the idempotency fingerprint hashed the raw code, so a retry that only changed the code's case would have been misreported as key reuse. I fixed it, and `test_coupon_applies_discount_and_is_single_use` now covers it.

## 11. If I had two more hours

1. **Payment-failure path:** a `PaymentGateway` protocol with a failure-injecting fake, the `PENDING → PLACED` / release flow, and a test proving a coupon and stock survive a payment failure.
2. **Stock reservations with TTL**, to close the "item vanished at checkout" UX gap. I'd re-run the oversell suite against reservations.
3. **Load test on a hot SKU** (e.g. `locust`, 200 concurrent buyers) to measure lock wait times and the 503 rate, and decide whether per-line conditional decrements are worth the loss of "report all shortfalls".
4. **Idempotency-key TTL and per-client scoping**, plus a test for the PK-conflict path under a key reused hours later.
5. **Property-based tests:** random interleavings of add, update, checkout and generate, then assert the global invariants (stock + sold = initial; redeemed = orders with a coupon; report reconciles).
