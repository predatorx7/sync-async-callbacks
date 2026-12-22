# Architecture

This document describes what the system is and how its parts fit together. For the reasoning behind each decision, see [DESIGN.md](DESIGN.md).

Everything here describes the code in this repository, with one exception: the section labeled **Designed, not built**. Two features are built but off by default. They are labeled **opt-in**: the [outbox and CDC job transport](#opt-in-job-transport-outbox-and-cdc) and [tracing and metrics](#opt-in-tracing-and-metrics).

## Contents

- [Goals and constraints](#goals-and-constraints)
- [System context](#system-context)
- [Containers](#containers)
- [Local deployment](#local-deployment)
- [Request flows](#request-flows)
- [Opt-in job transport: outbox and CDC](#opt-in-job-transport-outbox-and-cdc)
- [Opt-in tracing and metrics](#opt-in-tracing-and-metrics)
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
- Postgres is both the store and the job queue. An opt-in transport sends job announcements through Kafka, but Postgres still holds every job.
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
  pg[("Postgres 18<br/>[Database]<br/>Requests, queue, deliveries,<br/>attempts, API keys, outbox")]
  rd[("Valkey (Redis API)<br/>[Database]<br/>Rate buckets, key cache,<br/>load gauges")]
  recv["Callback receiver<br/>[External system]"]
  dbz["Debezium Server<br/>[Container, opt-in: cdc]<br/>Reads the outbox"]
  kf[("Kafka<br/>[Database, opt-in: cdc]<br/>Topic: jobs")]
  otel["Grafana otel-lgtm<br/>[Container, opt-in: observability]<br/>Traces, metrics, dashboard"]

  caller -->|"HTTPS"| api
  api -->|"SQL"| pg
  api -->|"Lua, GET"| rd
  cw -->|"claim_jobs,<br/>complete_job"| pg
  cw -->|"SET gauges"| rd
  dw -->|"claim_deliveries,<br/>record_attempt"| pg
  dw -->|"HTTPS POST"| recv
  pg -.->|"logical replication"| dbz
  dbz -.->|"publish"| kf
  kf -.->|"consume"| cw
  api -.->|"OTLP/HTTP"| otel
  cw -.->|"OTLP/HTTP"| otel
  dw -.->|"OTLP/HTTP"| otel

  classDef person fill:#08427b,stroke:#052e56,color:#fff
  classDef cont fill:#1168bd,stroke:#0b4884,color:#fff
  classDef db fill:#2f7d4f,stroke:#1d5233,color:#fff
  classDef ext fill:#999,stroke:#6b6b6b,color:#fff
  class caller person
  class api,cw,dw,dbz,otel cont
  class pg,rd,kf db
  class recv ext
```

Dashed lines are the opt-in parts. Without them, the system is the API, two workers, Postgres, and Redis.

The API, compute worker, and delivery worker are three processes from one image. They never call each other: they share state only through Postgres and Redis. Because the delivery worker is separate, a slow receiver can't starve the compute worker of CPU.

Postgres holds the truth. Redis holds only data that is cheap to lose: a 60-second copy of API key records, the rate-limit buckets, and two kinds of load gauges that the compute worker refreshes every second with a 5-second TTL. Queue steps are SQL functions in [`service/db/functions.sql`](../service/db/functions.sql), so every state change happens in one statement or one transaction.

## Local deployment

```mermaid
flowchart LR
  host(["Your machine"])
  subgraph compose["docker compose (published ports bind to 127.0.0.1)"]
    api["api<br/>:8000"]
    cw["compute-worker"]
    dw["delivery-worker"]
    pg[("postgres:18<br/>:5432<br/>wal_level=logical<br/>volume: pgdata")]
    rd[("redis (valkey 8)<br/>:6379")]
    subgraph load["profile: load"]
      rc["receiver<br/>:9000<br/>volume: load/results"]
    end
    subgraph cdcp["profile: cdc"]
      dbz["debezium<br/>volume: debezium-data"]
      kf["kafka (KRaft, one node)<br/>no published port<br/>volume: kafka-data"]
    end
    subgraph obsp["profile: observability"]
      lg["lgtm (Grafana)<br/>:3000"]
    end
  end

  host --> api
  host -.-> rc
  host -.-> lg
  api --> pg
  api --> rd
  cw --> pg
  cw --> rd
  dw --> pg
  dw -.->|"CALLBACK_ALLOW_PRIVATE<br/>receiver:9000"| rc
  pg -.-> dbz
  dbz -.-> kf
  kf -.-> cw
  api -.->|"OTLP"| lg
  cw -.-> lg
  dw -.-> lg
```

`docker compose up --build` starts the five core services. `docker compose --profile load up --build` also starts the callback receiver that the load tests use. A one-shot `migrate` container applies the migrations in `service/db/migrations/` with dbmate on every start, and the API and the workers wait for it. Postgres always runs with `wal_level=logical` and `max_slot_wal_keep_size=1GB`, whichever transport you use.

To turn on the opt-in parts:

- `make up-cdc` starts Kafka and Debezium and sets `JOB_TRANSPORT=cdc`. `make up` uses the default Postgres transport.
- To send traces and metrics to Grafana at <http://localhost:3000>, set `OTEL_EXPORTER_OTLP_ENDPOINT=http://lgtm:4318` in your shell and start Compose with `--profile observability`.
- `make down` removes all profiles and deletes the data.

Notice that the receiver is a private address. The SSRF guard blocks private addresses, so `.env.example` lists `receiver:9000` in `CALLBACK_ALLOW_PRIVATE`. That setting works only when `ENV=dev`. Leave it empty in production. Outside dev, every process refuses to start while `INPUT_HMAC_KEY` still has its default value.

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

The checks run from cheapest to most expensive: body size, authentication, rate limit, validation, then work. A request that fails a check never reaches the thread pool. Authentication is the one early check that can reach Postgres: an unknown key is never cached, so each request with one reads the database (see [Known gaps](DESIGN.md#known-gaps)). `/sync` has no queue by design, so when all work slots are busy it answers `503` after a short wait.

### POST /async through job completion

This diagram shows the default Postgres transport. For the CDC transport, see [the next section](#opt-in-job-transport-outbox-and-cdc).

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
  opt Idempotency-Key already used
    A->>P: Look up the first request
    A-->>C: 202 {id} (422 if the input differs)
  end
  A->>R: GET gauge:oldest_queued_age_s, gauge:outstanding:id
  opt queue age gauge missing
    A->>P: Oldest queued age (one indexed query)
  end
  opt queue delay or caller share exceeded
    A-->>C: 429 + Retry-After
  end
  A->>P: INSERT request (queued, traceparent), Idempotency-Key unique
  A-->>C: 202 {id} + Location
  W->>P: claim_jobs(owner, n, lease)
  P-->>W: rows (status running)
  W->>W: derive() in thread pool
  W->>P: complete_job(id, digest)
  Note over P: One transaction: mark succeeded,<br/>clear text, insert delivery (pending)
```

The API answers `202` after one insert. A repeated `Idempotency-Key` is recognised before admission, so a busy queue never turns a retry of an accepted request into a `429`.

Admission reads Redis gauges. When the queue age gauge is missing, because the compute worker is down or Redis can't answer, the API runs one indexed Postgres query instead. If that fails too, or if the caller's outstanding count is missing, the API admits the request on that check. The worker claims jobs with `FOR UPDATE SKIP LOCKED` and a lease, so several workers claim in parallel without blocking each other, and a job left behind by a dead worker is claimed again after its lease expires. The worker claims only as many jobs as it has free slots, and wakes when a slot frees instead of sleeping on a timer.

`complete_job` saves the result and creates the delivery in one transaction. There is no moment when a job is finished but its callback is not scheduled. The worker retries a failed result write up to three times before it leaves the job to its lease.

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
    D->>P: Load request, current secret, revocation, traceparent
    D->>D: Refuse if key revoked or URL syntax invalid
    D->>D: Resolve DNS, check every IP
    D->>D: Sign body (fresh timestamp)
    D->>X: POST callback (no redirects, traceparent header)
    X-->>D: response or error
    D->>P: record_attempt(outcome, next_attempt_at)
    Note over D,P: The write is tried up to three times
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

`claim_deliveries` leaves out every host that already has its cap of attempts in flight before it picks rows, so one slow host with a long backlog can't hide the callbacks of other hosts. A worker that claims nothing while attempts are running wakes when the first one finishes.

A worker that lost its lease can't change state: `record_attempt` updates a row only if the worker still owns it. If an attempt can't be loaded or recorded because of a database error, the delivery stays `in_flight` and another worker claims it when the lease expires. That claim counts as an attempt, so the trace can skip a number.

## Opt-in job transport: outbox and CDC

The default transport has the compute worker poll Postgres. Set `JOB_TRANSPORT=cdc` (or run `make up-cdc`) to send job announcements through Debezium and Apache Kafka instead. Postgres still holds the job: a Kafka message names a job, and the worker claims it in Postgres. Callbacks stay on the Postgres queue in both transports.

```mermaid
flowchart LR
  api["API"]
  subgraph pg["Postgres (wal_level=logical)"]
    req[("requests +<br/>outbox<br/>one statement")]
    del[("deliveries")]
  end
  dbz["Debezium Server<br/>slot outbox_slot<br/>publication outbox_pub"]
  k[("Kafka topic: jobs<br/>12 partitions")]
  cw["Compute workers<br/>consumer group: compute"]
  dw["Delivery workers"]

  api -->|"insert request<br/>and outbox row"| req
  req -.->|"logical replication<br/>(pgoutput)"| dbz
  dbz -->|"one message<br/>per outbox row"| k
  k -->|"poll"| cw
  cw -->|"claim_job_by_id"| req
  cw -.->|"fallback: claim_jobs for jobs queued<br/>longer than cdc_fallback_after_s"| req
  cw -->|"complete_job"| del
  del --> dw
```

How it works:

1. The API inserts the request and an `outbox` row in one statement. A job is announced if and only if it's stored.
2. Debezium Server reads inserts into `outbox` through logical replication. It uses the `pgoutput` plugin, a named slot (`outbox_slot`), and the publication `outbox_pub`, which the schema creates and which covers only the `outbox` table. It ignores updates, deletes, and truncates, and publishes each row to the Kafka topic `jobs` (12 partitions).
3. The compute worker consumes the topic in the group `compute`. For each message it calls `claim_job_by_id`. That function returns nothing when the job is finished or another worker holds a live lease, so a message that arrives twice or late is skipped.
4. When every slot stays busy for more than one second, the worker pauses its partitions. It commits offsets once a second, and only up to the highest offset below which every job has finished, per partition, because jobs finish out of order.
5. Every 5 seconds, a fallback claims jobs from Postgres directly: jobs that stayed `queued` longer than `cdc_fallback_after_s` (30 by default), and jobs whose lease expired. A stalled Debezium or Kafka delays jobs. It doesn't lose them.

Two settings keep the pipeline from hurting Postgres. `max_slot_wal_keep_size=1GB` makes Postgres drop a slot that falls too far behind, so a stalled reader can't fill the disk. A Debezium heartbeat runs every 5 seconds with an action query (`pg_logical_emit_message`), so the slot advances even when the outbox is quiet and other tables keep writing to the log. The compute worker deletes outbox rows older than 24 hours. Debezium ignores those deletes.

Debezium keeps its offsets in a file on the `debezium-data` volume. With `snapshot.mode=when_needed`, it takes a snapshot of the outbox when it has no stored offsets or when its slot position is gone. A snapshot can publish a row twice. That is harmless, because the worker claims by id. The local Kafka is one node with no replication.

## Opt-in tracing and metrics

Telemetry is off unless `OTEL_EXPORTER_OTLP_ENDPOINT` has a value. When it's off, no process starts a thread or opens a connection for it. When it's on, each process exports spans and metrics over OTLP/HTTP from background threads. The span queue is bounded and drops spans when it's full, so a slow collector never blocks a request.

One async request produces one trace across three processes:

```mermaid
flowchart LR
  api["API<br/>server span: POST /async"]
  row[("requests.traceparent")]
  job["Compute worker<br/>job.run"]
  att["Delivery worker<br/>callback.attempt<br/>one per attempt"]
  rx["Receiver"]

  api -->|"saves traceparent"| row
  row -->|"claim reads it"| job
  row -->|"attempt reads it"| att
  att -->|"traceparent header"| rx
```

The API saves the W3C `traceparent` of its request span in `requests.traceparent` when it inserts the request. The compute worker reads it when it claims the job and starts `job.run` under it. The delivery worker reads it when it loads the request and starts `callback.attempt` under it, once per attempt. The trace crosses processes through the row, so it doesn't depend on the transport: a Kafka message carries no trace context. The delivery worker also sends a `traceparent` header on every callback, so a receiver can join the trace.

What the spans and logs carry:

- The API traces every request except `/healthz` and `/readyz`. Both workers record only spans that continue a request's trace, so their polling queries stay out of traces. A request stored while telemetry was off has no `traceparent` and gets no worker spans.
- `job.run` has the attribute `request.id`. `callback.attempt` has `request.id`, `attempt.number`, `callback.outcome`, and `error.kind`.
- Postgres calls appear as child spans, each named after its query in `service/db/queries/` (for example `insert_job`). They carry the SQL text with placeholders, never the parameter values or the database address.
- JSON log lines carry `trace_id` while a span is active.

The service exports five metrics, all with low-cardinality attributes:

| Metric | Attributes | Emitted by |
| --- | --- | --- |
| `callbacks.requests.refused` | `reason`: `rate_limited`, `queue_delay`, `caller_quota`, `sync_busy` | API |
| `callbacks.job.duration` | `mode`: `sync`, `async` | API (sync), compute worker (async) |
| `callbacks.delivery.attempts` | `outcome`, `error_kind` | Delivery worker |
| `callbacks.queue.oldest_age` | none | Compute worker |
| `callbacks.queue.depth` | none | Compute worker |

With the `observability` profile, Grafana loads a provisioned dashboard named Callbacks from [`observability/callbacks-dashboard.json`](../observability/callbacks-dashboard.json). Its four panels show accepted and refused requests, job duration, delivery attempts by outcome, and the age of the oldest queued request. For the reasoning, see [Tracing and metrics](DESIGN.md#tracing-and-metrics-opt-in).

## State machines

### Request status

```mermaid
stateDiagram-v2
  [*] --> queued: POST /async
  [*] --> succeeded: POST /sync
  queued --> running: claim_jobs or claim_job_by_id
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

`dead` is not final. The `redeliver` function resets a dead delivery to `pending`, and the caller triggers it with `POST /requests/{id}/redeliver`. Attempt numbers keep counting, so the trace never repeats one. The retry limits start over: `attempts_before_redelivery` marks where the new attempt budget begins, and the 24-hour window restarts at the next claim. Only `delivered` is final.

### How an attempt outcome is decided

```mermaid
flowchart TD
  s(["Attempt starts"]) --> g{"Caller key revoked,<br/>or URL syntax invalid?"}
  g -->|yes| dead["dead<br/>key_revoked, blocked_url"]
  g -->|no| r["Resolve the host and<br/>send the callback"]
  r --> c{"Result"}
  c -->|"2xx"| ok["delivered"]
  c -->|"host resolves to a<br/>private address"| dead4["dead<br/>blocked_url"]
  c -->|"1xx, 3xx, or other 4xx"| dead2["dead<br/>http_1xx, http_3xx, http_4xx"]
  c -->|"408, 429, 5xx, timeout,<br/>network error, or<br/>unexpected error"| t{"Next attempt before<br/>deadline and under<br/>max attempts?"}
  t -->|yes| retry["retry_scheduled<br/>jittered delay"]
  t -->|no| dead3["dead<br/>deadline_exceeded, or<br/>last error kind"]
```

If a response status arrives, the status decides the outcome, even when the body then stalls or breaks. An unexpected error during an attempt is recorded as a retry with `error_kind` `internal_error`, so the attempt limit and the deadline still end the delivery.

The retry delay is `random.uniform(0, min(retry_cap_s, retry_base_s * 2**attempt))`, where `attempt` counts the attempts in the current retry window. A `Retry-After` header from the receiver raises the delay but is clamped to `retry_cap_s`. The deadline is `retry_deadline_s` after the first attempt of the window, and `retry_max_attempts` is a second limit. See [Delivery and retries](DESIGN.md#at-least-once-delivery-and-the-retry-schedule) for the numbers and the reasoning.

## Data model

```mermaid
erDiagram
  api_keys ||--o{ requests : "api_key_id"
  api_keys ||--o{ deliveries : "api_key_id"
  requests ||--o| deliveries : "request_id"
  requests ||--o{ delivery_attempts : "request_id"
  requests ||--o{ outbox : "request_id"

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
    text traceparent "trace context of the API request"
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
    int attempts_before_redelivery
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
  outbox {
    bigint id PK
    uuid request_id FK
    timestamptz created_at
  }
```

[`service/db/ddl.sql`](../service/db/ddl.sql) is the declared schema, and the migrations in `service/db/migrations/` bring a database to it. The diagram shows key columns only. `outbox` is written only with the `cdc` transport.

Notice these choices:

- **The request row is also the job.** An async request carries `status`, `lease_owner`, and `lease_expires_at`, so one table serves as the store and the queue. Partial indexes keep the queue lookups small: `requests_queued` covers only `queued` rows and `requests_running` covers only `running` rows.
- **Ids are UUIDv7.** They sort by creation time, so `ORDER BY id` is "oldest first", and the `GET /requests` cursor is the last id seen.
- **`text` is temporary.** The work input is cleared when the job finishes. `input_hmac` is a keyed hash (HMAC-SHA256) of a JSON array of the text, salt, iterations, and callback URL. It remains, so an `Idempotency-Key` can still be compared.
- **A delivery is a separate row.** A request can be done while its callback is still retrying. `delivery_attempts` holds one row per attempt and is the trace of the request.
- **The outbox is a log, not a queue.** Nothing reads it with a query: Debezium reads it from the write-ahead log. The compute worker deletes rows older than 24 hours.
- **API keys are stored hashed.** The table keeps `sha256(key)`. The `webhook_secret` is stored in clear text because the service needs it to sign.

## Production deployment (designed)

**Designed, not built.** This section describes where the system runs in production. For when each part becomes worth building, see [Not built, and when it becomes worth building](DESIGN.md#not-built-and-when-it-becomes-worth-building).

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

The job path is the [built CDC transport](#opt-in-job-transport-outbox-and-cdc) on managed services. Notice three choices:

- **Separate sync and async API services** from one image. A storm of `/sync` requests can't fail the health checks of the async service.
- **The delivery workers have no direct route to the internet.** They reach receivers only through Smokescreen, which is a second wall behind the in-app address check.
- **Autoscaling uses oldest job age**, not CPU, because job age is the signal that callers feel.

Other production details: RDS Proxy for application pools (Debezium connects to RDS directly, because the proxy can't carry replication), Debezium offsets stored in Kafka instead of a local file, failover replication slots on Postgres 17 and later, uvicorn keep-alive longer than the ALB idle timeout, secrets in Secrets Manager, migrations as a pre-deploy task, and daily partitions for retention.
