# API

This document defines EventHub's HTTP API. It implements the [requirements](requirements.md), follows the state machines in [flows](flows.md) and reads and writes the tables in the [data model](data-model.md). Story IDs (US-xx) link each endpoint to its requirement.

FastAPI also generates an interactive OpenAPI page at `/docs`. This document is the design; `/docs` is the implementation and must match it.

---

## 1. Conventions

| Topic | Rule |
| --- | --- |
| Base path | `/api/v1`. All paths below are relative to it, except health checks |
| Format | JSON request and response bodies, `snake_case` field names. File uploads use `multipart/form-data` |
| Authentication | `Authorization: Bearer <JWT access token>`. Endpoints marked **Public** need no token |
| IDs | UUID strings (UUIDv7) |
| Money | Integers in VND, never strings or decimals. `2500000` means 2,500,000 VND |
| Time | ISO 8601 with offset. Responses use Asia/Ho_Chi_Minh (`+07:00`). Requests accept any offset |
| Pagination | `?limit=20&cursor=<opaque>`. `limit` is 1–50, default 20. Responses return `{ "items": [...], "next_cursor": "..." }`, and `next_cursor` is `null` on the last page. The cursor is opaque: clients pass it back unchanged |
| Idempotency | `POST /holds` and `POST /orders` require an `Idempotency-Key` header (1–64 characters, a new UUID per user action). Repeating a request with the same key returns the original result and creates nothing new |
| Waiting room | For shows with `queue_enabled`, `POST /holds` also requires an `Admission-Token` header (US-30, US-31) |

### 1.1 Errors

Every error uses the same body:

```json
{
  "error": {
    "code": "SEAT_UNAVAILABLE",
    "message": "Seat A-12-5 is no longer available.",
    "details": { "seat_ids": ["0193f2c1-8b7e-7c3a-9d41-5e2f8a6b1c90"] }
  }
}
```

- `code` is stable and meant for programs. Clients branch on it.
- `message` is for people and may change.
- `details` is optional and depends on the code.

| HTTP | `code` | When |
| --- | --- | --- |
| 401 | `UNAUTHENTICATED` | Missing, invalid or expired access token |
| 401 | `INVALID_CREDENTIALS` | Wrong email or password at login |
| 401 | `INVALID_SIGNATURE` | Webhook signature check failed |
| 403 | `FORBIDDEN` | Wrong role, or acting on another user's resource |
| 403 | `NOT_ADMITTED` | Show has the waiting room on and the admission token is missing or invalid |
| 404 | `NOT_FOUND` | Resource does not exist, or the caller may not see it |
| 409 | `EMAIL_TAKEN` | Email already registered |
| 409 | `SEAT_UNAVAILABLE` | A requested seat is already held or sold |
| 409 | `ACTIVE_HOLD_EXISTS` | Customer already has a `HELD` or `PAYING` hold for this show |
| 409 | `HOLD_NOT_ACTIVE` | Hold is not in a state that allows this action, for example cancelling a `PAYING` hold |
| 409 | `ORDER_ALREADY_EXISTS` | Hold already has an order created with a different idempotency key |
| 409 | `SHOW_HAS_SALES` | Show has `PAID` orders and cannot be deleted |
| 409 | `INVALID_STATE` | Transition not allowed by the state machine, for example approving a `DRAFT` event |
| 409 | `QUEUE_DISABLED` | Joining the waiting room of a show that does not use it |
| 410 | `HOLD_EXPIRED` | Hold passed its deadline |
| 422 | `VALIDATION_ERROR` | Request body or parameters are invalid. `details.fields` lists each problem |
| 422 | `PURCHASE_LIMIT_EXCEEDED` | Over the limit of 8 tickets per customer per show |
| 422 | `UNSUPPORTED_FILE` | Poster is not JPEG, PNG or WebP |
| 422 | `FILE_TOO_LARGE` | Poster is over 5 MB |
| 422 | `INVALID_RESET_TOKEN` | Password reset token is wrong, expired or already used |
| 429 | `RATE_LIMITED` | Too many requests. The `Retry-After` header gives the seconds to wait |
| 500 | `INTERNAL_ERROR` | Unexpected server error. Safe to retry with the same `Idempotency-Key` |
| 503 | `SERVICE_UNAVAILABLE` | A dependency is down, or the server is shedding load. The waiting room returns it when Redis is down |

**403 or 404:** reading another user's private resource (an order, a hold, a ticket) returns 404, so the API does not confirm that it exists. Changing a resource the caller can see but does not own (for example another organizer's published event) returns 403.

---

## 2. Endpoints at a glance

| Method | Path | Who | Story |
| --- | --- | --- | --- |
| GET | `/health/live` | Public | |
| GET | `/health/ready` | Public | |
| POST | `/auth/register` | Public | US-06 |
| POST | `/auth/token` | Public | US-06 |
| POST | `/auth/password-reset/request` | Public | US-07 |
| POST | `/auth/password-reset/confirm` | Public | US-07 |
| GET | `/me` | Any user | US-06 |
| GET | `/shows` | Public | US-01 |
| GET | `/events/{event_id}` | Public, or the owning organizer | US-02 |
| GET | `/shows/{show_id}/seats` | Public | US-02 |
| GET | `/venues` | Organizer, admin | US-03 |
| POST | `/events` | Organizer | US-03 |
| GET | `/me/events` | Organizer | US-03 |
| PATCH | `/events/{event_id}` | Owning organizer | US-03, US-04 |
| POST | `/events/{event_id}/poster` | Owning organizer | US-05 |
| POST | `/events/{event_id}/submit` | Owning organizer | US-04 |
| POST | `/events/{event_id}/shows` | Owning organizer | US-03 |
| PATCH | `/shows/{show_id}` | Owning organizer | US-03 |
| DELETE | `/shows/{show_id}` | Owning organizer | US-03 |
| PATCH | `/ticket-categories/{category_id}` | Owning organizer | US-03 |
| GET | `/shows/{show_id}/revenue` | Owning organizer, admin | US-08 |
| POST | `/check-ins` | Owning organizer | US-26 |
| POST | `/shows/{show_id}/queue` | Customer | US-30 |
| GET | `/queue/{queue_token}` | Customer | US-30, US-31 |
| POST | `/holds` | Customer | US-10, US-11 |
| GET | `/holds/{hold_id}` | Owning customer | US-10 |
| DELETE | `/holds/{hold_id}` | Owning customer | US-12 |
| POST | `/orders` | Customer | US-20 |
| GET | `/orders/{order_id}` | Owning customer | US-20, US-21 |
| GET | `/me/orders` | Customer | US-25 |
| GET | `/me/tickets` | Customer | US-25 |
| POST | `/payments/sepay/webhook` | SePay (signed) | US-21, US-22 |
| GET | `/admin/events` | Admin | US-04 |
| POST | `/admin/events/{event_id}/approve` | Admin | US-04 |
| POST | `/admin/events/{event_id}/reject` | Admin | US-04 |
| GET | `/admin/orders` | Admin | US-22 |
| POST | `/admin/orders/{order_id}/refund` | Admin | US-22 |
| POST | `/admin/orders/{order_id}/resolve` | Admin | US-22 |
| GET | `/admin/payments` | Admin | US-22 |
| POST | `/admin/payments/{payment_id}/resolve` | Admin | US-22 |
| POST | `/admin/payments/{payment_id}/apply` | Admin | US-22 |
| POST | `/admin/venues` | Admin | US-03 |
| PATCH | `/admin/users/{user_id}` | Admin | US-06 |

---

## 3. Health

Health checks live outside `/api/v1` so load balancers and Docker can call them without versioning.

| Endpoint | Checks | Response |
| --- | --- | --- |
| `GET /health/live` | The process is running. Touches no dependency | `200 { "status": "ok" }` |
| `GET /health/ready` | PostgreSQL and Redis answer within 1 second | `200` with each check, or `503` if any fails |

```json
{ "status": "ok", "checks": { "database": "ok", "redis": "ok" } }
```

---

## 4. Auth and users

### `POST /auth/register` (US-06)

Creates a customer account. Organizer and admin roles are granted by an admin, never self-assigned. The first admin is created by a seed command when the database is set up.

```json
{ "email": "lan@example.com", "password": "correct horse battery", "full_name": "Nguyễn Thị Lan" }
```

- Password: at least 10 characters.
- `201` with the user (without any password field). `409 EMAIL_TAKEN` if the email exists, compared case-insensitively.

### `POST /auth/token` (US-06)

Logs in. Uses the OAuth2 password form (`application/x-www-form-urlencoded`, fields `username` and `password`, where `username` is the email), so the **Authorize** button in `/docs` works out of the box.

```json
{ "access_token": "eyJhbGciOi...", "token_type": "bearer", "expires_in": 3600 }
```

`401 INVALID_CREDENTIALS` for a wrong email or password, with the same message for both.

### `POST /auth/password-reset/request` (US-07)

```json
{ "email": "lan@example.com" }
```

Always `202`, whether the email exists or not. If it exists, a link with a one-time token valid for 30 minutes is emailed.

### `POST /auth/password-reset/confirm` (US-07)

```json
{ "token": "x9F2...", "new_password": "a new long password" }
```

`204` on success. `422 INVALID_RESET_TOKEN` if the token is wrong, expired or used.

### `GET /me`

The current user: `id`, `email`, `full_name`, `role`.

### `PATCH /admin/users/{user_id}` (Admin)

```json
{ "role": "organizer" }
```

---

## 5. Catalog (public)

### `GET /shows` (US-01)

Lists upcoming shows of `PUBLISHED` events, one item per show, ordered by `starts_at` then `id`.

| Query | Type | Notes |
| --- | --- | --- |
| `city` | string | Exact match on the venue city |
| `from`, `to` | datetime | `starts_at` range. `from` defaults to now |
| `limit`, `cursor` | | Pagination |

```json
{
  "items": [
    {
      "show_id": "0193f2c1-7a10-7c3a-9d41-5e2f8a6b1c90",
      "starts_at": "2026-12-20T20:00:00+07:00",
      "event": { "id": "0193f2b0-...", "title": "Year-End Concert", "poster_url": "https://..." },
      "venue": { "id": "0193f2a0-...", "name": "My Dinh Stadium", "city": "Hanoi" },
      "min_price": 800000,
      "available_seats": 1240
    }
  ],
  "next_cursor": "eyJzIjoiMjAyNi0xMi0yMFQxMzowMDowMFoiLCJpIjoiMDE5M..."
}
```

Cached in Redis for `CACHE_TTL_SECONDS` (2 by default), so `available_seats` may lag by up to 2 seconds. `GET /events/{event_id}` (published events only) and `GET /shows/{show_id}/seats` are cached the same way. Seat holds always re-check PostgreSQL.

### `GET /events/{event_id}` (US-02)

An event with its shows and each show's ticket categories. Returns `404` unless the event is `PUBLISHED`, except for its own organizer.

### `GET /shows/{show_id}/seats` (US-02)

The seat map, grouped by section and row.

```json
{
  "show_id": "0193f2c1-7a10-...",
  "categories": [
    { "id": "0193f2c2-...", "name": "VIP", "price": 2500000 },
    { "id": "0193f2c3-...", "name": "Standard", "price": 800000 }
  ],
  "sections": [
    {
      "section": "A",
      "rows": [
        {
          "row_label": "1",
          "seats": [
            { "seat_id": "0193f2d0-...", "number": 1, "category_id": "0193f2c2-...", "status": "AVAILABLE" },
            { "seat_id": "0193f2d1-...", "number": 2, "category_id": "0193f2c2-...", "status": "SOLD" }
          ]
        }
      ]
    }
  ],
  "as_of": "2026-12-20T19:55:03+07:00"
}
```

Status may be up to 2 seconds old. `POST /holds` always re-checks the database.

---

## 6. Organizer

### `GET /venues`

Venues with their sections and seat counts, for choosing where a show takes place.

### `POST /events` (US-03)

```json
{ "title": "Year-End Concert", "description": "..." }
```

`201` with the event in `DRAFT`.

### `GET /me/events` (US-03)

The organizer's own events in any status, with pagination.

### `PATCH /events/{event_id}` (US-03, US-04)

Updates `title` or `description`. Allowed only in `DRAFT` or `REJECTED`. Editing a `REJECTED` event moves it back to `DRAFT`. Other states return `409 INVALID_STATE`.

### `POST /events/{event_id}/poster` (US-05)

`multipart/form-data` with one field, `file`. JPEG, PNG or WebP up to 5 MB, checked by content, not by file name. Returns `{ "poster_url": "..." }`.

### `POST /events/{event_id}/submit` (US-04)

`DRAFT → PENDING_REVIEW`. The event must have at least one show. Otherwise `409 INVALID_STATE`.

### `POST /events/{event_id}/shows` (US-03)

Creates a show, its ticket categories and one `show_seats` row per seat of the venue. Each section is assigned to one category.

```json
{
  "venue_id": "0193f2a0-...",
  "starts_at": "2026-12-20T20:00:00+07:00",
  "queue_enabled": false,
  "sale_starts_at": "2026-12-01T10:00:00+07:00",
  "categories": [
    { "name": "VIP", "price": 2500000, "sections": ["A", "B"] },
    { "name": "Standard", "price": 800000, "sections": ["C", "D", "E"] }
  ]
}
```

Every section of the venue must be assigned to exactly one category (`422 VALIDATION_ERROR` otherwise). `sale_starts_at` is optional (default `null`: on sale once published) and must be before `starts_at`. Before it, `POST /holds` returns `409 INVALID_STATE`.

### `PATCH /shows/{show_id}` and `DELETE /shows/{show_id}` (US-03)

`PATCH` updates `starts_at`, `queue_enabled` or `sale_starts_at` (`null` clears it). `DELETE` returns `204`, or `409 SHOW_HAS_SALES` if the show has any `PAID` order.

### `PATCH /ticket-categories/{category_id}` (US-03)

Updates `name` or `price`. Tickets already sold keep the price they were bought at.

### `GET /shows/{show_id}/revenue` (US-08)

Counts only `PAID` orders. Uses the price stored on each ticket.

```json
{
  "show_id": "0193f2c1-...",
  "categories": [
    { "category_id": "0193f2c2-...", "name": "VIP", "tickets_sold": 120, "revenue": 300000000 }
  ],
  "total_tickets_sold": 120,
  "total_revenue": 300000000
}
```

### `POST /check-ins` (US-26)

```json
{ "code": "q3V9x...", "show_id": "0b5c..." }
```

`show_id` is the show this gate admits. Always `200` when the ticket belongs to one of the organizer's events, so the gate app reads one field:

```json
{ "valid": true, "checked_in_at": "2026-12-20T19:31:12+07:00",
  "seat": { "section": "A", "row_label": "1", "number": 5 }, "category": "VIP" }
```

```json
{ "valid": false, "reason": "ALREADY_CHECKED_IN", "checked_in_at": "2026-12-20T19:02:40+07:00" }
```

A ticket for another show, even of the same event, is refused and stays unused:

```json
{ "valid": false, "reason": "WRONG_SHOW" }
```

`404` if no ticket has this code. `403` if the ticket belongs to another organizer's event.

---

## 7. Waiting room (phase F)

### `POST /shows/{show_id}/queue` (US-30)

Joins the queue. Calling it again returns the same number. Customers who join before `sale_starts_at` get `"number": null`: at on-sale time they are numbered in random order, ahead of everyone who joins later.

```json
{ "queue_token": "eyJhbGciOi...", "number": 15233 }
```

`409 QUEUE_DISABLED` if the show does not use the waiting room.

### `GET /queue/{queue_token}` (US-30, US-31)

```json
{ "status": "WAITING", "position": 4120, "poll_after_ms": 5000 }
```

Before on-sale time `position` is left out, since numbers are not drawn yet. `poll_after_ms` is about half the expected wait, between 1 and 10 seconds.

```json
{ "status": "ADMITTED", "admission_token": "eyJhbGciOi...", "admission_expires_at": "2026-12-20T19:10:00+07:00" }
```

Clients must wait `poll_after_ms` before polling again. Customers are admitted in number order at `QUEUE_ADMIT_PER_SECOND` per show. The admission token is valid for 10 minutes from the first `ADMITTED` poll, and only for this show and user. After that, polling returns `{ "status": "EXPIRED" }` and joining again gives a new number at the back.

`404` if the token is not the caller's, or the queue was lost (join again).

---

## 8. Booking and payment

### `POST /holds` (US-10, US-11, US-32)

Headers: `Idempotency-Key` (required), `Admission-Token` (when the show uses the waiting room).

```json
{ "show_id": "0193f2c1-7a10-...", "seat_ids": ["0193f2d0-...", "0193f2d4-..."] }
```

`201`:

```json
{
  "id": "0193f3a0-...",
  "status": "HELD",
  "show_id": "0193f2c1-7a10-...",
  "seats": [
    { "seat_id": "0193f2d0-...", "section": "A", "row_label": "1", "number": 1, "category": "VIP", "price": 2500000 },
    { "seat_id": "0193f2d4-...", "section": "A", "row_label": "1", "number": 5, "category": "VIP", "price": 2500000 }
  ],
  "estimated_total": 5000000,
  "expires_at": "2026-12-20T19:15:00+07:00"
}
```

| Case | Response |
| --- | --- |
| 1–8 seats, all from this show, no duplicates | Otherwise `422 VALIDATION_ERROR` |
| Any seat already held or sold | `409 SEAT_UNAVAILABLE`, `details.seat_ids` lists them. No seat is held |
| Customer already has an active hold for this show | `409 ACTIVE_HOLD_EXISTS`, `details.hold_id` gives it |
| Over 8 tickets including held, paying and bought | `422 PURCHASE_LIMIT_EXCEEDED`, `details.remaining` gives how many more are allowed |
| Waiting room on, no valid admission token | `403 NOT_ADMITTED` |
| Before the show's `sale_starts_at` | `409 INVALID_STATE` |
| Too many requests from this user (more than 10 per minute, any outcome) | `429 RATE_LIMITED` with `Retry-After` |
| Same `Idempotency-Key` as an earlier hold | The original `201` response |

`estimated_total` uses current prices. The amount to pay is fixed at checkout.

### `GET /holds/{hold_id}` (US-10)

The hold with its current `status` and `expires_at`.

### `DELETE /holds/{hold_id}` (US-12)

`HELD → RELEASED`, seats return to sale, `204`. `409 HOLD_NOT_ACTIVE` if the hold is `PAYING` or already finished.

### `POST /orders` (US-20)

Header: `Idempotency-Key` (required).

```json
{ "hold_id": "0193f3a0-..." }
```

`201`:

```json
{
  "id": "0193f3b2-...",
  "status": "PENDING",
  "total": 5000000,
  "amount_received": 0,
  "payment": {
    "reference": "EVH7K2P9QX",
    "amount": 5000000,
    "bank_name": "MBBank",
    "account_number": "0123456789",
    "account_name": "EVENTHUB",
    "transfer_content": "EVH7K2P9QX",
    "qr_url": "https://...",
    "expires_at": "2026-12-20T19:12:00+07:00"
  }
}
```

| Case | Response |
| --- | --- |
| Hold is `HELD` and not expired | `201`, hold moves to `PAYING`, deadline now plus 5 minutes |
| Hold expired | `410 HOLD_EXPIRED` |
| Show has already started | `409 INVALID_STATE` |
| Hold already has an order, different `Idempotency-Key` | `409 ORDER_ALREADY_EXISTS`, `details.order_id` gives it |
| Same `Idempotency-Key` as an earlier checkout | The original `201` response |

The customer transfers `amount` with exactly `transfer_content`. `qr_url` encodes both, so scanning it fills them in.

Transfers with the same reference add up. `amount` is what is still due: the total, or after a transfer that was too small, only the rest. Too little leaves the order `PENDING` until its usual deadline, so the customer can top up. Too much confirms the order and flags only the surplus for a refund (US-22).

### `GET /orders/{order_id}` (US-20, US-21)

The client polls this every few seconds after showing the QR code.

```json
{
  "id": "0193f3b2-...",
  "status": "PAID",
  "total": 5000000,
  "amount_received": 5000000,
  "paid_at": "2026-12-20T19:08:41+07:00",
  "tickets": [
    { "id": "0193f3c0-...", "code": "q3V9x...", "seat": { "section": "A", "row_label": "1", "number": 1 }, "category": "VIP", "price": 2500000 }
  ]
}
```

Tickets are created by a background worker. For a few seconds after `PAID`, `tickets` can be empty. Clients keep polling until it is not.

### `GET /me/orders` and `GET /me/tickets` (US-25)

Newest first, with pagination. `/me/tickets` returns only tickets of `PAID` orders, each with its show, seat and `code` for the QR code.

---

## 9. SePay webhook

### `POST /payments/sepay/webhook` (US-21, US-22)

Called by SePay when money arrives in the linked bank account. Not called by clients.

**Verification.** The request is signed with HMAC-SHA256 using a secret from the environment. The signature is checked over the raw request bytes, before parsing JSON. Requests with a timestamp older than 5 minutes are rejected to stop replays. A failed check returns `401 INVALID_SIGNATURE` and changes nothing. Exact header and field names follow SePay's webhook documentation and are confirmed in their sandbox before going live.

**Fields used.** SePay's transaction ID (stored as `provider_transaction_id`), the transfer direction (only incoming money is processed), the amount, the receiving account, and the transfer content (where the payment reference is found, even when split by spaces or dashes). Money into any account other than `BANK_ACCOUNT_NUMBER` is ignored with `200`. The number is compared with both `accountNumber` and `subAccount`, because BIDV personal accounts report transfers only through a virtual account, whose number SePay sends in `subAccount`.

**Processing**, in one transaction:

1. Insert into `payment_events`. A duplicate transaction ID does nothing.
2. Find the order by the payment reference in the transfer content.
3. Apply the rules from US-21 and US-22 through `confirm_payment`, and record the `outcome`.

**Response.** `200` with `{ "success": true }` whenever the event was stored, including duplicates, unmatched references and flagged payments. Returning an error for those would only make SePay retry something already handled. A `5xx` is returned only when processing itself fails, so SePay retries later.

---

## 10. Admin

| Endpoint | Purpose |
| --- | --- |
| `GET /admin/events?status=PENDING_REVIEW` | Review queue, oldest first |
| `POST /admin/events/{event_id}/approve` | `PENDING_REVIEW → PUBLISHED` |
| `POST /admin/events/{event_id}/reject` | `PENDING_REVIEW → REJECTED`. Body `{ "reason": "..." }`, required |
| `GET /admin/orders?status=NEEDS_REVIEW` | Flagged orders. `status` also accepts `NEEDS_REFUND`. Each order carries `amount_received`, which is what a refund returns: the sum of its transfers, except `DUPLICATE_PAYMENT` ones, which are flagged and refunded on their own |
| `POST /admin/orders/{order_id}/refund` | `NEEDS_REVIEW` or `NEEDS_REFUND → REFUNDED`. Body `{ "note": "..." }` |
| `POST /admin/orders/{order_id}/resolve` | `NEEDS_REVIEW → RESOLVED`. Body `{ "note": "..." }` |
| `GET /admin/payments?flagged=true` | Unresolved `UNMATCHED`, `DUPLICATE_PAYMENT` and `OVERPAID` payments. Each carries `refund_amount`: the whole transfer, or for `OVERPAID` only the surplus over the order total |
| `POST /admin/payments/{payment_id}/resolve` | Marks a flagged payment as handled. Body `{ "note": "..." }` |
| `POST /admin/payments/{payment_id}/apply` | Applies an unresolved `UNMATCHED` payment to the order the admin identified, for a customer who mistyped the reference. Body `{ "order_id": "...", "note": "..." }`. Processed exactly like a webhook for that order, and the new `outcome` is returned. `409 INVALID_STATE` if the payment is not an unresolved `UNMATCHED` one |
| `POST /admin/venues` | Creates a venue and its seat map |
| `PATCH /admin/users/{user_id}` | Changes a user's role |

Any transition not allowed by the state machines returns `409 INVALID_STATE`.

`POST /admin/venues` body:

```json
{
  "name": "My Dinh Stadium",
  "city": "Hanoi",
  "address": "...",
  "sections": [
    { "section": "A", "rows": [ { "row_label": "1", "seats": 20 }, { "row_label": "2", "seats": 22 } ] }
  ]
}
```

---

## 11. Implementation notes for FastAPI

- One `APIRouter` per module (`auth`, `catalog`, `booking`, `payments`, `ticketing`, `admin`), each mounted under `/api/v1`.
- Role checks are dependencies: `get_current_user`, then `require_role("organizer")`. Ownership is checked in the service layer, which also decides between 403 and 404.
- One exception handler turns domain errors into the error body in section 1.1, and another reformats FastAPI's own validation errors into `VALIDATION_ERROR`.
- The webhook route reads `await request.body()` for the signature check before parsing, because parsing and re-serializing JSON changes the bytes.