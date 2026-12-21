# Load tests

This directory holds the tools that compare `POST /sync` with `POST /async`
under load:

- `k6/sync.js` and `k6/async.js` send the load.
- `receiver/` receives the signed callbacks and records when each one arrives.
- `report.py` combines both into one report.

Run every command from the repository root.

## Prerequisites

- [k6](https://grafana.com/docs/k6/latest/) v1 or later.
- Python 3.9 or later for `report.py`. It uses only the standard library.
- The stack running with the `load` profile, which adds the receiver:

  ```sh
  docker compose --profile load up --build
  ```

## Run a test

1. Clear the receiver's counters and log:

   ```sh
   curl -X POST localhost:9000/admin/reset
   ```

2. Run one or both scripts:

   ```sh
   SCENARIO=steady k6 run load/k6/sync.js
   SCENARIO=steady k6 run load/k6/async.js
   ```

3. Print the report:

   ```sh
   python3 load/report.py
   ```

Each script writes its full summary to `load/results/k6-sync.json` or
`load/results/k6-async.json`. The report is also written to
`load/results/report.md`. Reset the receiver before each async run, because
the report counts everything in `callbacks.jsonl`.

### Settings

Set these environment variables before `k6 run`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SCENARIO` | `steady` | Load shape: `steady`, `ramp`, `spike` or `soak`. |
| `RATE` | depends on the scenario | Requests per second at the peak. |
| `DURATION` | depends on the scenario | Test length, such as `30s`, `5m` or `1h`. |
| `ITERATIONS` | `20000` | PBKDF2 iterations per request. Raise it to make each request heavier. |
| `BASE_URL` | `http://localhost:8000` | Where the API listens. |
| `API_KEY` | `demo-key-1` | Bearer token for the caller. |
| `CALLBACK_URL` | `http://receiver:9000/cb` | Where the service sends async results. The host name must resolve from the service, not from k6. |
| `MAX_VUS` | `max(200, 30 × RATE)` | Upper limit on virtual users. |
| `RESULTS_DIR` | `load/results` | Where `handleSummary` writes the JSON file. |

Every request carries a unique `text`, so no response can come from a cache.

## Scenarios

All scenarios use an open model: k6 starts requests on a schedule whatever the
latency, so a slow service gets more concurrent requests, as it would with real
callers. Closed-model tools slow down when the service slows down and hide
the problem.

| Scenario | Shape | Default | What it shows |
| --- | --- | --- | --- |
| `steady` | Constant `RATE` for `DURATION`. | 20/s for 30 s | The baseline: latency at a load the service can carry. |
| `ramp` | 0 to `RATE` over `DURATION`. | 40/s over 60 s | The rate at which latency bends and the first refusals appear. |
| `spike` | `RATE / 10`, then a jump to `RATE` for 30% of `DURATION`, then back. | 100/s for 90 s | Sync refuses with 503 once the executor is full. Async absorbs the burst in the queue and refuses with 429 only past the queue-delay target. Watch how fast the async backlog drains afterward. |
| `soak` | Moderate `RATE` for a long time. | 10/s for 30 m | Slow leaks: connection counts, queue age, or latency that creeps up. |

## Failure modes for the receiver

Switch the receiver at run time to see how delivery behaves when the caller
misbehaves:

```sh
curl -X POST localhost:9000/admin/mode -d '{"mode": "fail"}'
```

| Mode | Behavior |
| --- | --- |
| `ok` | Verifies, records, answers 204. |
| `fail` | Answers 503 and records nothing. |
| `slow` | Waits 15 s, longer than the sender's 10 s timeout, then records and answers. The sender retries, so you see duplicates. |
| `flaky` | Answers 503 for a random half of the requests and does not record those. |

`GET /admin/stats` returns `{mode, received, unique, duplicates, bad_signature}`.
`POST /admin/reset` clears the counters and truncates the log. It keeps the mode.

The receiver reads its keys from `WEBHOOK_SECRETS` (comma-separated `whsec_...`
values). The defaults match `.env.example`.

## Read the report

```text
## Sync
- Total sent / Accepted / Refused on purpose (429, 503) / Errors
- Latency of accepted requests: p50, p95, p99
## Async
- The same four counts
- Time to callback: p50, p95, p99, max
- Callbacks never received, Duplicate deliveries, Bad signatures
```

- **Accepted** counts 200 and 202. **Refused on purpose** counts 429 and 503,
  which are the service protecting itself. **Errors** counts everything else,
  including network failures. Errors should be zero.
- **Sync latency** covers accepted requests only. Refusals are fast and would
  flatter the numbers.
- **Time to callback** is `received_at − created_at` for the first valid copy
  of each callback. It includes queue wait, compute time and delivery.
- **Callbacks never received** is accepted requests minus unique callbacks. The report polls the receiver until all callbacks arrive
  or `--drain-timeout` seconds pass (default 60). A nonzero value after
  the drain means the service lost a result or has not finished retrying.
  Check `GET /requests/{id}` for the delivery state.
- **Duplicate deliveries** are expected after a `slow` or `flaky` run. Delivery
  is at least once, and receivers must deduplicate on `webhook-id`.
- **Bad signatures** should be zero. A nonzero value means the receiver's secret
  does not match the caller's, or a callback was altered or replayed.
- A line about virtual users means k6 could not start every planned request.
  Raise `MAX_VUS` and run again.

## Limits

These numbers show how the two designs behave relative to each other. They are
not capacity figures. The load generator, the service, Postgres, Valkey and the
receiver share one machine, so they compete for the same CPU cores, and
PBKDF2 work competes with the load generator itself. Time to callback
subtracts the service's `created_at` from the receiver's `received_at`. Both
come from the same host clock here, so the subtraction is sound. If you run the
receiver elsewhere, clock skew goes straight into the result. The receiver is a
single process that keeps its seen-ID set in memory, so treat it as a test tool and not as a model of a production caller. One run is one sample, so repeat a run before you trust a small
difference.
