# Deploy to AWS with autoscaling

This directory holds [OpenTofu](https://opentofu.org) files that describe a
production-shaped deployment of the service on AWS: three autoscaled services
on ECS Fargate behind a load balancer, with a managed database and cache.

## This configuration has never been applied to a real AWS account

Read this section before you rely on anything below.

**What is verified.** Every file passes `tofu fmt -check` and `tofu validate`,
which runs the argument checks of the real AWS provider. The 13 tests in
[`tests/deploy.tftest.hcl`](tests/deploy.tftest.hcl) pass against a mocked
provider. Each of 12 deliberate mistakes, such as an open database port or a
scaling alarm wired to the wrong policy, made at least one test fail.

**What is not verified.** Nobody has run `tofu plan` or `tofu apply` against
AWS with these files. No task has started, no metric has reached CloudWatch,
and no scaling action has happened. A mocked provider accepts anything that
has the right type: it doesn't know whether AWS offers an engine version,
accepts an IAM policy, or starts a container.

**What will most likely need a change on the first apply**, with the most
likely first:

1. **The queue-age metric in CloudWatch.** The alarms that scale the compute
   worker read the metric `callbacks.queue.oldest_age` in the namespace
   `Callbacks` with the dimension `OTelLib=callbacks`. Those names come from
   reading the source of the collector's exporter, not from seeing the metric.
   If a name is off, the compute worker stays at its minimum count. The
   `callbacks-queue-age-missing` alarm fires after 5 minutes in that case.
   Open the `Callbacks` namespace in the CloudWatch console and compare.
1. **Engine versions.** `db_engine_version = "18"` and
   `cache_engine_version = "8.0"` must be versions that RDS and ElastiCache
   offer in your region for the chosen instance classes.
1. **Task startup.** Three settings in the task definitions are untested on
   Fargate: the `migrate` container that the application waits for, the
   restart policy of the collector container, and the init process. The first
   migration also creates a publication for the Kafka transport, which RDS
   must accept without logical replication.
1. **The hand-written IAM policies.** They name exact resources. If the
   collector or ECS needs an action that isn't listed, the task or the
   collector logs an access error. See [`iam.tf`](iam.tf).
1. **TLS to the cache.** The service connects with a `rediss://` URL. The
   client library supports that, but the handshake with ElastiCache from this
   image is untested.
1. **Outbound rules.** Tasks may send only to the database, the cache, and
   port 443 anywhere. If a container needs another port, it times out.
1. **`db_max_connections`.** The default of 400 is an estimate for
   `db.t4g.medium`. Run `SHOW max_connections` and correct the variable.
1. **Scaling thresholds.** The targets and thresholds are starting values
   from reasoning, not from a load test in AWS.
1. **Traces in X-Ray.** The path from the collector to X-Ray is configured
   but unseen.

## What gets created

```mermaid
flowchart LR
  callers(["Callers"])
  receivers(["Callback receivers"])
  dns["Route 53 zone<br/>api.&lt;domain&gt;"]

  subgraph vpc["VPC, two availability zones"]
    subgraph public["Public subnets"]
      alb["Application Load Balancer<br/>HTTPS, ACM certificate"]
      nat["NAT gateway"]
    end
    subgraph private["Private subnets"]
      api["api service<br/>2 to 6 tasks"]
      compute["compute-worker service<br/>1 to 8 tasks"]
      delivery["delivery-worker service<br/>1 to 4 tasks"]
      rds[("RDS for PostgreSQL 18<br/>Multi-AZ")]
      cache[("ElastiCache for Valkey")]
    end
  end

  cw["CloudWatch<br/>logs, metrics, alarms, dashboard"]
  xray["X-Ray"]
  scaling["Application Auto Scaling"]

  callers --> dns --> alb --> api
  api --> rds
  api --> cache
  compute --> rds
  compute --> cache
  delivery --> rds
  delivery --> nat --> receivers
  api -. telemetry .-> cw
  compute -. queue age .-> cw
  delivery -. telemetry .-> cw
  api -. traces .-> xray
  cw -- alarms --> scaling
  scaling -- task counts --> compute
```

| File | Resources |
| --- | --- |
| [`network.tf`](network.tf) | A VPC with two public and two private subnets, an internet gateway, one NAT gateway (or one for each zone), and six security groups. |
| [`dns.tf`](dns.tf) | A public hosted zone for `<domain>`, an ACM certificate for `api.<domain>` that is validated through DNS, and the record that points `api.<domain>` at the load balancer. |
| [`load_balancer.tf`](load_balancer.tf) | An Application Load Balancer that redirects HTTP to HTTPS and forwards to the API tasks. |
| [`ecs.tf`](ecs.tf) | An ECR repository, an ECS cluster, and three Fargate services (arm64) from one image: `api`, `compute-worker`, and `delivery-worker`. |
| [`autoscaling.tf`](autoscaling.tf) | A scaling target and the scaling policies of each service. |
| [`database.tf`](database.tf) | RDS for PostgreSQL 18: private, encrypted, Multi-AZ, with backups and deletion protection. |
| [`cache.tf`](cache.tf) | ElastiCache for Valkey: private, encrypted at rest and in transit. |
| [`secrets.tf`](secrets.tf) | Generated secrets, stored in Secrets Manager. |
| [`iam.tf`](iam.tf) | The role that ECS uses to start tasks, and the role of the containers. |
| [`observability.tf`](observability.tf) | Log groups, the collector configuration, four alarms with an SNS topic, and a dashboard. |

Each task has three containers:

- `migrate` applies the database migrations that are missing, and exits.
- `app` is the API or a worker. It starts after `migrate` exits with 0.
- `collector` is the AWS Distro for OpenTelemetry collector. It receives
  traces and metrics from `app`, and sends them to X-Ray and CloudWatch.

Who can reach what:

- The load balancer accepts ports 80 and 443 from the internet. Nothing else
  has a public address.
- The API tasks accept traffic only from the load balancer. The workers
  accept none.
- The database accepts connections only from the three services, and the
  cache only from the API and the compute worker.
- Tasks send to the internet only on port 443, through the NAT gateway. The
  service allows callbacks only to port 443 outside development, so this
  rule doesn't limit callbacks.

### Design choices

**One NAT gateway by default.** `nat_gateway_per_zone = false` halves the NAT
cost. The trade: if the zone of that gateway fails, tasks in the other zone
can't send callbacks, pull images, or reach the AWS APIs, so no new task
starts and telemetry stops. The API keeps answering, because the database and
the cache are inside the VPC. Callbacks that fail are retried later. Set the
variable to `true` to remove that dependency.

**The load balancer checks `/healthz`, not `/readyz`.** `/readyz` fails when
Postgres or Redis doesn't answer. During a short database failover it would
fail on every task at once, and ECS would replace all the tasks, which fixes
nothing and delays recovery. `/healthz` says that the process is up. While
the database is away, the tasks stay and answer `503` with `Retry-After`.

**Migrations run in every task, before the application.** dbmate takes a
Postgres advisory lock, so when several tasks start together, one applies the
migrations and the others wait and then find nothing to do. What happens on
failure:

- If a migration fails, `migrate` exits with an error, `app` never starts,
  and ECS stops the task. The deployment circuit breaker then rolls the
  service back to the previous task definition. dbmate runs each migration
  in a transaction, so a failed migration leaves no partial change.
- During a deployment, old tasks run against the new schema for a short
  time. Write each migration so that the previous version of the code still
  works with it.
- A task that starts during scale-out pays one or two seconds for a run that
  finds nothing to apply.

**The Kafka job transport isn't deployed.** The services run with
`JOB_TRANSPORT=pg`. There is no Kafka cluster, no Debezium, no logical
replication, and so no database parameter group.

**Grafana isn't deployed.** The CloudWatch dashboard takes its place. It has
the four panels of the local Grafana dashboard, with two differences:
accepted requests come from the load balancer for all routes together, and
job duration shows the average and the maximum, not percentiles. It adds
panels for CPU, load balancer errors, and the database.

## How scaling works

Application Auto Scaling changes the task count of each service between its
`min_count` and `max_count`.

| Service | Signal | Policy | Default range |
| --- | --- | --- | --- |
| `api` | Average CPU, target 60%. Requests for each task, target 1,000 a minute. | Two target-tracking policies. The service scales out when either asks, and scales in when both agree. | 2 to 6 |
| `compute-worker` | Age of the oldest queued job. | Step scaling from two CloudWatch alarms. | 1 to 8 |
| `delivery-worker` | Average CPU, target 50%. | Target tracking. | 1 to 4 |

### The compute worker scales on queue age

Hashing keeps every thread of a compute worker at 100% CPU whether the worker
is keeping up or far behind, so CPU can't tell the two apart. The age of the
oldest queued job can. It's near 0 when the workers keep up, and it grows by
one second every second when they don't.

| Oldest job age | Action |
| --- | --- |
| 10 s or more, for one minute | Add 1 task. |
| 20 s or more | Add 2 tasks. |
| 30 s or more (the API now refuses new async requests) | Add 4 tasks. |
| Under 2 s for 10 minutes in a row | Remove 1 task, at most once every 5 minutes. |

Scale-out waits 60 seconds between steps. Within that time, a larger step
adds only the difference to the step already taken.

This is step scaling, not target tracking, because target tracking assumes a
metric that moves in proportion to the task count. Queue age is 0 with enough
workers, whatever their number.

The path of the metric:

1. The compute worker sets the gauge `callbacks.queue.oldest_age` every
   second.
1. The OpenTelemetry SDK in the worker exports it every 30 seconds to the
   collector container of the same task.
1. The collector writes it to the log group `/callbacks/metrics` in the
   embedded metric format.
1. CloudWatch turns it into the metric `callbacks.queue.oldest_age` in the
   namespace `Callbacks`, with the dimension `OTelLib=callbacks`.
1. The two scaling alarms read the maximum for each minute.

Edge cases:

- **The worker publishes its own scaling signal.** With no compute worker
  there is no metric, and nothing would start the first task. So `min_count`
  for the compute worker must be at least 1, and OpenTofu refuses 0.
- **Missing data changes nothing.** If the metric stops, neither alarm
  fires: the service doesn't scale in while the queue might be growing, and
  it doesn't add tasks up to the maximum because of a broken collector. The
  alarm `callbacks-queue-age-missing` tells a person after 5 minutes.
  Meanwhile, the API reads the queue age from Postgres itself and still
  refuses work past the delay target.
- **Scale-in doesn't lose work.** ECS sends SIGTERM to the task it removes.
  The worker stops claiming jobs, finishes the ones it holds, and exits. Its
  stop timeout is the job lease plus 15 seconds (75 seconds by default). If
  a worker is killed anyway, its jobs return to the queue when the lease
  expires, and another worker runs them.

### The delivery worker scales on CPU

The delivery worker waits on the network. The service has no metric for
callbacks that are due, so CPU stands in: signing and TLS make CPU rise with
the number of callbacks sent. CPU doesn't rise when receivers are slow. A
gauge for the age of the oldest due callback would be a better signal, and
the same step-scaling setup could read it.

### Autoscaling and backpressure

A new task takes a minute or more to start: the alarm needs up to a minute,
and Fargate needs time to pull the image and run the containers. Until then,
the service protects itself. `POST /async` answers `429` when the oldest
queued job is older than 30 seconds, and `POST /sync` answers `503` when no
hashing slot frees up. Both carry `Retry-After`. Autoscaling changes how much
the service can accept. It doesn't replace the refusals, and the scale-out
threshold (10 s) sits below the refusal threshold (30 s) so that capacity is
usually on its way before callers are refused.

### The database limits the task counts

Each task holds a pool of up to `db_pool_max` connections. A rolling
deployment starts new tasks before it stops old ones, so a service at its
maximum count runs twice as many tasks for a short time.

| Service | `max_count` | `db_pool_max` | Connections at maximum |
| --- | --- | --- | --- |
| `api` | 6 | 10 | 60 |
| `compute-worker` | 8 | 5 | 40 |
| `delivery-worker` | 4 | 10 | 40 |
| Sum | | | 140 |
| Worst case: all at maximum, during a deployment | | | 280 |

The budget is 80% of `db_max_connections`: 320 of an estimated 400 for
`db.t4g.medium`. The other 20% covers the connections that Postgres and RDS
reserve, the `migrate` containers, a person with `psql`, and the error in the
estimate. RDS derives `max_connections` from the memory of the instance
class. The formula gives at most 450 for 4 GiB, and the real value is lower.

A plan fails when the worst case exceeds the budget. To run more tasks, use a
larger instance class and raise `db_max_connections`, or lower `db_pool_max`.
The next step after that is RDS Proxy, which shares a small number of
database connections among many tasks.

The pool sizes are lower than the service default of 20. A 2-vCPU compute
worker runs two jobs at a time and needs few connections. If the API logs
pool timeouts under load, raise `api.db_pool_max` and lower a `max_count`.

## Cost

This deployment costs far more than one server. With the default sizes at
their minimum task counts in `ap-south-1`, the fixed cost is about USD 0.43
an hour, or about USD 312 a month (730 hours).

Every unit price below was looked up in the
[AWS public price list](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/index.json)
for `ap-south-1` on 22 December 2026. The monthly figures are computed from
them. Taxes and free tiers aren't included.

| Item | Unit price (looked up) | Default | Per month (computed) |
| --- | --- | --- | --- |
| Fargate arm64, 4 tasks: 4.5 vCPU and 9 GB | USD 0.02383 per vCPU-hour, USD 0.00261 per GB-hour | USD 0.1307 an hour | 95.43 |
| RDS `db.t4g.medium`, Multi-AZ | USD 0.167 per hour | | 121.91 |
| RDS storage, gp3, Multi-AZ, 20 GB | USD 0.262 per GB-month | | 5.24 |
| ElastiCache `cache.t4g.micro`, Valkey, 1 node | USD 0.016 per hour | | 11.68 |
| NAT gateway, 1 | USD 0.056 per hour | | 40.88 |
| Application Load Balancer | USD 0.0239 per hour | | 17.45 |
| Public IPv4 addresses, 3 (two for the load balancer, one for NAT) | USD 0.005 per hour each | | 10.95 |
| Secrets Manager, 3 secrets | USD 0.40 per secret-month | | 1.20 |
| Route 53 hosted zone | USD 0.50 per month | | 0.50 |
| CloudWatch custom metrics, about 11 | USD 0.30 per metric-month | | 3.30 |
| CloudWatch alarms, 6 | USD 0.10 per alarm-month | | 0.60 |
| CloudWatch dashboard, 1 | USD 3.00 per month | | 3.00 |
| **Fixed total** | | **about USD 0.43 an hour** | **about 312** |

Costs that depend on use, at looked-up unit prices:

- Fargate at the maximum task counts (24 vCPU and 48 GB): USD 0.70 an hour.
  That is about USD 509 for a month spent entirely at the maximum.
- NAT data: USD 0.056 per GB processed. Callbacks, image pulls, logs, and
  telemetry all pass through it.
- Data transfer out to the internet: USD 0.1093 per GB.
- Load balancer capacity units: USD 0.008 per LCU-hour.
- CloudWatch Logs: USD 0.67 per GB ingested and USD 0.03 per GB-month
  stored.
- X-Ray: USD 5.00 per million traces. The collector keeps 5% of the traces
  (`trace_sample_percent`).
- ECR storage: USD 0.10 per GB-month.

The Fargate arm64 price is the one in the price list, effective 1 November
2026. It's 44% below the x86 price in the same file, which is a wider gap
than in earlier years. Compare it with the
[Fargate pricing page](https://aws.amazon.com/fargate/pricing/) before you
budget on it.

### The cheapest safe configuration

About USD 0.20 an hour, or about USD 145 a month, computed from the same
price list:

```hcl
api                = { cpu = 512, memory = 1024, min_count = 1, max_count = 1 }
compute_worker     = { cpu = 1024, memory = 2048, max_count = 2 }
delivery_worker    = { cpu = 256, memory = 512, max_count = 1 }
db_instance_class  = "db.t4g.micro"
db_max_connections = 80
db_multi_az        = false
```

| Item | Per month (computed) |
| --- | --- |
| Fargate, 3 tasks: 1.75 vCPU and 3.5 GB | 37.11 |
| RDS `db.t4g.micro`, one zone (USD 0.021 per hour) | 15.33 |
| RDS storage, gp3, 20 GB (USD 0.131 per GB-month) | 2.62 |
| ElastiCache, NAT gateway, load balancer, addresses, and the rest: unchanged | 89.56 |
| **Total** | **about 145** |

It keeps the private network, encryption, backups, deletion protection, and
autoscaling of the compute worker. It gives up the database standby and the
second API task, so the failure of a zone, or of one task, is an outage until
AWS replaces it. `db_max_connections = 80` is an estimate for 1 GiB, and the
task counts above fit it: 2 x (10 + 10 + 10) = 60 of a budget of 64. A test
checks that arithmetic.

The NAT gateway and the load balancer are the floor: together with their
addresses, they cost about USD 69 a month before any task runs.

## Before you start

You need:

- OpenTofu 1.13 or later.
- AWS credentials for the account that you deploy to, with rights to manage
  the resources above.
- Docker with buildx, and the AWS CLI, to push the image.
- A domain or subdomain that you can add NS records for.

## Check the files without creating anything

```sh
make deploy-check
```

This runs `tofu fmt -check`, `tofu validate`, and `tofu test`. The tests need
no credentials and create nothing. They check that:

- Only the load balancer is open to the internet, and only on ports 80 and
  443.
- API tasks accept traffic only from the load balancer, workers accept none,
  and no task has a public address.
- The database and the cache are private, encrypted, and reachable only from
  the task security groups.
- Secrets reach containers only through `secrets`, each from the right
  secret, and no generated value is in a plain environment variable.
- The application starts only after the migrations, and a failed deployment
  rolls back.
- Every service has a scaling target with 1 <= min <= max and a policy.
- The compute worker scales on queue age and not on CPU. The alarms use the
  metric name that the service emits, and the namespace and dimension that
  the collector is configured to write. Missing data changes nothing.
- `WORK_THREADS` and the stop timeouts follow the task size and the leases.
- Task counts that could exceed the database connection budget, a compute
  worker minimum of 0, a task size that Fargate doesn't offer, and a domain
  with a scheme are refused.

CI runs the same checks.

## Deploy

OpenTofu doesn't build the image. The order is: create the repository and the
hosted zone, push the image and delegate the domain, then create the rest.

1. Set the domain and the image tag for this shell. The files never contain
   the domain:

   ```sh
   cd deploy
   export TF_VAR_domain=demo.example.com
   export TF_VAR_image_tag="$(git rev-parse --short=12 HEAD)"
   tofu init
   ```

1. Create the image repository and the hosted zone only:

   ```sh
   tofu apply -target=aws_ecr_repository.app -target=aws_route53_zone.main
   ```

1. Delegate the domain to the new hosted zone. Print the name servers:

   ```sh
   tofu output name_servers
   ```

   At your DNS provider, add one NS record set for `demo.example.com` with
   those four values.

1. Build and push the image. Commit your changes first: the default tag is
   the commit hash, and it must equal `TF_VAR_image_tag`:

   ```sh
   ./push-image.sh "$(tofu output -raw ecr_repository_url)"
   ```

1. Create everything else:

   ```sh
   tofu apply
   ```

   This takes 15 minutes or more, mostly for the database. The apply waits
   until ACM has validated the certificate, which happens only after the NS
   records from step 3 are visible. If it times out, run it again.

   The apply returns when the services exist, not when their tasks are
   healthy. Watch the services in the ECS console until each one is steady.

1. Check the API, read the generated keys, and send a request:

   ```sh
   curl https://api.demo.example.com/readyz

   tofu output -json api_keys
   tofu output -json webhook_secrets

   curl https://api.demo.example.com/sync \
     -H "Authorization: Bearer <api key>" \
     -H "Content-Type: application/json" \
     -d '{"text": "hello world", "salt": "demo-salt", "iterations": 100000}'
   ```

1. Optional: get the alarms by email. Set `alarm_email`, apply, and confirm
   the message that SNS sends.

In this deployment, a callback URL must use `https`, port 443, and a host
with a public address.

## Push a new image and roll out

1. Commit the change.
1. Push the images. The script prints the new tag:

   ```sh
   deploy/push-image.sh "$(tofu -chdir=deploy output -raw ecr_repository_url)"
   ```

1. Apply with that tag:

   ```sh
   cd deploy
   tofu apply -var image_tag=<tag>
   ```

ECS starts new tasks, waits until they're healthy, and then stops the old
ones. Each new task runs the migrations first. If the new tasks keep failing,
ECS returns the service to the previous version on its own. In that case the
state of OpenTofu still names the new tag, so apply the previous tag again to
make the two agree.

To roll back by hand, apply the previous tag. A migration that was applied
stays applied.

## Read the logs and open the dashboard

Each service has a log group, with one stream prefix for each container
(`app`, `migrate`, and `collector`):

```sh
tofu output log_groups
aws logs tail /callbacks/api --follow
aws logs tail /callbacks/compute-worker --follow --log-stream-name-prefix app
```

The application writes one JSON object for each line, with `request_id` and,
while a trace is active, `trace_id`.

```sh
tofu output -raw dashboard_url
```

The dashboard is in CloudWatch. Traces are in the X-Ray section of the
CloudWatch console.

## Where the secrets live

OpenTofu generates four kinds of secret with the `random` provider: the
database password, the input HMAC key, and an API key and a webhook secret
for each seeded caller. It stores them in three Secrets Manager secrets,
named after the environment variables that receive them:

| Secret | Content | Given to |
| --- | --- | --- |
| `callbacks/DATABASE_URL` | The database URL, with the password. | All three services, and the `migrate` container. |
| `callbacks/INPUT_HMAC_KEY` | The key of the input hash. | All three services. |
| `callbacks/SEED_API_KEYS` | The seeded callers, as `name:api_key:webhook_secret;...`. | The API. |

ECS reads a secret when it starts a task and sets it as an environment
variable of the container. No secret value is in a task definition. When a
secret changes, the next apply starts a deployment so that new tasks read it.

**The generated values are also in the OpenTofu state.** By default the state
is `terraform.tfstate`, a local file in this directory, which Git ignores.
Anyone who can read it can read every secret. A team keeps the state in a
remote backend that encrypts it and locks it, such as an S3 bucket with
encryption and restricted access, and turns on OpenTofu's own state
encryption. Keep the state: without it, OpenTofu no longer knows what it
created.

The connection to the cache is encrypted but has no password. The security
group is what limits access to it.

## Destroy everything

1. Turn off the deletion protection of the database, and decide about the
   last snapshot:

   ```sh
   tofu apply -var db_deletion_protection=false -var db_skip_final_snapshot=true
   ```

   Without `db_skip_final_snapshot=true`, RDS keeps a snapshot named
   `callbacks-final`, which you pay for until you delete it.

1. Destroy, with the same variables:

   ```sh
   tofu destroy -var db_deletion_protection=false -var db_skip_final_snapshot=true
   ```

   This also deletes every image in the repository and, at once, the three
   secrets.

1. Remove the NS records at your DNS provider.

## What this deployment leaves out

- **A web application firewall, and load balancer access logs.**
- **An egress proxy for callbacks.** The service checks every callback
  address itself. A proxy would be a second wall.
- **VPC endpoints.** Every call to an AWS API goes through the NAT gateway.
- **RDS Proxy**, a read replica, and a second region.
- **Fargate Spot for the workers.** The lease design tolerates a killed
  worker, so Spot is a way to lower the cost.
- **A deployment pipeline.** You push the image and apply by hand.
- **Separate sync and async API services.** One API service handles both.
