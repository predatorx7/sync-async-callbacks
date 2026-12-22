.PHONY: up up-cdc up-otel down logs demo check test load load-spike report openapi sqlc sqlc-check migration migrate schema-check deploy-check

up:            ## Build and start the API, both workers, Postgres, and Redis.
	docker compose --profile load up --build -d

up-cdc:        ## Like up, but jobs travel through Debezium and Kafka (JOB_TRANSPORT=cdc).
	JOB_TRANSPORT=cdc docker compose --profile cdc --profile load up --build -d

up-otel:       ## Like up, plus traces and metrics in Grafana at http://localhost:3000.
	OTEL_EXPORTER_OTLP_ENDPOINT=http://lgtm:4318 docker compose --profile load --profile observability up --build -d

down:          ## Stop everything and delete the data.
	docker compose --profile load --profile cdc --profile observability down -v

logs:          ## Follow the logs of the API and the workers.
	docker compose logs -f api compute-worker delivery-worker

demo:          ## A step-by-step tour: signup, sync, async with a callback, load tests.
	./scripts/demo.sh

check:         ## Lint, format check, and type check.
	cd service && uv run ruff check . && uv run ruff format --check . && uv run pyright

test:          ## Run the tests. Needs Postgres and Redis (make up).
	cd service && uv run pytest -q

# Load tests use the "load" caller, whose rate limit is high, so the tests
# reach the capacity limits. Override RATE, DURATION, or ITERATIONS as needed.
LOAD = -e API_KEY=load-key -e ITERATIONS=$(or $(ITERATIONS),100000)

load:          ## Steady load on both endpoints, then print the report.
	curl -s -X POST localhost:9000/admin/reset > /dev/null
	k6 run $(LOAD) -e SCENARIO=steady -e RATE=$(or $(RATE),300) -e DURATION=$(or $(DURATION),30s) load/k6/sync.js
	k6 run $(LOAD) -e SCENARIO=steady -e RATE=$(or $(RATE),300) -e DURATION=$(or $(DURATION),30s) load/k6/async.js
	python3 load/report.py

load-spike:    ## A sudden spike far above capacity, then print the report.
	curl -s -X POST localhost:9000/admin/reset > /dev/null
	k6 run $(LOAD) -e SCENARIO=spike -e RATE=$(or $(RATE),800) load/k6/sync.js
	k6 run $(LOAD) -e SCENARIO=spike -e RATE=$(or $(RATE),800) load/k6/async.js
	python3 load/report.py --drain-timeout 180

report:        ## Print the report for the last load run.
	python3 load/report.py

openapi:       ## Regenerate api/openapi.json from the code.
	cd service && uv run python scripts/export_openapi.py

sqlc:          ## Regenerate the query code in service/src/callbacks/queries from service/db/queries.
	cd service && sqlc generate

sqlc-check:    ## Fail when a query doesn't compile against the schema or the query code is stale.
	cd service && sqlc diff

migration:     ## Write a migration from your edits to service/db/ddl.sql and functions.sql.
	cd service && scripts/schema.sh new $(or $(name),$(error Usage: make migration name=<name>))

migrate:       ## Apply the migrations that the running database doesn't have yet.
	docker compose run --rm migrate

schema-check:  ## Fail when the migrations and the declared schema differ.
	cd service && scripts/schema.sh check

deploy-check:  ## Format-check, validate, and test the OpenTofu files. Creates nothing.
	cd deploy && tofu fmt -check -recursive && tofu init -backend=false -input=false && tofu validate && tofu test
