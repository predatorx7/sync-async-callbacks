# One image, three services on Fargate (arm64): the API, the compute worker,
# and the delivery worker. OpenTofu doesn't build the image: push-image.sh
# does, into the repository below.

resource "aws_ecr_repository" "app" {
  name = local.name

  # A tag always names the same image, so a rollback gets what ran before.
  image_tag_mutability = "IMMUTABLE"

  # Every image can be built again from Git, so tofu destroy may delete them.
  force_delete = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

# Each release pushes two images: the application and its migrations.
resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the 40 newest images, which is 20 releases."
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 40
      }
      action = { type = "expire" }
    }]
  })
}

resource "aws_ecs_cluster" "main" {
  name = local.name
}

locals {
  image         = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
  migrate_image = "${aws_ecr_repository.app.repository_url}:${var.image_tag}-migrate"

  # What differs between the three services. Everything else is the same and
  # is in the task definition below.
  #
  # stop_timeout: seconds between SIGTERM and SIGKILL when ECS stops a task.
  # A worker stops claiming on SIGTERM and finishes what it holds. Work that
  # takes longer than its lease is claimed by another worker anyway, so a
  # worker gets its lease plus 15 seconds for the last write. If it's killed
  # before that, its jobs return to the queue when the lease expires.
  #
  # work_threads: the API and the compute worker hash, one thread per vCPU.
  # The value is set because a process can't count the vCPUs of a Fargate task
  # reliably. The delivery worker doesn't hash.
  services = {
    api = {
      size = var.api
      command = [
        "uvicorn", "callbacks.api.app:app", "--host", "0.0.0.0", "--port", "8000",
        "--limit-concurrency", "2000", "--timeout-keep-alive", "75", "--no-access-log",
      ]
      port         = 8000
      stop_timeout = 30
      work_threads = max(1, floor(var.api.cpu / 1024))
      uses_cache   = true
      secrets      = ["DATABASE_URL", "INPUT_HMAC_KEY", "SEED_API_KEYS"]
    }
    compute-worker = {
      size         = var.compute_worker
      command      = ["python", "-m", "callbacks.workers.compute"]
      port         = null
      stop_timeout = var.job_lease_s + 15
      work_threads = max(1, floor(var.compute_worker.cpu / 1024))
      uses_cache   = true
      secrets      = ["DATABASE_URL", "INPUT_HMAC_KEY"]
    }
    delivery-worker = {
      size         = var.delivery_worker
      command      = ["python", "-m", "callbacks.workers.delivery"]
      port         = null
      stop_timeout = var.delivery_lease_s + 15
      work_threads = null
      uses_cache   = false
      secrets      = ["DATABASE_URL", "INPUT_HMAC_KEY"]
    }
  }

  # Memory that Fargate offers for each CPU size, in MiB: lowest, highest,
  # and the step between two sizes.
  fargate_memory = {
    256   = { min = 512, max = 2048, step = 512 }
    512   = { min = 1024, max = 4096, step = 1024 }
    1024  = { min = 2048, max = 8192, step = 1024 }
    2048  = { min = 4096, max = 16384, step = 1024 }
    4096  = { min = 8192, max = 30720, step = 1024 }
    8192  = { min = 16384, max = 61440, step = 4096 }
    16384 = { min = 32768, max = 122880, step = 8192 }
  }

  # Settings that every process reads. None of them is a secret: this map
  # becomes plain environment variables.
  common_environment = {
    # Anything but "dev" turns the safety checks on: no default HMAC key, and
    # callbacks only to public addresses on port 443.
    ENV            = "prod"
    JOB_TRANSPORT  = "pg"
    SIGNUP_ENABLED = tostring(var.signup_enabled)
    # Only the load balancer can reach the API tasks (see the security
    # groups), so uvicorn may trust its X-Forwarded-For header. Without this,
    # every client would share the load balancer's signup bucket.
    FORWARDED_ALLOW_IPS  = "*"
    QUEUE_DELAY_TARGET_S = tostring(var.queue_delay_target_s)
    JOB_LEASE_S          = tostring(var.job_lease_s)
    DELIVERY_LEASE_S     = tostring(var.delivery_lease_s)

    # Telemetry goes to the collector container of the same task. Containers
    # of one Fargate task share a network namespace, so it's on 127.0.0.1.
    OTEL_EXPORTER_OTLP_ENDPOINT = "http://127.0.0.1:4318"
    # Two exports in every one-minute CloudWatch period, so that a period
    # without a data point means that something is wrong.
    OTEL_METRIC_EXPORT_INTERVAL = "30000"
    # CloudWatch adds up what it receives. With the default (cumulative),
    # a histogram would send its running total again on every export.
    OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE = "delta"
  }
}

resource "aws_cloudwatch_log_group" "service" {
  for_each = local.services

  name              = "/${local.name}/${each.key}"
  retention_in_days = var.log_retention_days
}

resource "aws_ecs_task_definition" "service" {
  for_each = local.services

  family                   = "${local.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = each.value.size.cpu
  memory                   = each.value.size.memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([
    # Applies the database migrations that are missing, then exits. The
    # application container starts only after it exits with 0. dbmate takes a
    # Postgres advisory lock, so when several tasks start together one runs
    # the migrations and the others wait, then find nothing to do.
    {
      name      = "migrate"
      image     = local.migrate_image
      essential = false
      command   = ["--wait", "--no-dump-schema", "up"]
      secrets = [
        { name = "DATABASE_URL", valueFrom = aws_secretsmanager_secret.this["DATABASE_URL"].arn },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.service[each.key].name
          awslogs-region        = var.region
          awslogs-stream-prefix = "migrate"
        }
      }
    },

    merge(
      {
        name      = "app"
        image     = local.image
        essential = true
        command   = each.value.command

        dependsOn   = [{ containerName = "migrate", condition = "SUCCESS" }]
        stopTimeout = each.value.stop_timeout
        # An init process forwards signals and reaps child processes, like
        # "init: true" in compose.yaml.
        linuxParameters = { initProcessEnabled = true }

        environment = [
          for name, value in merge(
            local.common_environment,
            { DB_POOL_MAX = tostring(each.value.size.db_pool_max) },
            each.value.work_threads == null ? {} : { WORK_THREADS = tostring(each.value.work_threads) },
            each.value.uses_cache ? { REDIS_URL = local.redis_url } : {},
          ) : { name = name, value = value }
        ]

        secrets = [
          for name in each.value.secrets :
          { name = name, valueFrom = aws_secretsmanager_secret.this[name].arn }
        ]

        logConfiguration = {
          logDriver = "awslogs"
          options = {
            awslogs-group         = aws_cloudwatch_log_group.service[each.key].name
            awslogs-region        = var.region
            awslogs-stream-prefix = "app"
            # A slow CloudWatch must not block the process that writes a log line.
            mode            = "non-blocking"
            max-buffer-size = "25m"
          }
        }
      },
      each.value.port == null ? {} : {
        portMappings = [{ containerPort = each.value.port, protocol = "tcp" }]
      },
    ),

    # Receives traces and metrics from the application and sends them to
    # X-Ray and CloudWatch. See observability.tf. It isn't essential: if it
    # stops, ECS restarts this container and leaves the application alone.
    {
      name          = "collector"
      image         = var.collector_image
      essential     = false
      restartPolicy = { enabled = true }
      environment = [
        { name = "AOT_CONFIG_CONTENT", value = local.collector_config[each.key] },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.service[each.key].name
          awslogs-region        = var.region
          awslogs-stream-prefix = "collector"
        }
      }
    },
  ])

  lifecycle {
    precondition {
      condition = (
        contains(keys(local.fargate_memory), tostring(each.value.size.cpu))
        && try(
          each.value.size.memory >= local.fargate_memory[tostring(each.value.size.cpu)].min
          && each.value.size.memory <= local.fargate_memory[tostring(each.value.size.cpu)].max
          && each.value.size.memory % local.fargate_memory[tostring(each.value.size.cpu)].step == 0,
          false,
        )
      )
      error_message = "Fargate doesn't offer ${each.value.size.cpu} CPU units with ${each.value.size.memory} MiB for ${each.key}. Valid CPU sizes are 256, 512, 1024, 2048, 4096, 8192, and 16384, each with its own memory range. See fargate_memory in ecs.tf."
    }
  }
}

resource "aws_ecs_service" "service" {
  for_each = local.services

  name            = each.key
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.service[each.key].arn
  launch_type     = "FARGATE"

  # Autoscaling owns the count after the first apply. See autoscaling.tf.
  desired_count = each.value.size.min_count

  # A rolling deployment: start new tasks, wait until they're healthy, then
  # stop the old ones. If the new tasks keep failing, for example because a
  # migration fails, ECS stops the deployment and returns to the last one
  # that worked.
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  # A new version of a secret reaches a task only when the task starts, so a
  # changed secret starts a deployment.
  force_new_deployment = true
  triggers = {
    secrets = join(",", [for name in each.value.secrets : aws_secretsmanager_secret_version.this[name].version_id])
  }

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.this[each.key].id]
    assign_public_ip = false
  }

  dynamic "load_balancer" {
    for_each = each.value.port == null ? [] : [each.value.port]

    content {
      target_group_arn = aws_lb_target_group.api.arn
      container_name   = "app"
      container_port   = load_balancer.value
    }
  }

  # Time for the migration container and the application to start before the
  # load balancer's health check counts.
  health_check_grace_period_seconds = each.value.port == null ? null : 120

  propagate_tags = "SERVICE"

  lifecycle {
    ignore_changes = [desired_count]
  }

  depends_on = [
    aws_lb_listener.https,
    aws_iam_role_policy.execution,
    aws_iam_role_policy.task,
    aws_route.private_nat,
  ]
}
