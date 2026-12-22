# Deploy to one AWS server

This directory holds [OpenTofu](https://opentofu.org) files that put the whole
stack on one EC2 server, with HTTPS on your own domain:

- `https://api.<domain>`: the API. The reference is at `/docs`.
- `https://grafana.<domain>`: Grafana, with the traces, the metrics, and the
  **Callbacks** dashboard.

This is one server, not a highly available setup. If the server stops, the
service is down, and if its disk is lost, the data is gone. See
[What this is not](#what-this-is-not).

## What gets created

| Resource | Purpose |
| --- | --- |
| EC2 instance, `c7g.xlarge` (4 vCPUs, 8 GiB, arm64), Amazon Linux 2023 | Runs the Docker Compose stack. The work is CPU-bound hashing, so the type is compute-optimized. |
| Root volume, 30 GiB gp3, encrypted | Holds the images, the Postgres data, and the telemetry. |
| Elastic IP | A fixed public address for the DNS records. |
| Security group | Inbound ports 80 and 443 only. There is no SSH port. |
| IAM role and instance profile | Lets you open a shell through Session Manager. Grants nothing else. |
| Route 53 public hosted zone for `<domain>`, with two A records | `api.<domain>` and `grafana.<domain>`. |
| Generated secrets | Two callers (`demo` and `partner`) with an API key and a webhook secret each, the input HMAC key, the Postgres password, and the Grafana admin password. |

The server uses the default VPC of the region.

On its first boot, the server installs Docker, clones the repository, writes
a `.env` file with the secrets, and starts `compose.yaml` together with
[`compose.prod.yaml`](compose.prod.yaml). That file adds
[Caddy](https://caddyserver.com), which gets the TLS certificates from Let's
Encrypt and is the only container that listens on a public port. It also sets
`ENV=prod`, turns telemetry on, and puts Grafana behind a sign-in.

### Cost

About USD 0.11 per hour in `ap-south-1`, which is about USD 2.60 per day:

| Item | Price |
| --- | --- |
| `c7g.xlarge`, on demand | USD 0.0982 per hour (AWS public price list, 22 December 2026) |
| Public IPv4 address | USD 0.005 per hour |
| 30 GiB gp3 volume | About USD 0.004 per hour (approximate) |
| Hosted zone | USD 0.50 per month, charged when you create it |

Data transfer out is extra. Run `tofu destroy` when you're done.

## Before you start

You need:

- OpenTofu 1.10 or later.
- AWS credentials that can manage EC2, IAM roles, and Route 53, and can read
  SSM parameters.
- The [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html)
  for the AWS CLI, to open a shell on the server.
- A domain or subdomain that you can add NS records for.
- The commit that you want to deploy, pushed to the repository. The server
  clones the repository, so a commit that exists only on your machine isn't
  deployed. The commit must contain this `deploy/` directory.

## Check the files without creating anything

```sh
make deploy-check
```

This runs `tofu fmt`, `tofu validate`, and `tofu test`. The tests in
`tests/deploy.tftest.hcl` plan against a mocked AWS provider, so they need no
credentials. They check that only ports 80 and 443 are open, that the server
requires IMDSv2 and encrypts its disk, that the DNS names follow the domain,
and that a bad domain or a non-Graviton instance type is refused. CI runs the
same checks.

To see what a real apply would create, run `tofu plan -var domain=<domain>`
with your AWS credentials. A plan reads from AWS and creates nothing.

## Deploy

1. Set the domain once for this shell. The files never contain it:

   ```sh
   cd deploy
   export TF_VAR_domain=demo.example.com
   ```

1. Create everything:

   ```sh
   tofu init
   tofu apply
   ```

   If your credentials can't read SSM parameters, name the image yourself:
   add `-var ami_id=ami-...` with a current Amazon Linux 2023 arm64 AMI.

1. Delegate the domain to the new hosted zone. Print the name servers:

   ```sh
   tofu output name_servers
   ```

   At your DNS provider, add one NS record set for `demo.example.com` with
   those four values.

1. Wait for the certificates. The first boot takes a few minutes, because the
   server builds the image. Caddy can get certificates only after the NS
   records are visible, and it retries on its own. Check with:

   ```sh
   curl https://api.demo.example.com/readyz
   ```

   If Caddy has been waiting for a long time, it retries less often. To make
   it try again at once, restart it (see [View the logs](#view-the-logs) for
   the directory):

   ```sh
   sudo docker compose restart caddy
   ```

1. Read the generated keys and send a request:

   ```sh
   tofu output -json api_keys
   tofu output -json webhook_secrets
   tofu output -raw grafana_admin_password

   curl https://api.demo.example.com/sync \
     -H "Authorization: Bearer <api key>" \
     -H "Content-Type: application/json" \
     -d '{"text": "hello world", "salt": "demo-salt", "iterations": 100000}'
   ```

   Sign in to Grafana as `admin`.

In this deployment, a callback URL must use `https`, port 443, and a host
with a public address. The local test receiver isn't started.

## Open a shell

There is no SSH. Use Session Manager:

```sh
aws ssm start-session --target "$(tofu output -raw instance_id)"
```

## View the logs

In a shell on the server:

```sh
cd /opt/callbacks
sudo docker compose ps
sudo docker compose logs -f api compute-worker delivery-worker
sudo docker compose logs -f caddy
```

The log of the first-boot setup is in `/var/log/cloud-init-output.log`.

## Update to a new commit

Push the commit, and then, in a shell on the server:

```sh
cd /opt/callbacks
sudo git pull
sudo docker compose up --detach --build
```

This keeps the data. The `migrate` container runs first and applies any new
database migrations, and then the API and the workers restart.

If you change `git_ref`, `domain`, or a secret and run `tofu apply` instead,
OpenTofu replaces the server. That gives you a clean install, and the data on
the old server is lost.

## Destroy everything

```sh
tofu destroy
```

Then remove the NS records at your DNS provider.

## Where the secrets live

The secrets are generated by OpenTofu and stored in `terraform.tfstate`, a
local file in this directory. Git ignores the state and every `*.tfvars`
file. Treat the state file as a secret, and keep it: without it, OpenTofu no
longer knows what it created.

The secrets reach the server through its user data, so anyone who can read
instance attributes in the AWS account can read them too.

A team would keep the state in a remote, encrypted backend with locking, and
would keep the secrets in a secrets manager that the server reads at startup.

## What this is not

This deployment is for a demo. It deliberately leaves out:

- **A managed database.** Postgres and Redis run as containers on the same
  disk as everything else.
- **More than one availability zone.** One server in one zone is a single
  point of failure, and an update restarts the service.
- **Backups.** Nothing copies the database anywhere.
- **Durable telemetry.** Traces and metrics are lost when the Grafana
  container is recreated.
- **Automatic updates.** You update the code by hand.

A managed version would run the three processes on ECS Fargate or Kubernetes
across several zones behind a load balancer, with RDS for PostgreSQL
(Multi-AZ, with backups), ElastiCache, Secrets Manager, and a managed
telemetry backend.
