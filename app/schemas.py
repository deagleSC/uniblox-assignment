"""Request/response models. Every amount is exposed as integer cents plus a display string."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

MAX_LINE_QUANTITY = 999
Quantity = Field(ge=1, le=MAX_LINE_QUANTITY, strict=True)


class Product(BaseModel):
    id: str
    name: str
    price_cents: int
    price: str
    stock: int


class AddItemRequest(BaseModel):
    product_id: str = Field(min_length=1, max_length=100)
    quantity: int = Quantity


class SetQuantityRequest(BaseModel):
    quantity: int = Quantity


class CartLine(BaseModel):
    product_id: str
    name: str
    quantity: int
    unit_price_cents: int
    unit_price: str
    line_total_cents: int
    line_total: str
    available: int
    insufficient_stock: bool


class Cart(BaseModel):
    id: UUID
    status: str
    order_id: UUID | None
    currency: str
    items: list[CartLine]
    item_count: int
    subtotal_cents: int
    subtotal: str
    created_at: datetime


class CheckoutRequest(BaseModel):
    coupon_code: str | None = Field(default=None, min_length=1, max_length=64)
    expected_total_cents: int | None = Field(default=None, ge=0)


class OrderLine(BaseModel):
    product_id: str
    name: str
    quantity: int
    unit_price_cents: int
    unit_price: str
    line_total_cents: int
    line_total: str


class Order(BaseModel):
    id: UUID
    cart_id: UUID
    status: str
    currency: str
    items: list[OrderLine]
    subtotal_cents: int
    subtotal: str
    coupon_code: str | None
    discount_percent: int | None
    discount_cents: int
    discount: str
    total_cents: int
    total: str
    created_at: datetime


class Coupon(BaseModel):
    code: str
    milestone: int
    earned_at_order_count: int
    percent_off: int
    status: str
    redeemed_order_id: UUID | None
    created_at: datetime
    redeemed_at: datetime | None


class ProductSales(BaseModel):
    product_id: str
    name: str
    quantity: int


class CouponCounts(BaseModel):
    generated: int
    available: int
    redeemed: int


class MilestoneStatus(BaseModel):
    every_n: int
    percent_off: int
    reached: int
    rewarded: int
    next_milestone_at_order: int


class Report(BaseModel):
    currency: str
    orders_placed: int
    items_by_product: list[ProductSales]
    gross_revenue_cents: int
    gross_revenue: str
    discounts_cents: int
    discounts: str
    net_revenue_cents: int
    net_revenue: str
    coupons: CouponCounts
    milestones: MilestoneStatus
