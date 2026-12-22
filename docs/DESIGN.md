# Design

This document explains why the system is built the way it is. For what the system is and how its parts connect, see [ARCHITECTURE.md](ARCHITECTURE.md). The README and `load/results/` hold the load-test results. This document quotes a measurement only where it supports a decision.

Numbers in this document are of two kinds:

- **Measured** means someone ran it on one 12-core laptop with Python 3.13. For load tests, the load generator, the service, and the receiver shared that laptop, and each job ran 100,000 iterations. Treat these as orders of magnitude, not as capacity claims.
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
- Threads and processes performed alike in a short comparison. Threads are the default because they are lighter; processes add crash isolation and the option to kill a stuck job.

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

**Decision.** Postgres is both. An async request row is also the job. Workers claim rows with `FOR UPDATE SKIP LOCKED` and a lease, and every queue step is a SQL function (`claim_jobs`, `claim_job_by_id`, `start_jobs`, `complete_job`, `fail_job`, `claim_deliveries`, `record_attempt`, `redeliver`). `complete_job` saves the result and creates the delivery in one transaction.

**Why.**

- One system holds the data and the queue, so there is no two-system gap in which a job is accepted but not queued, or finished but not recorded.
- `SKIP LOCKED` lets workers claim in parallel without waiting for each other ([PostgreSQL documentation](https://www.postgresql.org/docs/current/sql-select.html#SQL-FOR-UPDATE-SHARE)).
- A lease makes a crash safe: when a worker dies, the lease expires and another worker claims the job. The work is deterministic, so the rerun is harmless. `start_jobs` is the only statement that starts a job, and it rechecks the job's state, so two workers never start the same one. The status check in `complete_job` makes sure that only the first finisher counts.
- The functions are the only code that writes queue state, so the rules for it live in one file you can read: [`service/db/functions.sql`](../service/db/functions.sql).

**Trade-offs and alternatives.**

Postgres stops being a good queue at some volume, because every job is several row updates and each update leaves a dead row (MVCC). A worked example (checked): at 1,000 jobs/s with 4 updates per job, the table gains 4,000 dead rows per second. A report query that runs for 10 minutes holds back cleanup (vacuum), which leaves 2.4 million dead rows. Claims slow down, the queue grows, and the extra delay feeds more load. One primary also takes all writes, and queue churn competes with application queries.

Move the job transport off Postgres when one of these shows up in the metrics, not before:

- Oldest job age grows while workers are idle or claim latency rises.
- Vacuum can't keep up with queue churn.
- Several independent systems need to consume the same job events.

First fixes, in order: partition by day so you can drop old data instantly, batch claims, and move the queue to its own server. The last one needs the outbox described in [the next decision](#outbox-and-cdc-job-transport-opt-in), because one transaction can't span two servers.

Options considered for a relay or broker beyond that: your own relay on `pglogrepl` (no Java, but you own every edge case), and Conduit or Sequin (no Java, less proven). A polling relay is simpler but adds constant query load and latency. At broker scale: SQS (managed, visibility timeout works as a lease, built-in dead-letter queue), RabbitMQ (routing, priorities, delayed retries), Kafka (replayable log, many consumers). Task libraries such as Celery, RQ, arq and Dramatiq need Redis or RabbitMQ beside Postgres, which brings back the two-system gap; Temporal and Hatchet are heavy. `pgmq` and Procrastinate stay inside Postgres, and `pgmq` is the drop-in if you outgrow the hand-written functions.

### Outbox and CDC job transport (opt-in)

**Context.** At some volume Postgres stops being a good queue (see above). A move to a broker must not create a gap in which a request is stored but never announced, or announced but never stored.

**Decision.** Built, and off by default. With `JOB_TRANSPORT=cdc` (`make up-cdc`, Compose profile `cdc`), the API inserts the request and an `outbox` row in one statement. [Debezium Server](https://debezium.io) reads the outbox through logical replication (`pgoutput`, publication `outbox_pub`, slot `outbox_slot`) and publishes each row to the Apache Kafka topic `jobs`, which has 12 partitions. The compute worker consumes the topic and claims each job by id with `claim_job_by_id`. Callbacks stay on the Postgres queue in both transports. The rule to keep: no lost jobs (a `202` without a job) and no ghost jobs (a job without its request). The build handles failures like this:

- **Duplicates and crashes.** `claim_job_by_id` returns nothing when the job is finished or another worker holds a live lease, so a message that arrives twice or late starts nothing. A job left `running` by a crashed worker runs again after its lease expires. Saving the result and creating the delivery is one conditional transaction, so one finisher wins.
- **Offsets.** The consumer pauses its partitions when every slot stays busy for more than one second. Per partition it commits only the highest offset below which every job has finished, because jobs finish out of order.
- **Fallback.** Every 5 seconds, the worker also claims directly from Postgres the jobs that stayed `queued` longer than `cdc_fallback_after_s` (30 by default) and the jobs whose lease expired. A stalled Debezium or Kafka delays jobs and doesn't lose them.
- **WAL growth.** An unread replication slot keeps WAL on disk until the disk fills. Postgres runs with `wal_level=logical` and `max_slot_wal_keep_size=1GB`, so it invalidates a stalled slot instead of filling the disk. Debezium runs a heartbeat with an action query, so the slot advances when the outbox is quiet. It ignores deletes, so the compute worker's cleanup of outbox rows older than 24 hours emits nothing.

**Why it's opt-in.** The Postgres queue is the default because it's enough for the load it was measured at, and it needs no extra service. The CDC transport adds two services (Kafka and a Java program) and one more thing that can stall. No test measured a throughput gain, and the job state still lives in `requests`, so the row updates remain. What the transport adds is a job event stream that other consumers can read, and a claim by id instead of a scan of the queued rows. Build on it when the symptoms above appear.

**What it costs.**

- **Latency.** Measured on the steady 300 requests/s run for 30 seconds, time to callback is p50 0.09 s, p95 0.19 s, p99 0.23 s with the Postgres transport, and p50 0.14 s, p95 0.24 s, p99 0.28 s with CDC. Nothing went missing in either run, and CDC produced no duplicates. The extra hop costs about 50 ms.
- **Failure handling.** With Debezium stopped, 20 requests stayed `queued`. The fallback claimed them at about 34 s and all were delivered. After Debezium restarted, the compute worker skipped the late messages, with no duplicate callbacks. With the compute worker killed mid-run in CDC mode, 9,000 requests were accepted, and none went missing or arrived twice.
- **Delay when the pipeline stalls.** A job that Kafka doesn't deliver waits at least `cdc_fallback_after_s` for the fallback.
- **Operations.** Debezium keeps its offsets in a file on a Docker volume, and the local Kafka is one node with no replication. If Postgres invalidates the slot at the WAL cap, you must drop the slot by hand before Debezium takes a new snapshot (see [Known gaps](#known-gaps)). `snapshot.mode=when_needed` then publishes the outbox rows again, and the duplicates are harmless.

**Alternatives.** A polling relay, your own relay on `pglogrepl`, and Conduit or Sequin are listed above. Debezium Server is the most proven option, and it needs Java.

Delivery stays in Postgres in both transports. Kafka handles per-message retry delays poorly (one slow message blocks the ones behind it), and a table with `next_attempt_at` handles them well.

### Workers wake when a slot frees

**Context.** A worker that sleeps on a timer while its slots are free leaves capacity idle.

**Decision.** The compute worker waits for a free slot instead of sleeping when every slot is busy, and the delivery worker wakes when its first running attempt finishes if it can claim nothing. The compute worker still polls every 0.1 s when it has free slots and finds no job.

**Why.** Measured before the change, the compute worker topped out near 120 jobs/s. After it, the worker peaks near 360 jobs/s.

### At-least-once delivery and the retry schedule

**Context.** The receiver may be down, slow, or wrong. Exactly-once delivery over HTTP is impossible: if the connection drops after the receiver processed the request, the sender can't know.

**Decision.** Delivery is at least once. The delay before attempt *n* is `random.uniform(0, min(4 h, 5 s × 2^n))`, which is exponential backoff with full jitter. The delivery stops 24 hours after the first attempt, or after 30 attempts, and becomes `dead`. The caller can then run `POST /requests/{id}/redeliver`. That call keeps the attempt numbering, so the trace never repeats a number, and gives the delivery a fresh budget of 30 attempts and a new 24-hour window (`attempts_before_redelivery` marks where the new budget starts). Every attempt writes a `delivery_attempts` row, and the worker tries that write up to three times. Every callback carries a `webhook-id` that is the same on every retry, so a receiver can drop duplicates.

**Why.**

- **Jitter.** After an outage, every failed callback would otherwise retry at the same instant and knock the receiver down again ([AWS Builders' Library](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/)).
- **24 hours.** It covers an overnight outage plus a working day to fix it. Older results are usually stale. Results stay readable after `dead`, and `redeliver` sends them again. For comparison, Stripe retries for up to three days. The value is a setting.
- **Checked numbers.** The schedule was simulated 300,000 times against a receiver that never answers: the median run makes 22 attempts, and 99% make 28 or fewer.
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
| 1xx as the final answer | Dead | `http_1xx` |
| 3xx | Dead | `http_3xx` |
| Other 4xx | Dead | `http_4xx` |
| Blocked URL | Dead | `blocked_url` |
| Caller's key revoked | Dead | `key_revoked` |
| Next attempt past the 24 h deadline | Dead | `deadline_exceeded` |
| Attempt limit reached | Dead | the last attempt's kind |
| Unexpected error in the attempt | Retry | `internal_error` |

A `Retry-After` header raises the delay, and the delay is clamped to the 4-hour cap. If the response status arrives and the body then stalls or breaks, the status decides the outcome. A body that fails after a `2xx` is still a delivery.

**Why.** A 4xx means the request itself is wrong, so sending it again gives the same answer. Retrying every 4xx would also give an attacker leverage: aim 1,000 requests at a victim's URL that answers 404, and about 22,000 hits reach the victim (1,000 × the median 22 attempts, checked). Redirects are never followed, because a redirect can point to an internal address.

**Trade-offs and alternatives.** A receiver that briefly returns 401 or 404 during a deploy sends its callbacks to `dead`, and the caller must redeliver. That costs one call and is safer than amplification. An unexpected error counts as a retry, so the attempt limit and the deadline still end a delivery that fails the same way every time. `error_kind` is a coarse category: it never holds an IP address or a response body, so the delivery trace can't be used to scan networks.

### SSRF guard

**Context.** The caller chooses a URL and the service sends a request to it from inside your network. Without checks, a caller can reach internal services, cloud metadata endpoints, or the database (server-side request forgery, [CWE-918](https://cwe.mitre.org/data/definitions/918.html)).

**Decision.** Two checks:

1. At admission, and again before every attempt, `parse_callback_url` checks syntax only: length up to 2,048 characters, no whitespace or control characters, `https`, no user info, a host, and port 443 in production. A host name must be a valid DNS name: at most 253 characters, with labels of 1 to 63 characters. An IP literal must be public, and forms such as `127.1` are refused. It does no DNS lookup.
2. On every delivery attempt, a custom aiohttp resolver resolves the host and refuses to connect unless every returned address is globally routable. An IPv6 address that embeds an IPv4 address (IPv4-mapped, NAT64 `64:ff9b::/96`, or IPv4-compatible `::/96`) is unwrapped, and the inner IPv4 address is checked. aiohttp connects to the checked IP and keeps the host name for TLS server name indication and the `Host` header. Redirects are off, the response is read up to `callback_max_response_bytes` (4 KB) and then closed, and timeouts are 3 s to connect and 10 s total.

**Why.**

- Checking and connecting to the same resolved address closes the DNS-rebinding gap between "check" and "use".
- Checking on every attempt means a host that was public yesterday and private today is refused today. DNS answers are never cached.
- Syntax-only admission keeps DNS off the request path, so a slow resolver can't slow `/async`.
- The address rules follow [RFC 6890](https://www.rfc-editor.org/rfc/rfc6890) and the [OWASP SSRF cheat sheet](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html).

**Trade-offs and alternatives.** The check lives in the application, so a bug there is a hole. In production, an egress proxy ([Smokescreen](https://github.com/stripe/smokescreen)) is a second wall, and delivery workers get no other route out (designed, not built). `httpx` would work, but pinning an IP while keeping SNI is awkward there. In development, `CALLBACK_ALLOW_PRIVATE` lets the `host:port` targets you list through, over plain `http` too, for the local receiver. It has no effect outside `ENV=dev`; leave it empty in production.

### Per-caller signing with fresh timestamps

**Context.** A receiver needs to know a callback came from this service and wasn't replayed.

**Decision.** Callbacks follow [Standard Webhooks](https://www.standardwebhooks.com): the headers `webhook-id`, `webhook-timestamp`, and `webhook-signature`, where the signature is `v1,` plus the base64 HMAC-SHA256 of `{id}.{timestamp}.{body}`. Each caller has its own secret (`api_keys.webhook_secret`). `webhook-id` is the request id and stays the same across retries. The timestamp and signature are new on every attempt.

**Why.**

- A shared secret would let caller A forge callbacks that look like they went to caller B. Per-caller secrets limit a leak to one caller.
- A fresh timestamp lets the receiver reject old captured requests (a typical window is 5 minutes) even for the 10th retry of a callback that is hours old. A fixed timestamp would force the receiver to accept stale ones.
- A stable `webhook-id` gives the receiver a deduplication key.

**Trade-offs and alternatives.** The secret is stored as plain text, because the service needs it to sign. The service checks the secrets of seeded callers at startup and stops if one can't sign, because every callback for that caller would fail later. Secret rotation (sign with the current and the previous secret) isn't built. [RFC 9421](https://www.rfc-editor.org/rfc/rfc9421) HTTP message signatures are the heavier IETF alternative; Standard Webhooks has libraries in most languages.

### Admission, backpressure, and fair share

**Context.** Arrivals can exceed capacity. Without limits, a queue grows without bound and every caller waits, including the ones who behaved. Overload can also sustain itself: retries and slow responses create more load, which keeps the system overloaded (see [Metastable failures](#references)).

**Decision.** Refuse early and cheaply, queue only where waiting helps, and push pressure back to its source. Every refusal carries `Retry-After`.

- `POST /sync` has no buffer. If no work slot frees within 200 ms, the API answers `503`.
- `POST /async` is the buffer, up to a delay target. It answers `429` when the oldest queued job is older than `queue_delay_target_s` (30 s by default), or when the caller's outstanding count has reached its `max_outstanding`.
- The compute worker publishes two kinds of gauge to Redis every second with a 5-second TTL: the age of the oldest `queued` request, and each caller's outstanding count. Outstanding means async requests that are `queued` or `running`, plus deliveries that are not yet `delivered` or `dead`. Admission normally reads only Redis, so refusing load doesn't query Postgres.
- If the queue age gauge is missing, for example because the compute worker is down, the API runs one indexed Postgres query for the age. The gauge is missing when the queue grows fastest, so the check keeps working then. A missing outstanding count means zero.
- A repeated `Idempotency-Key` is recognised before admission, so a retry of an accepted request is never refused because the queue is busy.
- Workers pull: each takes only as many jobs as it has free slots.
- The delivery worker caps in-flight attempts per callback host (`delivery_host_cap`) inside `claim_deliveries`. The function leaves out every host that is at its cap before it picks rows, so a slow host with a long backlog can't take every slot or hide the callbacks of other hosts.
- Workers wake when a slot frees ([see above](#workers-wake-when-a-slot-frees)), so free slots don't wait for a timer.

**Why.**

- **Delay target.** Limiting by queue delay instead of queue length follows the CoDel idea ([CoDel](#references)): a long queue of fast jobs is fine, and a short queue of slow ones is not. By Little's law, delay is what callers feel.
- **Fair share counts undelivered callbacks.** A caller whose receiver is down accumulates outstanding work and gets `429` alone. Other callers are unaffected.
- **Example (checked).** Suppose capacity is 280 jobs/s and arrivals are 400/s. These numbers illustrate the arithmetic and are not measurements. With no limit, the backlog grows by 120 jobs/s, which is 7,200 jobs after 60 s, and the newest job waits 7,200 / 280 = 25.7 s. The number keeps growing for as long as the overload lasts. With the limits, the excess gets an instant `429`, and accepted work stays fast.

- **Measured.** In a spike to 800 requests/s, `/sync` accepted 14,590 requests and refused 12,768 with `503`, and accepted requests had p99 271 ms. `/async` accepted 26,481 and refused 876 with `429`. Every callback arrived once. Time to callback had p99 39 s against the 30 s queue-delay limit.

**Trade-offs and alternatives.**

- The gauges are up to a few seconds old, so a burst can overshoot the cap briefly.
- If the compute worker stops, the gauges expire after 5 seconds. Admission then reads the queue age from Postgres, which costs one query per request. The per-caller cap isn't enforced until the gauges return. See [known gaps](#known-gaps).
- The per-host cap is approximate when several workers claim at the same instant.
- Alternatives: a hard queue-length limit (cheap to build, but blind to job cost), per-request deadlines (see [Breakwater and DAGOR](#references)), and a Postgres count on every request (adds load exactly when load is the problem).

### Rate limiting in Redis, and what fails open

**Context.** One caller's burst shouldn't consume another caller's share, and the limiter must itself be cheap.

**Decision.** A token bucket per API key in Redis, in one Lua script, using the key's `rate_per_sec` and `burst`. Every request costs one token, and a job costs one token per 100,000 iterations (`RATE_COST_ITERATIONS`), so the largest job costs ten. The work time grows in step with the iteration count, which makes the cost known before the work runs; without this, a caller could buy ten times the CPU with the same number of requests. Over the limit gives `429` with `Retry-After`. Each key carries its own limits (defaults: 50 requests/s, burst 100, 2,000 outstanding). A seeded caller sets them with `name:key:secret:rate:burst:max_outstanding`.

**Why.** The script reads and updates the bucket atomically, so replicas share one count. In-process counters break with more than one API replica. Postgres counters add a write to every request.

**What fails open and what fails closed.**

| Check | Redis error | Reason |
| --- | --- | --- |
| Rate limit | Allow | A cache outage shouldn't take the API down. The queue admission and the thread pool still bound the load. |
| Admission gauges | Queue age: read Postgres. Caller cap: don't apply it. | Same reason. The queue age is the check that protects the queue, so it has a fallback. |
| Authentication | Read Postgres | Authentication never fails open. A miss or an error falls back to the database. |

The Redis client uses a blocking connection pool (64 connections) with a 0.25 s timeout for a free connection, for the connect, and for the reply. A burst of requests waits briefly for a connection instead of failing at once, so a burst alone can't switch the rate limit off. An unreachable Redis costs a short wait and never a hang.

**Trade-offs and alternatives.** While Redis is down, rate limits don't apply, so a noisy caller is bounded only by admission and by compute slots. The key cache has a 60-second TTL, so a revoked key can still authenticate from the cache for up to 60 seconds.

### Idempotency

**Context.** A caller that times out on `POST /async` can't tell whether the job exists. Retrying could create a second one.

**Decision.** An optional `Idempotency-Key` header (up to 255 characters). The pair (API key, idempotency key) is unique in the database. The same key with the same input returns `202` with the existing id. The same key with different input returns `422`. "Same input" is compared through `input_hmac`, a keyed hash of a JSON array of the text, salt, iterations, and callback URL. JSON escapes each field, so two different inputs can't produce the same message the way fields joined by a separator character can. The service recognises a repeat of the key before admission, so a busy queue doesn't refuse it.

**Why.** A unique index decides the race, so two simultaneous retries create one row. The keyed hash lets the service compare inputs after it cleared `text`, and a leaked database doesn't allow guessing inputs offline.

**Trade-offs and alternatives.** The header follows an IETF draft, not a final standard. Keys are scoped per caller and never expire in this build. There is no result cache: the load test must measure real work, and storing derived keys by input is a security risk. The idempotency key is the only replay.

### Error format

**Decision.** Every error is `application/problem+json` ([RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)) with `type` (`/problems/<slug>`), `title`, `status`, `detail`, `instance`, and `errors` for validation failures. FastAPI's own 422 response is replaced so that validation errors have the same shape.

**Why.** One format means one client code path. A failed job's error in the callback uses the same problem object.

**Trade-offs and alternatives.** The `type` URIs are relative paths and don't resolve to documents yet.

### Raw SQL and SQL functions, not an ORM

**Context.** The interesting logic is the queue: leases, `SKIP LOCKED`, atomic state changes, and per-host caps.

**Decision.** Every statement is hand-written SQL in [`service/db/queries/`](../service/db/queries), and the Python code holds none. [sqlc](https://sqlc.dev/) checks each query against the declared schema and generates a typed method for it, which runs on a SQLAlchemy async engine with the psycopg driver. SQLAlchemy is only the connection pool and the way to send a statement: there are no ORM models and no query builder. [`ddl.sql`](../service/db/ddl.sql) is the declared schema, and queue transitions are SQL functions. dbmate applies timestamped migrations, pg-schema-diff writes each new migration from an edit to the declared schema, and CI fails when the migrations or the generated code are stale.

**Why.**

- An ORM hides the statements that matter most for correctness and performance here: `FOR UPDATE SKIP LOCKED`, partial indexes, and conditional updates.
- A function runs in one round trip and one transaction, so a worker can't leave a half-done transition.
- You can read and test the queue in `psql` without running Python.
- A query that names a missing column, or passes a value of the wrong type, fails when the code is generated and not at run time. The type checker then checks every caller: parameters by name and type, and each column of a result, including whether it can be null.
- The SQL lives in `.sql` files that tools can format and check, and a schema change shows which queries it breaks.

**How it runs.**

- The engine is in autocommit mode with a bounded pool (`DB_POOL_MAX`, no overflow). A statement is one round trip, and no code opens a transaction. A caller waits at most `DB_POOL_WAIT_S` for a connection and then gets a `503`.
- The generated code reads a query that returns many rows with SQLAlchemy's `stream`, which uses a server-side cursor. Postgres allows one only inside a transaction, so a claim of a batch of jobs would cost five round trips (begin, declare, fetch, close, commit) where it needs one. Measured on this machine, that's 1.33 ms for a claim against 0.49 ms. [`core/db.py`](../service/src/callbacks/core/db.py) hands out a connection whose `stream` runs the statement once and returns the fetched rows. Every such query returns a bounded number of rows.
- Each new connection registers the three enum types with psycopg, so an enum column arrives as the generated enum class that its type says.
- SQLAlchemy wraps driver errors in its own classes. `core/db.py` names the two groups that the code handles (any database error; the database is busy or unreachable), and tests make the real errors happen: an unreachable database and an exhausted pool.

**Trade-offs and alternatives.**

- SQLAlchemy costs CPU on every statement. A statement that takes about 60 µs of client CPU with psycopg alone takes about 150 µs through the engine (a loop of 4,000 lookups by key hash on this machine). The table shows what that does under load. Engine options (`skip_autocommit_rollback`, no reset when a connection returns) don't change it, and the cost is in SQLAlchemy's own path for running a statement and building its result.
- The Python plugin of sqlc (1.3.0) has no type overrides. A `bytea` parameter is typed `memoryview`, so callers wrap their bytes, and a `jsonb` value is typed `Any`. A column that's null only in other states of a row (the text of a claimed job, the callback URL of a delivery) is typed as optional, and the workers check it where they use it.
- The generated package is excluded from ruff, and pyright doesn't report on it (unused imports), but still checks its callers against it.
- Generated code is one more thing to keep current: `make sqlc` after a change to a query or the schema.
- psycopg with SQL strings in the Python code was the first version. It was the fastest per statement, but nothing checked a statement or its callers before it ran.
- pg-schema-diff doesn't compare publications, so a change to `outbox_pub` needs a hand-written migration.

**Measured before and after.** Same machine (12 cores, the whole stack and the load generator on it), same commands (`make load`, `make load-spike`). Each cell is the range over the runs on a quiet machine: two or three before, four or five after. Runs that another process on the machine disturbed are left out.

| Measure | psycopg, SQL strings in Python | sqlc on a SQLAlchemy engine |
| --- | --- | --- |
| Steady, 300/s: sync latency p50, p99 | 31 ms, 46 to 102 ms | 32 to 34 ms, 49 to 91 ms |
| Steady, 300/s: time to callback p50, p99 | 0.10 to 0.11 s, 0.20 to 0.38 s | 0.10 to 0.15 s, 0.20 to 0.38 s |
| Spike: sync requests accepted, of 27,358 | 13,805 to 14,320 | 13,446 to 13,989 |
| Spike: sync latency p99 of accepted requests | 279 to 298 ms | 295 to 366 ms |
| Spike: async requests accepted, of 27,358 | 26,152 to 26,386 | 25,694 to 26,184 |
| Spike: time to callback p99 | 42.6 to 46.1 s | 44.0 to 46.8 s |
| Spike: `POST /async` latency p95 | 26 to 36 ms | 56 to 249 ms |
| Errors, callbacks never received, duplicates | 0 | 0 |

The steady load and the time the queue takes to drain are the same within the noise between runs. The spike shows the CPU cost: at 800 requests per second the API's one event loop already runs at about 93% of a core, so about 100 µs more per statement gives `POST /async` a longer tail and lets about 2% fewer sync requests in. Both stay far below any timeout, and nothing is lost. More API processes remove that ceiling (see "Raising the request rate" in the README).

### Open-model load testing

**Context.** A load generator that waits for each response before sending the next request slows down exactly when the service does. That hides overload (coordinated omission), and real callers don't wait for each other ([Open versus closed](#references)).

**Decision.** The k6 scripts use arrival-rate executors (`constant-arrival-rate`, `ramping-arrival-rate`), which start requests on a schedule regardless of responses. A receiver records the arrival time of every callback, and the report script waits for a drain window before it counts. The report counts `429` and `503` as "refused on purpose", separate from errors, and counts callbacks that never arrive.

**Why.** Counting time-to-callback only for callbacks that arrived would hide the ones that didn't. The drain window and the missing count remove that bias.

**Trade-offs and alternatives.** A laptop test shares one machine between the load generator, the service, and the database, so absolute numbers are small. Locust is closed-loop by default; vegeta and wrk2 have no scenarios.

### Privacy of the input text

**Context.** `text` can be password-like.

**Decision.** The service clears `text` from the row when the job finishes, and keeps only `input_hmac`. Logs and trace attributes never contain request bodies, API keys, secrets, or resolved IP addresses. The `GET /requests/{id}` response never includes `text`.

**Why.** The text is needed only until the work is done.

**Trade-offs and alternatives.** Clearing a column doesn't erase the old row version from the write-ahead log or from backups. The production answer is envelope encryption with a key management service before insert (not built). A queued job still holds its text in the table.

### Tracing and metrics (opt-in)

**Context.** An async request crosses three processes and, with the CDC transport, two more services. The JSON logs and the `delivery_attempts` table show each part, but not the whole path. You also want alerts on queue age and refusals.

**Decision.** Built with OpenTelemetry, and off unless `OTEL_EXPORTER_OTLP_ENDPOINT` has a value (Compose profile `observability` starts `grafana/otel-lgtm` for local use). One trace covers one async request: the API span, `job.run` in the compute worker, and one `callback.attempt` per attempt. The API saves a W3C `traceparent` on the request row, and each worker continues from it, so the trace doesn't depend on the job transport. `trace_id` appears in the JSON logs. The service exports five low-cardinality metrics and a provisioned Grafana dashboard shows four of them. See [the architecture](ARCHITECTURE.md#opt-in-tracing-and-metrics) for what each span and metric holds.

**Why.**

- **Opt-in.** With no endpoint, the code uses the no-op tracer and instruments of OpenTelemetry. No process starts a thread or opens a connection, so the one-command local start has no collector to run and the request path pays almost nothing. When it's on, the span queue is bounded and drops spans when it's full, so a missing collector can't block a request.
- **OTLP over HTTP.** OTLP is the standard export protocol, so you can point the service at any collector. The HTTP exporter needs no gRPC package, and one port (4318) takes both traces and metrics.
- **No high-cardinality attributes on metrics.** Every distinct attribute value is a new time series. Request ids, caller ids, and host names would grow the series without bound. Metric attributes are `reason`, `mode`, `outcome`, and `error_kind`. The per-request detail lives in traces and logs, joined by `trace_id`. The service also turns on the stable HTTP conventions, which leave the host name out of metric attributes.
- **No IPs or inputs in span attributes.** The rules for logs and `error_kind` apply to traces too. `callback.attempt` doesn't record exceptions, because their text can hold a resolved address. Postgres spans carry the name of the query and its SQL text with placeholders, and never the parameter values, the database address, or the text of a database error (which can quote the values). No span carries `text`, the callback URL, or a secret.
- **Workers don't start traces.** Their polling queries have no parent request, and they would bury the traces of real requests. A worker records only spans that continue a request's trace.

**Trade-offs and alternatives.** When telemetry is on, the API keeps every trace, and there is no sampling setting. A request stored while telemetry was off has no trace in the workers. Debezium and Kafka aren't instrumented, so a trace shows the time between the API span and `job.run` as a gap. Vendor agents would add more detail and more dependencies. Logs and the `delivery_attempts` table still work with telemetry off.

### Safe defaults at startup

**Decision.** Every process refuses to start outside `ENV=dev` while `INPUT_HMAC_KEY` still has its public default. The API refuses to start when a seeded caller's webhook secret can't sign. Every published port in `compose.yaml` binds to `127.0.0.1`.

**Why.** The default key lets anyone who gets a copy of the database guess inputs offline. A bad secret would fail every callback of that caller, later and silently. A local stack with demo keys shouldn't be reachable from another machine.

**Trade-offs and alternatives.** The check covers one secret and the seeded secrets. Secrets that you add to the database in another way aren't checked.

## Consistency and availability per boundary

Each boundary picks consistency or availability when its other side is unreachable. The "Else" column is the choice when nothing is broken: latency or consistency (the PACELC trade-off).

| Boundary | When partitioned | Else | Why |
| --- | --- | --- | --- |
| API ↔ Postgres | Consistency first: answer `503` | Consistency | One primary, transactions. A `202` means the row exists. |
| API ↔ Redis, authentication | Consistency first: read Postgres | Cached up to 60 s | A revoked key must not pass for long. |
| API ↔ Redis, rate limit | Availability first: allow | Rate limit is exact | Refusing everyone because a cache is down is worse than briefly not limiting. |
| API ↔ Redis, admission | Queue age: read Postgres. Caller cap: allow | Gauges up to a few seconds old | The queue-delay limit protects the queue, so it has a fallback. The caller cap needs the gauges. |
| Worker ↔ receiver | Availability first: keep retrying for up to 24 h | At least once | Receivers can duplicate and must deduplicate. |
| Postgres → Kafka (opt-in, built) | Availability first: the outbox keeps rows while Debezium or Kafka is down, and a fallback claims jobs that stay queued from Postgres | At least once, about 50 ms more latency (measured) | A claim by id skips finished requests, so duplicates are harmless. |

## What happens when a dependency fails

| Failure | Signal | Automatic behavior | What the caller sees |
| --- | --- | --- | --- |
| Redis down | `/readyz` returns `503`; Redis errors in logs | Authentication reads Postgres; the rate limit and the caller cap allow everything; admission reads the queue age from Postgres; workers can't publish gauges | Requests succeed, with no `429` from the rate limit or the caller cap. Latency is higher because of the Postgres lookups. `429` for queue delay still works. |
| Postgres down | `/readyz` returns `503`; pool timeouts | The API answers `503` on both endpoints (cached keys still pass authentication, but the insert fails); workers retry their loops, and their leases expire; nothing is lost | `503` with a problem body. Accepted jobs resume when Postgres returns. |
| A callback host down or slow | Attempts with `error_kind` `timeout`, `connect_error`, or `http_5xx`; `retry_scheduled` count grows | Backoff with jitter; the per-host cap limits in-flight attempts; after 24 h the delivery goes `dead` | Other callers: nothing. This caller: its outstanding count grows until `/async` returns `429`. `GET /requests/{id}` shows every attempt. |
| Compute worker down | Oldest queued age rises; gauges expire after 5 s | Admission reads the queue age from Postgres; jobs stay `queued` and are claimed when a worker returns; the per-caller cap isn't enforced | Accepted jobs wait. `/async` answers `429` once the oldest job passes the delay target. |
| Debezium or Kafka down (`cdc` transport only) | Jobs stay `queued`; the replication slot lags; no `job_claimed` logs with `source=kafka` | The API keeps accepting and writes outbox rows. After `cdc_fallback_after_s`, the compute worker claims queued jobs from Postgres. When Debezium returns, it publishes the rows it missed, and the worker skips messages for finished jobs. | Jobs run late, by about the fallback delay, and none are lost or duplicated (measured with Debezium stopped). |
| Compute saturation | Oldest queued age rises; `/sync` slot waits time out | `/sync` answers `503` after 200 ms; `/async` answers `429` once the oldest job passes the delay target | `Retry-After` on every refusal. Accepted work stays fast. |

## Ordering and timing guarantees

**What the system promises:**

- A `202` means the request is stored. It will run and a callback will be attempted.
- A callback is delivered at least once or ends `dead`, and `dead` is visible in `GET /requests/{id}`.
- With the Postgres transport, jobs are claimed oldest first. With the CDC transport, jobs are claimed in the order Kafka delivers them, and the fallback claims oldest first. Deliveries are claimed oldest `next_attempt_at` first, with a cap per callback host.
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
- Same `Idempotency-Key` with a different body: `422`. The same body: `202` with the existing id, even while the queue is too slow to take new work.

**Callback URL**

- `http` outside development, a private or reserved IP literal (including `127.1` and other short forms), user info, whitespace, a URL over 2,048 characters, a host name over 253 characters or with a label over 63 characters, or a port other than 443 in production: refused at admission.
- A host that resolves to a private, loopback, or link-local address, or to a mix that includes one: refused at attempt time and recorded as `blocked_url`. An IPv6 address that embeds a private IPv4 address (IPv4-mapped, NAT64, or IPv4-compatible) counts as that IPv4 address.
- DNS rebinding between check and connect: the connection goes to the checked address.

**Receiver**

- Slow receiver: attempt times out at 10 s and retries.
- Endless response body: reading stops at 4 KB and the connection closes.
- Redirect: not followed; the delivery goes `dead`.
- A `1xx` final answer: `dead` with `http_1xx`.
- Status received, then the body stalls or breaks: the status decides the outcome.
- An unexpected error inside an attempt: recorded as a retry with `internal_error`.
- A dead callback that the caller redelivers: attempt numbers continue, and the retry budget and the 24-hour window start over.
- `410` or another 4xx except 408 and 429: `dead`.
- `429` with `Retry-After`: the retry waits at least that long, up to 4 hours.
- TLS error: retried.
- `2xx` after the service already timed out: a duplicate callback, deduplicated by the receiver through `webhook-id`.

**Workers**

- Compute worker crash mid-job: the lease expires and another worker claims the job. After `job_max_attempts` claims, the job goes `failed` and the failure is delivered.
- Two workers, one job: `SKIP LOCKED` prevents a double claim, `start_jobs` rechecks the job's state, and the status check in `complete_job` lets one finisher win.
- The database write that saves a result or an attempt fails: the worker tries it up to three times, 0.2 s apart. If all fail, the lease expires and the work repeats.
- A Kafka message for a finished job, or a message that arrives twice or late (`cdc` transport): the claim by id returns nothing, and the worker skips it.
- Debezium or Kafka stalls (`cdc` transport): jobs that stay `queued` for `cdc_fallback_after_s` are claimed from Postgres.
- A worker that dies while it holds Kafka partitions: its partitions move to another worker after the 10-second session timeout, and the fallback covers jobs whose lease expired.
- Delivery worker crash after sending but before recording: the lease expires and the callback is sent again, so the receiver sees a duplicate.
- Stale worker writes: `record_attempt` changes nothing when the worker no longer owns the lease.
- Shutdown: on SIGTERM, workers stop claiming, finish what is in flight, and exit.

**Load**

- Spike above capacity: instant `429` or `503` with `Retry-After`, while accepted work stays fast.
- One noisy caller: bounded by its rate limit and its `max_outstanding`.
- All callbacks failing for one host: backoff with jitter and a per-host cap.
- Redis down: the rate limit and the caller cap allow requests, admission reads the queue age from Postgres, and authentication reads Postgres.
- A burst of requests: the Redis pool makes commands wait up to 0.25 s for a connection, so the burst alone doesn't switch the rate limit off.
- Compute worker down: admission reads the queue age from Postgres and answers `429` once the oldest job passes the delay target.
- Postgres down: `503` on both endpoints.

### Known gaps

- While the compute worker is down, the gauges expire and the per-caller cap isn't enforced. Admission still reads the queue age from Postgres, but it costs one query per request.
- A flood of unknown API keys reaches Postgres before any rate limit applies. The service doesn't cache a failed lookup, and the rate limit needs a valid key.
- A revoked key keeps working for up to 60 seconds, because of the key cache in Redis.
- The per-host cap in `claim_deliveries` is approximate when several delivery workers claim at the same time.
- If Postgres invalidates the replication slot at the WAL cap (`max_slot_wal_keep_size`), you must drop the slot by hand before Debezium takes a new snapshot. Until then, jobs run through the fallback only (`cdc` transport).
- Debezium keeps its offsets in a file on a Docker volume, and the local Kafka has one node (`cdc` transport).
- Webhook secrets can't rotate without downtime, and there is no endpoint to change them.
- `text` remains in the write-ahead log and in backups after it is cleared, and a queued job holds it.
- There is no per-host circuit breaker. A dead host costs one attempt per retry, and the per-host cap bounds how many run at once.
- The schema has no migration tooling and no retention job, except for the outbox. Old rows stay.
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
| [W3C Trace Context](https://www.w3.org/TR/trace-context/) | `traceparent` saved on the request row and sent on callbacks (opt-in) |
| [OpenTelemetry](https://opentelemetry.io) (OTLP/HTTP) | Traces and metrics (opt-in) |

## Not built, and when it becomes worth building

The outbox and CDC transport and OpenTelemetry are built, and both are opt-in. Everything below is not built.

| Item | Build it when |
| --- | --- |
| AWS deployment (ECS Fargate, separate sync and async API services, RDS Multi-AZ, MSK, ElastiCache, ALB with WAF, Smokescreen, autoscaling on oldest job age) | You run it for real callers. See [ARCHITECTURE.md](ARCHITECTURE.md#production-deployment-designed). |
| Per-host circuit breaker | A few dead hosts waste a noticeable share of delivery capacity, even with the per-host cap. |
| Table partitioning for retention | Old `requests` and `delivery_attempts` rows slow queries or vacuum. Drop whole partitions instead of deleting rows. |
| Registered webhook endpoints | Callers want many event types or several subscribers, or you need to verify that a caller owns its endpoint. |
| Key self-service | Outside customers sign up themselves. Hashed keys with scopes, or OAuth 2.0 client credentials. |
| Secret rotation (current and previous secret) | You need to change a caller's secret without downtime. |
| Multi-region | The service level must survive the loss of a region, or data must stay in one region. |
| Strict per-key ordering | Receivers apply changes in sequence, such as a ledger. |
| CLI client | People call the API by hand often enough that `curl` is the bottleneck. |

## References

Specifications and guides

- [RFC 9457: Problem details for HTTP APIs](https://www.rfc-editor.org/rfc/rfc9457)
- [RFC 9562: UUIDs (includes UUIDv7)](https://www.rfc-editor.org/rfc/rfc9562)
- [RFC 8018: PKCS #5 (PBKDF2)](https://www.rfc-editor.org/rfc/rfc8018)
- [RFC 6890: Special-purpose IP address registries](https://www.rfc-editor.org/rfc/rfc6890)
- [RFC 9421: HTTP message signatures](https://www.rfc-editor.org/rfc/rfc9421)
- [Standard Webhooks](https://www.standardwebhooks.com)
- [W3C Trace Context](https://www.w3.org/TR/trace-context/)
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
- [OpenTelemetry](https://opentelemetry.io)
- [Smokescreen](https://github.com/stripe/smokescreen)
- [pg-schema-diff](https://github.com/stripe/pg-schema-diff)
- [sqlc-gen-python](https://github.com/sqlc-dev/sqlc-gen-python)
