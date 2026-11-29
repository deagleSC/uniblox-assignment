"""Error model: every failure is `application/problem+json` (RFC 9457) with a stable `code`.

Clients branch on `code`; `status` is the coarse class:
  400 malformed request · 404 resource in the URL missing · 422 well-formed but invalid
  409 conflicts with current state · 503 transient (retry) · 500 unexpected.
"""

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger(__name__)
PROBLEM = "application/problem+json"


class DomainError(Exception):
    status: int = 400
    code: str = "BAD_REQUEST"
    title: str = "Bad request"

    def __init__(
        self,
        detail: str | None = None,
        *,
        errors: list[dict[str, Any]] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail or self.title)
        self.detail = detail or self.title
        self.errors = errors
        self.extra = extra or {}


def _err(name: str, status: int, code: str, title: str) -> type[DomainError]:
    return type(name, (DomainError,), {"status": status, "code": code, "title": title})


# 400
IdempotencyKeyMissing = _err("IdempotencyKeyMissing", 400, "IDEMPOTENCY_KEY_MISSING",
                             "Idempotency-Key header is required")
# 404
CartNotFound = _err("CartNotFound", 404, "CART_NOT_FOUND", "Cart not found")
ProductNotFound = _err("ProductNotFound", 404, "PRODUCT_NOT_FOUND", "Product not found")
CartItemNotFound = _err("CartItemNotFound", 404, "CART_ITEM_NOT_FOUND", "Item is not in the cart")
OrderNotFound = _err("OrderNotFound", 404, "ORDER_NOT_FOUND", "Order not found")
# 409
CartNotOpen = _err("CartNotOpen", 409, "CART_NOT_OPEN", "Cart is already checked out")
CartAlreadyCheckedOut = _err("CartAlreadyCheckedOut", 409, "CART_ALREADY_CHECKED_OUT",
                             "Cart has already been checked out")
InsufficientInventory = _err("InsufficientInventory", 409, "INSUFFICIENT_INVENTORY",
                             "Insufficient inventory")
CouponAlreadyRedeemed = _err("CouponAlreadyRedeemed", 409, "COUPON_ALREADY_REDEEMED",
                             "Coupon has already been redeemed")
PriceChanged = _err("PriceChanged", 409, "PRICE_CHANGED", "Cart total changed")
NoEligibleMilestone = _err("NoEligibleMilestone", 409, "NO_ELIGIBLE_MILESTONE",
                           "No unrewarded order milestone has been reached")
# 422
CartEmpty = _err("CartEmpty", 422, "CART_EMPTY", "Cart is empty")
CouponNotFound = _err("CouponNotFound", 422, "COUPON_NOT_FOUND", "Coupon code is not valid")
IdempotencyKeyReused = _err("IdempotencyKeyReused", 422, "IDEMPOTENCY_KEY_REUSED",
                            "Idempotency-Key was already used for a different request")
ValidationFailed = _err("ValidationFailed", 422, "VALIDATION_ERROR", "Request validation failed")
# 503
TryAgain = _err("TryAgain", 503, "TRY_AGAIN", "Temporarily unable to complete the request")


def problem(status: int, code: str, title: str, detail: str, **fields: Any) -> JSONResponse:
    body = {
        "type": f"https://errors.checkout.local/{code.lower().replace('_', '-')}",
        "title": title,
        "status": status,
        "code": code,
        "detail": detail,
        **{k: v for k, v in fields.items() if v is not None},
    }
    headers = {"Retry-After": "1"} if status == 503 else None
    return JSONResponse(body, status_code=status, media_type=PROBLEM, headers=headers)


# SQLSTATEs that mean "contention, retry later" rather than a bug:
# lock timeout, statement timeout, serialization failure, deadlock.
_TRANSIENT_SQLSTATES = {"55P03", "57014", "40001", "40P01"}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(DomainError)
    async def _domain(_: Request, exc: DomainError) -> JSONResponse:
        return problem(exc.status, exc.code, exc.title, exc.detail, errors=exc.errors, **exc.extra)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"field": ".".join(str(p) for p in e["loc"] if p != "body"), "message": e["msg"]}
            for e in exc.errors()
        ]
        return problem(422, "VALIDATION_ERROR", "Request validation failed",
                       "One or more fields are invalid.", errors=errors)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(exc.status_code, "HTTP_ERROR")
        return problem(exc.status_code, code, str(exc.detail), str(exc.detail))

    @app.exception_handler(DBAPIError)
    async def _db(_: Request, exc: DBAPIError) -> JSONResponse:
        sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(
            getattr(exc.orig, "__cause__", None), "sqlstate", None
        )
        if sqlstate in _TRANSIENT_SQLSTATES:
            return problem(503, "TRY_AGAIN", TryAgain.title,
                           "The request conflicted with concurrent activity; retry shortly.")
        log.exception("database error")
        return problem(500, "INTERNAL_ERROR", "Internal error", "An unexpected error occurred.")

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error")
        return problem(500, "INTERNAL_ERROR", "Internal error", "An unexpected error occurred.")
