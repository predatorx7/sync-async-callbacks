# Run it on your Mac

For the architecture diagrams and the design reasoning, see the
[documentation index in the README](README.md#start-here).

This page takes you from a fresh clone to a working system, a load test, and
the optional modes. To run and try the service you need Docker, git, make,
bash, curl, and python3.

## Before you start

- Start Docker Desktop. It includes Compose v2, which the commands use.
- Free these ports: 8000 (API), 9000 (test callback receiver), 5432
  (Postgres), and 6379 (Redis). If a local Postgres or Redis is running, stop
  it first.

## Start the service

```sh
git clone https://github.com/predatorx7/sync-async-callbacks.git
cd sync-async-callbacks
make up
make demo
```

`make up` builds the image and starts the API, the two workers, Postgres,
Redis, and a test receiver for callbacks. A one-shot container applies the
database migrations first. The first run takes a few minutes.

`make demo` sends one sync request and one async request, shows the delivery
record and the signed callback that the receiver got, and shows two callback
URLs that the service refuses.

The API reference is at <http://localhost:8000/docs>. That page loads its
script from the internet.

## Try it by hand

```sh
cp client/.env.example client/.env
client/sync.sh             # the result comes back in the response
client/async.sh            # prints a request id
client/get.sh <id>         # the request and its callback attempts
client/list.sh async
```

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

To change the load, set variables on the command line:

```sh
make load RATE=100 DURATION=60s ITERATIONS=50000
```

## Optional modes

Move jobs through Debezium and Kafka, not the Postgres queue:

```sh
make up-cdc
```

Send traces and metrics to a local Grafana at <http://localhost:3000>:

```sh
OTEL_EXPORTER_OTLP_ENDPOINT=http://lgtm:4318 \
  docker compose --profile load --profile observability up -d --build
```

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
- **You changed branches or pulled new code.** Run `make up` again. It
  rebuilds the image and applies any new migrations.
