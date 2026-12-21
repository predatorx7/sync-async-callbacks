# Design

This document explains why the system is built the way it is. For what the system is and how its parts connect, see [ARCHITECTURE.md](ARCHITECTURE.md). Load-test results are in the README and in `load/results/`; this document doesn't repeat them.

Numbers in this document are of two kinds:

- **Measured** means someone ran it on a 12-core laptop with Python 3.13. Treat these as orders of magnitude, not as capacity claims.
- **Checked** means the arithmetic or a simulation was verified. The text says which.

Everything else is a design target.

## Contents

1. [Decisions](#decisions)
2. [Consistency and availability per boundary](#consistency-and-availability-per-boundary)
3. [What happens when a dependency fails](#what-happens-when-a-dependency-fails)
4. [Ordering and timing guarantees](#ordering-and-timing-guarantees)
5. [Edge cases](#edge-cases)
6. [Standards followed](#standards-followed)
7. [Not built, and when it becomes worth building](#not-built-and-when-it-becomes-worth-building)
8. [References](#references)

## Decisions

### The work function

**Context.** Both endpoints run the same deterministic work. The work has to load the CPU enough to show overload on a laptop, have a cost you can tune with one number, and give the same output for the same input so that a retry is safe.

**Decision.** `derive(text, salt, iterations)` computes PBKDF2-HMAC-SHA256 ([RFC 8018](https://www.rfc-editor.org/rfc/rfc8018)). It runs in a thread pool with one thread per CPU core. `WORK_EXECUTOR=process` switches to a process pool.

**Why.**

- `hashlib.pbkdf2_hmac` releases the GIL, so threads use every core. Measured: 8 jobs took 220 ms in sequence and 36 ms on 8 threads.
- One job at 100,000 iterations takes about 28 ms (measured), and `iterations` scales the cost linearly, up to `max_iterations`.
- The same input always gives the same digest, so a job that runs twice produces the same result.
- Threads and processes performed alike. Measured: about 270 jobs/s on threads and 288 jobs/s on processes. Threads are the default because they are lighter; processes add crash isolation and the option to kill a stuck job.

**Trade-offs and alternatives.**

| Alternative | Why not |
| --- | --- |
| `sleep()` | Uses no CPU, so it fakes overload. |
| One SHA-256 | Takes microseconds, so it can't overload anything. |
| bcrypt | Cost doubles per step, which is too coarse, and it needs an extra package. |
| scrypt, Argon2 | Memory-hard: memory runs out before CPU does. |
| Pure-Python loop | Holds the GIL, so threads don't help. |
| Call to an outside API | Not deterministic. |

### Postgres as store and queue, and when to move to a broker

**Context.** The service must store every request, list recent ones, and trace each async request through its callback attempts. It also needs a job queue and a delivery queue with leases and retries.

**Decision.** Postgres is both. An async request row is also the job. Workers claim rows with `FOR UPDATE SKIP LOCKED` and a lease, and every queue step is a SQL function (`claim_jobs`, `complete_job`, `fail_job`, `claim_deliveries`, `record_attempt`, `redeliver`). `complete_job` saves the result and creates the delivery in one transaction.

**Why.**

- One system holds the data and the queue, so there is no two-system gap in which a job is accepted but not queued, or finished but not recorded.
- `SKIP LOCKED` lets workers claim in parallel without waiting for each other ([PostgreSQL documentation](https://www.postgresql.org/docs/current/sql-select.html#SQL-FOR-UPDATE-SHARE)).
- A lease makes a crash safe: when a worker dies, the lease expires and another worker claims the job. The work is deterministic, so the rerun is harmless. The status check in `complete_job` makes sure that only the first finisher counts.
- The functions are the only code that writes queue state, so the rules for it live in one file you can read: [`service/db/functions.sql`](../service/db/functions.sql).

**Trade-offs and alternatives.**

Postgres stops being a good queue at some volume, because every job is several row updates and each update leaves a dead row (MVCC). A worked example (checked): at 1,000 jobs/s with 4 updates per job, the table gains 4,000 dead rows per second. A report query that runs for 10 minutes holds back cleanup (vacuum), which leaves 2.4 million dead rows. Claims slow down, the queue grows, and the extra delay feeds more load. One primary also takes all writes, and queue churn competes with application queries.

Move the job transport off Postgres when one of these shows up in the metrics, not before:

- Oldest job age grows while workers are idle or claim latency rises.
- Vacuum can't keep up with queue churn.
- Several independent systems need to consume the same job events.

First fixes, in order: partition by day so you can drop old data instantly, batch claims, and move the queue to its own server. The last one needs the outbox below, because one transaction can't span two servers.

**The designed transport: transactional outbox and CDC (not built).** The API writes the request and an `outbox` row in one transaction. [Debezium](https://debezium.io) reads the outbox from the write-ahead log and publishes to Apache Kafka, keyed by caller. Compute workers form a consumer group. The rule to keep: no lost jobs (a `202` without a job) and no ghost jobs (a job without its request). The design handles failures like this:

- **Duplicates and crashes.** A worker skips a message only if the request already finished. A job left `running` by a crashed worker runs again. Saving the result and creating the delivery is one conditional transaction, so one finisher wins.
- **Offsets.** A consumer pauses a partition when its slots are full. Per partition it commits only the highest offset below which every job is saved, because jobs finish out of order.
- **WAL growth.** An unread replication slot keeps WAL on disk until the disk fills. Set `max_slot_wal_keep_size` so Postgres drops the slot instead of filling the disk, and alert on slot lag. Run a Debezium heartbeat so the slot advances when the outbox is quiet. Make Debezium ignore deletes, so cleaning the outbox emits nothing. Store Debezium offsets durably, in Kafka or Redis, not in a local file. On Postgres 17 and later, failover slots survive a primary switch.
- **Fallback.** While the slot is unhealthy, a job republishes `queued` requests older than a threshold. It never runs during a normal backlog.

Delivery stays in Postgres in both designs. Kafka handles per-message retry delays poorly (one slow message blocks the ones behind it), and a table with `next_attempt_at` handles them well.

Options considered for the relay: Debezium Server (most proven, needs Java), your own relay on `pglogrepl` (no Java, but you own every edge case), and Conduit or Sequin (no Java, less proven). A polling relay is simpler but adds constant query load and latency. At broker scale: SQS (managed, visibility timeout works as a lease, built-in dead-letter queue), RabbitMQ (routing, priorities, delayed retries), Kafka (replayable log, many consumers). Task libraries such as Celery, RQ, arq and Dramatiq need Redis or RabbitMQ beside Postgres, which brings back the two-system gap; Temporal and Hatchet are heavy. `pgmq` and Procrastinate stay inside Postgres, and `pgmq` is the drop-in if you outgrow the hand-written functions.

### At-least-once delivery and the retry schedule

**Context.** The receiver may be down, slow, or wrong. Exactly-once delivery over HTTP is impossible: if the connection drops after the receiver processed the request, the sender can't know.

**Decision.** Delivery is at least once. The delay before attempt *n* is `random.uniform(0, min(4 h, 5 s × 2^n))`, which is exponential backoff with full jitter. The delivery stops 24 hours after the first attempt, or after 30 attempts, and becomes `dead`. The caller can then run `POST /requests/{id}/redeliver`. Every attempt writes a `delivery_attempts` row. Every callback carries a `webhook-id` that is the same on every retry, so a receiver can drop duplicates.

**Why.**

- **Jitter.** After an outage, every failed callback would otherwise retry at the same instant and knock the receiver down again ([AWS Builders' Library](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/)).
- **24 hours.** It covers an overnight outage plus a working day to fix it. Older results are usually stale. Results stay readable after `dead`, and `redeliver` sends them again. For comparison, Stripe retries for up to three days. The value is a setting.
- **Checked numbers.** An earlier schedule (15 tries, 15-minute cap) ends within 1.28 hours and never reaches 24 hours. The current schedule was simulated 100,000 times: the median run makes 23 attempts, and 99% make 29 or fewer.
- **Lease longer than the timeout.** The delivery lease is 60 s and the attempt timeout is 10 s total, so a live attempt is never stolen. A worker that lost its lease can't write a result.

**Trade-offs and alternatives.** A receiver that returns a 2xx after the service timed out gets a duplicate. This is the cost of at-least-once, and the receiver must deduplicate. Retrying forever would never lose a result but would pile up work for receivers that are gone for good.

### Which responses are retried

**Context.** Some failures fix themselves and some never do. Retrying the second kind wastes capacity and can hurt a third party.

**Decision.**

| Response | Action | `error_kind` |
| --- | --- | --- |
| 2xx | Delivered | none |
| 408, 429 | Retry | `http_408`, `http_429` |
| 5xx | Retry | `http_5xx` |
| Timeout, connect, TLS, DNS error | Retry | `timeout`, `connect_error`, `tls_error`, `dns_error` |
| 3xx | Dead | `http_3xx` |
| Other 4xx | Dead | `http_4xx` |
| Blocked URL | Dead | `blocked_url` |
| Caller's key revoked | Dead | `key_revoked` |
| Next attempt past the 24 h deadline | Dead | `deadline_exceeded` |
| Attempt limit reached | Dead | the last attempt's kind |

A `Retry-After` header raises the delay, and the delay is clamped to the 4-hour cap.

**Why.** A 4xx means the request itself is wrong, so sending it again gives the same answer. Retrying every 4xx would also give an attacker leverage: aim 1,000 requests at a victim's URL that answers 404, and about 23,000 hits reach the victim (1,000 × the median 23 attempts, checked). Redirects are never followed, because a redirect can point to an internal address.

**Trade-offs and alternatives.** A receiver that briefly returns 401 or 404 during a deploy sends its callbacks to `dead`, and the caller must redeliver. That costs one call and is safer than amplification. `error_kind` is a coarse category: it never holds an IP address or a response body, so the delivery trace can't be used to scan networks.

### SSRF guard

**Context.** The caller chooses a URL and the service sends a request to it from inside your network. Without checks, a caller can reach internal services, cloud metadata endpoints, or the database (server-side request forgery, [CWE-918](https://cwe.mitre.org/data/definitions/918.html)).

**Decision.** Two checks:

1. At admission, `parse_callback_url` checks syntax only: length up to 2,048 characters, `https`, no user info, a host, and port 443 in production. It does no DNS lookup.
2. On every delivery attempt, a custom aiohttp resolver resolves the host and refuses to connect unless every returned address is globally routable (IPv4-mapped IPv6 addresses are unwrapped first). aiohttp connects to the checked IP and keeps the host name for TLS server name indication and the `Host` header. Redirects are off, the response is read up to `callback_max_response_bytes` (4 KB) and then closed, and timeouts are 3 s to connect and 10 s total.

**Why.**

- Checking and connecting to the same resolved address closes the DNS-rebinding gap between "check" and "use".
- Checking on every attempt means a host that was public yesterday and private today is refused today. DNS answers are never cached.
- Syntax-only admission keeps DNS off the request path, so a slow resolver can't slow `/async`.
- The address rules follow [RFC 6890](https://www.rfc-editor.org/rfc/rfc6890) and the [OWASP SSRF cheat sheet](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html).

**Trade-offs and alternatives.** The check lives in the application, so a bug there is a hole. In production, an egress proxy ([Smokescreen](https://github.com/stripe/smokescreen)) is a second wall, and delivery workers get no other route out (designed, not built). `httpx` would work, but pinning an IP while keeping SNI is awkward there. In development, `CALLBACK_ALLOW_PRIVATE` lets one named `host:port` through, for the local receiver; leave it empty in production.

### Per-caller signing with fresh timestamps

**Context.** A receiver needs to know a callback came from this service and wasn't replayed.

**Decision.** Callbacks follow [Standard Webhooks](https://www.standardwebhooks.com): the headers `webhook-id`, `webhook-timestamp`, and `webhook-signature`, where the signature is `v1,` plus the base64 HMAC-SHA256 of `{id}.{timestamp}.{body}`. Each caller has its own secret (`api_keys.webhook_secret`). `webhook-id` is the request id and stays the same across retries. The timestamp and signature are new on every attempt.

**Why.**

- A shared secret would let caller A forge callbacks that look like they went to caller B. Per-caller secrets limit a leak to one caller.
- A fresh timestamp lets the receiver reject old captured requests (a typical window is 5 minutes) even for the 10th retry of a callback that is hours old. A fixed timestamp would force the receiver to accept stale ones.
- A stable `webhook-id` gives the receiver a deduplication key.

**Trade-offs and alternatives.** The secret is stored as plain text, because the service needs it to sign. Secret rotation (sign with the current and the previous secret) isn't built. [RFC 9421](https://www.rfc-editor.org/rfc/rfc9421) HTTP message signatures are the heavier IETF alternative; Standard Webhooks has libraries in most languages.

### Admission, backpressure, and fair share

**Context.** Arrivals can exceed capacity. Without limits, a queue grows without bound and every caller waits, including the ones who behaved. Overload can also sustain itself: retries and slow responses create more load, which keeps the system overloaded (see [Metastable failures](#references)).

**Decision.** Refuse early and cheaply, queue only where waiting helps, and push pressure back to its source. Every refusal carries `Retry-After`.

- `POST /sync` has no buffer. If no work slot frees within 200 ms, the API answers `503`.
- `POST /async` is the buffer, up to a delay target. It answers `429` when the oldest queued job is older than `queue_delay_target_s` (30 s by default), or when the caller's outstanding count has reached its `max_outstanding`.
- The compute worker publishes two kinds of gauge to Redis every second with a 5-second TTL: the age of the oldest `queued` request, and each caller's outstanding count. Outstanding means async requests that are `queued` or `running`, plus deliveries that are not yet `delivered` or `dead`. Admission reads only Redis, so refusing load never queries Postgres.
- Workers pull: each takes only as many jobs as it has free slots.
- The delivery worker caps in-flight attempts per callback host (`delivery_host_cap`) inside `claim_deliveries`, so a slow host can't take every slot.

**Why.**

- **Delay target.** Limiting by queue delay instead of queue length follows the CoDel idea ([CoDel](#references)): a long queue of fast jobs is fine, and a short queue of slow ones is not. By Little's law, delay is what callers feel.
- **Fair share counts undelivered callbacks.** A caller whose receiver is down accumulates outstanding work and gets `429` alone. Other callers are unaffected.
- **Example (checked).** Suppose capacity is 280 jobs/s and arrivals are 400/s. With no limit, the backlog grows by 120 jobs/s, which is 7,200 jobs after 60 s, and the newest job waits 7,200 / 280 = 25.7 s. The number keeps growing for as long as the overload lasts. With the limits, the excess gets an instant `429`, and accepted work stays fast. The 280 jobs/s is the measured ceiling at 100,000 iterations.

**Trade-offs and alternatives.**

- The gauges are up to a few seconds old, so a burst can overshoot the cap briefly.
- If the compute worker stops, the gauges expire after 5 seconds and admission opens. See [known gaps](#known-gaps).
- The per-host cap is approximate when several workers claim at the same instant.
- Alternatives: a hard queue-length limit (simple, but blind to job cost), per-request deadlines (see [Breakwater and DAGOR](#references)), and a Postgres count on every request (adds load exactly when load is the problem).

### Rate limiting in Redis, and what fails open

**Context.** One caller's burst shouldn't consume another caller's share, and the limiter must itself be cheap.

**Decision.** A token bucket per API key in Redis, in one Lua script, using the key's `rate_per_sec` and `burst`. Over the limit gives `429` with `Retry-After`.

**Why.** The script reads and updates the bucket atomically, so replicas share one count. In-process counters break with more than one API replica. Postgres counters add a write to every request.

**What fails open and what fails closed.**

| Check | Redis error | Reason |
| --- | --- | --- |
| Rate limit | Allow | A cache outage shouldn't take the API down. The queue admission and the thread pool still bound the load. |
| Admission gauges | Admit | Same reason. |
| Authentication | Read Postgres | Authentication never fails open. A miss or an error falls back to the database. |

**Trade-offs and alternatives.** While Redis is down, rate limits don't apply, so a noisy caller is bounded only by admission and by compute slots. The key cache has a 60-second TTL, so a revoked key can still authenticate from the cache for up to 60 seconds.

### Idempotency

**Context.** A caller that times out on `POST /async` can't tell whether the job exists. Retrying could create a second one.

**Decision.** An optional `Idempotency-Key` header (up to 255 characters). The pair (API key, idempotency key) is unique in the database. The same key with the same input returns `202` with the existing id. The same key with different input returns `422`. "Same input" is compared through `input_hmac`, a keyed hash of text, salt, iterations, and callback URL.

**Why.** A unique index decides the race, so two simultaneous retries create one row. The keyed hash lets the service compare inputs after it cleared `text`, and a leaked database doesn't allow guessing inputs offline.

**Trade-offs and alternatives.** The header follows an IETF draft, not a final standard. Keys are scoped per caller and never expire in this build. There is no result cache: the load test must measure real work, and storing derived keys by input is a security risk. The idempotency key is the only replay.

### Error format

**Decision.** Every error is `application/problem+json` ([RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)) with `type` (`/problems/<slug>`), `title`, `status`, `detail`, `instance`, and `errors` for validation failures. FastAPI's own 422 response is replaced so that validation errors have the same shape.

**Why.** One format means one client code path. A failed job's error in the callback uses the same problem object.

**Trade-offs and alternatives.** The `type` URIs are relative paths and don't resolve to documents yet.

### Raw SQL and SQL functions, not an ORM

**Context.** The interesting logic is the queue: leases, `SKIP LOCKED`, atomic state changes, and per-host caps.

**Decision.** The API and workers use psycopg with hand-written SQL. [`ddl.sql`](../service/db/ddl.sql) is the single source of truth for the schema, and queue transitions are SQL functions.

**Why.**

- An ORM hides the statements that matter most for correctness and performance here: `FOR UPDATE SKIP LOCKED`, partial indexes, and conditional updates.
- A function runs in one round trip and one transaction, so a worker can't leave a half-done transition.
- You can read and test the queue in `psql` without running Python.

**Trade-offs and alternatives.** Callers of the functions aren't type-checked against the SQL by a compiler. A code generator such as [sqlc](https://github.com/sqlc-dev/sqlc-gen-python) would fix that and is not built. Migrations aren't built either: the schema applies once when the database is created (see [Not built](#not-built-and-when-it-becomes-worth-building)).

### Open-model load testing

**Context.** A load generator that waits for each response before sending the next request slows down exactly when the service does. That hides overload (coordinated omission), and real callers don't wait for each other ([Open versus closed](#references)).

**Decision.** The k6 scripts use arrival-rate executors (`constant-arrival-rate`, `ramping-arrival-rate`), which start requests on a schedule regardless of responses. A receiver records the arrival time of every callback, and the report script waits for a drain window before it counts. The report counts `429` and `503` as "refused on purpose", separate from errors, and counts callbacks that never arrive.

**Why.** Counting time-to-callback only for callbacks that arrived would hide the ones that didn't. The drain window and the missing count remove that bias.

**Trade-offs and alternatives.** A laptop test shares one machine between the load generator, the service, and the database, so absolute numbers are small. Locust is closed-loop by default; vegeta and wrk2 have no scenarios.

### Privacy of the input text

**Context.** `text` can be password-like.

**Decision.** The service clears `text` from the row when the job finishes, and keeps only `input_hmac`. Logs never contain request bodies, API keys, secrets, or resolved IP addresses. The `GET /requests/{id}` response never includes `text`.

**Why.** The text is needed only until the work is done.

**Trade-offs and alternatives.** Clearing a column doesn't erase the old row version from the write-ahead log or from backups. The production answer is envelope encryption with a key management service before insert (not built). A queued job still holds its text in the table.

## Consistency and availability per boundary

Each boundary picks consistency or availability when its other side is unreachable. The "Else" column is the choice when nothing is broken: latency or consistency (the PACELC trade-off).

| Boundary | When partitioned | Else | Why |
| --- | --- | --- | --- |
| API ↔ Postgres | Consistency first: answer `503` | Consistency | One primary, transactions. A `202` means the row exists. |
| API ↔ Redis, authentication | Consistency first: read Postgres | Cached up to 60 s | A revoked key must not pass for long. |
| API ↔ Redis, rate limit and admission | Availability first: allow | Gauges up to a few seconds old | Refusing everyone because a cache is down is worse than briefly not limiting. |
| Worker ↔ receiver | Availability first: keep retrying for up to 24 h | At least once | Receivers can duplicate and must deduplicate. |
| Postgres → Kafka (designed) | Availability first: the outbox keeps rows while Kafka is down | At least once | A consumer skips finished requests, so duplicates are harmless. |

## What happens when a dependency fails

| Failure | Signal | Automatic behavior | What the caller sees |
| --- | --- | --- | --- |
| Redis down | `/readyz` returns `503`; Redis errors in logs | Authentication reads Postgres; rate limit and admission allow everything; workers can't publish gauges, which expire | Requests succeed, with no `429` from limits. Latency is higher because of the Postgres lookups. |
| Postgres down | `/readyz` returns `503`; pool timeouts | The API answers `503` on both endpoints (cached keys still pass authentication, but the insert fails); workers retry their loops, and their leases expire; nothing is lost | `503` with a problem body. Accepted jobs resume when Postgres returns. |
| A callback host down or slow | Attempts with `error_kind` `timeout`, `connect_error`, or `http_5xx`; `retry_scheduled` count grows | Backoff with jitter; the per-host cap limits in-flight attempts; after 24 h the delivery goes `dead` | Other callers: nothing. This caller: its outstanding count grows until `/async` returns `429`. `GET /requests/{id}` shows every attempt. |
| Compute saturation | Oldest queued age rises; `/sync` slot waits time out | `/sync` answers `503` after 200 ms; `/async` answers `429` once the oldest job passes the delay target | `Retry-After` on every refusal. Accepted work stays fast. |

## Ordering and timing guarantees

**What the system promises:**

- A `202` means the request is stored. It will run and a callback will be attempted.
- A callback is delivered at least once or ends `dead`, and `dead` is visible in `GET /requests/{id}`.
- Jobs are claimed oldest first. Deliveries are claimed oldest `next_attempt_at` first, with a cap per callback host.
- `webhook-id` is the same on every attempt of one callback.
- Ids are UUIDv7 ([RFC 9562](https://www.rfc-editor.org/rfc/rfc9562)), so they sort by creation time. `GET /requests` returns newest first by id.

**What it doesn't promise:**

- Callbacks don't arrive in request order. Jobs finish out of order in the pool, and a retrying callback doesn't block newer ones.
- No exactly-once delivery.
- No strict per-key ordering.
- No bound on time-to-callback during overload or while a receiver is down, beyond the 24-hour retry deadline.

**What a receiver does:**

1. Verify the signature and reject timestamps older than your window, for example 5 minutes.
2. Deduplicate on `webhook-id`. Store it when you process the callback, and return `2xx` for a repeat.
3. Handle out-of-order callbacks. Compare the UUIDv7 ids, or `finished_at`, with the last one you applied, and ignore an older one. The work is a pure function of its input, so applying a result twice or late doesn't change it, and most receivers need only the deduplication.

## Edge cases

These cases are handled by the built system.

**Input**

- Empty or oversize body: bytes are counted while reading, so a body over `max_body_bytes` is refused with `413` without being read in full.
- `iterations` over the cap, `text` or `salt` out of range, or unknown fields: `422` problem with an `errors` list.
- Missing, unknown, or revoked API key: `401`.
- Same `Idempotency-Key` with a different body: `422`. The same body: `202` with the existing id.

**Callback URL**

- `http` outside development, an IP literal, user info, a URL over 2,048 characters, or a port other than 443 in production: refused at admission.
- A host that resolves to a private, loopback, link-local, or IPv4-mapped IPv6 address, or to a mix that includes one: refused at attempt time and recorded as `blocked_url`.
- DNS rebinding between check and connect: the connection goes to the checked address.

**Receiver**

- Slow receiver: attempt times out at 10 s and retries.
- Endless response body: reading stops at 4 KB and the connection closes.
- Redirect: not followed; the delivery goes `dead`.
- `410` or another 4xx except 408 and 429: `dead`.
- `429` with `Retry-After`: the retry waits at least that long, up to 4 hours.
- TLS error: retried.
- `2xx` after the service already timed out: a duplicate callback, deduplicated by the receiver through `webhook-id`.

**Workers**

- Compute worker crash mid-job: the lease expires and another worker claims the job. After `job_max_attempts` claims, the job goes `failed` and the failure is delivered.
- Two workers, one job: `SKIP LOCKED` prevents a double claim, and the status check in `complete_job` lets one finisher win.
- Delivery worker crash after sending but before recording: the lease expires and the callback is sent again, so the receiver sees a duplicate.
- Stale worker writes: `record_attempt` changes nothing when the worker no longer owns the lease.
- Shutdown: on SIGTERM, workers stop claiming, finish what is in flight, and exit.

**Load**

- Spike above capacity: instant `429` or `503` with `Retry-After`, while accepted work stays fast.
- One noisy caller: bounded by its rate limit and its `max_outstanding`.
- All callbacks failing for one host: backoff with jitter and a per-host cap.
- Redis down: rate limit and admission allow requests, and authentication reads Postgres.
- Postgres down: `503` on both endpoints.

### Known gaps

- If the compute worker is down, its gauges expire in 5 seconds and admission opens. Jobs keep queuing while nothing consumes them.
- The per-host cap in `claim_deliveries` is approximate when several delivery workers claim at the same time.
- Key revocation takes up to 60 seconds to pass through the Redis key cache.
- Webhook secrets can't rotate without downtime, and there is no endpoint to change them.
- `text` remains in the write-ahead log and in backups after it is cleared, and a queued job holds it.
- There is no per-host circuit breaker. A dead host costs one attempt per retry, and the per-host cap bounds how many run at once.
- The schema has no migration tooling and no retention job. Old rows stay.
- The `type` URIs in problem responses don't resolve.

## Standards followed

"Follows" means the design uses the standard as a guide. It doesn't claim certification or full compliance.

| Standard | Where it's used |
| --- | --- |
| [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110) (HTTP semantics) | Status codes, `Retry-After`, `Location`, conditional requests |
| [RFC 9111](https://www.rfc-editor.org/rfc/rfc9111) (HTTP caching) | `ETag`, `If-None-Match`, `Cache-Control` on `GET /requests/{id}` |
| [RFC 6585](https://www.rfc-editor.org/rfc/rfc6585) | `429 Too Many Requests` |
| [RFC 8288](https://www.rfc-editor.org/rfc/rfc8288) (web linking) | `Link: rel="next"` on `GET /requests` |
| [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) (problem details) | All error responses and the error in failed callbacks |
| [RFC 9562](https://www.rfc-editor.org/rfc/rfc9562) (UUIDv7) | Primary keys, cursors, and ordering |
| [RFC 3339](https://www.rfc-editor.org/rfc/rfc3339) (timestamps) | Timestamps in JSON bodies |
| [RFC 8259](https://www.rfc-editor.org/rfc/rfc8259) (JSON) | Request and callback bodies |
| [RFC 8018](https://www.rfc-editor.org/rfc/rfc8018) (PBKDF2) | The work function |
| [RFC 2104](https://www.rfc-editor.org/rfc/rfc2104) (HMAC) and [FIPS 180-4](https://csrc.nist.gov/pubs/fips/180-4/upd1/final) (SHA-256) | Callback signatures, API key hashes, input hash |
| [RFC 4648](https://www.rfc-editor.org/rfc/rfc4648) (base64) | Signature encoding |
| [RFC 6890](https://www.rfc-editor.org/rfc/rfc6890) (special-purpose addresses) | SSRF address check |
| [RFC 6066](https://www.rfc-editor.org/rfc/rfc6066) (TLS extensions, SNI) | Host name kept for TLS when connecting to the checked IP |
| [Standard Webhooks](https://www.standardwebhooks.com) (community specification) | Callback headers and signature |
| [OpenAPI 3.1](https://spec.openapis.org/oas/v3.1.0) (community specification) | Generated API description |
| [Idempotency-Key header](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/) (IETF **draft**) | `POST /async` |
| [OWASP API Security Top 10 2023](https://owasp.org/API-Security/editions/2023/en/0x11-t10/) (API4 resource consumption, API7 server-side request forgery) and [CWE-918](https://cwe.mitre.org/data/definitions/918.html) | Admission, limits, SSRF guard |
| [UML 2.5.1](https://www.omg.org/spec/UML/2.5.1) | Sequence and state diagram notation, as far as Mermaid supports it |
| [C4 model](https://c4model.com) | Context and container diagrams. C4 is a convention, not an ISO standard. |
| [W3C Trace Context](https://www.w3.org/TR/trace-context/) | Designed, not built: `traceparent` on callbacks |

## Not built, and when it becomes worth building

| Item | Build it when |
| --- | --- |
| Transactional outbox and CDC (Debezium, Kafka) for job transport | The Postgres queue shows the symptoms in [Postgres as store and queue](#postgres-as-store-and-queue-and-when-to-move-to-a-broker), or several systems must consume job events. The delivery queue stays in Postgres. |
| AWS deployment (ECS Fargate, separate sync and async API services, RDS Multi-AZ, MSK, ElastiCache, ALB with WAF, Smokescreen, autoscaling on oldest job age) | You run it for real callers. See [ARCHITECTURE.md](ARCHITECTURE.md#production-deployment-designed). |
| OpenTelemetry traces and metrics | You need one trace across API, job, and every attempt, or alerts on queue age and dead count. Until then, JSON logs with `request_id` and the `delivery_attempts` table are the trace. |
| Per-host circuit breaker | A few dead hosts waste a noticeable share of delivery capacity, even with the per-host cap. |
| Migrations with [pg-schema-diff](https://github.com/stripe/pg-schema-diff) | The first schema change on a database that holds data you keep. |
| Table partitioning for retention | Old `requests` and `delivery_attempts` rows slow queries or vacuum. Drop whole partitions instead of deleting rows. |
| Registered webhook endpoints | Callers want many event types or several subscribers, or you need to verify that a caller owns its endpoint. |
| Key self-service | Outside customers sign up themselves. Hashed keys with scopes, or OAuth 2.0 client credentials. |
| Multi-region | The service level must survive the loss of a region, or data must stay in one region. |
| Strict per-key ordering | Receivers apply changes in sequence, such as a ledger. |
| Secret rotation (current and previous secret) | You need to change a caller's secret without downtime. |
| CLI client | People call the API by hand often enough that `curl` is the bottleneck. |

## References

Specifications and guides

- [RFC 9457: Problem details for HTTP APIs](https://www.rfc-editor.org/rfc/rfc9457)
- [RFC 9562: UUIDs (includes UUIDv7)](https://www.rfc-editor.org/rfc/rfc9562)
- [RFC 8018: PKCS #5 (PBKDF2)](https://www.rfc-editor.org/rfc/rfc8018)
- [RFC 6890: Special-purpose IP address registries](https://www.rfc-editor.org/rfc/rfc6890)
- [RFC 9421: HTTP message signatures](https://www.rfc-editor.org/rfc/rfc9421)
- [Standard Webhooks](https://www.standardwebhooks.com)
- [OWASP: Server-side request forgery prevention cheat sheet](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html)
- [OWASP API Security Top 10, 2023](https://owasp.org/API-Security/editions/2023/en/0x11-t10/)
- [AWS Builders' Library: Timeouts, retries, and backoff with jitter](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/)
- [k6: Open and closed models](https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/open-vs-closed/)
- [C4 model](https://c4model.com) and [Mermaid](https://mermaid.js.org)

Papers

- Dean and Barroso, [The Tail at Scale](https://research.google/pubs/the-tail-at-scale/), Communications of the ACM, 2013.
- Bronson and others, [Metastable Failures in Distributed Systems](https://sigops.org/s/conferences/hotos/2021/papers/hotos21-s11-bronson.pdf), HotOS 2021.
- Schroeder, Wierman, and Harchol-Balter, [Open Versus Closed: A Cautionary Tale](https://www.usenix.org/legacy/event/nsdi06/tech/full_papers/schroeder/schroeder.pdf), NSDI 2006.
- Cho and others, [Breakwater: Overload control for microsecond-scale RPCs](https://www.usenix.org/conference/osdi20/presentation/cho), OSDI 2020.
- Zhou and others, [Overload control for scaling WeChat microservices (DAGOR)](https://dl.acm.org/doi/10.1145/3267809.3267823), SoCC 2018.
- Nichols and Jacobson, [Controlling queue delay (CoDel)](https://queue.acm.org/detail.cfm?id=2209336), ACM Queue, 2012.
- Little's law: Little, "A proof for the queuing formula L = λW", Operations Research, 1961.

Systems

- [PostgreSQL: SELECT, locking clause (`FOR UPDATE SKIP LOCKED`)](https://www.postgresql.org/docs/current/sql-select.html#SQL-FOR-UPDATE-SHARE)
- [PostgreSQL: Logical replication](https://www.postgresql.org/docs/current/logical-replication.html)
- [Debezium](https://debezium.io) and [Apache Kafka](https://kafka.apache.org)
- [Smokescreen](https://github.com/stripe/smokescreen)
- [pg-schema-diff](https://github.com/stripe/pg-schema-diff)
- [sqlc-gen-python](https://github.com/sqlc-dev/sqlc-gen-python)
