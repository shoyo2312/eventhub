# Flows

This document describes how the main entities change state and how the core flows run step by step. It is derived from the [requirements](requirements.md). Story IDs (US-xx) link each transition back to its requirement.

Rules that apply to every state machine below:

- Only the transitions listed in each table are allowed. Code must reject any other transition.
- Every transition is a conditional `UPDATE ... WHERE status = '<from>'`. If 0 rows change, another request got there first, and the caller returns a conflict instead of overwriting.
- Confirming a payment always goes through one function, `confirm_payment`, whether it is called by the webhook (US-21), reconciliation (US-23) or a late transfer (US-22). There is only one code path that can sell a seat.

---

## 1. Seat

```mermaid
stateDiagram-v2
    [*] --> AVAILABLE
    AVAILABLE --> HELD: customer holds
    HELD --> AVAILABLE: hold released or expired
    HELD --> SOLD: payment confirmed
    AVAILABLE --> SOLD: late transfer, seat still free
    SOLD --> [*]
```

| From | To | Triggered by | Story |
| --- | --- | --- | --- |
| `AVAILABLE` | `HELD` | Customer holds seats | US-10 |
| `HELD` | `AVAILABLE` | Customer releases the hold, cleanup job, reconciliation finds no transfer, or the amount is wrong | US-12, US-13, US-22, US-23 |
| `HELD` | `SOLD` | `confirm_payment` | US-21, US-23 |
| `AVAILABLE` | `SOLD` | `confirm_payment` for a late transfer while the seat is still free. The seats to sell come from `hold_seats`, because `show_seats.hold_id` was cleared when the hold expired | US-22 |

`SOLD` is final. A sold seat never returns to sale, because cancelling paid orders is out of scope.

---

## 2. Hold

```mermaid
stateDiagram-v2
    [*] --> HELD: customer holds seats
    HELD --> PAYING: checkout
    HELD --> RELEASED: customer cancels
    HELD --> EXPIRED: 10 minutes pass
    PAYING --> PAYING: not paid in full yet, deadline plus 2 minutes
    PAYING --> CONFIRMED: transfers reach the total
    PAYING --> EXPIRED: not paid in full after 3 extensions
    EXPIRED --> CONFIRMED: late transfer before the show, seats free, within limit
    CONFIRMED --> [*]
    RELEASED --> [*]
    EXPIRED --> [*]
```

| From | To | Triggered by | Story |
| --- | --- | --- | --- |
| (new) | `HELD` | Customer holds seats. Expires in 10 minutes | US-10 |
| `HELD` | `PAYING` | Checkout. Deadline set to now plus 5 minutes | US-20 |
| `HELD` | `RELEASED` | Customer cancels | US-12 |
| `HELD` | `EXPIRED` | Cleanup job, after the 10-minute deadline | US-13 |
| `PAYING` | `PAYING` | Reconciliation finds no transfer yet, or only part of the total. Deadline plus 2 minutes, at most 3 times | US-22, US-23 |
| `PAYING` | `CONFIRMED` | `confirm_payment` from the webhook or reconciliation, once the transfers reach the total | US-21, US-23 |
| `PAYING` | `EXPIRED` | Not paid in full after 3 extensions | US-22, US-23 |
| `EXPIRED` | `CONFIRMED` | Late transfer before the show starts, the seats are still free and the 8-ticket limit still holds | US-22 |

Notes:

- `HELD` and `PAYING` are the active states. The partial unique index on `holds (user_id, show_id) WHERE status IN ('HELD', 'PAYING')` guarantees at most one active hold per customer per show.
- The cleanup job only touches `HELD`. Only reconciliation can expire a `PAYING` hold, because the customer may already have paid.
- The 8-ticket limit counts `HELD`, `PAYING` and `CONFIRMED` holds.

---

## 3. Order

```mermaid
stateDiagram-v2
    [*] --> PENDING: checkout
    PENDING --> PAID: transfers reach the total
    PENDING --> NEEDS_REVIEW: part paid, 3 extensions pass
    PENDING --> EXPIRED: no transfer after 3 extensions
    EXPIRED --> PAID: late transfer before the show, seats free, within limit
    EXPIRED --> NEEDS_REFUND: late transfer, show started, seats gone or over limit
    EXPIRED --> NEEDS_REVIEW: late transfer, short of the total
    NEEDS_REVIEW --> REFUNDED: admin refunds
    NEEDS_REVIEW --> RESOLVED: admin closes without refund
    NEEDS_REFUND --> REFUNDED: admin refunds
    PAID --> [*]
    REFUNDED --> [*]
    RESOLVED --> [*]
```

| From | To | Triggered by | Story |
| --- | --- | --- | --- |
| (new) | `PENDING` | Checkout, with a unique payment reference and an idempotency key | US-20 |
| `PENDING` | `PAID` | `confirm_payment`, once the transfers for the order reach its total. A surplus is flagged as `OVERPAID` on the transfer that crossed it. An admin applying an `UNMATCHED` transfer to the order goes through the same function | US-21, US-22, US-23 |
| `PENDING` | `NEEDS_REVIEW` | Reconciliation expires the order after 3 extensions with only part of the total received | US-22, US-23 |
| `PENDING` | `EXPIRED` | Reconciliation finds no transfer after 3 extensions | US-23 |
| `EXPIRED` | `PAID` | Late transfer before the show starts, the seats are still free and the 8-ticket limit still holds | US-22 |
| `EXPIRED` | `NEEDS_REFUND` | Late transfer, but the show has started, the seats are sold or the limit would be exceeded | US-22 |
| `EXPIRED` | `NEEDS_REVIEW` | Late transfer short of the order total | US-22 |
| `NEEDS_REVIEW` | `REFUNDED` | Admin marks the money as returned | US-22 |
| `NEEDS_REVIEW` | `RESOLVED` | Admin closes the case without a refund | US-22 |
| `NEEDS_REFUND` | `REFUNDED` | Admin marks the money as returned | US-22 |

The hold and the order always change together, in the same transaction:

| Hold | Order |
| --- | --- |
| `PAYING` | `PENDING` |
| `CONFIRMED` | `PAID` |
| `EXPIRED` | `EXPIRED`, `NEEDS_REVIEW` or `NEEDS_REFUND` |
| `EXPIRED` or `RELEASED` before checkout | No order |

Two kinds of transfer change no order and are flagged in `payment_events` for an admin instead:

- **Unmatched:** the payment reference matches no order.
- **Duplicate payment:** a second, separate transfer for an order that is already `PAID`, for example a customer who pays twice. The order stays `PAID`. The extra money is refunded manually.

---

## 4. Event

```mermaid
stateDiagram-v2
    [*] --> DRAFT: organizer creates
    DRAFT --> PENDING_REVIEW: organizer submits
    PENDING_REVIEW --> PUBLISHED: admin approves
    PENDING_REVIEW --> REJECTED: admin rejects
    REJECTED --> DRAFT: organizer edits
    PUBLISHED --> [*]
```

| From | To | Triggered by | Story |
| --- | --- | --- | --- |
| (new) | `DRAFT` | Organizer creates the event | US-03 |
| `DRAFT` | `PENDING_REVIEW` | Organizer submits | US-04 |
| `PENDING_REVIEW` | `PUBLISHED` | Admin approves | US-04 |
| `PENDING_REVIEW` | `REJECTED` | Admin rejects with a reason | US-04 |
| `REJECTED` | `DRAFT` | Organizer edits the event | US-04 |

Only `PUBLISHED` events are visible to customers. A show with any `PAID` order cannot be cancelled or deleted (409 `SHOW_HAS_SALES`).

---

## 5. Successful purchase

```mermaid
sequenceDiagram
    autonumber
    actor C as Customer
    participant API as EventHub API
    participant DB as PostgreSQL
    participant S as SePay
    participant W as Worker
    participant E as Email

    C->>API: POST /v1/holds with Idempotency-Key
    API->>DB: Lock user and show, check limit, insert hold HELD and hold_seats
    API->>DB: UPDATE seats to HELD WHERE status = AVAILABLE
    API-->>C: 201 hold_id, expires_at

    C->>API: POST /v1/orders with Idempotency-Key
    API->>DB: Insert order PENDING, hold to PAYING, deadline plus 5 min
    API-->>C: 201 order_id, payment QR, payment reference

    C->>S: Bank transfer by scanning the QR
    S->>API: POST /v1/payments/webhook, HMAC signed
    API->>API: Verify signature
    API->>DB: Insert payment_events, unique on SePay transaction ID

    alt First delivery of this transaction
        API->>DB: confirm_payment: hold CONFIRMED, seats SOLD, order PAID, outbox OrderPaid
        API-->>S: 200
    else Duplicate delivery
        API-->>S: 200, nothing changes
    end

    W->>DB: Take OrderPaid from outbox FOR UPDATE SKIP LOCKED
    W->>DB: Insert one ticket per row in hold_seats, add TicketsIssued to outbox, mark OrderPaid processed
    W->>DB: Take TicketsIssued from outbox FOR UPDATE SKIP LOCKED
    W->>E: Send the ticket email
    W->>DB: Mark TicketsIssued processed
```

Steps 2 and 3 run in one database transaction, so a hold never exists without its seats.

Steps 11 and 12 also run in one transaction. If the API crashes between them, nothing is saved, and SePay delivers the webhook again.

Issuing tickets and sending the email are two separate outbox events:

- Steps 15 and 16 are one transaction. If the worker dies before it commits, `OrderPaid` is picked up again, and `UNIQUE (show_id, seat_id)` on `tickets` stops any duplicate.
- Steps 17–19 handle the email. If the worker dies after sending but before step 19, the email is sent again. A duplicate email is acceptable, a missing one is not.

If both happened in one step, a crash right after marking the event processed but before sending would lose the email for good.

---

## 6. Two customers hold the same seat at the same time

```mermaid
sequenceDiagram
    actor A as Customer A
    actor B as Customer B
    participant API as EventHub API
    participant DB as PostgreSQL

    par Same moment
        A->>API: POST /v1/holds seat A12
    and
        B->>API: POST /v1/holds seat A12
    end
    API->>DB: A: UPDATE seat A12 to HELD WHERE status = AVAILABLE
    API->>DB: B: same UPDATE, waits for A's row lock
    DB-->>API: A: 1 row updated, COMMIT
    API-->>A: 201 hold created
    DB-->>API: B: re-checks the row, status is now HELD, 0 rows updated
    API->>DB: B: ROLLBACK
    API-->>B: 409 SEAT_UNAVAILABLE
```

This is the scenario the core test for US-10 repeats: 100 concurrent requests on one seat, run 50 times, with exactly 1 success each time.

---

## 7. Missing webhook (reconciliation)

```mermaid
sequenceDiagram
    participant J as Reconciliation job
    participant DB as PostgreSQL
    participant S as SePay API

    loop Every minute
        J->>DB: Read holds PAYING with deadline passed, then commit
        J->>S: Find a transfer with the order's payment reference
        alt Transfer found
            J->>DB: confirm_payment, same as the webhook
        else Not found, fewer than 3 extensions
            J->>DB: Deadline plus 2 minutes WHERE status = PAYING AND extensions < 3
        else Not found after 3 extensions
            J->>DB: Hold EXPIRED, order EXPIRED, seats AVAILABLE, WHERE status = PAYING
        end
    end
```

The job never keeps a transaction or a row lock open while it waits for SePay. Holding a lock during an external call would block the webhook for the same order until SePay answered. Instead, every write in the `alt` block is a conditional `UPDATE ... WHERE status = 'PAYING'`. If the webhook confirmed the order in the meantime, the update changes 0 rows and the job moves on.

If the SePay API fails, the job treats the run as "no transfer found". Holds keep using up their extensions and expire, instead of blocking seats for as long as SePay is down.

If a transfer arrives after this job expired the order, the webhook still reaches `confirm_payment`, which follows the late-transfer rules in US-22.
