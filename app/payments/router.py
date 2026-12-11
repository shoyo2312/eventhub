"""Payment: US-20 checkout, US-21 webhook, US-22 wrong or late transfers, US-23 reconciliation.

Every way an order gets paid goes through confirm_payment, the only code path that sells a seat.
"""

import hashlib
import hmac
import json
import logging
import re
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import require_role
from app.booking.router import TICKET_LIMIT, lock_customer_show
from app.config import LOCAL_TZ, settings
from app.db import SessionLocal, get_session
from app.errors import (
    AppError,
    idempotency_key_reused,
    invalid_state,
    not_found,
    validation_error,
)
from app.models import Hold, HoldSeat, Order, Outbox, PaymentEvent, Show, ShowSeat, User
from app.schemas import LocalDatetime
from app.ticketing.router import TicketOut, order_tickets

PAY_MINUTES = 5
EXTEND_MINUTES = 2
MAX_EXTENSIONS = 3
SIGNATURE_MAX_AGE = 300  # seconds
# No look-alike characters (0/O, 1/I), because customers sometimes type the reference by hand.
_REF_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_REF_RE = re.compile(r"EVH[A-HJ-NP-Z2-9]{7}")

log = logging.getLogger(__name__)
router = APIRouter(tags=["payments"])


class OrderIn(BaseModel):
    hold_id: uuid.UUID


class PaymentOut(BaseModel):
    reference: str
    amount: int
    bank_name: str
    account_number: str
    account_name: str
    transfer_content: str
    qr_url: str
    expires_at: LocalDatetime


class OrderOut(BaseModel):
    id: uuid.UUID
    status: str
    total: int
    amount_received: int  # every transfer recorded for the order
    paid_at: LocalDatetime | None
    payment: PaymentOut | None
    tickets: list[TicketOut]


class SepayTransfer(BaseModel):
    """Fields of SePay's webhook body that EventHub uses (docs.sepay.vn/tich-hop-webhooks)."""

    id: int | str
    transferType: str  # noqa: N815  SePay's field name
    transferAmount: int = Field(ge=0)  # noqa: N815
    content: str = ""
    # The main account, and the virtual account the money landed in, if any. BIDV personal
    # accounts report transfers only through a virtual account.
    accountNumber: str  # noqa: N815
    subAccount: str | None = None  # noqa: N815


def _new_reference() -> str:
    return "EVH" + "".join(secrets.choice(_REF_ALPHABET) for _ in range(7))


def _find_reference(content: str) -> str | None:
    """The payment reference in a transfer's content, even when a bank or the customer split
    it with spaces or dashes (`EVH ABC-1234`). The content as sent is searched first, so
    stripping separators never joins other words onto the real reference."""
    text = content.upper()
    match = _REF_RE.search(text) or _REF_RE.search(re.sub(r"[^A-Z0-9]", "", text))
    return match and match.group()


async def _show_started(session: AsyncSession, show_id: uuid.UUID) -> bool:
    starts_at = await session.scalar(select(Show.starts_at).where(Show.id == show_id))
    return starts_at <= datetime.now(UTC)


async def _received(session: AsyncSession, order_id: uuid.UUID) -> int:
    """Sum of every transfer recorded for an order."""
    total = select(func.coalesce(func.sum(PaymentEvent.amount), 0))
    return int(await session.scalar(total.where(PaymentEvent.order_id == order_id)))


async def _order_out(session: AsyncSession, order: Order) -> OrderOut:
    received = await _received(session, order.id)
    payment = None
    if order.status == "PENDING":
        expires_at = await session.scalar(select(Hold.expires_at).where(Hold.id == order.hold_id))
        due = order.total - received  # after a partial transfer, only the rest is asked for
        qr = {
            "acc": settings.bank_account_number,
            "bank": settings.bank_code,
            "amount": due,
            "des": order.payment_reference,
        }
        payment = PaymentOut(
            reference=order.payment_reference,
            amount=due,
            bank_name=settings.bank_code,
            account_number=settings.bank_account_number,
            account_name=settings.bank_account_name,
            transfer_content=order.payment_reference,
            qr_url=f"https://vietqr.app/img?{urlencode(qr)}",
            expires_at=expires_at,
        )
    return OrderOut(
        id=order.id,
        status=order.status,
        total=order.total,
        amount_received=received,
        paid_at=order.paid_at,
        payment=payment,
        tickets=await order_tickets(session, order.id),
    )


# ---------- checkout ----------


@router.post("/orders", status_code=201)
async def create_order(
    body: OrderIn,
    idempotency_key: str = Header(min_length=1, max_length=64),
    user: User = Depends(require_role("customer")),
    session: AsyncSession = Depends(get_session),
) -> OrderOut:
    by_key = select(Order).where(Order.user_id == user.id, Order.idempotency_key == idempotency_key)
    if (existing := await session.scalar(by_key)) is not None:
        return await _order_out(session, existing)
    hold = await session.get(Hold, body.hold_id)
    if hold is None or hold.user_id != user.id:
        raise not_found("Hold")
    if await _show_started(session, hold.show_id):  # held before the start, paid after
        raise invalid_state("This show has already started.")

    # HELD → PAYING. Competes with the cleanup job and with a second checkout on the same row.
    started = await session.scalar(
        update(Hold)
        .where(Hold.id == hold.id, Hold.status == "HELD", Hold.expires_at > func.now())
        .values(status="PAYING", expires_at=func.now() + timedelta(minutes=PAY_MINUTES))
        .returning(Hold.id)
        .execution_options(synchronize_session=False)
    )
    if started is None:
        # The UPDATE waited for any concurrent checkout to commit, so its order is visible now.
        if (existing := await session.scalar(by_key)) is not None:
            return await _order_out(session, existing)
        other = await session.scalar(select(Order.id).where(Order.hold_id == hold.id))
        if other is not None:
            raise AppError(
                409,
                "ORDER_ALREADY_EXISTS",
                "This hold already has an order.",
                {"order_id": str(other)},
            )
        await session.refresh(hold)
        if hold.status in ("HELD", "EXPIRED"):
            raise AppError(410, "HOLD_EXPIRED", "This hold has expired. Please pick seats again.")
        raise AppError(409, "HOLD_NOT_ACTIVE", "This hold can no longer be checked out.")

    # Freeze each seat's current price; the order total is their sum (US-20).
    total = await session.scalar(
        text("""
            WITH priced AS (
                UPDATE hold_seats hs SET price = tc.price
                FROM show_seats ss JOIN ticket_categories tc ON tc.id = ss.category_id
                WHERE hs.hold_id = :hold_id
                  AND ss.show_id = hs.show_id AND ss.seat_id = hs.seat_id
                RETURNING hs.price
            )
            SELECT sum(price)::bigint FROM priced  -- sum() of bigint is numeric
        """),
        {"hold_id": hold.id},
    )
    for _ in range(5):
        order = Order(
            user_id=user.id,
            show_id=hold.show_id,
            hold_id=hold.id,
            status="PENDING",
            total=total,
            payment_reference=_new_reference(),
            idempotency_key=idempotency_key,
        )
        try:
            async with session.begin_nested():
                session.add(order)
            break
        except IntegrityError as exc:
            if "idempotency_key" in str(exc.orig):  # same key, another hold, same moment
                raise idempotency_key_reused() from exc
            if "payment_reference" not in str(exc.orig):
                raise
    else:
        raise RuntimeError("could not generate a unique payment reference")
    await session.commit()
    return await _order_out(session, order)


@router.get("/orders/{order_id}")
async def get_order(
    order_id: uuid.UUID,
    user: User = Depends(require_role("customer")),
    session: AsyncSession = Depends(get_session),
) -> OrderOut:
    order = await session.get(Order, order_id)
    if order is None or order.user_id != user.id:
        raise not_found("Order")
    return await _order_out(session, order)


# ---------- confirming payments ----------


async def _release(session: AsyncSession, order: Order, order_status: str) -> None:
    """Order leaves PENDING without a sale: a PAYING hold expires and its seats go back on sale."""
    order.status = order_status
    expired = await session.scalar(
        update(Hold)
        .where(Hold.id == order.hold_id, Hold.status == "PAYING")
        .values(status="EXPIRED")
        .returning(Hold.id)
        .execution_options(synchronize_session=False)
    )
    if expired is not None:
        await session.execute(
            update(ShowSeat)
            .where(ShowSeat.hold_id == order.hold_id, ShowSeat.status == "HELD")
            .values(status="AVAILABLE", hold_id=None)
        )


def _mark_paid(session: AsyncSession, order: Order) -> None:
    order.status = "PAID"
    order.paid_at = datetime.now(UTC)
    session.add(
        Outbox(event_type="OrderPaid", aggregate_id=order.id, payload={"order_id": str(order.id)})
    )


async def confirm_payment(session: AsyncSession, order_id: uuid.UUID) -> str:
    """Applies the transfer just recorded for an order and returns its outcome (US-21, US-22).

    Every transfer for the order counts, so a customer who sent too little can top up with
    the same reference. The caller commits. The order row lock serializes this with
    reconciliation and with another transfer for the same order, so each one sums the
    transfers committed before it.
    """
    # populate_existing: a caller that already loaded the order would otherwise get its
    # stale copy back, and could sell an order another transfer has just paid.
    order = await session.scalar(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if order.status not in ("PENDING", "EXPIRED"):
        # Already paid or flagged: this is a second, separate transfer. Refunded by hand.
        return "DUPLICATE_PAYMENT"
    received = await _received(session, order.id)
    if received < order.total:
        if order.status == "PENDING":
            # The seats stay held until the usual deadline, never longer: otherwise 1 VND
            # transfers could hold them forever. Reconciliation flags the order if it
            # expires short.
            return "UNDERPAID"
        order.status = "NEEDS_REVIEW"  # late and short: nothing to sell, refunded by hand
        return "AMOUNT_MISMATCH"
    # Paid in full. A surplus is flagged on this transfer, and only the surplus is refunded.
    surplus = "OVERPAID" if received > order.total else None

    if order.status == "PENDING":  # the hold is PAYING and still owns its seats
        await session.execute(
            update(Hold)
            .where(Hold.id == order.hold_id, Hold.status == "PAYING")
            .values(status="CONFIRMED")
            .execution_options(synchronize_session=False)
        )
        await session.execute(
            update(ShowSeat)
            .where(ShowSeat.hold_id == order.hold_id, ShowSeat.status == "HELD")
            .values(status="SOLD")
        )
        _mark_paid(session, order)
        return surplus or "CONFIRMED"

    # Late transfer: the hold expired and its seats were released. Sell the seats it asked
    # for if the show has not started, they are still free and the customer stays within
    # the limit. (A PENDING order paid before its deadline is sold even if the show has
    # just started: its seats were held for it.)
    if await _show_started(session, order.show_id):
        order.status = "NEEDS_REFUND"
        return "NEEDS_REFUND"
    await lock_customer_show(session, order.user_id, order.show_id)
    hold = await session.get(Hold, order.hold_id)
    taken = await session.scalar(
        select(func.coalesce(func.sum(Hold.qty), 0)).where(
            Hold.user_id == order.user_id,
            Hold.show_id == order.show_id,
            Hold.status.in_(("HELD", "PAYING", "CONFIRMED")),
        )
    )
    if taken + hold.qty > TICKET_LIMIT:
        order.status = "NEEDS_REFUND"
        return "NEEDS_REFUND"
    seats = select(HoldSeat.seat_id).where(HoldSeat.hold_id == hold.id)
    free = (
        select(ShowSeat.seat_id)
        .where(
            ShowSeat.show_id == hold.show_id,
            ShowSeat.seat_id.in_(seats),
            ShowSeat.status == "AVAILABLE",
        )
        .order_by(ShowSeat.seat_id)  # same lock order as POST /holds
        .with_for_update()
    )
    savepoint = await session.begin_nested()
    sold = (
        await session.scalars(
            update(ShowSeat)
            .where(ShowSeat.show_id == hold.show_id, ShowSeat.seat_id.in_(free))
            .values(status="SOLD", hold_id=hold.id)
            .returning(ShowSeat.seat_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    if len(sold) < hold.qty:
        await savepoint.rollback()
        order.status = "NEEDS_REFUND"
        return "NEEDS_REFUND"
    await savepoint.commit()
    await session.execute(
        update(Hold)
        .where(Hold.id == hold.id, Hold.status == "EXPIRED")
        .values(status="CONFIRMED")
        .execution_options(synchronize_session=False)
    )
    _mark_paid(session, order)
    return surplus or "LATE_CONFIRMED"


async def record_payment(
    session: AsyncSession, transaction_id: str, amount: int, content: str, payload: dict
) -> str | None:
    """Stores one SePay transfer and applies it. Returns None for a transfer already stored."""
    reference = _find_reference(content)
    order_id = reference and await session.scalar(
        select(Order.id).where(Order.payment_reference == reference)
    )
    # Stored before processing, in the same transaction. A repeat of the same SePay
    # transaction hits the unique constraint and changes nothing (US-21).
    event_id = await session.scalar(
        pg_insert(PaymentEvent)
        .values(
            provider_transaction_id=transaction_id,
            order_id=order_id,
            amount=amount,
            transfer_content=content,
            payload=payload,
        )
        .on_conflict_do_nothing(index_elements=["provider", "provider_transaction_id"])
        .returning(PaymentEvent.id)
    )
    if event_id is None:
        return None
    outcome = "UNMATCHED" if order_id is None else await confirm_payment(session, order_id)
    await session.execute(
        update(PaymentEvent).where(PaymentEvent.id == event_id).values(outcome=outcome)
    )
    return outcome


# ---------- webhook ----------


def _verify_signature(request: Request, body: bytes) -> None:
    """HMAC-SHA256 over "{timestamp}.{raw body}", sent as `X-SePay-Signature: sha256=<hex>`."""
    timestamp = request.headers.get("x-sepay-timestamp", "")
    signature = request.headers.get("x-sepay-signature", "")
    secret = settings.sepay_webhook_secret.encode()
    signed = timestamp.encode() + b"." + body
    expected = "sha256=" + hmac.new(secret, signed, hashlib.sha256).hexdigest()
    fresh = timestamp.isdigit() and abs(time.time() - int(timestamp)) <= SIGNATURE_MAX_AGE
    if not (secret and fresh and hmac.compare_digest(expected, signature)):
        raise AppError(401, "INVALID_SIGNATURE", "Webhook signature is invalid or expired.")


@router.post("/payments/sepay/webhook")
async def sepay_webhook(request: Request, session: AsyncSession = Depends(get_session)) -> dict:
    body = await request.body()  # raw bytes: re-serialized JSON would not match the signature
    _verify_signature(request, body)
    try:
        transfer = SepayTransfer.model_validate_json(body)
    except ValidationError as exc:
        raise validation_error("Webhook body is invalid.") from exc
    ours = settings.bank_account_number in (transfer.accountNumber, transfer.subAccount)
    if transfer.transferType == "in" and not ours:
        # A webhook set to "all accounts" also reports money paid into other accounts.
        log.warning("SePay transaction %s went to another account; ignored", transfer.id)
    elif transfer.transferType == "in":
        outcome = await record_payment(
            session, str(transfer.id), transfer.transferAmount, transfer.content, json.loads(body)
        )
        await session.commit()
        if outcome not in (None, "CONFIRMED", "LATE_CONFIRMED", "UNDERPAID"):
            log.warning("SePay transaction %s flagged: %s", transfer.id, outcome)
    # SePay counts a delivery as done only on 2xx with this body.
    return {"success": True}


# ---------- reconciliation (US-23) ----------


async def find_transfers(since: datetime) -> list[dict]:
    """Incoming transfers to our account since a time, from SePay's transactions API."""
    if not settings.sepay_api_token:
        log.warning("SEPAY_API_TOKEN is not set; reconciliation cannot check for transfers")
        return []
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(
            f"{settings.sepay_api_url}/transactions/list",
            params={
                "account_number": settings.bank_account_number,
                "transaction_date_min": since.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            },
            headers={"Authorization": f"Bearer {settings.sepay_api_token}"},
        )
        r.raise_for_status()
        return r.json().get("transactions") or []


async def reconcile_payments() -> int:
    """Checks every overdue PAYING hold with SePay. Returns how many holds it looked at.

    No transaction or lock is held during the SePay call. Each write below is conditional,
    so a webhook that confirms the order meanwhile simply wins.
    """
    async with SessionLocal() as session:
        due = (
            await session.execute(
                select(Order.id, Order.payment_reference, Order.created_at, Hold.id)
                .join(Hold, Hold.id == Order.hold_id)
                .where(Hold.status == "PAYING", Hold.expires_at <= func.now())
            )
        ).all()
    if not due:
        return 0
    # One API call per run for all overdue orders (SePay allows 2 calls per second).
    # A SePay outage counts as "no transfer yet": holds still use up their extensions and
    # expire instead of blocking seats until SePay recovers. A transfer that arrives later
    # still reaches confirm_payment through the webhook (US-22).
    try:
        transfers = await find_transfers(min(d.created_at for d in due))
    except (httpx.HTTPError, ValueError):
        log.exception("SePay transactions API failed; treating it as no transfers this run")
        transfers = []
    by_reference: dict[str, list[dict]] = {}
    for t in transfers:
        amount_in = Decimal(str(t.get("amount_in") or 0))
        reference = _find_reference(str(t.get("transaction_content") or ""))
        if amount_in > 0 and reference:
            by_reference.setdefault(reference, []).append(t)

    for order_id, reference, _, hold_id in due:
        async with SessionLocal() as session:
            # Each is recorded like a webhook: enough money pays, extras are flagged.
            outcomes = [
                await record_payment(
                    session,
                    str(t["id"]),
                    int(Decimal(str(t["amount_in"]))),
                    t["transaction_content"],
                    t,
                )
                for t in by_reference.get(reference, [])
            ]
            # Nothing new, only part of the total, or the order was settled elsewhere: same
            # deadline rules as an order with no transfer. Any other outcome settled it here.
            if set(outcomes) <= {None, "UNDERPAID", "DUPLICATE_PAYMENT"}:
                extended = await session.scalar(
                    update(Hold)
                    .where(
                        Hold.id == hold_id,
                        Hold.status == "PAYING",
                        Hold.extensions < MAX_EXTENSIONS,
                    )
                    .values(
                        expires_at=Hold.expires_at + timedelta(minutes=EXTEND_MINUTES),
                        extensions=Hold.extensions + 1,
                    )
                    .returning(Hold.id)
                )
                if extended is None:
                    order = await session.scalar(
                        select(Order)
                        .where(Order.id == order_id, Order.status == "PENDING")
                        .with_for_update()
                    )
                    if order is not None:
                        # Expired short of the total: the money received is refunded by hand.
                        short = await _received(session, order.id) > 0
                        await _release(session, order, "NEEDS_REVIEW" if short else "EXPIRED")
            await session.commit()
    return len(due)
