# Sync and async callbacks

One job, two ways to ask for it:

- `POST /sync` runs the job and returns the result in the response.
- `POST /async` accepts the job, answers at once with a request ID, and later
  sends the result to your `callback_url` as a signed HTTP request.

Both endpoints run the same work function. The service is built to stay
correct and fast when far more requests arrive than it can serve: it refuses
the excess quickly instead of slowing down for everyone.

The job itself is a stand-in for any CPU-heavy task: PBKDF2-HMAC-SHA256 over
your input, with an iteration count that sets how expensive it is.

## Start here

| If you want to | Read |
| --- | --- |
| Run it on your Mac, step by step | [REVIEWER.md](REVIEWER.md) |
| See the architecture diagrams: system context, containers, request flows, state machines, data model, AWS deployment | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Read why each decision was made, the trade-offs, the edge cases, and what isn't built | [docs/DESIGN.md](docs/DESIGN.md) |
| Read how AI tools were used, and what was decided by hand | [docs/AI-USAGE.md](docs/AI-USAGE.md) |
| Browse the API | [api/openapi.json](api/openapi.json), or <http://localhost:8000/docs> when the service runs |
| Run the load generator and read its report | [load/README.md](load/README.md) |
| Review the AWS deployment files and their autoscaling | [deploy/README.md](deploy/README.md) |

## Contents

The core service:

- [How it works](#how-it-works)
- [Run it locally](#run-it-locally)
- [Try it by hand](#try-it-by-hand), with the [endpoints](#endpoints)
- [Run the load generator](#run-the-load-generator), with [results](#results)
- [Key design decisions](#key-design-decisions)

Optional, and not needed to run or judge the core:

- [Opt-in features](#opt-in-features)
  - [Jobs through Debezium and Kafka](#jobs-through-debezium-and-kafka)
  - [Traces and metrics](#traces-and-metrics)
  - [Process pool for the hashing](#process-pool-for-the-hashing)
- [Raising the request rate](#raising-the-request-rate)
- [Deploy to AWS](#deploy-to-aws)
- [Development](#development)

Reference:

- [Repository layout](#repository-layout)
- [Limits](#limits)

## How it works

```mermaid
flowchart LR
  client([Client]) -->|POST /sync, POST /async| api[API<br/>FastAPI]
  api -->|store request and job| pg[(Postgres<br/>state and queue)]
  api -->|rate limit, admission| redis[(Redis)]
  compute[Compute worker] -->|claim job, save result| pg
  delivery[Delivery worker] -->|claim callback, record attempt| pg
  delivery -->|signed POST, with retries| receiver([Your callback URL])
```

- The API, the compute worker, and the delivery worker are three processes
  from one image. They share one work function and one database.
- Postgres stores every request and is also the queue. Workers claim rows
  with `FOR UPDATE SKIP LOCKED` and hold them under a lease, so a job whose
  worker dies is picked up again.
- A callback is delivered at least once. Failed attempts are retried with
  randomized exponential backoff for up to 24 hours, then parked as `dead`
  until you re-send them.
- A caller has an API key and a webhook secret. You get both from
  `POST /signup`, and you can rotate each one without downtime.

For diagrams of every flow, see [the architecture](docs/ARCHITECTURE.md). For
the reasoning behind each decision, see [the design](docs/DESIGN.md).

## Run it locally

You need Docker. For the load tests, you also need
[k6](https://grafana.com/docs/k6/latest/set-up/install-k6/) and Python 3.9 or
later. [REVIEWER.md](REVIEWER.md) has the same steps with more detail and a
troubleshooting list.

1. Start everything:

   ```sh
   make up
   ```

   This starts Postgres, Redis, the API on port 8000, both workers, and a
   callback receiver on port 9000 that stands in for your own server. A
   one-shot `migrate` container applies the database migrations first.

1. Walk through the API:

   ```sh
   make demo
   ```

   The script stops before each step. It signs up a caller and saves the
   key in `client/.env`, sends a sync request, and asks for a callback
   address. To get one, run `scripts/callback-receiver.sh` in a second
   terminal: it starts a receiver on your machine behind a Cloudflare quick
   tunnel (`brew install cloudflared`). Or press Enter to use the built-in
   test receiver. The script then sends an async request, shows the delivery
   trace, verifies the callback's signature with
   `scripts/verify_signature.py`, shows a refused callback URL, and offers to
   run both load tests.

1. Browse the API reference at <http://localhost:8000/docs>.

To stop everything and delete the data, run `make down`.

## Try it by hand

`client/` holds one small script per endpoint. Each one is a single `curl`
call, so it also documents the request. The scripts need `curl` and `jq`.

```sh
client/signup.sh            # creates a caller and writes client/.env
client/sync.sh              # the result comes back in the response
client/async.sh             # prints the request id
client/get.sh <id>          # the request and its callback attempts
client/list.sh async
client/me.sh                # your limits and the state of your credentials
```

`client/signup.sh` calls `POST /signup`, which needs no API key. It writes
the new API key and webhook secret to `client/.env`, and gives the secret to
the local receiver so that the receiver can verify your callbacks. The other
scripts read `client/.env`.

`client/async.sh` answers like this:

```json
{"id": "01a29a6c-cc3a-74ed-a7ab-e9eb9e286546", "mode": "async", "status": "queued", "created_at": "2026-12-21T21:05:51.162218Z"}
```

`client/get.sh` with that ID shows the result, the delivery status, and one
entry for every callback attempt.

Three more scripts cover the rest of the API:

```sh
client/redeliver.sh <id>    # re-sends a callback that ended up dead
client/rotate-key.sh        # new API key; the old one works for 24 more hours
client/rotate-secret.sh     # new webhook secret; callbacks carry two signatures for 24 hours
```

### Endpoints

| Endpoint | What it does |
| --- | --- |
| `POST /sync` | Runs the job and returns the result. |
| `POST /async` | Queues the job and returns `202` with a request ID. Accepts an `Idempotency-Key` header. |
| `GET /requests?mode=sync\|async` | Lists your recent requests, newest first. |
| `GET /requests/{id}` | Shows one request, its result, and its delivery trace. |
| `POST /requests/{id}/redeliver` | Re-sends a callback that ended up `dead`. |
| `POST /signup` | Creates a caller and returns its API key and webhook secret, once. Needs no API key. Answers `404` unless `SIGNUP_ENABLED=true`. |
| `GET /me` | Shows your name, your limits, and until when a rotated key or secret stays valid. Never shows a key or a secret. |
| `POST /me/api-key/rotate` | Returns a new API key. The old key keeps working for an overlap period, 24 hours by default. |
| `POST /me/webhook-secret/rotate` | Returns a new webhook secret. During the overlap, each callback carries a signature for the new secret and one for the old. |
| `GET /healthz`, `GET /readyz` | Liveness and readiness. No API key. |

Every endpoint except `POST /signup` and the two health checks needs
`Authorization: Bearer <api key>`.

Where callers come from:

- **Signup.** `.env.example` sets `SIGNUP_ENABLED=true` for local use. The
  setting is off by default, because the endpoint lets anyone create a
  caller. One client address gets 5 signups at once and one more every 60
  seconds.
- **Seeding.** The API also creates the callers listed in `SEED_API_KEYS` at
  startup. The tests, the load generator (`load-key`, with a high rate
  limit), and the AWS deployment use seeded callers. The local receiver
  starts with the secret of the `load` caller only, which is why the steps
  above sign up instead of using a seeded key.

## Run the load generator

The load generator is [k6](https://k6.io) with open-model scenarios: it sends
requests at a fixed rate, whether or not the service keeps up. That's how real
traffic behaves, and it's what exposes overload.

```sh
make load          # steady: 300 requests per second for 30 seconds, each endpoint
make load-spike    # spike: a sudden jump to 800 requests per second
```

Each target runs the sync test, runs the async test, waits for the callbacks
to arrive, and prints a report: totals, accepted, refused on purpose, errors,
sync latency percentiles, time-to-callback percentiles, and callbacks that
never arrived. For other scenarios and options, see
[the load test guide](load/README.md).

### Results

Measured on one 12-core laptop that ran the load generator, the service, and
the receiver together, with 100,000 iterations per job (about 26 ms of CPU).
At that cost, the compute worker peaked at about 360 jobs per second.

| Test | Sent | Accepted | Refused on purpose | Errors | Result |
| --- | ---: | ---: | ---: | ---: | --- |
| Sync, steady 300/s | 9,001 | 9,001 | 0 | 0 | Latency p50 30 ms, p95 36 ms, p99 42 ms |
| Sync, spike to 800/s | 27,357 | 14,287 | 13,070 | 0 | Latency of accepted requests p50 243 ms, p95 268 ms, p99 284 ms |
| Async, steady 300/s | 9,001 | 9,001 | 0 | 0 | Time to callback p50 0.09 s, p95 0.17 s, p99 0.23 s; every callback arrived, none twice |
| Async, spike to 800/s | 27,358 | 26,472 | 886 | 0 | Time to callback p50 20 s, p95 37 s, p99 39 s; every callback arrived, none twice |

What the spike rows show:

- **Sync has no buffer.** A request waits at most 200 ms for a free worker,
  then gets `503` with `Retry-After`. Accepted requests stay under 300 ms even
  at more than twice the capacity.
- **Async uses the queue as a buffer.** The service keeps accepting until the
  oldest queued job is 30 seconds old, then answers `429`. That bounds how
  late a callback can be, which is why the p99 sits a little above 30
  seconds.
- **Nothing crashes and nothing is lost.** Every accepted async request
  produced exactly one callback.

These rows were measured before the typed query layer (sqlc) replaced the
first database code. With it, the steady rows don't change, and the spike
accepts about 2% fewer sync requests. [Limits](#limits) has the numbers.

In a separate test, the receiver answered `503` to everything while 501
requests were accepted. After it recovered, 487 callbacks arrived within 45
seconds, and the rest followed as their backoff timers ran out.

## Key design decisions

Each of these is explained, with the alternatives, in
[the design document](docs/DESIGN.md).

- **Postgres is the store and the queue.** A request and its job are one row,
  so a `202` never points at a job that doesn't exist. The cost is a ceiling
  on throughput; the design document says where that ceiling is and why the
  outbox transport is opt-in.
- **Delivery is at least once, never exactly once.** HTTP can't do better.
  Every callback carries a stable `webhook-id`, so a receiver can drop
  duplicates.
- **Only failures that can heal are retried.** Timeouts, `5xx`, `408`, and
  `429` are retried. Other `4xx` responses and redirects are final, so the
  service can't be used to hammer someone else's server.
- **The callback URL is checked on every attempt.** The service resolves the
  host, refuses private and reserved addresses, and connects to the exact
  address it checked. That closes the window for DNS rebinding.
- **Each caller has its own signing secret.** Callbacks follow the
  [Standard Webhooks](https://www.standardwebhooks.com/) format, with a fresh
  timestamp on every attempt.
- **Callers serve themselves, and rotate without downtime.** Signup returns
  the key and the secret once, and the service stores only a hash of the key.
  A rotation keeps the previous key or secret valid for an overlap period.
  Open signup is off unless a deployment turns it on, and its limit per
  client address fails closed.
- **Overload is refused early and fairly.** A rate limit per caller that
  charges a job by its size (one token per 100,000 iterations), a short
  wait for `/sync`, a queue-delay limit for `/async`, and a per-caller cap on
  unfinished work. Every refusal carries `Retry-After`.
- **Authentication never fails open.** If Redis is down, key lookups fall back
  to Postgres. The per-caller rate limit fails open, and the signup limit
  fails closed.
- **Every SQL statement is checked before it runs.** The statements live in
  `.sql` files, and sqlc generates typed Python for them. That costs some
  CPU per statement, which [Limits](#limits) quantifies.
- **Errors use one format.** Every error is an
  [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) problem document.

---

**Everything from here to [Repository layout](#repository-layout) is
optional.** The core service above runs, and can be judged, without any of it.

## Opt-in features

_Optional._ Three features are built and tested, but off until you turn them
on. The default start stays small: the API, two workers, Postgres, Redis, and
the test receiver, from one command. Each feature below adds moving parts
that cost memory, start-up time, or latency, and each one pays for itself
only under certain conditions.

| Feature | Turn it on with | Turn it on when |
| --- | --- | --- |
| Jobs through Debezium and Kafka | `make up-cdc` | Other systems need the job events, or the queue outgrows one Postgres server |
| Traces and metrics | The `observability` profile | The service runs anywhere you can't read every log line yourself |
| Process pool for the hashing | `WORK_EXECUTOR=process` | The work changes to code that holds Python's interpreter lock |

### Jobs through Debezium and Kafka

By default, the compute worker claims jobs straight from Postgres. A second
transport is built in and off by default:

```sh
make up-cdc
```

In this mode, the API writes each job to an outbox table in the same statement
as the request. [Debezium](https://debezium.io) reads the outbox from the
Postgres write-ahead log and publishes it to Kafka, and the compute worker
consumes the topic. Callbacks stay on the Postgres queue, because Kafka is a
poor fit for retrying one message in five minutes.

Measured with the same steady test (300 requests per second):

| Transport | Time to callback p50 | p95 | p99 | Missing | Duplicates |
| --- | ---: | ---: | ---: | ---: | ---: |
| Postgres queue (default) | 0.09 s | 0.17 s | 0.23 s | 0 | 0 |
| Outbox, Debezium, Kafka | 0.14 s | 0.24 s | 0.28 s | 0 | 0 |

The extra hop costs about 50 ms on this machine and doesn't raise throughput,
because the hashing is the bottleneck. It's here to show the path a larger
system takes, and what keeps it safe:

- **Debezium or Kafka stops.** Jobs that stay queued for more than 30 seconds
  are claimed straight from Postgres. In a test with Debezium stopped, 20
  requests completed through this fallback, and no callback was sent twice
  after Debezium came back.
- **A compute worker dies mid-job.** Offsets are committed only after a result
  is saved, and a lease returns the job to the queue. In a test that killed
  the worker during a load run, all 9,000 accepted requests were delivered
  once.
- **Debezium falls far behind.** Postgres keeps at most 1 GB of write-ahead
  log for it, so a stalled reader can't fill the disk.

Advantages:

- The compute workers stop polling Postgres, so the queue no longer adds read
  load and row locks to the database that also serves the API.
- Kafka keeps the events, so other consumers (analytics, billing, audit) can
  read the same stream without touching the service's tables.
- Kafka partitions spread jobs across many workers without the workers
  competing for the same rows.
- The outbox row is written in the same statement as the request, so a job
  can't be accepted without its event, or the other way round.

Disadvantages:

- Two more systems to run, watch, and upgrade, both of them JVM services
  that need their own memory.
- About 50 ms more latency per job, and no more throughput at this size.
- More ways to fail: a stalled replication slot holds write-ahead log, and a
  consumer that falls behind needs its own alerting.
- Messages can arrive more than once, so the worker has to claim each job by
  id and skip the ones that are already done.

Turn it on when a single Postgres server can no longer carry the queue next
to the API traffic, or when a second system needs the events. Until then the
Postgres queue is faster, has fewer parts, and is easier to reason about.

### Traces and metrics

The service writes structured JSON logs. OpenTelemetry tracing and metrics are
built in and off by default. To turn them on with a local Grafana:

```sh
OTEL_EXPORTER_OTLP_ENDPOINT=http://lgtm:4318 \
  docker compose --profile load --profile observability up -d --build
```

Open Grafana at <http://localhost:3000>. One trace follows an async request
from the API, through the job, to every callback attempt. The **Callbacks**
dashboard shows accepted and refused requests, job duration, delivery
outcomes, and the age of the oldest queued job.

Advantages:

- One trace shows where the time went for a single request across all three
  processes, including every callback attempt.
- The dashboard shows overload as it builds: refusals, job duration, and the
  age of the oldest queued job.
- The data leaves the service as OTLP, a vendor-neutral format, so the same
  setup works with any backend that accepts it.

Turn it on in any shared or deployed environment. Leave it off for a quick
local run, where the JSON logs and `GET /requests/{id}` answer the same
questions.

### Process pool for the hashing

The hashing runs in a thread pool with one thread per CPU core. Threads work
here because `hashlib.pbkdf2_hmac` releases Python's interpreter lock while it
runs. To use processes instead:

```sh
WORK_EXECUTOR=process make up
```

Measured with 700 requests per second offered for 20 seconds, which is about
twice what the machine can do:

| Pool | Sync, peak completed per second | Async, peak jobs per second |
| --- | ---: | ---: |
| Threads (default) | 340 | 343 |
| Processes | 317 | 313 |

Threads were a little faster, because a process pool has to copy each input
and result between processes.

Advantages of processes: work that holds the interpreter lock (pure Python
code) still uses every core, and a crash in the work can't take the API
process down with it.

Disadvantages: more memory, slower start, the copying cost above, and nothing
gained for work that already releases the lock.

Turn it on when the work function changes to something that doesn't release
the lock. For this hash, threads are the better choice.

## Raising the request rate

_Optional tuning._ The hashing sets the limit. One job at 100,000 iterations uses about 26 ms of
one CPU core, so 12 cores can finish at most about 470 jobs per second. The
tests above reached about 340, because the load generator, the receiver,
Postgres, and Redis share the same cores.

To see the next limit, the same test ran with cheap work (1,000 iterations)
and 3,000 requests per second offered for 20 seconds:

| Setup | Sync requests completed | Sync, peak per second | Async, peak jobs per second |
| --- | ---: | ---: | ---: |
| One API process (default) | 5,512 | 898 | 840 |
| Four API processes | 45,262 | 3,418 | 1,089 |

With cheap work, the single API process is the limit, and more API processes
raise the sync rate almost in step. The async rate then stops at the single
compute worker process.

Ways to go faster, cheapest first:

1. **Run the load generator on another machine.** It competes with the
   hashing for the same cores.
1. **Run more API processes** once the work is cheap: add `--workers 4` to
   the `uvicorn` command of the `api` service in `compose.yaml`. Each process
   has its own database pool, so lower `DB_POOL_MAX` or put a connection
   pooler in front of Postgres. Four processes with the default pool size ran
   into the Postgres limit of 100 connections in this test. Each process also
   has its own hashing threads and its own counter of free `/sync` slots, so
   set `WORK_THREADS` to the core count divided by the number of processes.
   Otherwise the processes together start more hashing threads than the
   machine has cores.
1. **Run more compute workers.** They keep no state, and the queue hands each
   job to one worker only, so another container or another machine adds its
   cores directly.
1. **Add machines.** Past one computer's cores, this is the only way up. The
   API, both workers, and the queue already support it.

Accepting `/async` requests faster than the workers finish them doesn't help.
The queue grows until the oldest job is 30 seconds old, and then the service
refuses new work on purpose.

## Deploy to AWS

_Optional._ The `deploy/` directory holds OpenTofu files for a
production-shaped deployment: three autoscaled services on ECS Fargate behind
an Application Load Balancer, RDS for PostgreSQL 18 (Multi-AZ), ElastiCache
for Valkey, Secrets Manager, and CloudWatch. The compute worker scales on the
age of the oldest queued job, not on CPU. Signup is off there unless you set
`signup_enabled`, and OpenTofu generates the credentials of the seeded
callers.

**The files are validated and tested against a mocked AWS provider, and have
never been applied to a real account.** `make deploy-check` runs those checks
without credentials, and so does CI. See
[the deployment guide](deploy/README.md) for the design, the cost breakdown,
and the list of what will most likely need a change on the first apply.

## Development

_Optional._ You need this section only to change the code. The commands run
on your machine and need [uv](https://docs.astral.sh/uv/).

```sh
make check         # lint, format check, type check
make test          # tests; needs Postgres and Redis from `make up`
make openapi       # regenerate api/openapi.json
make sqlc          # regenerate the query code after you edit a query or the schema
make sqlc-check    # fail when a query doesn't compile or the query code is stale
make migration name=<name>   # write a migration from an edit to the declared schema
make migrate       # apply the migrations that the local database doesn't have
make schema-check  # fail when the migrations and the declared schema differ
make deploy-check  # validate and test the OpenTofu files; needs OpenTofu, no AWS account
make logs          # follow the logs of the API and the workers
```

Stop the two worker containers before you run the tests
(`docker compose stop compute-worker delivery-worker`). The tests run their
own workers against the same database. `make up` starts them again.

CI runs three jobs. The first runs the lint, format, and type checks,
`sqlc diff`, the schema drift check, the migrations, the tests, and a check
that `api/openapi.json` is current. The second attaches an SPDX software bill
of materials to the run. The third validates and tests the deployment files.

The tests are few on purpose. Each one covers a behavior that would hurt if
it broke: the queue's claim SQL, the delivery flow and its retries, the URL
guard, signing, signup and rotation, the rate limit, and what the code does
when the database is unreachable.

### SQL queries

The Python code holds no SQL. Every statement is a named query in
`service/db/queries/`, and [sqlc](https://sqlc.dev/) generates a typed method
for each one in `service/src/callbacks/queries/`. sqlc checks each query
against the declared schema, so a query that names a missing column or passes
a value of the wrong type fails at `make sqlc`, and the type checker then
checks every caller.

To add or change a query:

1. Edit a file in `service/db/queries/`, or add one. A query starts with a
   comment such as `-- name: GetRequest :one`. Use `:one` for at most one row,
   `:many` for a list, and `:exec` for no result. Write a parameter as
   `sqlc.arg(name)`, or `sqlc.narg(name)` when it can be null.
1. Run `make sqlc`.
1. Call the new method on a connection:

   ```python
   async with connect(engine) as conn:
       row = await requests.AsyncQuerier(conn).get_request(id=request_id, api_key_id=key.id)
   ```

1. Commit the query file and the generated code together.

`make sqlc-check` fails when a query doesn't compile or the generated code is
stale, and CI runs the same check. Both commands need `sqlc` 1.31.1 on your `PATH`
(`go install github.com/sqlc-dev/sqlc/cmd/sqlc@v1.31.1`). `sqlc.yaml` pins the
Python plugin, `sqlc-gen-python` 1.3.0, by its checksum. After you change the
schema, run `make sqlc` too: a query that the change breaks fails there.

### Database schema

`service/db/ddl.sql` and `service/db/functions.sql` are the declared schema.
A database gets the schema from the migrations in `service/db/migrations/`,
which the one-shot `migrate` container applies with
[dbmate](https://github.com/amacneil/dbmate) each time you run `make up`.
There are two migrations so far: the initial schema, and the columns for
credential rotation.

To change the schema:

1. Edit `ddl.sql` or `functions.sql`.
1. Run `make migration name=<name>`. It compares the existing migrations with
   the declared schema, using
   [pg-schema-diff](https://github.com/stripe/pg-schema-diff), and writes a
   new migration file.
1. Review the file and write its `-- migrate:down` part.
1. Run `make migrate` to apply it to your local database.

`make schema-check` fails when the migrations and the declared schema differ,
and CI runs it. These commands need `dbmate` 2.39.0 and `pg-schema-diff`
1.0.10 on your `PATH`, and the stack running. pg-schema-diff doesn't compare
publications, so write a change to `outbox_pub` by hand.

## Repository layout

```text
service/
  db/                 ddl.sql (schema) and functions.sql (queue steps)
    migrations/       what dbmate applies to a database
    queries/          every SQL statement the service runs, one file per area
  sqlc.yaml           how sqlc turns db/queries into typed Python
  scripts/            schema.sh (migration and drift check), export_openapi.py
  src/callbacks/
    api/              HTTP endpoints, auth, signup and rotation, rate limit, admission, errors
    core/             the work function, settings, database engine, URL guard, signing, backoff
    queries/          generated by sqlc from db/queries; don't edit it by hand
    workers/          compute worker (Postgres and Kafka), delivery worker, gauges
  tests/
client/               one curl script per endpoint, starting with signup.sh
scripts/              demo.sh (the tour that `make demo` runs), a callback receiver, a signature check
load/                 k6 scenarios, callback receiver, report script
deploy/               OpenTofu files for an autoscaled AWS deployment (tested with mocks, never applied)
cdc/                  Debezium configuration for the optional transport
observability/        Grafana dashboard for the optional telemetry
docs/                 architecture, design, and how AI tools were used
api/openapi.json      generated from the code; CI fails if it's stale
```

## Limits

- The load numbers come from one laptop that also ran the load generator.
  They show behavior under overload, not the capacity of a production setup.
- The typed query code costs some speed under overload. sqlc's Python plugin
  runs every statement through a SQLAlchemy engine, and a statement then
  costs about 150 µs of client CPU where psycopg alone needs about 60 µs.
  The SQL itself is unchanged. At a steady 300 requests per second nothing
  changes. In the 800-per-second spike, about 2% fewer sync requests are
  accepted, and the p95 of the `POST /async` response time is 56 to 249 ms
  where it was 26 to 36 ms. Errors, missing callbacks, and duplicates are 0
  before and after. More API processes recover the difference. See
  [the persistence decision](docs/DESIGN.md#raw-sql-and-sql-functions-not-an-orm)
  for the measurements.
- Retention isn't built: finished requests stay in the database.
- A request with an unknown API key costs one database lookup before any rate
  limit applies. A production setup puts a per-address limit in front.
- A revoked API key keeps working for up to 60 seconds, until its cache entry
  expires. A key that a rotation ended can do the same in two rare cases,
  which [the known gaps](docs/DESIGN.md#known-gaps) describe.
- Signup has a limit per client address and no global cap, no email
  verification, and no way to delete a caller.
- The delivery worker has no metric for the oldest due callback, so the AWS
  deployment scales it on CPU.
- The AWS deployment files have never been applied to a real account.
- For everything else that's designed but not built, see
  [the roadmap in the design document](docs/DESIGN.md#not-built-and-when-it-becomes-worth-building).
