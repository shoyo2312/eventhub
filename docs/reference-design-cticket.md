# Reference Design: A CTicket-Scale Ticketing Platform

[Tiếng Việt](reference-design-cticket.vi.md)

This document designs a concert ticketing platform at the scale of CTicket, Vietnam's largest platform for high-demand shows, following a 5-step system design framework. EventHub implements a scaled-down version of this design. See the [README](../README.md) for what EventHub actually builds.

| This design (CTicket scale) | EventHub |
| --- | --- |
| 4 services on Kubernetes | One FastAPI app with `catalog`, `queue`, `booking` and `ticketing` modules |
| Outbox pushed to Kafka | A worker reads the outbox table directly with `FOR UPDATE SKIP LOCKED` |
| Multi-AZ, Patroni, PgBouncer, CDN, WAF, regional DR | One VPS, Docker Compose, daily backups |
| Redis ticket-number queue | Same design, built in a later phase |
| REAL FAN, sale phases, geo filtering | Out of scope |
| Offline check-in, multiple payment gateways | Out of scope |
| 300k concurrent users, 30k–60k read RPS | At least 1,000 concurrent users, p95 under 500 ms, measured with k6 |

---

## 1. Context: what is CTicket?

CTicket.vn is a Vietnamese online ticketing platform operated by Cresta Joint Stock Company, headquartered at Riverbank Place, Ho Chi Minh City. Press releases describe it as "powered by Cake by VPBank". CTicket has sold tickets for major shows, including G-Dragon's 2025 tour in Hanoi, Daesung, Tempest, Kim Jae Joong, BIGBANG at My Dinh Stadium and the T1 fan meeting. ([CTicket](https://cticket.vn/dispute-resolution-12Jun.pdf))

---

## 2. Functional requirements

### 2.1 Core use cases

- **Browse events, seat maps and ticket categories.** eSports events add their own ticket types: per match, per day, per round and full-tournament passes, with separate Team Zones and Fan Zones. ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- **Join the waiting room and virtual queue at on-sale time.** Users are placed in a queue and given a number. ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- **Verify buyers and block bots.** This is CTicket's main differentiator:
    - REAL FAN replaces a standard CAPTCHA with multiple-choice questions about the artist. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html))
    - A geo filter blocks some IP addresses and VPN connections. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html))
    - Verification happens inside the purchase flow, not after tickets have already been resold. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html))
- **Select seats, hold them and pay.** Seats are managed centrally in real time so two people cannot book the same seat. Buyers can pay with e-wallets and QR, credit cards or international cards. ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- **Receive e-tickets and check in.** Tickets are sent by email. Attendees check in with a QR code, with real-time crowd routing to avoid congestion at the gates. ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- **Organizer use case: configure sales rules per event.** Organizers can verify an artist's fans, recognize customers from a partner's ecosystem, or prioritize buyers by region. They also split sales into phases. BIGBANG had three: a V.I.P Membership presale that sold out in under 2 hours, a VPBank Mastercard presale that sold out in under 4 hours, and a general sale that sold out in about 90 minutes. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html))

### 2.2 Out of scope

CTicket does not appear to run an official resale marketplace. Its approach is to stop scalpers at the point of purchase. The following are therefore out of scope:

- Resale marketplace or ticket transfers
- Dynamic pricing
- Personalized event recommendations
- Gate scanning hardware
- Complex refunds and dispute resolution
- Detailed event creation tools for organizers

The focus is the flow **queue → verification → seat hold → payment → ticket issuance**.

### 2.3 Users and platforms

- **Buyers (fans):** mostly in Vietnam. For BIGBANG, nearly 90% of successful buyers were in Vietnam, with the rest from nearly 20 other countries and territories. eSports fans are mostly Gen Z, so the interface keeps the number of steps to a minimum. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html), [Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- **Organizers:** configure sale phases and sales rules.
- **Bank partners:** for example VPBank and Cake, for card-based presales.
- **Gate staff:** work at the venue.
- **Platforms:** web and mobile app. A Cake promotion applies to ticket purchases on CTicket through both the app and the website. ([Cake](https://cake.vn/uu-dai/doi-tac-uu-dai/cham-cake-2in1-san-ve-cticket-hoan-den-200k))

---

## 3. Non-functional requirements

CTicket does not publish DAU, MAU or RPS. The figures below combine published numbers with my own back-of-envelope estimates.

**Published figures:**

- T1 fan meeting: more than 300,000 people in the waiting room at on-sale time. Selecting tickets and paying took about 1 minute on average. ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- BIGBANG: more than 150,000 people queued at peak. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html))
- Show size: CTicket says it has handled shows of up to 40,000 attendees and that its sales portal can auto-scale. ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))

| Question | Estimate or proposal |
| --- | --- |
| **DAU/MAU** | Normal days: tens of thousands DAU, a few hundred thousand MAU (estimate). On-sale day for a major show: **150k–300k concurrent users** within minutes. Traffic is spiky, not steady. |
| **RPS** | 300k people in the waiting room, each polling queue status every 5–10 seconds → **about 30k–60k read RPS**, not counting page loads and static assets. Behind the queue: 40k tickets, about 2 tickets per order → about 20k orders in 1–2 hours → **only about 10–200 write RPS** (seat holds, orders). |
| **Read/write ratio** | Heavily read-skewed at peak, about **100:1 to 1000:1** (seat maps, queue status, ticket availability). Writes are few but need **strong consistency** so no two people hold the same seat. |
| **Latency** | Event pages and queue status: **under 100 ms**, served from CDN or cache. Seat holds and order creation: **p99 around 200 ms**, because correctness matters more than speed. Payment depends on the gateway (several seconds), so it runs asynchronously with a timeout that releases seats. |
| **Acceptable downtime** | During an on-sale window: **close to zero**, target ≥ 99.99%, because a few minutes of outage becomes a PR crisis. Outside on-sale windows: 99.9% is enough. On-sale times are known in advance, so maintenance and scale-up can be scheduled around them. During incidents, favor **consistency (CP)** for ticket inventory and **availability (AP)** for browsing. |

**Payment security:** CTicket does not store card data. It keeps only encrypted tokens issued by its payment gateway partners. For domestic cards it stores only the order ID, transaction ID and bank name. This keeps the system out of most PCI-DSS scope. ([CTicket](https://cticket.vn/payment-privacy_sep25.pdf))

Note: most published figures come from CTicket press releases and have not been independently verified. DAU/MAU, RPS and latency are my own estimates.

---

## 4. Core data and APIs

PostgreSQL as the primary database and Redis as the cache is a sound choice. One refinement: Redis does more than caching. It also runs the virtual queue, rate limiting and fast inventory counters. PostgreSQL remains the source of truth for tickets and seats.

### 4.1 Database choice

**Why PostgreSQL as the primary database**

- **The domain needs ACID.** Seats, orders, payments and tickets must be fully consistent, because selling a seat twice is a serious incident. Postgres has transactions, `UNIQUE` constraints, row locks, and atomic `UPDATE ... WHERE status = 'AVAILABLE'` statements.
- **Write volume is small.** Writes are only about 10–200 RPS because the queue limits how many people can buy at once. A single Postgres primary handles thousands of transactions per second, so a distributed write-scalable database is unnecessary.
- **The data is clearly relational.** Event → show → section → seat → order → ticket. Organizers also need reports (revenue, check-in counts), which SQL handles well.
- **`JSONB` stores flexible per-event sales rules** (REAL FAN, card BIN, regional limits) without schema changes.
- **Partial indexes and partitioning** keep queries on seat and ticket tables fast as data grows.

**Redis handles four jobs**

| Role | How |
| --- | --- |
| Virtual queue | `INCR queue:{show}:seq` assigns a number when a user joins. An admission worker increments `queue:{show}:serving` at the rate the system can absorb. Users who join before on-sale time are collected in a set and shuffled at on-sale time before they get numbers. |
| Read cache | Event pages, seat maps, availability (bitmap or hash per section). Absorbs 30k–60k read RPS instead of Postgres. |
| Rate limiting and bot defense | Token buckets per user, IP and device. Counts wrong REAL FAN answers. |
| Pre-check counter for general admission (GA) tickets | `DECRBY` rejects requests early once tickets run out. Postgres still confirms every purchase. |

**Safety rule:** if Redis loses data, only the experience degrades (users lose their queue position, caches reload). Tickets are never double-sold, because every seat hold and order confirmation goes through Postgres.

**Alternatives considered**

| Option | Why not |
| --- | --- |
| MySQL | Nearly equivalent, and MySQL 8 also has `SKIP LOCKED`. Postgres wins on `JSONB`, partial indexes and stronger constraints. This is a close call, not a wrong one. |
| DynamoDB or Cassandra | Built for very high write volume, which this system does not have. Multi-row transactions (seat hold + order) and reporting are much harder. Cassandra is not strongly consistent by default. |
| CockroachDB or Spanner | Suited to distributed multi-region SQL. With about 90% of users in Vietnam, this adds write latency and cost for no benefit. |
| MongoDB | The data is tightly relational and needs transactions, so there is no advantage. |

**Trade-offs to state explicitly**

- A single Postgres primary is the only write bottleneck. This is acceptable because the queue caps the load. Multi-AZ high availability (Patroni or RDS Multi-AZ) is needed to reach near-zero downtime during on-sales.
- **Connection pooling (PgBouncer) is mandatory**, because every Postgres connection is expensive. The queue also keeps concurrent connections at a reasonable level.
- Read replicas serve browsing, which tolerates replication lag. The checkout screen and a user's own ticket status must read from the primary.
- GA tickets have a single inventory counter row that many requests contend for (hot row). Two fixes: split the counter into N bucket rows, or reject early in Redis and let Postgres confirm.

Supporting components: Kafka or SQS for ticket issuance, email and asynchronous webhook processing; S3 for images and PDF tickets.

### 4.2 Data model

```text
users             (id PK, phone UNIQUE, email UNIQUE, country, created_at)
organizers        (id PK, name)
venues            (id PK, name, city)
seats             (id PK, venue_id FK, section, row, number)   -- fixed seat map of a venue
events            (id PK, organizer_id FK, title, status, starts_at)
shows             (id PK, event_id FK, venue_id FK, starts_at) -- one event, many nights
ticket_categories (id PK, show_id FK, name, price, is_seated, total_qty)
sale_phases       (id PK, show_id FK, name, starts_at, ends_at,
                   max_per_user, rules JSONB)                  -- membership, card BIN, geo, REAL FAN
show_seats        (show_id FK, seat_id FK, category_id FK,
                   status,                                     -- AVAILABLE | HELD | SOLD
                   hold_id FK NULL,                            -- hold expiry lives in holds.expires_at
                   PRIMARY KEY (show_id, seat_id))
holds             (id PK, user_id FK, show_id FK, phase_id FK, qty, expires_at,
                   status)                                     -- HELD | PAYING | CONFIRMED | EXPIRED | RELEASED
hold_seats        (hold_id FK, show_id, seat_id,
                   PRIMARY KEY (hold_id, seat_id))             -- seats a hold asked for, never changed
orders            (id PK, user_id FK, show_id FK, hold_id FK UNIQUE,
                   status, total, idempotency_key UNIQUE, created_at)
payments          (id PK, order_id FK, gateway, gateway_txn_id UNIQUE,
                   status, amount, created_at)                 -- tokens and transaction IDs only, never card numbers
tickets           (id PK, order_id FK, show_id FK, seat_id FK NULL, category_id FK,
                   qr_code UNIQUE, checked_in_at NULL,
                   UNIQUE (show_id, seat_id))                  -- blocks double-selling at the database level
```

Note: `UNIQUE (show_id, seat_id)` on `tickets` still allows many GA tickets with `seat_id = NULL`, because PostgreSQL treats NULL values as distinct by default. This is intentional: GA tickets have no seat, so they are not deduplicated here. GA inventory is controlled by the counter.

`hold_seats` records which seats each hold asked for. `show_seats.hold_id` is cleared when a hold expires, so without this table a payment that arrives after expiry could not tell which seats to sell.

**Key indexes**

- `show_seats (show_id, status) WHERE status = 'AVAILABLE'`: partial index for building the available-seat map.
- `holds (user_id, show_id) WHERE status IN ('HELD', 'PAYING', 'CONFIRMED')`: counts how many tickets each user has held and bought, to enforce the limit of 8 tickets per night. Counting must use `holds`, not `orders`, because held seats also count toward the limit.
- `holds (expires_at) WHERE status = 'HELD'`: for the job that releases expired holds. Holds in `PAYING` are not in this index, so the job never touches them.
- `tickets (order_id)` and `tickets (qr_code)`.
- Partition `orders` and `tickets` by `show_id` or by month as data grows.

**Strongly consistent vs eventually consistent data**

| Strongly consistent (Postgres primary) | Eventually consistent (cache or replica) |
| --- | --- |
| `show_seats` status and GA inventory | Event list and detail pages |
| `orders` and `payments` (with idempotency) | Displayed seat map (1–2 seconds of lag is fine) |
| The limit of 8 tickets per user per night, plus any per-phase limit | Queue position |
| `tickets.checked_in_at` (each QR scans only once) | Organizer statistics and reports |

**Four core operations**

```sql
-- 1. Hold seats: runs in ONE transaction
BEGIN;

-- Lock on the (user, show) pair so two tabs of the same user cannot both exceed the limit
SELECT pg_advisory_xact_lock(hashtextextended($user_id || ':' || $show_id, 0));

-- Count seats this user is holding, paying for or has bought for this show
SELECT COALESCE(SUM(qty), 0) AS used
FROM holds
WHERE user_id = $user_id AND show_id = $show_id
  AND status IN ('HELD', 'PAYING', 'CONFIRMED');
-- used + requested seats > 8 → ROLLBACK, return 422 PURCHASE_LIMIT_EXCEEDED
-- If sale_phases.max_per_user is lower than 8, also check it per phase_id the same way

INSERT INTO holds (user_id, show_id, phase_id, qty, expires_at, status)
VALUES ($user_id, $show_id, $phase_id, $qty, now() + interval '10 minutes', 'HELD')
RETURNING id;

-- Conditional UPDATE: atomic, no race condition
UPDATE show_seats
SET status = 'HELD', hold_id = $hold_id
WHERE show_id = $show_id AND seat_id = ANY($seat_ids) AND status = 'AVAILABLE';
-- Fewer rows updated than seats requested → ROLLBACK, return 409 SEAT_UNAVAILABLE

COMMIT;

-- 2. Move to payment: when the order is created and the user is sent to the gateway
UPDATE holds
SET status = 'PAYING', expires_at = now() + interval '5 minutes'
WHERE id = $hold_id AND user_id = $user_id
  AND status = 'HELD' AND expires_at > now();
-- 0 rows → the hold has expired, return 410 HOLD_EXPIRED

-- 3. Cleanup job: releases only expired HELD holds, never PAYING
WITH expired AS (
  UPDATE holds SET status = 'EXPIRED'
  WHERE status = 'HELD' AND expires_at < now()
  RETURNING id
)
UPDATE show_seats SET status = 'AVAILABLE', hold_id = NULL
WHERE hold_id IN (SELECT id FROM expired);

-- 4. Check-in: each QR code works only once
UPDATE tickets SET checked_in_at = now()
WHERE qr_code = $qr AND checked_in_at IS NULL;
-- 0 rows → ticket does not exist or was already scanned, return valid: false
```

### 4.3 API design

REST, versioned in the URL (`/v1`), authenticated with JWT. Purchase-flow endpoints also require an `Admission-Token`, issued when the user leaves the queue.

```text
GET    /v1/events?city=HN&cursor=abc&limit=20        → { items[], next_cursor }
GET    /v1/shows/{showId}/seatmap                    → { sections[], availability }   (cached in Redis/CDN)

POST   /v1/shows/{showId}/queue                      → { queue_token }
GET    /v1/queue/{queueToken}                        → { position, status: WAITING|ADMITTED,
                                                         admission_token?, poll_after_ms }

POST   /v1/shows/{showId}/verify                     (REAL FAN, membership code, card BIN)
       { answers[], membership_code? }               → { verified: true }

POST   /v1/holds              Headers: Admission-Token, Idempotency-Key
       { show_id, seat_ids[] } | { category_id, qty } → { hold_id, expires_at }
DELETE /v1/holds/{holdId}                            → 204   (user deselects, hold becomes RELEASED, seats freed)

POST   /v1/orders             Headers: Idempotency-Key
       { hold_id, payment_method }                   → { order_id, payment_url, status: PENDING }

POST   /v1/payments/webhook   (called by the gateway, HMAC signature verified)
GET    /v1/orders/{orderId}                          → { status, tickets[] }
GET    /v1/me/tickets?cursor=…                       → { items[], next_cursor }

POST   /v1/checkin            (gate staff app) { qr_code } → { valid, seat, category }
```

**Pagination:** cursor-based (keyset on `(starts_at, id)`) instead of offset, because offset is slow and can skip or duplicate items when data changes.

**Errors:** one shared format, `{ "error": { "code": "SEAT_UNAVAILABLE", "message": "...", "details": {...} } }`.

| HTTP | code | When |
| --- | --- | --- |
| 403 | `NOT_ADMITTED`, `GEO_BLOCKED`, `NOT_VERIFIED` | Not through the queue, IP or VPN blocked, fan verification missing |
| 409 | `SEAT_UNAVAILABLE` | Seat already held or sold |
| 410 | `HOLD_EXPIRED` | The hold has expired |
| 422 | `PURCHASE_LIMIT_EXCEEDED` | Over the limit of 8 tickets per night, or over a phase's own limit |
| 429 | `RATE_LIMITED` | Includes a `Retry-After` header |

**Rate limiting:** token buckets in Redis, stricter for more sensitive endpoints:

- Browsing: lenient, mostly served from cache.
- `GET /queue`: the server sets the polling rate through `poll_after_ms`.
- `POST /holds` and `/verify`: limited per user, IP and device, for example a few requests per minute.

**Idempotency:** required for `holds`, `orders` and the payment webhook. When a user clicks "Pay" twice or the network retries, the system returns the original result instead of creating a new order.

**Versioning:** `/v1` in the URL. Breaking changes go to `/v2`, with `/v1` kept alongside for a while because old mobile app versions do not update immediately.

---

## 5. High-level architecture

```mermaid
flowchart TB
    web[Web] --> cdn
    mobile[Mobile app] --> cdn
    scanner[Gate staff app] --> cdn
    cdn["CDN + WAF<br/>static cache, bot blocking, IP/VPN filtering"] --> lb["Load balancer (L7)"]
    lb --> gw["API gateway<br/>JWT, rate limit, admission token"]
    gw --> catalog["Catalog<br/>events, seat maps"]
    gw --> queue["Queue/Verify<br/>waiting room"]
    gw --> booking["Booking<br/>seat holds, orders"]
    gw --> ticketing["Ticketing<br/>QR tickets, check-in"]
    catalog --> redis[("Redis cluster<br/>cache, queue, rate limit")]
    queue --> redis
    booking --> pg[("PostgreSQL<br/>source of truth")]
    pg --> kafka[["Kafka<br/>outbox, email"]]
    kafka --> ticketing

    classDef svc fill:#3b3486,stroke:#6c63d8,color:#ffffff
    classDef store fill:#0f5a46,stroke:#2f9e7d,color:#ffffff
    class gw,catalog,queue,booking,ticketing svc
    class redis,pg,kafka store
```

### 5.1 Components

**Load balancer.** L7 (for example AWS ALB), placed behind a CDN and WAF. The edge absorbs most of the load: it serves static assets and event pages from cache, blocks bots, filters IPs and VPNs according to organizer rules, and mitigates DDoS. Only about 30k–60k RPS reaches the load balancer instead of the full traffic of 300k users. The load balancer runs health checks and spreads requests across availability zones.

**API servers.** Four stateless services on Kubernetes, each auto-scaling independently. An API gateway in front handles JWT validation, Redis rate limiting, admission token checks and `/v1` routing.

| Service | Responsibility | Load profile |
| --- | --- | --- |
| Catalog | Event list, seat maps, availability | Almost read-only, served from cache |
| Queue/Verify | Waiting room, admission tokens, REAL FAN, membership codes, card BIN checks | Very read-heavy (position polling), few writes |
| Booking | Seat holds, orders, payment gateway calls, webhooks | Few writes, strong consistency required |
| Ticketing | QR tickets, email and push, check-in | Asynchronous, spikes when gates open |

Booking is separated from Catalog because they scale differently. If reads are overloaded, order writes must keep working.

**Cache layer (Redis cluster)**, with a TTL per data type:

- Event pages: 1–5 minutes.
- Available seat map: 1–2 seconds, or updated whenever seat status changes.
- Admission tokens: 10–15 minutes.
- Rate-limit buckets: per time window.

Besides caching, Redis runs the virtual queue with a ticket-number model: `INCR` assigns numbers to people joining, and `serving` records how far admission has reached.

**Database.** PostgreSQL primary with a synchronous standby (Multi-AZ), read replicas for reporting, and PgBouncer in front. Only Booking and Ticketing write to the primary.

### 5.2 Main flows

**Purchase flow (writes):**

1. The client joins the waiting room. The Queue service assigns a number with `INCR`. People who joined before on-sale time are shuffled before they get numbers. The client polls its position at the `poll_after_ms` interval, where position = own number − `serving`.
2. The admission worker increments `serving` at a fixed rate. If the system can absorb about 200 seat holds per second, it admits about 200 people per second. Once a user's number is ≤ `serving`, their next poll returns an admission token.
3. The user passes verification (REAL FAN, membership, card BIN) to unlock the matching sale phase.
4. Booking holds seats in one transaction: lock on the (user, show) pair, check the 8-ticket limit, then run the conditional `UPDATE` in Postgres. The hold is `HELD` and expires after 10 minutes. When the user clicks Pay, Booking creates an order with an idempotency key, moves the hold to `PAYING` with a 5-minute deadline, and redirects the user to the payment gateway.
5. The gateway calls the webhook. Booking moves the hold to `CONFIRMED`, the seats to `SOLD`, the order to `PAID`, and writes an event to the outbox table. All four happen in the same transaction.
6. The outbox is published to Kafka. Ticketing consumes the event, generates the QR code and sends the email. Catalog invalidates or updates the seat map cache.

**Browsing flow (reads):** client → CDN (cache hit) → on miss, Catalog → Redis → on miss, Postgres replica. This flow never touches the primary.

### 5.3 Architecture decisions

- **The queue is the safety valve for the whole system.** It turns 300k simultaneous arrivals into a steady, predictable stream. Postgres sees only a few hundred writes per second, so one primary is enough.
- **Outbox pattern instead of writing to Postgres and then publishing to Kafka separately.** If the two steps are separate, a service can crash in between: the money is taken and the seat is sold, but no ticket is issued. The outbox writes the event in the same transaction as the data, so nothing is lost.
- **Expired hold cleanup job.** A worker runs every few seconds and releases only expired `HELD` holds, returning their seats to `AVAILABLE`. It never releases `PAYING` holds, because the customer may have paid and the webhook may not have arrived yet. Expired `PAYING` holds are handled by the reconciliation job (see Fallbacks). If a webhook still arrives after the seats were released, the system re-checks: if the seats are still free it confirms the order, otherwise it refunds automatically.
- **The gate staff app must work offline.** Mobile networks at a 40k-person venue are usually congested. The app pre-downloads the tickets for its gate, scans QR codes locally and syncs later. Trade-off: two gates could scan the same ticket while offline. This is mitigated by assigning each ticket category to a fixed gate.
- **Single points of failure and mitigations:**
    - If Redis dies, users lose their queue position, but no ticket is double-sold. Mitigated with Redis replicas and Sentinel/Cluster.
    - If the Postgres primary dies, it fails over to the synchronous standby in about 30 seconds. Admission from the queue pauses during failover.
    - If a payment gateway fails, a circuit breaker switches to a backup gateway.

---

## 6. Bottlenecks, scale and reliability

### 6.1 Where the system breaks first

| Bottleneck | Why | Fix |
| --- | --- | --- |
| Queue hot key in Redis | 300k people polling every 5–10 seconds is about 60k `ZRANK` calls per second on one key and one shard | Drop `ZRANK` and use the **ticket-number model**. Each user gets `my_no = INCR` once when joining. The admission worker increments `serving`. Position = `my_no − serving`. Every poll then reads a single value, which each pod can cache in memory for about 1 second. Load on Redis almost disappears. |
| Fairness at on-sale time | People who enter the waiting room early gain an advantage | Everyone who joins before T0 is placed in the queue in **random order** (similar to Ticketmaster). People joining after T0 are queued in arrival order. |
| Hot rows in Postgres | GA tickets and popular sections funnel many writes into the same rows | Split the GA counter into N sub-rows. Assign sections to different workers. Queue admission already caps how many people compete at once. |
| Postgres connections | Every pod opens its own pool, so scaling to 100 pods exhausts connections | PgBouncer in transaction mode. A connection budget per service. |
| Payment gateways | Each gateway has its own rate limit, usually a few hundred TPS | Keep the admission rate below the combined gateway TPS. Spread payments across gateways. |
| Email | 40k emails in 1–2 hours | Send asynchronously through Kafka. Tickets are always available under "My tickets", so email is a secondary channel. |
| Venue gates | 40k people entering in about 2 hours | Offline-first scanning, with ticket categories assigned to gates (see 6.3). |

### 6.2 Single points of failure

| Component | If it fails | Mitigation |
| --- | --- | --- |
| Load balancer | The whole system is unreachable | Managed LB across 3 AZs. Ask the cloud provider to pre-warm it before on-sale. |
| API pods | Some capacity is lost | At least 3 replicas per service, spread across AZs, with a PodDisruptionBudget. |
| Admission worker | Nobody is admitted, the queue stalls | Several instances, with leader election (Kubernetes Lease) so only one increments `serving`. If the leader dies, another takes over within seconds. |
| Redis (queue) | Users lose their queue position | Replicas with automatic failover. AOF `everysec` limits data loss to about 1 second. |
| Postgres primary | No tickets can be sold | Synchronous standby in another AZ, automatic failover with Patroni or RDS Multi-AZ in about 30 seconds. RPO = 0. |
| Kafka | Tickets are issued late | 3 brokers, `replication.factor=3`, `min.insync.replicas=2`. The outbox keeps events while Kafka is down. |
| Payment gateway | Buyers cannot pay | At least 2 gateways, with a circuit breaker that switches automatically. |
| Region | Total outage | Run in one region close to Vietnam. Warm-standby DR in another region, RTO about 30–60 minutes. If an outage hits an on-sale window, the organizer reschedules. Trade-off: active-active multi-region costs too much for the benefit. |
| People | A bad deploy in the middle of an on-sale | Deploy freeze from 24 hours before each major sale. Feature flags to switch off a problematic feature quickly. |

### 6.3 Fallbacks and error handling

**General principle:** reads may return stale data (fail open), purchases stop on errors (fail closed). Stale data is better than an error, but tickets are never sold based on stale data.

- **Cache failure:**
    - The CDN uses `stale-while-revalidate` and `stale-if-error`, so event pages stay up.
    - Catalog reads straight from a replica, with request coalescing (singleflight) so 10k identical requests produce 1 query. A circuit breaker prevents the full load from hitting the database (cache stampede).
    - A seat map a few seconds old is fine. A user who picks a seat that is already sold gets a 409 and chooses another.
- **Queue Redis failure:** pause admission. Users see a static waiting page from the CDN. Never let everyone in at once, because the database would collapse immediately.
- **REAL FAN verification failure:** pause admission rather than skipping verification. Skipping it would let bots flood in.
- **Lost payment webhook:** a reconciliation job scans `PAYING` holds that are past their 5-minute deadline and calls the gateway's status API.
    - Paid: confirm the order exactly as if the webhook had arrived.
    - Failed or no transaction: move the hold to `EXPIRED` and release the seats.
    - Still processing: extend by 2 minutes, up to 3 times, then treat it as failed.
- **Money taken but seats already released:** if the seats are still free, confirm the order. Otherwise refund automatically and notify the customer.
- **Ticket issuance or email failure:** retry with exponential backoff. After too many failures, move the message to a dead-letter queue for manual handling. The ticket is still visible in the app.
- **Load shedding under overload**, by priority: payment > seat holds > browsing. Browsing is cut first, returning 503 with `Retry-After`.
- **Network partitions:**
    - Postgres uses `synchronous_commit`: if the standby is unreachable, writes stop rather than half-commit. This is the CP choice. Patroni uses fencing to prevent two primaries (split-brain).
    - Redis sets `min-replicas-to-write` so a primary cut off from the cluster stops accepting writes. Even if data is lost, Redis is not the source of truth, so nothing is double-sold.
    - Venue network loss: the gate app scans QR codes offline against the pre-downloaded ticket list and syncs when the network returns. Each ticket category enters through one gate only, so a ticket can only be scanned twice on the same device, which the device detects itself.

### 6.4 Redundancy and scale

- **3 AZs for every component.** The Redis cluster has several shards, each with a replica in another AZ. Postgres has 1 synchronous standby and 2 asynchronous replicas, plus PITR backups.
- **Auto-scaling is too slow for a peak that arrives within seconds.** **Pre-scale on a schedule** 30–60 minutes before on-sale, based on how many users registered interest. HPA is only a fallback. Also pre-warm the CDN cache, database connection pools and the load balancer.
- **Load test before every major sale** at 2× the expected load (k6 or Locust), simulating 300k users entering the waiting room and polling.
- **Target capacity:**
    - Waiting room: 500k concurrent users.
    - Reads: 100k RPS at the edge.
    - Seat holds: 500 TPS.
    - Postgres primary: under 40% CPU at peak.

### 6.5 Monitoring

- **Technical metrics:**
    - p50/p95/p99 latency per endpoint.
    - Error rate by code: 409 is normal, 5xx is a problem.
    - Postgres replication lag, lock waits and connection count.
    - Redis CPU and hot keys.
    - Kafka consumer lag.
- **Business metrics (more important):**
    - Queue depth, admission rate, average wait time.
    - Conversion from hold → order → successful payment, broken down by payment gateway.
    - Tickets remaining.
    - Bot block rate and wrong-answer rate on REAL FAN.
- **Double-sale check:** continuously compare tickets issued with `SOLD` seats per show. Any non-zero difference is a top-severity alert.
- **Logs and traces:** structured JSON logs, with a `request_id`/`trace_id` carried across services (OpenTelemetry). Never log card numbers, only hashed `user_id`s.
- **SLO-based alerts.** Each on-sale has a central dashboard (war room) and an on-call engineer.

---

## 7. Trade-offs and extensions

| # | Priority | Cost | Why |
| --- | --- | --- | --- |
| 1 | **Consistency over availability** in the purchase flow (CP) | Sales pause for about 30 seconds during a Postgres failover | Selling a seat twice is far worse than a 30-second pause. It causes a PR crisis, refunds and lost trust with organizers. |
| 2 | **A virtual queue controls admission** instead of scaling writes | Users wait, sometimes for tens of minutes | The queue turns 300k users into a few hundred predictable, fair writes per second. Everything behind it becomes simpler. |
| 3 | **One Postgres primary** instead of a distributed database | A write ceiling, no horizontal write scaling | Decision 2 keeps writes small. ACID and SQL let the team move faster with fewer bugs. |
| 4 | **One region with warm-standby DR** | Recovery takes 30–60 minutes if the whole region fails | About 90% of buyers are in Vietnam. Active-active multi-region doubles the cost for something rarely used. |
| 5 | **Stale reads allowed** for browsing | The seat map can lag by a few seconds, and users occasionally get a 409 | Caching absorbs about 100× more reads than writes. A few seconds of lag is harmless because the hold step re-checks in Postgres. |
| 6 | **Verification inside the purchase flow** (REAL FAN, IP/VPN filtering) | One extra step, and real fans can be blocked by mistake (fans abroad using VPNs, wrong answers) | Bots and scalpers are the biggest problem in concert ticketing. Stopping them up front is far cheaper than dealing with resold tickets. |
| 7 | **Asynchronous ticket issuance** through the outbox and Kafka | Tickets arrive a few seconds after payment | The payment flow never blocks on email or QR generation, and no ticket is ever lost. |
| 8 | **Offline-first gate scanning** | A small risk of a ticket being scanned twice while offline | Mobile networks at a 40k-person venue will almost certainly be congested. Fans stuck at the gate is the bigger failure. |

What these decisions share: **correctness and fairness on the money and ticket path, accepting slowness or staleness everywhere else.**

### 7.1 With more time, or at 10× load

10× load means about 3 million people in the waiting room, several major shows on sale at once, or CTicket expanding across Southeast Asia.

**Infrastructure scale**

- **Move the waiting room fully to the edge** (Cloudflare Workers or Lambda@Edge). Tokens are signed, so the edge can verify them itself, and the origin only sees admitted users. 3 million pollers never touch the servers.
- **Cell-based architecture:** each very large show runs on its own cell with dedicated Booking, Redis and Postgres. A spike on one show cannot take down others.
- **Shard Postgres by `show_id`** (Citus or application-level sharding). It is the natural shard key because no transaction writes across shows.
- **Move analytics out of Postgres:** use CDC to stream data into ClickHouse or BigQuery for organizer reports, instead of reading from replicas.

**Changes to the sales model**

- **Pre-registration and lottery** (like Ticketmaster Verified Fan) instead of a race at T0. Fans register and verify over several days, the system draws winners at random, and winners get a purchase code for a time slot. This **removes the T0 peak entirely**, and bots lose their speed advantage. This is the highest-impact change.
- **An official resale marketplace with a price cap**, plus **dynamic QR codes** that rotate every few seconds so screenshots are useless. This targets the black market directly. Scalped BIGBANG tickets reportedly reached about 10× face value.
- **Named tickets with eKYC** for shows where demand far exceeds supply.

**Smarter bot defense**

- Device fingerprinting combined with machine-learning behavior scoring (click speed, mouse paths) instead of fixed rules.
- One queue position per phone-verified account, so one person cannot hold 10 places with 10 tabs or devices.

**Operations**

- Game days with deliberate failures before each major sale: take out an AZ, kill the Redis primary, simulate a slow payment gateway.
- Real-time seat map updates over SSE instead of polling.

### 7.2 Remaining weaknesses

- **Dependence on external payment gateways.** Multiple gateways reduce the risk but cannot remove it.
- **Queue state lost on Redis failover.** About 1 second of queue joins can be lost, and those users must rejoin.
- **Verification can still be beaten.** A capable bot can answer REAL FAN questions with an LLM. Bot defense is an endless race that needs continuous updates.
