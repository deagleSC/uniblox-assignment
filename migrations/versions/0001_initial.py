"""Initial schema.

Integrity constraints here are the last line of defence for the invariants in
DECISIONS.md: even if application code regresses, the database refuses to store
negative stock, a second order for a cart, a doubly-redeemed coupon, two coupons
for one milestone, or an order whose totals do not add up.

Revision ID: 0001
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


SCHEMA = """
        CREATE TABLE products (
            id          TEXT PRIMARY KEY,
            name        TEXT NOT NULL,
            price_cents BIGINT  NOT NULL CHECK (price_cents >= 0),
            stock       INTEGER NOT NULL CHECK (stock >= 0),            -- I1
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        );

        CREATE TABLE carts (
            id         UUID PRIMARY KEY,
            status     TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'CHECKED_OUT')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );

        CREATE TABLE cart_items (
            cart_id    UUID NOT NULL REFERENCES carts(id) ON DELETE CASCADE,
            product_id TEXT NOT NULL REFERENCES products(id),
            quantity   INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 999),
            added_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (cart_id, product_id)
        );

        CREATE TABLE coupons (
            id          UUID PRIMARY KEY,
            code        TEXT NOT NULL UNIQUE,
            milestone   INTEGER NOT NULL UNIQUE CHECK (milestone >= 1),  -- I6
            percent_off INTEGER NOT NULL CHECK (percent_off BETWEEN 1 AND 100),
            status      TEXT NOT NULL DEFAULT 'AVAILABLE'
                        CHECK (status IN ('AVAILABLE', 'REDEEMED')),
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            redeemed_at TIMESTAMPTZ NULL,
            CHECK ((status = 'REDEEMED') = (redeemed_at IS NOT NULL))
        );

        CREATE TABLE orders (
            id               UUID PRIMARY KEY,
            cart_id          UUID NOT NULL UNIQUE REFERENCES carts(id),     -- I2
            subtotal_cents   BIGINT NOT NULL CHECK (subtotal_cents >= 0),
            discount_cents   BIGINT NOT NULL
                             CHECK (discount_cents BETWEEN 0 AND subtotal_cents),  -- I9
            total_cents      BIGINT NOT NULL CHECK (total_cents = subtotal_cents - discount_cents),
            coupon_id        UUID NULL UNIQUE REFERENCES coupons(id),       -- I4
            coupon_code      TEXT NULL,
            discount_percent INTEGER NULL,
            status           TEXT NOT NULL DEFAULT 'PLACED',
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
            CHECK ((coupon_id IS NULL) = (discount_percent IS NULL))
        );

        CREATE TABLE order_items (
            order_id         UUID NOT NULL REFERENCES orders(id),
            product_id       TEXT NOT NULL REFERENCES products(id),
            product_name     TEXT NOT NULL,
            unit_price_cents BIGINT NOT NULL CHECK (unit_price_cents >= 0),
            quantity         INTEGER NOT NULL CHECK (quantity > 0),
            line_total_cents BIGINT NOT NULL CHECK (line_total_cents = unit_price_cents * quantity),
            PRIMARY KEY (order_id, product_id)
        );

        CREATE TABLE idempotency_keys (
            key             TEXT PRIMARY KEY,                                -- I3
            request_hash    TEXT NOT NULL,
            response_status INTEGER NOT NULL,
            response_body   JSONB NOT NULL,
            order_id        UUID NOT NULL REFERENCES orders(id),
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        );
"""


def upgrade() -> None:
    # asyncpg runs one statement per call, so execute the DDL statement by statement.
    for statement in SCHEMA.split(";\n"):
        if statement.strip():
            op.execute(statement)


def downgrade() -> None:
    op.execute(
        "DROP TABLE idempotency_keys, order_items, orders, coupons, cart_items, carts, products"
    )
