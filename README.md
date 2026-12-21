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

For diagrams of every flow, see [the architecture](docs/ARCHITECTURE.md). For
the reasoning behind each decision, see [the design](docs/DESIGN.md).

## Run it locally

You need Docker. For the load tests, you also need
[k6](https://grafana.com/docs/k6/latest/set-up/install-k6/) and Python 3.9 or
later.

1. Start everything:

   ```sh
   make up
   ```

   This starts Postgres, Redis, the API on port 8000, both workers, and a
   callback receiver on port 9000 that stands in for your own server.

1. Walk through the API:

   ```sh
   make demo
   ```

   The script sends a sync request and an async request, shows the delivery
   trace, and shows two callback URLs that the service refuses.

1. Browse the API reference at <http://localhost:8000/docs>.

To stop everything and delete the data, run `make down`.

### Try it by hand

```sh
curl -s localhost:8000/async \
  -H "Authorization: Bearer demo-key-1" \
  -H "Content-Type: application/json" \
  -d '{"text": "hello world", "salt": "demo-salt", "iterations": 100000,
       "callback_url": "http://receiver:9000/cb"}'
```

```json
{"id": "01a29a6c-cc3a-74ed-a7ab-e9eb9e286546", "mode": "async", "status": "queued", "created_at": "2026-12-21T21:05:51.162218Z"}
```

Then follow the request through to its callback:

```sh
curl -s localhost:8000/requests/01a29a6c-cc3a-74ed-a7ab-e9eb9e286546 \
  -H "Authorization: Bearer demo-key-1"
```

The response includes the result, the delivery status, and one entry for
every callback attempt.

| Endpoint | What it does |
| --- | --- |
| `POST /sync` | Runs the job and returns the result. |
| `POST /async` | Queues the job and returns `202` with a request ID. Accepts an `Idempotency-Key` header. |
| `GET /requests?mode=sync\|async` | Lists your recent requests, newest first. |
| `GET /requests/{id}` | Shows one request, its result, and its delivery trace. |
| `POST /requests/{id}/redeliver` | Re-sends a callback that ended up `dead`. |
| `GET /healthz`, `GET /readyz` | Liveness and readiness. |

Three callers are created at startup from `.env.example`: `demo-key-1`,
`demo-key-2`, and `load-key`, which has a high rate limit for load tests.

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
the receiver together, with 100,000 iterations per job (about 28 ms of CPU).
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
  late a callback can be, which is why the p99 sits just above 30 seconds.
- **Nothing crashes and nothing is lost.** Every accepted async request
  produced exactly one callback.

In a separate test, the receiver answered `503` to everything while 501
requests were accepted. After it recovered, 487 callbacks arrived within 45
seconds, and the rest followed as their backoff timers ran out.

## Optional: jobs through Debezium and Kafka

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

## Optional: traces and metrics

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

## Key design decisions

Each of these is explained, with the alternatives, in
[the design document](docs/DESIGN.md).

- **Postgres is the store and the queue.** A request and its job commit in one
  transaction, so a `202` never points at a job that doesn't exist. The cost
  is a ceiling on throughput; the design document says where that ceiling is
  and why the outbox transport is opt-in.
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
- **Overload is refused early and fairly.** A rate limit per caller, a short
  wait for `/sync`, a queue-delay limit for `/async`, and a per-caller cap on
  unfinished work. Every refusal carries `Retry-After`.
- **Authentication never fails open.** If Redis is down, key lookups fall back
  to Postgres. Only the rate limit fails open.
- **Errors use one format.** Every error is an
  [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) problem document.

## Repository layout

```text
service/
  db/                 ddl.sql (schema) and functions.sql (queue steps)
  src/callbacks/
    api/              HTTP endpoints, auth, rate limit, admission, errors
    core/             the work function, settings, URL guard, signing, backoff
    workers/          compute worker (Postgres and Kafka), delivery worker, gauges
  tests/
load/                 k6 scenarios, callback receiver, report script
cdc/                  Debezium configuration for the optional transport
observability/        Grafana dashboard for the optional telemetry
docs/                 architecture, design, and how AI tools were used
api/openapi.json      generated from the code; CI fails if it's stale
```

## Development

```sh
make check    # lint, format check, type check
make test     # tests; needs Postgres and Redis from `make up`
make openapi  # regenerate api/openapi.json
```

Stop the two worker containers before you run the tests
(`docker compose stop compute-worker delivery-worker`). The tests run their
own workers against the same database.

## Limits

- The load numbers come from one laptop that also ran the load generator.
  They show behavior under overload, not the capacity of a production setup.
- Retention isn't built: finished requests stay in the database.
- A request with an unknown API key costs one database lookup before any rate
  limit applies. A production setup puts a per-address limit in front.
- A revoked API key keeps working for up to 60 seconds, until its cache entry
  expires.
- For everything else that's designed but not built, see the roadmap in
  [the design document](docs/DESIGN.md).
