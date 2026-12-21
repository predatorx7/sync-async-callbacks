# Architecture

This document describes what the system is and how its parts fit together. For the reasoning behind each decision, see [DESIGN.md](DESIGN.md).

Parts of the production design are not built. Each such diagram or section is labeled **Designed, not built**. Everything else describes the code in this repository.

## Contents

- [Goals and constraints](#goals-and-constraints)
- [System context](#system-context)
- [Containers](#containers)
- [Local deployment](#local-deployment)
- [Request flows](#request-flows)
- [State machines](#state-machines)
- [Data model](#data-model)
- [Production deployment (designed)](#production-deployment-designed)

## Goals and constraints

The service accepts a unit of CPU-bound work in two ways:

- `POST /sync` runs the work and returns the result in the response.
- `POST /async` stores a job, answers `202` at once, and later sends the result to the caller's `callback_url` as a signed HTTP request.

Goals:

- Survive overload by refusing excess work early, quickly, and fairly.
- Deliver every callback at least once, and keep a trace of every attempt.
- Stop callers from using the callback mechanism to attack other hosts.
- Start with one command, and run on a laptop.

Constraints:

- The work function is deterministic, so running a job twice is safe.
- Shared state lives in Postgres or Redis. No process keeps a cache of shared state.
- Postgres is both the store and the job queue.
- Callers authenticate with an API key. There is no sign-up flow.

## System context

```mermaid
flowchart LR
  caller(["API client<br/>[Person]<br/>Sends work, reads results"])
  svc["Callbacks service<br/>[System]<br/>Runs work, stores requests,<br/>delivers signed callbacks"]
  recv["Callback receiver<br/>[External system]<br/>The caller's HTTPS endpoint"]

  caller -->|"HTTPS: /sync, /async,<br/>/requests"| svc
  svc -->|"HTTPS POST: signed<br/>callback"| recv

  classDef person fill:#08427b,stroke:#052e56,color:#fff
  classDef system fill:#1168bd,stroke:#0b4884,color:#fff
  classDef ext fill:#999,stroke:#6b6b6b,color:#fff
  class caller person
  class svc system
  class recv ext
```

The caller talks to the service over HTTPS and also runs the receiver that the service calls back. The service never trusts the callback URL: it checks the URL on every attempt (see [SSRF guard](DESIGN.md#ssrf-guard)). The receiver verifies the signature to know the callback came from this service.

### Diagram legend

Both C4 diagrams use this notation. They are flowcharts with C4 naming because Mermaid's C4 diagram type renders poorly on GitHub.

```mermaid
flowchart LR
  p(["Person"])
  s["System or container"]
  d[("Database")]
  e["External system"]

  classDef person fill:#08427b,stroke:#052e56,color:#fff
  classDef system fill:#1168bd,stroke:#0b4884,color:#fff
  classDef db fill:#2f7d4f,stroke:#1d5233,color:#fff
  classDef ext fill:#999,stroke:#6b6b6b,color:#fff
  class p person
  class s system
  class d db
  class e ext
```

## Containers

```mermaid
flowchart TB
  caller(["API client<br/>[Person]"])
  api["API<br/>[Container: FastAPI, uvicorn]<br/>Authenticates, rate-limits,<br/>admits, serves /sync"]
  cw["Compute worker<br/>[Container: Python]<br/>Claims jobs, runs the work,<br/>publishes gauges"]
  dw["Delivery worker<br/>[Container: Python, aiohttp]<br/>Sends signed callbacks,<br/>retries, records attempts"]
  pg[("Postgres 18<br/>[Database]<br/>Requests, queue, deliveries,<br/>attempts, API keys")]
  rd[("Valkey (Redis API)<br/>[Database]<br/>Rate buckets, key cache,<br/>load gauges")]
  recv["Callback receiver<br/>[External system]"]

  caller -->|"HTTPS"| api
  api -->|"SQL"| pg
  api -->|"Lua, GET"| rd
  cw -->|"claim_jobs,<br/>complete_job"| pg
  cw -->|"SET gauges"| rd
  dw -->|"claim_deliveries,<br/>record_attempt"| pg
  dw -->|"HTTPS POST"| recv

  classDef person fill:#08427b,stroke:#052e56,color:#fff
  classDef cont fill:#1168bd,stroke:#0b4884,color:#fff
  classDef db fill:#2f7d4f,stroke:#1d5233,color:#fff
  classDef ext fill:#999,stroke:#6b6b6b,color:#fff
  class caller person
  class api,cw,dw cont
  class pg,rd db
  class recv ext
```

The API, compute worker, and delivery worker are three processes from one image. They never call each other: they share state only through Postgres and Redis. Because the delivery worker is separate, a slow receiver can't starve the compute worker of CPU.

Postgres holds the truth. Redis holds only data that is cheap to lose: a 60-second copy of API key records, the rate-limit buckets, and two kinds of load gauges that the compute worker refreshes every second with a 5-second TTL. Queue steps are SQL functions in [`service/db/functions.sql`](../service/db/functions.sql), so every state change happens in one statement or one transaction.

## Local deployment

```mermaid
flowchart LR
  host(["Your machine"])
  subgraph compose["docker compose"]
    api["api<br/>:8000"]
    cw["compute-worker"]
    dw["delivery-worker"]
    pg[("postgres:18<br/>:5432<br/>volume: pgdata")]
    rd[("redis (valkey 8)<br/>:6379")]
    subgraph load["profile: load"]
      rc["receiver<br/>:9000<br/>volume: load/results"]
    end
  end

  host --> api
  host -.-> rc
  api --> pg
  api --> rd
  cw --> pg
  cw --> rd
  dw --> pg
  dw -.->|"CALLBACK_ALLOW_PRIVATE<br/>receiver:9000"| rc
```

`docker compose up --build` starts the five core services. `docker compose --profile load up --build` also starts the callback receiver that the load tests use. The Postgres container applies `ddl.sql` and then `functions.sql` the first time it creates the volume.

Notice that the receiver is a private address. The SSRF guard blocks private addresses, so `.env.example` lists `receiver:9000` in `CALLBACK_ALLOW_PRIVATE`. That setting works only when `ENV=dev`. Leave it empty in production.

## Request flows

### POST /sync

```mermaid
sequenceDiagram
  autonumber
  actor C as Caller
  participant A as API
  participant R as Redis
  participant P as Postgres

  C->>A: POST /sync (Bearer key, JSON body)
  A->>A: Count body bytes while reading
  opt body over max_body_bytes
    A-->>C: 413 problem
  end
  A->>R: GET key:hash
  opt miss or Redis error
    A->>P: Look up sha256(key)
  end
  opt unknown or revoked key
    A-->>C: 401 problem
  end
  A->>R: Token bucket (Lua)
  Note over A,R: Redis error: allow the request
  opt bucket empty
    A-->>C: 429 + Retry-After
  end
  A->>A: Validate body (422 on error)
  A->>A: Wait for a work slot
  opt no slot within sync_slot_wait_s
    A-->>C: 503 + Retry-After: 1
  end
  A->>A: derive() in thread pool
  A->>P: INSERT request (sync, succeeded)
  A-->>C: 200 {id, digest_hex, ...}
```

The checks run from cheapest to most expensive: body size, authentication, rate limit, validation, then work. A request that fails an early check never reaches Postgres or the thread pool. `/sync` has no queue by design, so when all work slots are busy it answers `503` after a short wait.

### POST /async through job completion

```mermaid
sequenceDiagram
  autonumber
  actor C as Caller
  participant A as API
  participant R as Redis
  participant P as Postgres
  participant W as Compute worker

  loop every gauge_interval_s
    W->>R: SET gauges (5 s TTL)
  end
  C->>A: POST /async (key, body, callback_url)
  A->>A: Body size, auth, rate limit, validation
  A->>A: Check callback URL syntax (no DNS)
  A->>R: GET gauge:oldest_queued_age_s, gauge:outstanding:id
  opt queue delay or caller share exceeded
    A-->>C: 429 + Retry-After
  end
  A->>P: INSERT request (queued), Idempotency-Key unique
  A-->>C: 202 {id} + Location
  W->>P: claim_jobs(owner, n, lease)
  P-->>W: rows (status running)
  W->>W: derive() in thread pool
  W->>P: complete_job(id, digest)
  Note over P: One transaction: mark succeeded,<br/>clear text, insert delivery (pending)
```

The API answers `202` after one insert. Admission reads only Redis gauges, so refusing work never queries Postgres. Missing gauges or a Redis error admit the request. The worker claims jobs with `FOR UPDATE SKIP LOCKED` and a lease, so several workers claim in parallel without blocking each other, and a job left behind by a dead worker is claimed again after its lease expires.

`complete_job` saves the result and creates the delivery in one transaction. There is no moment when a job is finished but its callback is not scheduled.

### Callback delivery with retries

```mermaid
sequenceDiagram
  autonumber
  actor C as Caller
  participant A as API
  participant P as Postgres
  participant D as Delivery worker
  participant X as Receiver

  loop each attempt
    D->>P: claim_deliveries(owner, n, lease, host_cap)
    P-->>D: due deliveries
    D->>D: Parse URL, resolve DNS, check every IP
    D->>D: Sign body (fresh timestamp)
    D->>X: POST callback (no redirects)
    X-->>D: response or error
    D->>P: record_attempt(outcome, next_attempt_at)
  end
  alt 2xx
    Note over P: delivered
  else retryable, within limits
    Note over P: retry_scheduled, next_attempt_at = now + jittered delay
  else terminal, blocked, or limits reached
    Note over P: dead
  end
  C->>A: POST /requests/{id}/redeliver
  A->>P: redeliver(id, api_key_id)
  A-->>C: 202 (409 if not dead)
```

The URL check runs on every attempt because DNS answers change. The worker connects to the IP it checked and keeps the host name for TLS and the `Host` header, so a changed DNS answer can't redirect the connection after the check. `webhook-id` is the same on every attempt; `webhook-timestamp` and the signature are new each time. How an attempt becomes `delivered`, `retry`, or `dead` is shown in [the outcome flowchart](#how-an-attempt-outcome-is-decided).

A worker that lost its lease can't change state: `record_attempt` updates a row only if the worker still owns it.

## State machines

### Request status

```mermaid
stateDiagram-v2
  [*] --> queued: POST /async
  [*] --> succeeded: POST /sync
  queued --> running: claim_jobs
  running --> running: lease expired, claimed again
  running --> succeeded: complete_job
  running --> failed: fail_job (too many attempts)
  succeeded --> [*]
  failed --> [*]
```

A sync request is stored only after it succeeds, so it never has another status. An async job moves to `failed` after it was claimed more than `job_max_attempts` times. A failed job still produces a callback that carries the error.

### Delivery status

```mermaid
stateDiagram-v2
  [*] --> pending: complete_job or fail_job
  pending --> in_flight: claim_deliveries
  retry_scheduled --> in_flight: claim_deliveries
  in_flight --> in_flight: lease expired, claimed again
  in_flight --> delivered: 2xx
  in_flight --> retry_scheduled: retryable outcome
  in_flight --> dead: terminal outcome or limits
  dead --> pending: redeliver
  delivered --> [*]
```

`dead` is not final. The `redeliver` function resets a dead delivery to `pending` with a zero attempt count, and the caller triggers it with `POST /requests/{id}/redeliver`. Only `delivered` is final.

### How an attempt outcome is decided

```mermaid
flowchart TD
  s(["Attempt starts"]) --> g{"Caller key revoked,<br/>or URL blocked?"}
  g -->|yes| dead["dead<br/>key_revoked, blocked_url"]
  g -->|no| r["Send callback"]
  r --> c{"Response"}
  c -->|"2xx"| ok["delivered"]
  c -->|"408, 429, 5xx,<br/>timeout, network error"| t{"Next attempt before<br/>deadline and under<br/>max attempts?"}
  c -->|"3xx or other 4xx"| dead2["dead<br/>http_3xx, http_4xx"]
  t -->|yes| retry["retry_scheduled<br/>jittered delay"]
  t -->|no| dead3["dead<br/>deadline_exceeded, or<br/>last error kind"]
```

The retry delay is `random.uniform(0, min(retry_cap_s, retry_base_s * 2**attempt))`. A `Retry-After` header from the receiver raises the delay but is clamped to `retry_cap_s`. The deadline is `retry_deadline_s` after the first attempt, and `retry_max_attempts` is a second limit. See [Delivery and retries](DESIGN.md#at-least-once-delivery-and-the-retry-schedule) for the numbers and the reasoning.

## Data model

```mermaid
erDiagram
  api_keys ||--o{ requests : "api_key_id"
  api_keys ||--o{ deliveries : "api_key_id"
  requests ||--o| deliveries : "request_id"
  requests ||--o{ delivery_attempts : "request_id"

  api_keys {
    uuid id PK
    text name UK
    bytea key_hash UK
    text webhook_secret
    int rate_per_sec
    int burst
    int max_outstanding
    timestamptz revoked_at
  }
  requests {
    uuid id PK
    uuid api_key_id FK
    request_mode mode
    request_status status
    bytea input_hmac
    text text "cleared when finished"
    text callback_url
    text callback_host
    text idempotency_key "unique per api_key_id"
    text digest_hex
    jsonb error
    int attempts
    timestamptz lease_expires_at
  }
  deliveries {
    uuid request_id PK, FK
    uuid api_key_id FK
    text callback_host
    delivery_status status
    int attempt_count
    timestamptz next_attempt_at
    timestamptz first_attempt_at
    timestamptz lease_expires_at
    text last_error
    timestamptz delivered_at
  }
  delivery_attempts {
    bigint id PK
    uuid request_id FK
    int attempt_no
    int http_status
    text outcome "delivered, retry, dead"
    text error_kind
  }
```

[`service/db/ddl.sql`](../service/db/ddl.sql) is the single source of truth for the schema. The diagram shows key columns only.

Notice these choices:

- **The request row is also the job.** An async request carries `status`, `lease_owner`, and `lease_expires_at`, so one table serves as the store and the queue. Partial indexes keep the queue lookups small: `requests_queued` covers only `queued` rows and `requests_running` covers only `running` rows.
- **Ids are UUIDv7.** They sort by creation time, so `ORDER BY id` is "oldest first", and the `GET /requests` cursor is the last id seen.
- **`text` is temporary.** The work input is cleared when the job finishes. `input_hmac` is a keyed hash of the whole input and remains, so an `Idempotency-Key` can still be compared.
- **A delivery is a separate row.** A request can be done while its callback is still retrying. `delivery_attempts` holds one row per attempt and is the trace of the request.
- **API keys are stored hashed.** The table keeps `sha256(key)`. The `webhook_secret` is stored in clear text because the service needs it to sign.

## Production deployment (designed)

**Designed, not built.** This section describes where the system runs in production and how job transport changes at scale. For when each part becomes worth building, see [Not built, and when it becomes worth building](DESIGN.md#not-built-and-when-it-becomes-worth-building).

### AWS deployment

```mermaid
flowchart LR
  c(["Callers"])
  alb["ALB + WAF<br/>[Container: AWS]"]
  sync["API (sync)<br/>[ECS Fargate]"]
  asy["API (async)<br/>[ECS Fargate]"]
  cw["Compute workers<br/>[ECS Fargate]"]
  dw["Delivery workers<br/>[ECS Fargate]"]
  rds[("RDS Postgres<br/>Multi-AZ")]
  ec[("ElastiCache<br/>Valkey")]
  msk[("MSK<br/>Kafka")]
  dbz["Debezium<br/>[ECS Fargate]"]
  sm["Smokescreen<br/>egress proxy"]
  rx["Receivers<br/>[Internet]"]

  c --> alb
  alb --> sync
  alb --> asy
  sync --> rds
  asy --> rds
  asy --> ec
  sync --> ec
  rds -.->|WAL| dbz
  dbz --> msk
  msk --> cw
  cw --> rds
  dw --> rds
  dw --> sm
  sm --> rx
```

Designed, not built. Notice three choices:

- **Separate sync and async API services** from one image. A storm of `/sync` requests can't fail the health checks of the async service.
- **The delivery workers have no direct route to the internet.** They reach receivers only through Smokescreen, which is a second wall behind the in-app address check.
- **Autoscaling uses oldest job age**, not CPU, because job age is the signal that callers feel.

Other production details: RDS Proxy for application pools (Debezium connects to RDS directly, because the proxy can't carry replication), uvicorn keep-alive longer than the ALB idle timeout, secrets in Secrets Manager, migrations as a pre-deploy task, and daily partitions for retention.

### Outbox and CDC job flow

```mermaid
flowchart LR
  api["API"]
  subgraph pg["Postgres"]
    req[("requests +<br/>outbox<br/>one transaction")]
    del[("deliveries")]
  end
  dbz["Debezium Server<br/>reads the WAL"]
  k[("Kafka topic: jobs<br/>keyed by caller")]
  cw["Compute workers<br/>consumer group"]
  dw["Delivery workers"]

  api --> req
  req -.->|logical replication| dbz
  dbz --> k
  k --> cw
  cw -->|"complete_job"| del
  del --> dw
```

Designed, not built. The API writes the request and an outbox row in one transaction. Debezium reads the outbox from the write-ahead log and publishes it to Kafka, and compute workers consume from there. In the built system, workers claim jobs straight from the `requests` table instead.

The delivery queue stays in Postgres in both designs, because per-delivery retry delays suit a table with a `next_attempt_at` column and suit a log badly. A fallback republishes `queued` requests only while the replication slot is unhealthy. For the safety limits and the trade-offs, see [Postgres as store and queue](DESIGN.md#postgres-as-store-and-queue-and-when-to-move-to-a-broker).
