# Run it on your Mac

For the architecture diagrams and the design reasoning, see the
[documentation index in the README](README.md#start-here).

This page takes you from a fresh clone to a working system and a load test.
The optional modes come last. To run and try the service you need Docker,
git, make, bash, curl, and python3. The scripts for trying it by hand also
need `jq`, and the load test needs `k6`.

## Before you start

- Start Docker Desktop. It includes Compose v2, which the commands use.
- Free these ports: 8000 (API), 9000 (test callback receiver), 5432
  (Postgres), and 6379 (Redis). If a local Postgres or Redis is running, stop
  it first.

## Start the service

```sh
git clone https://github.com/predatorx7/sync-async-callbacks.git
cd sync-async-callbacks
make up-otel
make demo
```

`make up-otel` builds the image and starts the API, the two workers,
Postgres, Redis, and a test receiver for callbacks. A one-shot container
applies the database migrations first. The first run takes a few minutes.

It also starts a local Grafana at <http://localhost:3000> (port 3000 must be
free) and turns on traces and metrics, so you can watch what the service
does:

- **Metrics:** open **Dashboards**, then **Callbacks**.
- **Traces:** open **Explore**, choose **Tempo**, and search. One trace
  follows an async request from the API, through the job, to the callback
  attempt.

Grafana is optional. To start the service without it, run `make up` in place
of `make up-otel`. Everything else on this page works the same.

`make demo` is a step-by-step tour. It stops before each step so that you can
read the output:

1. It signs up a caller with `POST /signup` and saves the API key and the
   webhook secret in `client/.env`. A second run reuses them.
1. It sends a sync request.
1. It asks you for a callback address. In a second terminal, run
   `scripts/callback-receiver.sh`. That starts a small receiver on your Mac,
   on port 9100. In a third terminal, run
   `cloudflared tunnel --url http://localhost:9100`. That gives the receiver
   a public HTTPS address through a Cloudflare quick tunnel, with no account
   needed (`brew install cloudflared`). A new address can take a minute to
   start working. Paste it into the demo. To skip this, press Enter, and
   the demo uses the test receiver that `make up` started.
1. It sends an async request with that callback address.
1. It shows the trace: the job, then every callback attempt.
1. It verifies the callback's signature with `scripts/verify_signature.py`,
   which recomputes the HMAC from the webhook secret.
1. It shows a callback URL at a private address being refused.
1. It offers to run the steady load test, and then the spike test. Both need
   [k6](https://k6.io) (`brew install k6`).

The API reference is at <http://localhost:8000/docs>. That page loads its
script from the internet.

## Try it by hand

```sh
client/signup.sh           # creates a caller of your own and writes client/.env
client/sync.sh             # the result comes back in the response
client/async.sh            # prints a request id
client/get.sh <id>         # the request and its callback attempts
client/list.sh async
client/me.sh               # your limits and the state of your credentials
```

Run `client/signup.sh` first. If `client/.env` already holds an API key that
works, it keeps it. If not, it calls `POST /signup` and writes the new API
key and webhook secret to `client/.env`. The other scripts read that file.
Each script prints the `curl` command that it runs.

To see a rotation, run these in order:

```sh
client/rotate-secret.sh    # new webhook secret, written to client/.env
client/async.sh
sleep 2; tail -n 1 load/results/callbacks.jsonl
client/rotate-key.sh       # new API key, written to client/.env
client/me.sh               # shows until when the old key and secret stay valid
```

The last line of `callbacks.jsonl` has `"signatures": 2` and
`"signature_ok": true`: during the overlap, 24 hours by default, each
callback carries a signature for the new secret and one for the old. The
receiver knows only the old secret here, and that's enough.

Each script is one `curl` call. The scripts need `jq`. Recent macOS versions
include it. If yours doesn't, run `brew install jq`.

## Run the load generator

The load generator uses [k6](https://k6.io):

```sh
brew install k6
make load          # steady load on both endpoints, then a report
make load-spike    # a spike far above capacity, then a report
```

The report prints the totals, the accepted and refused counts, the sync
latency percentiles, and the time-to-callback percentiles. Close other heavy
programs first, because the load generator and the service share your CPU.
The load test uses the seeded caller `load-key`, which has a high rate limit,
so it needs no signup. To print the last report again, run `make report`.

To change the load, set variables on the command line:

```sh
make load RATE=100 DURATION=60s ITERATIONS=50000
```

## Optional modes

Nothing in this section, or in the sections after it, is needed to run or
judge the core service.

Move jobs through Debezium and Kafka, not the Postgres queue:

```sh
make up-cdc
```

Send traces and metrics to a local Grafana at <http://localhost:3000>:

```sh
make up-otel
```

Then run `make demo` as usual. In Grafana, open **Explore**, choose
**Tempo**, and search for recent traces: one trace follows an async request
from the API, through the job, to the callback attempt. The **Callbacks**
dashboard shows the metrics.

The [README](README.md#opt-in-features) explains when each mode is worth
turning on.

## See the logs and stop

```sh
make logs
make down          # stops everything and deletes the data
```

## Run the tests

The tests and the lint checks run on your Mac against the running stack, so
they also need [uv](https://docs.astral.sh/uv/) (`brew install uv`):

```sh
docker compose stop compute-worker delivery-worker
make check
make test
```

Stop the two workers first, because the tests run their own workers against
the same database. `make up` starts them again.

`make check` and `make test` don't need the tools that generate code. The
checks for generated code do: `make sqlc-check` needs `sqlc`, and
`make schema-check` needs `dbmate` and `pg-schema-diff`. The
[development section of the README](README.md#development) gives the
versions. CI runs both.

## Check the AWS deployment files

```sh
make deploy-check
```

This needs [OpenTofu](https://opentofu.org) 1.13 or later
(`brew install opentofu`) and no AWS account. It validates the files in
`deploy/` and runs their tests against a mocked AWS provider. The deployment
has never been applied to a real account. The
[deployment guide](deploy/README.md) says what that means.

## If something goes wrong

- **A port is already in use.** Stop the program that holds it, or run
  `make down` if an earlier copy of this stack is still up.
- **`make demo` shows a refusal with `Retry-After`.** The service is busy,
  usually because a load test is still draining. Wait a few seconds and run
  it again.
- **`make demo` or `client/signup.sh` answers "Too many signups".** One
  client address gets 5 signups at once and one more every 60 seconds. Wait
  for the time in `Retry-After`.
- **The client scripts answer `401` after `make down`.** `make down` deletes
  the data, and the caller in `client/.env` with it. Run
  `client/signup.sh`.
- **A callback to the built-in test receiver ends `dead` with `http_4xx`.**
  That receiver answers `401` until it knows your webhook secret. `make demo`
  gives it the secret when you choose the built-in receiver. To do it by
  hand, see the receiver's `POST /admin/secrets` in
  [the load guide](load/README.md).
- **You changed branches or pulled new code.** Run `make up` again. It
  rebuilds the image and applies any new migrations.
