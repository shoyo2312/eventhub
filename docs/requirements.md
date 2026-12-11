# Requirements

This document defines what EventHub builds. It is a scaled-down version of the [reference design at CTicket scale](reference-design-cticket.md): the same core flow, sized for one developer and one VPS.

Fixed business rules used throughout:

| Rule | Value |
| --- | --- |
| Seat hold while selecting | 10 minutes (`HELD`) |
| Extra time to pay after checkout starts | 5 minutes (`PAYING`) |
| Ticket limit | 8 tickets per user per show (held + paying + bought) |
| Active holds | 1 per user per show (`HELD` or `PAYING`) |
| Payment gateway | SePay (QR bank transfer) |
| Currency | VND, stored as integers |
| Time | Stored in UTC, shown in Asia/Ho_Chi_Minh |

---

## 1. Actors

| Actor | Description |
| --- | --- |
| Customer | Browses events, buys tickets, views their tickets |
| Organizer | Creates events and shows, scans tickets at the gate for their own events |
| Admin | Approves events, views revenue, resolves payment issues |
| Payment gateway | SePay. Sends a webhook when a bank transfer arrives |
| System | Background jobs: hold cleanup, payment reconciliation, ticket issuance |

---

## 2. User stories

Stories in phases C and D are the core features and have detailed acceptance criteria. Each criterion becomes at least one automated test. Phase B stories are basic features and only need to work correctly.

### Phase B: Foundation

**US-01: Browse events**
As a customer, I want to browse published events so that I can find a show to attend.
- Only events with status `PUBLISHED` are listed.
- Each result is one show, with its event title and venue. An event with three shows appears three times, so the date filter and sorting work per night.
- Supports filtering by city and by date range.
- Uses cursor pagination (`limit` up to 50, response includes `next_cursor`).

**US-02: View event details and seat map**
As a customer, I want to see an event's shows, ticket categories and available seats so that I can choose where to sit.
- Returns each show with its ticket categories and prices.
- The seat map shows each seat as `AVAILABLE`, `HELD` or `SOLD`.

**US-03: Create an event**
As an organizer, I want to create an event with its shows, venue, ticket categories and seats so that I can sell tickets.
- A new event starts as `DRAFT` and is not visible to customers.
- The organizer can edit only their own events (403 otherwise).
- Seats are generated from the venue's seat map, each assigned to a ticket category.
- A show that has any `PAID` order cannot be cancelled or deleted (409 `SHOW_HAS_SALES`).

**US-04: Submit and approve an event**
As an organizer, I want to submit my event for review, and as an admin, I want to approve or reject it, so that only checked events go on sale.
- `DRAFT → PENDING_REVIEW → PUBLISHED`, or `PENDING_REVIEW → REJECTED` with a reason.
- Only admins can approve or reject.
- A rejected event can be edited by its organizer, which moves it back to `DRAFT`.

**US-05: Upload an event poster**
As an organizer, I want to upload a poster for my event so that customers can recognize it.
- Accepts JPEG, PNG or WebP up to 5 MB. Other files return 422.
- Stored in MinIO or local storage, never in the database.

**US-06: Register and log in**
As a user, I want to create an account and log in so that I can buy tickets.
- Email must be unique (409 if already registered).
- Passwords are hashed, never stored in plain text.
- Login returns a JWT access token. Roles: customer, organizer, admin.

**US-07: Reset password**
As a user, I want to reset my password by email so that I can recover my account.
- The reset link expires after 30 minutes and works only once.
- The response is the same whether or not the email exists, so accounts cannot be discovered.

**US-08: View revenue**
As an admin or organizer, I want to see tickets sold and revenue per show and ticket category so that I can track sales.
- Organizers see only their own events. Admins see all.
- Counts only orders with status `PAID`.

### Phase C: Concurrent booking (core feature 1)

**US-10: Hold seats**
As a customer, I want to hold the seats I picked while I check out so that nobody else can buy them.
- Holding available seats creates a hold with status `HELD` that expires in 10 minutes.
- A customer can have only one active hold (`HELD` or `PAYING`) per show. A second hold request returns 409 `ACTIVE_HOLD_EXISTS`. To change seats, the customer releases the current hold first (US-12).
- If any requested seat is already held or sold, the whole request fails with 409 `SEAT_UNAVAILABLE` and no seat is held.
- When N requests try to hold the same seat at the same time, exactly 1 succeeds and N − 1 get 409.
- Sending the same request again with the same `Idempotency-Key` returns the original hold instead of creating a new one.

**US-11: Enforce the ticket limit**
As the organizer, I want each customer limited to 8 tickets per show so that tickets are spread fairly.
- The limit counts seats in holds that are `HELD`, `PAYING` or `CONFIRMED`.
- A request that would go over 8 returns 422 `PURCHASE_LIMIT_EXCEEDED` and holds nothing.
- Two requests from the same customer at the same time (for example, two browser tabs) cannot together exceed 8.

**US-12: Release a hold**
As a customer, I want to cancel my hold so that I can pick different seats.
- Cancelling sets the hold to `RELEASED` and the seats back to `AVAILABLE`.
- A customer can cancel only their own holds. Another customer's hold returns 404, so its existence is not revealed.
- A hold that is already `PAYING` cannot be cancelled (409).

**US-13: Release expired holds automatically**
As the system, I want expired holds released automatically so that unpaid seats return to sale.
- A hold still `HELD` after its expiry becomes `EXPIRED`, and its seats become `AVAILABLE`.
- Seats are released within 60 seconds of expiry.
- Holds in `PAYING` are never released by this job (see US-23).

### Phase D: Payment (core feature 2)

**US-20: Check out**
As a customer, I want to pay for my held seats so that I get my tickets.
- Checking out creates an order with status `PENDING`, moves the hold to `PAYING`, and sets its deadline to 5 minutes from now, replacing whatever was left of the 10-minute hold.
- The order total is the sum of the current prices of the held seats' categories. Each ticket later keeps the price that was paid.
- The response includes a SePay payment QR code with the amount and a unique payment reference in the transfer content.
- Checking out an expired hold returns 410 `HOLD_EXPIRED`.
- Sending the same checkout again with the same `Idempotency-Key` returns the same order. A second order is never created.

**US-21: Confirm payment from the gateway**
As the system, I want to confirm an order when the payment gateway reports the transfer so that the customer gets their tickets.
- The SePay webhook signature (HMAC-SHA256) is verified. An invalid signature returns 401 and changes nothing.
- The order is matched by the payment reference in the transfer content.
- On a valid payment, in one transaction: hold → `CONFIRMED`, seats → `SOLD`, order → `PAID`, and an `OrderPaid` event is written to the outbox.
- Every webhook is stored in `payment_events` before processing.
- The same webhook delivered 20 times results in exactly 1 paid order. Repeats return 200 and change nothing.
- Webhooks arriving out of order or hours late still produce the correct final state.

**US-22: Handle wrong or late transfers**
As an admin, I want unusual payments flagged so that no customer loses money silently.
- Transfers with the same payment reference add up. While they are short of the total, the order stays `PENDING` and the seats stay held until the usual deadline, so the customer can send the rest. The deadline is never extended for a partial transfer.
- If the order is still short when it expires, it becomes `NEEDS_REVIEW` and the seats return to sale. A late transfer short of the total also makes the order `NEEDS_REVIEW`.
- If the transfers exceed the total, the order is confirmed and only the surplus is flagged for refund.
- If a transfer arrives after the hold expired, and the seats are still available and the customer is still within the 8-ticket limit, the order is confirmed. The seats to sell are the ones the hold originally asked for.
- If a transfer arrives after the hold expired, and the show has started, the seats were sold to someone else or confirming would exceed the 8-ticket limit, the order becomes `NEEDS_REFUND`.
- If the payment reference matches no order, the payment is stored and flagged for review.
- If a second, separate transfer arrives for an order that is already `PAID`, the order stays `PAID` and the extra payment is flagged for refund.
- Admins can list flagged orders and flagged payments, and mark each one as refunded or resolved.
- An admin who identifies the order of an unmatched payment (a mistyped reference) can apply it to that order. It is then processed as if the reference had matched.

**US-23: Reconcile missing webhooks**
As the system, I want to check with the gateway when a webhook never arrives so that paid orders are not lost.
- A job runs every minute over holds still `PAYING` after their deadline and asks the SePay transactions API for a transfer with the order's payment reference.
- Transfer found: confirm the order exactly as in US-21.
- No transfer found: extend the deadline by 2 minutes, at most 3 times, because bank transfers can arrive late.
- Still no transfer after 3 extensions: the hold becomes `EXPIRED` and the seats become `AVAILABLE`. A transfer that arrives after this is handled by US-22.
- If the SePay API fails, the job treats it as no transfer found, so seats are never held for as long as SePay is down.

**US-24: Issue tickets**
As a customer, I want my tickets with QR codes by email after paying so that I can enter the venue.
- A worker reads `OrderPaid` events from the outbox and creates one ticket per seat.
- Each ticket has a random, unguessable code used for its QR code.
- The ticket email is sent in the background as a separate step and retried on failure. A crash can cause it to be sent twice, but never lost.
- If the worker is killed right after payment and restarted, every paid order still gets its tickets, and no ticket is created twice.

**US-25: View my tickets**
As a customer, I want to see all my tickets so that I can show them at the gate even without the email.
- Lists tickets for orders with status `PAID`, newest first, with cursor pagination.
- Customers see only their own tickets.

**US-26: Check in at the gate**
As an organizer, I want to scan a ticket's QR code so that only valid tickets get in.
- A valid, unused ticket returns `valid: true` with seat and category, and records the check-in time.
- A ticket already scanned returns `valid: false` with the first check-in time.
- The gate sends the show it admits. A ticket for another show, even of the same event, returns `valid: false` with `WRONG_SHOW` and stays unused.
- When the same ticket is scanned at two gates at the same time, exactly one scan succeeds.
- Organizers can scan only tickets for their own events.

### Phase F: Flash-sale traffic (core feature 3)

**US-30: Join the waiting room**
As a customer, I want to join a queue when a popular show goes on sale so that I get a fair chance to buy.
- Shows can have the waiting room turned on. When it is on, holding seats requires an admission token (403 `NOT_ADMITTED` otherwise).
- Joining returns a queue number. Joining again returns the same number.
- Customers who join before on-sale time are put in random order at on-sale time. Later customers are queued in arrival order.
- Checking queue status returns the position and a `poll_after_ms` value that controls how often the client polls.

**US-31: Get admitted to buy**
As a customer, I want to be let in when it is my turn so that I can hold seats.
- The system admits customers at a fixed rate that the database can handle.
- When admitted, the customer receives an admission token valid for 10 minutes for that show only.

**US-32: Limit request rates**
As the system, I want to limit how often each user can call sensitive endpoints so that bots cannot flood the booking flow.
- Seat hold requests are limited per user (for example, 10 per minute).
- Over the limit returns 429 `RATE_LIMITED` with a `Retry-After` header.

---

## 3. Non-functional requirements

| Area | Requirement | EventHub target | CTicket scale (reference) |
| --- | --- | --- | --- |
| Correctness | Double-sold seats | 0 across 50 runs of 100 concurrent requests on one seat | 0 |
| Correctness | Paid orders after a webhook is replayed 20 times | Exactly 1 | Exactly 1 |
| Correctness | Paid orders lost when the worker is killed mid-payment | 0 | 0 |
| Correctness | Dropped webhooks recovered by reconciliation | 50 out of 50 | All |
| Timeliness | Delay before expired seats are released | Under 60 seconds | A few seconds |
| Performance | Latency and errors during a simulated on-sale (k6) | p95 under 500 ms, error rate under 1% | p99 about 200 ms for holds |
| Scale | Concurrent users sustained | At least 1,000 | 300,000 in the waiting room |
| Performance | Cache hit ratio for event pages during load tests | At least 90% | Most reads served from CDN or cache |
| Freshness | Seat map staleness | Up to 2 seconds. Holds always re-check the database | 1–2 seconds |
| Quality | Test coverage of booking and payment modules | At least 85% | n/a |
| Delivery | Time from push to production | Under 10 minutes | n/a |
| Recovery | RPO (data that can be lost) | Up to 24 hours (daily backups) | 0 |
| Recovery | RTO (time to recover) | Measured and recorded | About 30 seconds |
| Retention | `payment_events`, holds and orders | Kept indefinitely, no cleanup job | Partitioned and archived by time |
| Security | Passwords | Hashed | Hashed |
| Security | Payment data | No card data stored. Only gateway transaction IDs | Same |
| Security | Webhooks | Signature verified, secrets in environment variables | Same |

Every target is measured with a script or test kept in the repo. Results go in the Evidence section of the README, along with the CPU and RAM of the machine used.

---

## 4. Out of scope

- General admission (standing) tickets without seat numbers
- Automatic refunds through the gateway (refunds are marked manually by an admin)
- Customers choosing to cancel a paid order
- Organizers cancelling a show after tickets are sold
- Automatic seat assignment
- Sale phases, REAL FAN verification and geo filtering
- Multiple real payment gateways at once
- Offline check-in
- Refresh tokens, social login, 2FA, session management
- Discount codes, ticket transfer, CSV export, organizer payouts
- CAPTCHA, Elasticsearch, real-time seat maps over WebSocket, feature flags
- Legal compliance such as e-invoices

---

## 5. Decisions

| # | Question | Decision | Reason |
| --- | --- | --- | --- |
| 1 | Can an organizer cancel a show after tickets are sold? | No. A show with any `PAID` order returns 409 `SHOW_HAS_SALES` | Cancelling a sold show requires mass refunds, which is a separate feature |
| 2 | One active hold per customer per show, or several? | One. Enforced in the database with a partial unique index on `holds (user_id, show_id) WHERE status IN ('HELD', 'PAYING')` | Simpler booking flow, and the database blocks the case even if the code has a bug |
| 3 | How long are `payment_events` and expired holds kept? | Kept indefinitely, no cleanup job for now | They are the audit trail, and demo data stays small |
| 4 | Which payment gateway? | SePay | Has a separate sandbox for development and tests, and a stable free plan of 50 transactions per month |
| 5 | Where does the on-sale time of US-30 come from? | A nullable `shows.sale_starts_at`, set by the organizer. NULL means on sale once published | Publishing happens at an admin's approval time, which organizers cannot announce in advance |
| 6 | What happens when an admission runs out? | Polling returns `EXPIRED`. Joining again gives a new number at the back of the queue | Otherwise an admitted customer could renew their window forever |
| 7 | What if Redis is down? | Caches and rate limits are skipped, the waiting room returns 503 | Seats are always decided by PostgreSQL, so Redis only protects capacity, never correctness |