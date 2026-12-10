"""All tables from docs/data-model.md. Statuses are text + CHECK, ids come from uuidv7()."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

ROLES = ("customer", "organizer", "admin")
EVENT_STATUSES = ("DRAFT", "PENDING_REVIEW", "PUBLISHED", "REJECTED")
SEAT_STATUSES = ("AVAILABLE", "HELD", "SOLD")
HOLD_STATUSES = ("HELD", "PAYING", "CONFIRMED", "EXPIRED", "RELEASED")
ORDER_STATUSES = (
    "PENDING", "PAID", "EXPIRED", "NEEDS_REVIEW", "NEEDS_REFUND", "REFUNDED", "RESOLVED",
)  # fmt: skip
PAYMENT_OUTCOMES = (
    "CONFIRMED", "LATE_CONFIRMED", "AMOUNT_MISMATCH", "NEEDS_REFUND", "UNMATCHED",
    "DUPLICATE_PAYMENT", "UNDERPAID", "OVERPAID",
)  # fmt: skip


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, server_default=text("uuidv7()"))


def _fk(target: str) -> Any:
    return ForeignKey(target, ondelete="RESTRICT")


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


def _updated() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


def _ts(nullable: bool = False) -> Any:
    return mapped_column(DateTime(timezone=True), nullable=nullable)


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = _pk()
    email: Mapped[str] = mapped_column(Text)
    password_hash: Mapped[str] = mapped_column(Text)
    full_name: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (CheckConstraint(_in("role", ROLES), name="role"),)


Index("uq_users_email_lower", func.lower(User.email), unique=True)


class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(_fk("users.id"))
    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    expires_at: Mapped[datetime] = _ts()
    used_at: Mapped[datetime | None] = _ts(nullable=True)
    created_at: Mapped[datetime] = _created()


class Venue(Base):
    __tablename__ = "venues"

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(Text)
    city: Mapped[str] = mapped_column(Text, index=True)
    address: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()


class Seat(Base):
    __tablename__ = "seats"

    id: Mapped[uuid.UUID] = _pk()
    venue_id: Mapped[uuid.UUID] = mapped_column(_fk("venues.id"))
    section: Mapped[str] = mapped_column(Text)
    row_label: Mapped[str] = mapped_column(Text)
    number: Mapped[int] = mapped_column(Integer)

    __table_args__ = (
        CheckConstraint("number > 0", name="number"),
        UniqueConstraint("venue_id", "section", "row_label", "number"),
    )


class Event(Base):
    __tablename__ = "events"

    id: Mapped[uuid.UUID] = _pk()
    organizer_id: Mapped[uuid.UUID] = mapped_column(_fk("users.id"), index=True)
    title: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text, server_default="")
    status: Mapped[str] = mapped_column(Text, server_default="DRAFT")
    reject_reason: Mapped[str | None] = mapped_column(Text)
    poster_url: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = _ts(nullable=True)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        CheckConstraint(_in("status", EVENT_STATUSES), name="status"),
        CheckConstraint("status <> 'REJECTED' OR reject_reason IS NOT NULL", name="reject_reason"),
        Index(
            "ix_events_review_queue",
            "created_at",
            postgresql_where=text("status = 'PENDING_REVIEW'"),
        ),
    )


class Show(Base):
    __tablename__ = "shows"

    id: Mapped[uuid.UUID] = _pk()
    event_id: Mapped[uuid.UUID] = mapped_column(_fk("events.id"), index=True)
    venue_id: Mapped[uuid.UUID] = mapped_column(_fk("venues.id"))
    starts_at: Mapped[datetime] = _ts()
    queue_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # NULL: on sale as soon as the event is published.
    sale_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        Index("ix_shows_starts_at_id", "starts_at", "id"),
        CheckConstraint("sale_starts_at < starts_at", name="sale_before_start"),
    )


class TicketCategory(Base):
    __tablename__ = "ticket_categories"

    id: Mapped[uuid.UUID] = _pk()
    show_id: Mapped[uuid.UUID] = mapped_column(_fk("shows.id"))
    name: Mapped[str] = mapped_column(Text)
    price: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        CheckConstraint("price > 0", name="price"),
        UniqueConstraint("show_id", "name"),
        UniqueConstraint("id", "show_id"),
    )


class ShowSeat(Base):
    __tablename__ = "show_seats"

    show_id: Mapped[uuid.UUID] = mapped_column(_fk("shows.id"), primary_key=True)
    seat_id: Mapped[uuid.UUID] = mapped_column(_fk("seats.id"), primary_key=True)
    category_id: Mapped[uuid.UUID]
    status: Mapped[str] = mapped_column(Text, server_default="AVAILABLE")
    hold_id: Mapped[uuid.UUID | None] = mapped_column(_fk("holds.id"), index=True)
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        ForeignKeyConstraint(
            ["category_id", "show_id"],
            ["ticket_categories.id", "ticket_categories.show_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in("status", SEAT_STATUSES), name="status"),
        CheckConstraint("(status = 'AVAILABLE') = (hold_id IS NULL)", name="hold_matches_status"),
        Index("ix_show_seats_available", "show_id", postgresql_where=text("status = 'AVAILABLE'")),
    )


class Hold(Base):
    __tablename__ = "holds"

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(_fk("users.id"))
    show_id: Mapped[uuid.UUID] = mapped_column(_fk("shows.id"))
    status: Mapped[str] = mapped_column(Text)
    qty: Mapped[int] = mapped_column(SmallInteger)
    expires_at: Mapped[datetime] = _ts()
    extensions: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    idempotency_key: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        CheckConstraint(_in("status", HOLD_STATUSES), name="status"),
        CheckConstraint("qty BETWEEN 1 AND 8", name="qty"),
        CheckConstraint("extensions BETWEEN 0 AND 3", name="extensions"),
        UniqueConstraint("user_id", "idempotency_key"),
        Index(
            "uq_holds_one_active",
            "user_id",
            "show_id",
            unique=True,
            postgresql_where=text("status IN ('HELD', 'PAYING')"),
        ),
        Index(
            "ix_holds_limit",
            "user_id",
            "show_id",
            postgresql_where=text("status IN ('HELD', 'PAYING', 'CONFIRMED')"),
        ),
        Index("ix_holds_held_expiry", "expires_at", postgresql_where=text("status = 'HELD'")),
        Index("ix_holds_paying_expiry", "expires_at", postgresql_where=text("status = 'PAYING'")),
    )


class HoldSeat(Base):
    __tablename__ = "hold_seats"

    hold_id: Mapped[uuid.UUID] = mapped_column(_fk("holds.id"), primary_key=True)
    show_id: Mapped[uuid.UUID]
    seat_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    # Category price frozen at checkout (US-20). Tickets copy it, so a price change between
    # checkout and payment cannot make the tickets disagree with the order total.
    price: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (
        CheckConstraint("price IS NULL OR price > 0", name="price"),
        ForeignKeyConstraint(
            ["show_id", "seat_id"],
            ["show_seats.show_id", "show_seats.seat_id"],
            ondelete="RESTRICT",
        ),
    )


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(_fk("users.id"))
    show_id: Mapped[uuid.UUID] = mapped_column(_fk("shows.id"))
    hold_id: Mapped[uuid.UUID] = mapped_column(_fk("holds.id"), unique=True)
    status: Mapped[str] = mapped_column(Text)
    total: Mapped[int] = mapped_column(BigInteger)
    payment_reference: Mapped[str] = mapped_column(Text, unique=True)
    idempotency_key: Mapped[str] = mapped_column(Text)
    paid_at: Mapped[datetime | None] = _ts(nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        CheckConstraint(_in("status", ORDER_STATUSES), name="status"),
        CheckConstraint("total > 0", name="total"),
        UniqueConstraint("user_id", "idempotency_key"),
        Index("ix_orders_user_recent", "user_id", "created_at", "id"),
        Index(
            "ix_orders_flagged",
            "status",
            postgresql_where=text("status IN ('NEEDS_REVIEW', 'NEEDS_REFUND')"),
        ),
        Index("ix_orders_paid_by_show", "show_id", postgresql_where=text("status = 'PAID'")),
    )


class PaymentEvent(Base):
    __tablename__ = "payment_events"

    id: Mapped[uuid.UUID] = _pk()
    provider: Mapped[str] = mapped_column(Text, server_default="sepay")
    provider_transaction_id: Mapped[str] = mapped_column(Text)
    order_id: Mapped[uuid.UUID | None] = mapped_column(_fk("orders.id"), index=True)
    amount: Mapped[int] = mapped_column(BigInteger)
    transfer_content: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSONB)
    outcome: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = _created()
    resolved_at: Mapped[datetime | None] = _ts(nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(f"outcome IS NULL OR {_in('outcome', PAYMENT_OUTCOMES)}", name="outcome"),
        UniqueConstraint("provider", "provider_transaction_id"),
        Index(
            "ix_payment_events_flagged",
            "received_at",
            postgresql_where=text(
                "outcome IN ('UNMATCHED', 'DUPLICATE_PAYMENT', 'OVERPAID') AND resolved_at IS NULL"
            ),
        ),
    )


class Ticket(Base):
    __tablename__ = "tickets"

    id: Mapped[uuid.UUID] = _pk()
    order_id: Mapped[uuid.UUID] = mapped_column(_fk("orders.id"), index=True)
    show_id: Mapped[uuid.UUID]
    seat_id: Mapped[uuid.UUID]
    category_id: Mapped[uuid.UUID] = mapped_column(_fk("ticket_categories.id"))
    price: Mapped[int] = mapped_column(BigInteger)
    code: Mapped[str] = mapped_column(Text, unique=True)
    checked_in_at: Mapped[datetime | None] = _ts(nullable=True)
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        CheckConstraint("price > 0", name="price"),
        UniqueConstraint("show_id", "seat_id"),
        ForeignKeyConstraint(
            ["show_id", "seat_id"],
            ["show_seats.show_id", "show_seats.seat_id"],
            ondelete="RESTRICT",
        ),
    )


class Outbox(Base):
    __tablename__ = "outbox"

    id: Mapped[uuid.UUID] = _pk()
    event_type: Mapped[str] = mapped_column(Text)
    aggregate_id: Mapped[uuid.UUID]
    payload: Mapped[dict] = mapped_column(JSONB)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_error: Mapped[str | None] = mapped_column(Text)
    processed_at: Mapped[datetime | None] = _ts(nullable=True)
    failed_at: Mapped[datetime | None] = _ts(nullable=True)
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        Index(
            "ix_outbox_due",
            "next_attempt_at",
            postgresql_where=text("processed_at IS NULL AND failed_at IS NULL"),
        ),
    )
