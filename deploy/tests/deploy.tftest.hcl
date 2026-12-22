# Every run applies the configuration to a mocked AWS provider, so the tests
# need no credentials and create nothing. "apply" is used instead of "plan"
# because the ids that the rules refer to exist only after an apply.

mock_provider "aws" {
  # The mock invents a value for each attribute that AWS would compute. These
  # are the few that need a particular shape.
  mock_data "aws_availability_zones" {
    defaults = {
      names = ["ap-south-1a", "ap-south-1b", "ap-south-1c"]
    }
  }

  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
    }
  }

  # The real provider still checks every argument, so an attribute that
  # another resource uses as an ARN must look like one.
  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::123456789012:role/mock"
    }
  }

  mock_resource "aws_sns_topic" {
    defaults = {
      arn = "arn:aws:sns:ap-south-1:123456789012:mock"
    }
  }

  mock_resource "aws_lb" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:ap-south-1:123456789012:loadbalancer/app/mock/0000000000000000"
    }
  }

  mock_resource "aws_lb_target_group" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:ap-south-1:123456789012:targetgroup/mock/0000000000000000"
    }
  }

  mock_resource "aws_appautoscaling_policy" {
    defaults = {
      arn = "arn:aws:autoscaling:ap-south-1:123456789012:scalingPolicy:00000000-0000-0000-0000-000000000000:resource/ecs/service/mock/mock:policyName/mock"
    }
  }

  # A certificate for one name has one validation record.
  mock_resource "aws_acm_certificate" {
    defaults = {
      arn = "arn:aws:acm:ap-south-1:123456789012:certificate/00000000-0000-0000-0000-000000000000"
      domain_validation_options = [{
        domain_name           = "api.demo.example.com"
        resource_record_name  = "_mock.api.demo.example.com."
        resource_record_type  = "CNAME"
        resource_record_value = "_mock.acm-validations.aws."
      }]
    }
  }
}

# The mock gives every instance of a resource the same id. The tests below
# tell security groups and subnets apart by id, so each one gets its own.

override_resource {
  target = aws_security_group.this["alb"]
  values = { id = "sg-alb" }
}

override_resource {
  target = aws_security_group.this["api"]
  values = { id = "sg-api" }
}

override_resource {
  target = aws_security_group.this["compute-worker"]
  values = { id = "sg-compute-worker" }
}

override_resource {
  target = aws_security_group.this["delivery-worker"]
  values = { id = "sg-delivery-worker" }
}

override_resource {
  target = aws_security_group.this["database"]
  values = { id = "sg-database" }
}

override_resource {
  target = aws_security_group.this["cache"]
  values = { id = "sg-cache" }
}

override_resource {
  target = aws_subnet.public[0]
  values = { id = "subnet-public-0" }
}

override_resource {
  target = aws_subnet.public[1]
  values = { id = "subnet-public-1" }
}

override_resource {
  target = aws_subnet.private[0]
  values = { id = "subnet-private-0" }
}

override_resource {
  target = aws_subnet.private[1]
  values = { id = "subnet-private-1" }
}

override_resource {
  target = aws_secretsmanager_secret.this["DATABASE_URL"]
  values = { arn = "arn:aws:secretsmanager:ap-south-1:123456789012:secret:callbacks/DATABASE_URL-mock" }
}

override_resource {
  target = aws_secretsmanager_secret.this["INPUT_HMAC_KEY"]
  values = { arn = "arn:aws:secretsmanager:ap-south-1:123456789012:secret:callbacks/INPUT_HMAC_KEY-mock" }
}

override_resource {
  target = aws_secretsmanager_secret.this["SEED_API_KEYS"]
  values = { arn = "arn:aws:secretsmanager:ap-south-1:123456789012:secret:callbacks/SEED_API_KEYS-mock" }
}

override_resource {
  target = aws_appautoscaling_policy.compute_scale_out
  values = { arn = "arn:aws:autoscaling:ap-south-1:123456789012:scalingPolicy:00000000-0000-0000-0000-000000000000:resource/ecs/service/callbacks/compute-worker:policyName/scale_out" }
}

override_resource {
  target = aws_appautoscaling_policy.compute_scale_in
  values = { arn = "arn:aws:autoscaling:ap-south-1:123456789012:scalingPolicy:00000000-0000-0000-0000-000000000000:resource/ecs/service/callbacks/compute-worker:policyName/scale_in" }
}

variables {
  domain    = "demo.example.com"
  image_tag = "0123456789ab"
}

run "only_the_load_balancer_is_open_to_the_internet" {
  command = apply

  assert {
    condition = alltrue([
      for name, rule in aws_vpc_security_group_ingress_rule.this :
      rule.security_group_id == aws_security_group.this["alb"].id && contains([80, 443], rule.from_port)
      if rule.cidr_ipv4 != null || rule.cidr_ipv6 != null || rule.prefix_list_id != null
    ])
    error_message = "Only the load balancer may accept traffic from an address range, and only on ports 80 and 443."
  }

  assert {
    condition = toset([
      for name, rule in aws_vpc_security_group_ingress_rule.this : rule.from_port
      if rule.cidr_ipv4 == "0.0.0.0/0"
    ]) == toset([80, 443])
    error_message = "The load balancer must accept HTTP and HTTPS from the internet."
  }

  assert {
    condition     = !aws_lb.api.internal && aws_lb_listener.http.default_action[0].type == "redirect" && aws_lb_listener.http.default_action[0].redirect[0].protocol == "HTTPS"
    error_message = "The load balancer must be public and must redirect HTTP to HTTPS."
  }
}

run "tasks_accept_traffic_only_from_the_load_balancer" {
  command = apply

  assert {
    condition = alltrue([
      for name, rule in aws_vpc_security_group_ingress_rule.this :
      rule.referenced_security_group_id == aws_security_group.this["alb"].id && rule.from_port == 8000 && rule.to_port == 8000
      if rule.security_group_id == aws_security_group.this["api"].id
    ])
    error_message = "The API tasks may accept traffic only from the load balancer, on port 8000."
  }

  assert {
    condition = length([
      for name, rule in aws_vpc_security_group_ingress_rule.this : name
      if rule.security_group_id == aws_security_group.this["api"].id
    ]) == 1
    error_message = "The API tasks need exactly one inbound rule: from the load balancer."
  }

  assert {
    condition = length([
      for name, rule in aws_vpc_security_group_ingress_rule.this : name
      if contains([aws_security_group.this["compute-worker"].id, aws_security_group.this["delivery-worker"].id], rule.security_group_id)
    ]) == 0
    error_message = "The workers must accept no inbound traffic."
  }

  assert {
    condition = alltrue([
      for service in aws_ecs_service.service :
      !service.network_configuration[0].assign_public_ip
      && toset(service.network_configuration[0].subnets) == toset(aws_subnet.private[*].id)
    ])
    error_message = "Every task must run in the private subnets without a public address."
  }
}

run "database_and_cache_are_private_and_encrypted" {
  command = apply

  assert {
    condition     = !aws_db_instance.main.publicly_accessible && aws_db_instance.main.storage_encrypted
    error_message = "The database must have no public address and must encrypt its storage."
  }

  assert {
    condition     = toset(aws_db_subnet_group.main.subnet_ids) == toset(aws_subnet.private[*].id) && toset(aws_elasticache_subnet_group.main.subnet_ids) == toset(aws_subnet.private[*].id)
    error_message = "The database and the cache must be in the private subnets."
  }

  assert {
    condition     = tostring(aws_elasticache_replication_group.main.at_rest_encryption_enabled) == "true" && aws_elasticache_replication_group.main.transit_encryption_enabled
    error_message = "The cache must encrypt its data at rest and in transit."
  }

  assert {
    condition = alltrue([
      for env in jsondecode(aws_ecs_task_definition.service["api"].container_definitions)[1].environment :
      startswith(env.value, "rediss://") if env.name == "REDIS_URL"
    ])
    error_message = "The cache requires TLS, so REDIS_URL must use the rediss:// scheme."
  }

  assert {
    condition = toset([
      for name, rule in aws_vpc_security_group_ingress_rule.this : rule.referenced_security_group_id
      if rule.security_group_id == aws_security_group.this["database"].id && rule.from_port == 5432
      ]) == toset([
      for service in ["api", "compute-worker", "delivery-worker"] : aws_security_group.this[service].id
    ])
    error_message = "The database must accept connections on port 5432 from the three task security groups and from nothing else."
  }

  assert {
    condition = alltrue([
      for name, rule in aws_vpc_security_group_ingress_rule.this :
      rule.from_port == 6379 && contains([aws_security_group.this["api"].id, aws_security_group.this["compute-worker"].id], rule.referenced_security_group_id)
      if rule.security_group_id == aws_security_group.this["cache"].id
    ])
    error_message = "The cache must accept connections only from the API and the compute worker, on port 6379."
  }

  assert {
    condition     = length(aws_route.private_nat) == 2 && alltrue([for route in aws_route.private_nat : route.gateway_id == null])
    error_message = "The private subnets must reach the internet through a NAT gateway, never through the internet gateway."
  }
}

run "secrets_reach_containers_only_through_secrets" {
  command = apply

  # No container has a secret's name or a generated value in its plain
  # environment. This covers all three containers of all three services.
  assert {
    condition = alltrue(flatten([
      for definition in aws_ecs_task_definition.service : [
        for container in jsondecode(definition.container_definitions) : [
          for env in try(container.environment, []) :
          !contains(["DATABASE_URL", "INPUT_HMAC_KEY", "SEED_API_KEYS"], env.name)
          && !strcontains(env.value, random_password.database.result)
          && !strcontains(env.value, random_password.input_hmac_key.result)
          && alltrue([for key in random_password.api_key : !strcontains(env.value, key.result)])
          && alltrue([for key in random_bytes.webhook_key : !strcontains(env.value, key.base64)])
        ]
      ]
    ]))
    error_message = "A secret must reach a container through \"secrets\", never as a plain environment value."
  }

  assert {
    condition = alltrue(flatten([
      for definition in aws_ecs_task_definition.service : [
        for container in jsondecode(definition.container_definitions) : [
          for secret in try(container.secrets, []) :
          secret.valueFrom == aws_secretsmanager_secret.this[secret.name].arn
        ]
      ]
    ]))
    error_message = "Each secret environment variable must come from the Secrets Manager secret of the same name."
  }

  assert {
    condition = alltrue([
      for service, names in { api = ["DATABASE_URL", "INPUT_HMAC_KEY", "SEED_API_KEYS"], compute-worker = ["DATABASE_URL", "INPUT_HMAC_KEY"], delivery-worker = ["DATABASE_URL", "INPUT_HMAC_KEY"] } :
      toset([for secret in jsondecode(aws_ecs_task_definition.service[service].container_definitions)[1].secrets : secret.name]) == toset(names)
    ])
    error_message = "Every process needs DATABASE_URL and INPUT_HMAC_KEY, and only the API needs SEED_API_KEYS."
  }

  assert {
    condition = toset(flatten([
      for statement in jsondecode(aws_iam_role_policy.execution.policy).Statement : statement.Resource
      if statement.Action == "secretsmanager:GetSecretValue"
    ])) == toset([for secret in aws_secretsmanager_secret.this : secret.arn])
    error_message = "The execution role must read exactly the three secrets."
  }

  # The formats that the service accepts at startup.
  assert {
    condition     = can(regex("^(demo|partner):[A-Za-z0-9]{40}:whsec_[A-Za-z0-9+/]{43}=(;(demo|partner):[A-Za-z0-9]{40}:whsec_[A-Za-z0-9+/]{43}=)*$", nonsensitive(aws_secretsmanager_secret_version.this["SEED_API_KEYS"].secret_string)))
    error_message = "SEED_API_KEYS must be name:api_key:webhook_secret entries separated by semicolons, where a webhook secret is whsec_ and a base64 key."
  }

  assert {
    condition     = can(regex("^postgresql://callbacks:[A-Za-z0-9]{32}@[^:/@]+:5432/callbacks\\?sslmode=require$", nonsensitive(aws_secretsmanager_secret_version.this["DATABASE_URL"].secret_string)))
    error_message = "DATABASE_URL must be a postgresql:// URL that requires TLS."
  }

  assert {
    condition = alltrue([
      for definition in aws_ecs_task_definition.service :
      contains(jsondecode(definition.container_definitions)[1].environment, { name = "ENV", value = "prod" })
      && contains(jsondecode(definition.container_definitions)[1].environment, { name = "SIGNUP_ENABLED", value = "false" })
    ])
    error_message = "Every process must run with ENV=prod, which turns the startup checks on, and with signup off unless signup_enabled is set."
  }
}

run "the_application_starts_only_after_the_migrations" {
  command = apply

  assert {
    condition = alltrue([
      for definition in aws_ecs_task_definition.service :
      jsondecode(definition.container_definitions)[0].name == "migrate"
      && !jsondecode(definition.container_definitions)[0].essential
      && jsondecode(definition.container_definitions)[1].name == "app"
      && jsondecode(definition.container_definitions)[1].dependsOn == [{ containerName = "migrate", condition = "SUCCESS" }]
    ])
    error_message = "In every task, the app container must wait for the migrate container to exit with 0."
  }

  assert {
    condition     = alltrue([for service in aws_ecs_service.service : service.deployment_circuit_breaker[0].enable && service.deployment_circuit_breaker[0].rollback])
    error_message = "A deployment whose tasks fail to start, for example on a failed migration, must roll back."
  }
}

run "every_service_scales_within_its_limits" {
  command = apply

  assert {
    condition     = toset(keys(aws_appautoscaling_target.service)) == toset(keys(aws_ecs_service.service))
    error_message = "Every service needs a scaling target."
  }

  assert {
    condition     = alltrue([for target in aws_appautoscaling_target.service : target.min_capacity >= 1 && target.min_capacity <= target.max_capacity])
    error_message = "Every scaling target needs 1 <= min <= max."
  }

  assert {
    condition = toset([
      aws_appautoscaling_policy.api_cpu.resource_id,
      aws_appautoscaling_policy.api_requests.resource_id,
      aws_appautoscaling_policy.delivery_cpu.resource_id,
      aws_appautoscaling_policy.compute_scale_out.resource_id,
      aws_appautoscaling_policy.compute_scale_in.resource_id,
    ]) == toset([for target in aws_appautoscaling_target.service : target.resource_id])
    error_message = "Every scaling target needs at least one policy. A target without a policy never changes its count."
  }

  assert {
    condition     = alltrue([for name, target in aws_appautoscaling_target.service : target.resource_id == "service/callbacks/${name}"])
    error_message = "A scaling target must name its own service."
  }

  # These numbers are quoted in README.md. If the defaults change, change the
  # README too.
  assert {
    condition     = output.db_connections == { worst_case = 280, budget = 320 }
    error_message = "With the defaults, the worst case is 2 x (6 x 10 + 8 x 5 + 4 x 10) = 280 connections against a budget of 320."
  }
}

run "compute_worker_scales_on_queue_age_not_cpu" {
  command = apply

  assert {
    condition = (
      aws_appautoscaling_policy.compute_scale_out.policy_type == "StepScaling"
      && aws_appautoscaling_policy.compute_scale_in.policy_type == "StepScaling"
      && alltrue([
        for policy in [aws_appautoscaling_policy.api_cpu, aws_appautoscaling_policy.api_requests, aws_appautoscaling_policy.delivery_cpu] :
        policy.resource_id != aws_appautoscaling_target.service["compute-worker"].resource_id
      ])
    )
    error_message = "The compute worker must not scale on CPU: hashing keeps CPU at 100% whether it keeps up or not."
  }

  # Each alarm drives its own policy, in the right direction.
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.compute_scale_out.alarm_actions == toset([aws_appautoscaling_policy.compute_scale_out.arn])
      && aws_cloudwatch_metric_alarm.compute_scale_out.comparison_operator == "GreaterThanOrEqualToThreshold"
      && alltrue([for step in aws_appautoscaling_policy.compute_scale_out.step_scaling_policy_configuration[0].step_adjustment : step.scaling_adjustment > 0])
      && aws_cloudwatch_metric_alarm.compute_scale_in.alarm_actions == toset([aws_appautoscaling_policy.compute_scale_in.arn])
      && aws_cloudwatch_metric_alarm.compute_scale_in.comparison_operator == "LessThanThreshold"
      && alltrue([for step in aws_appautoscaling_policy.compute_scale_in.step_scaling_policy_configuration[0].step_adjustment : step.scaling_adjustment < 0])
    )
    error_message = "The scale-out alarm must add tasks when the queue age is high, and the scale-in alarm must remove tasks when it's low."
  }

  assert {
    condition = alltrue([
      for alarm in [aws_cloudwatch_metric_alarm.compute_scale_out, aws_cloudwatch_metric_alarm.compute_scale_in] :
      alarm.treat_missing_data == "notBreaching" && alarm.statistic == "Maximum"
    ])
    error_message = "Missing queue-age data must change nothing: no scale-in during an outage of the metric, and no runaway scale-out."
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.queue_age_missing.treat_missing_data == "breaching" && aws_cloudwatch_metric_alarm.queue_age_missing.statistic == "SampleCount"
    error_message = "A person must be told when the metric that scales the compute worker is missing."
  }

  # The chain from the service to the alarm, link by link.

  assert {
    condition = (
      strcontains(file("${path.module}/../service/src/callbacks/core/telemetry.py"), "\"${aws_cloudwatch_metric_alarm.compute_scale_out.metric_name}\"")
      && strcontains(file("${path.module}/../service/src/callbacks/core/telemetry.py"), "get_meter(\"${aws_cloudwatch_metric_alarm.compute_scale_out.dimensions["OTelLib"]}\")")
    )
    error_message = "The alarm must read a metric that the service emits: the gauge name and the meter name in service/src/callbacks/core/telemetry.py must match the alarm's metric name and its OTelLib dimension."
  }

  assert {
    condition = (
      contains(jsondecode(aws_ecs_task_definition.service["compute-worker"].container_definitions)[1].environment, { name = "OTEL_EXPORTER_OTLP_ENDPOINT", value = "http://127.0.0.1:4318" })
      && yamldecode(jsondecode(aws_ecs_task_definition.service["compute-worker"].container_definitions)[2].environment[0].value).receivers.otlp.protocols.http.endpoint == "127.0.0.1:4318"
      && yamldecode(jsondecode(aws_ecs_task_definition.service["compute-worker"].container_definitions)[2].environment[0].value).service.pipelines.metrics == { receivers = ["otlp"], processors = ["batch/metrics"], exporters = ["awsemf"] }
    )
    error_message = "The compute worker must send its metrics to the collector of its own task, and the collector must export them to CloudWatch."
  }

  assert {
    condition = alltrue([
      for alarm in [aws_cloudwatch_metric_alarm.compute_scale_out, aws_cloudwatch_metric_alarm.compute_scale_in, aws_cloudwatch_metric_alarm.queue_age_high, aws_cloudwatch_metric_alarm.queue_age_missing] :
      alarm.namespace == yamldecode(jsondecode(aws_ecs_task_definition.service["compute-worker"].container_definitions)[2].environment[0].value).exporters.awsemf.namespace
      && length([
        for declaration in yamldecode(jsondecode(aws_ecs_task_definition.service["compute-worker"].container_definitions)[2].environment[0].value).exporters.awsemf.metric_declarations : declaration
        if anytrue([for selector in declaration.metric_name_selectors : can(regex(selector, alarm.metric_name))])
        && anytrue([for dimensions in declaration.dimensions : toset(dimensions) == toset(keys(alarm.dimensions))])
      ]) == 1
    ])
    error_message = "Each queue-age alarm must use the namespace that the collector writes to, and the collector must declare the alarm's metric with exactly the alarm's dimensions."
  }
}

run "settings_follow_the_task_size_and_the_lease" {
  command = apply

  variables {
    job_lease_s    = 90
    compute_worker = { cpu = 4096, memory = 8192 }
  }

  assert {
    condition = (
      contains(jsondecode(aws_ecs_task_definition.service["compute-worker"].container_definitions)[1].environment, { name = "WORK_THREADS", value = "4" })
      && contains(jsondecode(aws_ecs_task_definition.service["api"].container_definitions)[1].environment, { name = "WORK_THREADS", value = "1" })
      && !contains([for env in jsondecode(aws_ecs_task_definition.service["delivery-worker"].container_definitions)[1].environment : env.name], "WORK_THREADS")
    )
    error_message = "WORK_THREADS must equal the vCPU count of the task where the process hashes, and be unset for the delivery worker."
  }

  assert {
    condition = (
      contains(jsondecode(aws_ecs_task_definition.service["compute-worker"].container_definitions)[1].environment, { name = "JOB_LEASE_S", value = "90" })
      && jsondecode(aws_ecs_task_definition.service["compute-worker"].container_definitions)[1].stopTimeout == 105
      && jsondecode(aws_ecs_task_definition.service["delivery-worker"].container_definitions)[1].stopTimeout == 75
    )
    error_message = "A worker's stop timeout must be its lease plus 15 seconds, and the service must run with the same lease."
  }
}

run "the_cheapest_configuration_in_the_readme_fits_the_database" {
  command = plan

  variables {
    nat_gateway_per_zone = false
    db_instance_class    = "db.t4g.micro"
    db_max_connections   = 80
    db_multi_az          = false
    api                  = { cpu = 512, memory = 1024, min_count = 1, max_count = 1 }
    compute_worker       = { cpu = 1024, memory = 2048, max_count = 2 }
    delivery_worker      = { cpu = 256, memory = 512, max_count = 1 }
  }

  assert {
    condition     = output.db_connections == { worst_case = 60, budget = 64 }
    error_message = "The cheapest configuration in README.md must stay inside its connection budget: 2 x (1 x 10 + 2 x 5 + 1 x 10) = 60 of 64."
  }
}

run "too_many_tasks_for_the_database_are_refused" {
  command = plan

  variables {
    api = { max_count = 12 }
  }

  expect_failures = [terraform_data.db_connection_budget]
}

run "a_compute_worker_minimum_of_zero_is_refused" {
  command = plan

  variables {
    compute_worker = { min_count = 0 }
  }

  expect_failures = [var.compute_worker]
}

run "a_task_size_that_fargate_does_not_offer_is_refused" {
  command = plan

  variables {
    api = { cpu = 1024, memory = 1024 }
  }

  expect_failures = [aws_ecs_task_definition.service]
}

run "a_domain_with_a_scheme_is_refused" {
  command = plan

  variables {
    domain = "https://demo.example.com"
  }

  expect_failures = [var.domain]
}
