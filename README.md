# EventHub

Backend API for selling concert tickets under flash-sale traffic.

> **Status:** design phase. Requirements and reference design are in `docs/`. Code starts next.

## Scope

### Core features (built in depth)

Each core feature ships with a test or script in this repo that proves it works.

1. **Concurrent seat booking with no double-selling.** Time-limited seat holds, PostgreSQL row-level locking and unique constraints, a limit of 8 tickets per user per show.
2. **Exactly-once payment processing.** Idempotency keys, a webhook event log, the transactional outbox pattern and a reconciliation job.
3. **Handling flash-sale traffic.** A Redis-backed virtual waiting room, per-user rate limiting and caching, measured with k6 load tests.
4. **Production readiness.** CI/CD with GitHub Actions, Docker Compose deployment behind Nginx with SSL, error monitoring and tested daily backups.

### Basic features (working, not optimized)

- Event, ticket category and seat management with pagination and filters
- Registration and login with JWT, three roles: customer, organizer, admin
- QR tickets and gate scanning (each ticket scans once)
- Event poster upload
- Ticket emails and password reset
- Admin event approval and revenue report

### Out of scope

Social login, 2FA, session management, discount codes, ticket transfer, CSV export, organizer payouts, CAPTCHA, full-text search with Elasticsearch, real-time seat maps over WebSocket, feature flags, chaos engineering, sale phases and legal compliance. The [reference design](docs/reference-design-cticket.md) covers how these would work at scale.

## Evidence

| Core feature | Proof | Result |
| --- | --- | --- |
| Concurrent seat booking | _test link coming_ | _to be measured_ |
| Exactly-once payment | _test link coming_ | _to be measured_ |
| Flash-sale traffic | _k6 script link coming_ | _to be measured_ |
| Production readiness | _CI workflow link coming_ | _to be measured_ |

## Planned tech stack

Python, FastAPI, Pydantic, SQLAlchemy, Alembic, PostgreSQL, Redis, Pytest, Docker Compose, Nginx, GitHub Actions, k6. Payments go through a gateway interface with a Vietnamese QR bank-transfer gateway for real payments and a fake gateway for failure tests.

## Known limitations

EventHub runs on a single VPS, so it has no high availability. Data is protected by daily backups instead.

| | EventHub | At CTicket scale |
| --- | --- | --- |
| Database failure handling | Manual restore from the latest backup | Synchronous standby in another availability zone, automatic failover |
| RPO (data that can be lost) | Up to 24 hours | 0 |
| RTO (time to recover) | _to be measured_ | About 30 seconds |

## Documentation

- [Requirements](docs/requirements.md)
- [Reference design at CTicket scale](docs/reference-design-cticket.md) ([Tiếng Việt](docs/reference-design-cticket.vi.md))
