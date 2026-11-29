#!/usr/bin/env bash
# End-to-end walk-through against a running server (make up migrate seed run).
# Shows: cart totals, checkout, an idempotent retry, a conflicting re-checkout,
# reaching a milestone, generating + redeeming a coupon, coupon reuse, and the report.
# Requires curl and python3. Assumes the default config (COUPON_EVERY_N=5, COUPON_PERCENT_OFF=10).
set -euo pipefail
API="${API:-http://localhost:8000/api/v1}"

j() { python3 -c "import sys, json; d = json.load(sys.stdin); print($1)"; }
step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
post() { curl -sS -X POST "$API$1" -H 'content-type: application/json' "${@:2}"; }
uuid() { python3 -c 'import uuid; print(uuid.uuid4())'; }

new_cart() {  # new_cart <product> <qty> -> cart id
  local id; id=$(post /carts | j 'd["id"]')
  post "/carts/$id/items" -d "{\"product_id\":\"$1\",\"quantity\":$2}" >/dev/null
  echo "$id"
}

step "Create a cart, add items, view totals"
CART=$(post /carts | j 'd["id"]')
post "/carts/$CART/items" -d '{"product_id":"sku-mug","quantity":2}' >/dev/null
curl -sS "$API/carts/$CART" | j '"subtotal:", d["subtotal"], [(i["product_id"], i["quantity"], i["line_total"]) for i in d["items"]]'

step "Invalid quantity is rejected with a problem+json error"
post "/carts/$CART/items" -d '{"product_id":"sku-mug","quantity":0}' | j 'd["status"], d["code"]'

step "Checkout with Idempotency-Key"
KEY="demo-$(date +%s)-$RANDOM"
post "/carts/$CART/checkout" -H "Idempotency-Key: $KEY" -d '{}' | j '"order", d["id"], "total", d["total"]'

step "Retry with the same key -> same order, Idempotent-Replayed: true"
curl -sS -i -X POST "$API/carts/$CART/checkout" -H "Idempotency-Key: $KEY" \
  -H 'content-type: application/json' -d '{}' | grep -i -E '^HTTP|idempotent-replayed'

step "New key on the same cart -> 409 CART_ALREADY_CHECKED_OUT"
post "/carts/$CART/checkout" -H "Idempotency-Key: other-$KEY" -d '{}' | j 'd["status"], d["code"]'

step "Place orders until the next milestone, then generate a coupon"
NEXT=$(curl -sS "$API/admin/report" | j 'd["milestones"]["next_milestone_at_order"] - d["orders_placed"]')
for _ in $(seq "$NEXT"); do
  C=$(new_cart sku-tshirt 1)
  post "/carts/$C/checkout" -H "Idempotency-Key: $(uuid)" -d '{}' >/dev/null
done
COUPON=$(post /admin/coupons | j 'd["code"]')
echo "coupon: $COUPON"
post /admin/coupons | j '"generate again:", d["status"], d["code"]'

step "Redeem the coupon"
C=$(new_cart sku-hoodie 2)
post "/carts/$C/checkout" -H "Idempotency-Key: $(uuid)" -d "{\"coupon_code\":\"$COUPON\"}" \
  | j '"subtotal", d["subtotal"], "discount", d["discount"], "total", d["total"]'

step "Reuse the coupon -> 409 COUPON_ALREADY_REDEEMED"
C=$(new_cart sku-mug 1)
post "/carts/$C/checkout" -H "Idempotency-Key: $(uuid)" -d "{\"coupon_code\":\"$COUPON\"}" \
  | j 'd["status"], d["code"]'

step "Admin report"
curl -sS "$API/admin/report" | python3 -m json.tool
