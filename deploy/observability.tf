# Telemetry without a server to run: a collector container in every task
# sends metrics to CloudWatch and traces to X-Ray. Grafana isn't deployed.
#
# The path of the metric that scales the compute worker, link by link:
#
#   1. The compute worker sets the gauge callbacks.queue.oldest_age (unit s)
#      on the meter "callbacks". See service/src/callbacks/core/telemetry.py.
#   2. The OpenTelemetry SDK exports it over OTLP/HTTP to 127.0.0.1:4318
#      every 30 seconds (OTEL_METRIC_EXPORT_INTERVAL in ecs.tf).
#   3. The collector's awsemf exporter writes it to the log group below with
#      the namespace below, the metric name unchanged, the unit Seconds, and
#      the dimension OTelLib=callbacks. See otel-collector.yaml.tftpl.
#   4. CloudWatch extracts the metric from the log event.
#   5. The alarms read it with the same namespace, name, and dimension, which
#      all come from the locals below.

locals {
  metrics_namespace = "Callbacks"

  # The awsemf exporter adds the meter name as this dimension.
  metric_scope_dimension = "OTelLib"
  metric_scope           = "callbacks"

  queue_age_metric     = "callbacks.queue.oldest_age"
  queue_age_dimensions = { (local.metric_scope_dimension) = local.metric_scope }

  collector_config = {
    for service in keys(local.services) : service => templatefile("${path.module}/otel-collector.yaml.tftpl", {
      service              = service
      region               = var.region
      namespace            = local.metrics_namespace
      log_group            = aws_cloudwatch_log_group.metrics.name
      scope_dimension      = local.metric_scope_dimension
      scope                = local.metric_scope
      trace_sample_percent = var.trace_sample_percent
    })
  }
}

# The collectors write the metrics here as log events. One stream for each
# service.
resource "aws_cloudwatch_log_group" "metrics" {
  name              = "/${local.name}/metrics"
  retention_in_days = var.log_retention_days
}

# --- Alarms that go to a person. The two alarms that scale the compute
# worker are in autoscaling.tf.

resource "aws_sns_topic" "alarms" {
  name = "${local.name}-alarms"
}

resource "aws_sns_topic_subscription" "alarm_email" {
  count = var.alarm_email == null ? 0 : 1

  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

# Callers are being refused and more compute workers haven't fixed it: the
# service is at max_count, new tasks fail to start, or the database is slow.
resource "aws_cloudwatch_metric_alarm" "queue_age_high" {
  alarm_name        = "${local.name}-queue-age-high"
  alarm_description = "The oldest queued job has been at least ${var.queue_delay_target_s} s old for 5 minutes, so POST /async is answering 429."

  namespace   = local.metrics_namespace
  metric_name = local.queue_age_metric
  dimensions  = local.queue_age_dimensions
  statistic   = "Maximum"
  period      = 60

  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = var.queue_delay_target_s
  evaluation_periods  = 5
  treat_missing_data  = "notBreaching"

  alarm_actions = [aws_sns_topic.alarms.arn]
  ok_actions    = [aws_sns_topic.alarms.arn]
}

# The scaling alarms do nothing while the metric is missing, so a person has
# to know: no compute worker runs, or the path to CloudWatch is broken.
resource "aws_cloudwatch_metric_alarm" "queue_age_missing" {
  alarm_name        = "${local.name}-queue-age-missing"
  alarm_description = "No queue-age data for 5 minutes. The compute worker isn't scaling until the metric returns."

  namespace   = local.metrics_namespace
  metric_name = local.queue_age_metric
  dimensions  = local.queue_age_dimensions
  statistic   = "SampleCount"
  period      = 60

  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 5
  treat_missing_data  = "breaching"

  alarm_actions = [aws_sns_topic.alarms.arn]
  ok_actions    = [aws_sns_topic.alarms.arn]
}

# Counts the 5xx answers of the load balancer itself and of the API. A 503
# that the API sends on purpose when POST /sync is full counts too: at this
# rate, for this long, the API service isn't keeping up either.
resource "aws_cloudwatch_metric_alarm" "api_5xx" {
  alarm_name        = "${local.name}-api-5xx"
  alarm_description = "More than 5% of the requests have ended in a 5xx for 5 minutes."

  comparison_operator = "GreaterThanThreshold"
  threshold           = 5
  evaluation_periods  = 5
  treat_missing_data  = "notBreaching"

  metric_query {
    id          = "rate"
    label       = "5xx percent"
    expression  = "IF(requests > 0, 100 * (FILL(elb_5xx, 0) + FILL(target_5xx, 0)) / requests, 0)"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = {
      requests   = "RequestCount"
      elb_5xx    = "HTTPCode_ELB_5XX_Count"
      target_5xx = "HTTPCode_Target_5XX_Count"
    }

    content {
      id = metric_query.key

      metric {
        namespace   = "AWS/ApplicationELB"
        metric_name = metric_query.value
        dimensions  = { LoadBalancer = aws_lb.api.arn_suffix }
        stat        = "Sum"
        period      = 60
      }
    }
  }

  alarm_actions = [aws_sns_topic.alarms.arn]
  ok_actions    = [aws_sns_topic.alarms.arn]
}

# The task counts are planned to stay inside this budget (see database.tf).
# If the count passes it anyway, something holds connections that the plan
# doesn't know about.
resource "aws_cloudwatch_metric_alarm" "db_connections" {
  alarm_name        = "${local.name}-db-connections"
  alarm_description = "The database has had more than ${local.db_connection_budget} connections for 5 minutes, which is 80% of the configured limit."

  namespace   = "AWS/RDS"
  metric_name = "DatabaseConnections"
  dimensions  = { DBInstanceIdentifier = aws_db_instance.main.identifier }
  statistic   = "Maximum"
  period      = 60

  comparison_operator = "GreaterThanThreshold"
  threshold           = local.db_connection_budget
  evaluation_periods  = 5
  treat_missing_data  = "notBreaching"

  alarm_actions = [aws_sns_topic.alarms.arn]
  ok_actions    = [aws_sns_topic.alarms.arn]
}

# --- Dashboard. The first four widgets are the panels of the local Grafana
# dashboard (observability/callbacks-dashboard.json), as far as CloudWatch
# has the data. Two differences:
# - Accepted requests come from the load balancer, for all routes together.
#   The per-route HTTP metrics aren't sent to CloudWatch, to keep the number
#   of custom metrics small.
# - Job duration shows the average and the maximum. The collector sends a
#   histogram as count, sum, minimum, and maximum, so CloudWatch can't
#   compute a p50 or a p95 from it.

locals {
  scope = [local.metric_scope_dimension, local.metric_scope]

  dashboard_widgets = [
    {
      title = "Requests accepted and refused (per minute)"
      stat  = "Sum"
      metrics = concat(
        [["AWS/ApplicationELB", "HTTPCode_Target_2XX_Count", "LoadBalancer", aws_lb.api.arn_suffix, { label = "accepted (2xx, all routes)" }]],
        [for reason in ["rate_limited", "queue_delay", "caller_quota", "sync_busy"] :
        [local.metrics_namespace, "callbacks.requests.refused", local.scope[0], local.scope[1], "reason", reason, { label = "refused: ${reason}" }]],
      )
      annotations = []
    },
    {
      title = "Job duration (seconds)"
      stat  = "Average"
      metrics = flatten([for mode in ["sync", "async"] : [
        [[local.metrics_namespace, "callbacks.job.duration", local.scope[0], local.scope[1], "mode", mode, { label = "average ${mode}" }]],
        [[local.metrics_namespace, "callbacks.job.duration", local.scope[0], local.scope[1], "mode", mode, { stat = "Maximum", label = "maximum ${mode}" }]],
      ]])
      annotations = []
    },
    {
      title = "Delivery attempts by outcome (per minute)"
      stat  = "Sum"
      metrics = [for outcome in ["delivered", "retry", "dead"] :
      [local.metrics_namespace, "callbacks.delivery.attempts", local.scope[0], local.scope[1], "outcome", outcome, { label = outcome }]]
      annotations = []
    },
    {
      title   = "Oldest queued request (seconds)"
      stat    = "Maximum"
      metrics = [[local.metrics_namespace, local.queue_age_metric, local.scope[0], local.scope[1], { label = "oldest age" }]]
      annotations = [
        { label = "compute worker scales out", value = var.compute_scale_out_age_s },
        { label = "POST /async answers 429", value = var.queue_delay_target_s },
      ]
    },
    {
      title = "CPU by service (percent)"
      stat  = "Average"
      metrics = [for service in keys(local.services) :
      ["AWS/ECS", "CPUUtilization", "ClusterName", aws_ecs_cluster.main.name, "ServiceName", service, { label = service }]]
      annotations = []
    },
    {
      title = "Load balancer 5xx (per minute)"
      stat  = "Sum"
      metrics = [
        ["AWS/ApplicationELB", "HTTPCode_Target_5XX_Count", "LoadBalancer", aws_lb.api.arn_suffix, { label = "from the API" }],
        ["AWS/ApplicationELB", "HTTPCode_ELB_5XX_Count", "LoadBalancer", aws_lb.api.arn_suffix, { label = "from the load balancer" }],
      ]
      annotations = []
    },
    {
      title       = "Database connections"
      stat        = "Maximum"
      metrics     = [["AWS/RDS", "DatabaseConnections", "DBInstanceIdentifier", aws_db_instance.main.identifier, { label = "connections" }]]
      annotations = [{ label = "budget (80% of the limit)", value = local.db_connection_budget }]
    },
    {
      title       = "Database CPU (percent)"
      stat        = "Average"
      metrics     = [["AWS/RDS", "CPUUtilization", "DBInstanceIdentifier", aws_db_instance.main.identifier, { label = "CPU" }]]
      annotations = []
    },
  ]
}

resource "aws_cloudwatch_dashboard" "main" {
  dashboard_name = local.name

  # Two widgets in a row, each 12 of the 24 columns wide.
  dashboard_body = jsonencode({
    widgets = [
      for index, widget in local.dashboard_widgets : {
        type   = "metric"
        x      = (index % 2) * 12
        y      = floor(index / 2) * 6
        width  = 12
        height = 6
        properties = {
          title       = widget.title
          region      = var.region
          view        = "timeSeries"
          stat        = widget.stat
          period      = 60
          metrics     = widget.metrics
          yAxis       = { left = { min = 0 } }
          annotations = { horizontal = widget.annotations }
        }
      }
    ]
  })
}
