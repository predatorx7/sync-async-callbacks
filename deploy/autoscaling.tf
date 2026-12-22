# Application Auto Scaling changes the task count of each service between its
# min_count and max_count. Each service scales on the signal that says whether
# it's keeping up:
#
# - api: CPU and requests per task.
# - compute-worker: the age of the oldest queued job.
# - delivery-worker: CPU.
#
# New tasks take a minute or more to start. Until they do, the service
# protects itself: it refuses the work it can't take with 429 or 503 and a
# Retry-After header. Autoscaling changes how much the service can accept; it
# doesn't replace that.

resource "aws_appautoscaling_target" "service" {
  for_each = local.services

  service_namespace  = "ecs"
  scalable_dimension = "ecs:service:DesiredCount"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.service[each.key].name}"
  min_capacity       = each.value.size.min_count
  max_capacity       = each.value.size.max_count
}

# --- api. It hashes for POST /sync, so CPU follows the sync load. The request
# count covers a load of cheap requests that arrives faster than CPU shows.
# With two target-tracking policies, the service scales out when either one
# asks for it, and scales in only when both agree.

resource "aws_appautoscaling_policy" "api_cpu" {
  name               = "${local.name}-api-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.service["api"].service_namespace
  scalable_dimension = aws_appautoscaling_target.service["api"].scalable_dimension
  resource_id        = aws_appautoscaling_target.service["api"].resource_id

  target_tracking_scaling_policy_configuration {
    target_value       = var.api_cpu_target_percent
    scale_out_cooldown = 60
    scale_in_cooldown  = 300

    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}

resource "aws_appautoscaling_policy" "api_requests" {
  name               = "${local.name}-api-requests"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.service["api"].service_namespace
  scalable_dimension = aws_appautoscaling_target.service["api"].scalable_dimension
  resource_id        = aws_appautoscaling_target.service["api"].resource_id

  target_tracking_scaling_policy_configuration {
    target_value       = var.api_requests_per_target
    scale_out_cooldown = 60
    scale_in_cooldown  = 300

    predefined_metric_specification {
      predefined_metric_type = "ALBRequestCountPerTarget"
      resource_label         = "${aws_lb.api.arn_suffix}/${aws_lb_target_group.api.arn_suffix}"
    }
  }
}

# --- delivery-worker. It waits on the network, and the service has no metric
# for callbacks that are due. CPU is the stand-in: signing and TLS make CPU
# rise with the number of callbacks sent. It doesn't rise when receivers are
# slow, which is the case where more workers help least.

resource "aws_appautoscaling_policy" "delivery_cpu" {
  name               = "${local.name}-delivery-worker-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.service["delivery-worker"].service_namespace
  scalable_dimension = aws_appautoscaling_target.service["delivery-worker"].scalable_dimension
  resource_id        = aws_appautoscaling_target.service["delivery-worker"].resource_id

  target_tracking_scaling_policy_configuration {
    target_value       = var.delivery_cpu_target_percent
    scale_out_cooldown = 60
    scale_in_cooldown  = 300

    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}

# --- compute-worker. The hashing keeps every thread at 100% CPU whether the
# worker is keeping up or far behind, so CPU can't tell the two apart. The age
# of the oldest queued job can: it's near 0 when the workers keep up and it
# grows by a second every second when they don't.
#
# This is step scaling, not target tracking. Target tracking assumes a metric
# that moves in proportion to the task count, like average CPU. Queue age
# doesn't: it's 0 with enough workers, whatever their number, and unbounded
# with too few.
#
# Missing data means "don't know", and both alarms treat it as "do nothing":
# - The scale-out alarm doesn't fire on missing data, so a broken collector
#   can't add tasks up to the maximum.
# - The scale-in alarm doesn't fire on missing data either, so an outage of
#   the metric doesn't remove tasks while the queue may be growing.
# The queue_age_missing alarm in observability.tf tells a person instead.

locals {
  # Steps are measured from the alarm threshold. With the defaults (scale out
  # at 10 s, refuse at 30 s): 10 to 20 s adds 1 task, 20 to 30 s adds 2, and
  # 30 s or more, where callers are being refused, adds 4.
  compute_step_s = (var.queue_delay_target_s - var.compute_scale_out_age_s) / 2
}

resource "aws_appautoscaling_policy" "compute_scale_out" {
  name               = "${local.name}-compute-worker-scale-out"
  policy_type        = "StepScaling"
  service_namespace  = aws_appautoscaling_target.service["compute-worker"].service_namespace
  scalable_dimension = aws_appautoscaling_target.service["compute-worker"].scalable_dimension
  resource_id        = aws_appautoscaling_target.service["compute-worker"].resource_id

  step_scaling_policy_configuration {
    adjustment_type         = "ChangeInCapacity"
    metric_aggregation_type = "Maximum"
    # About the time a new task needs before it takes jobs. During the
    # cooldown, a larger step adds only the difference to the step already
    # taken, so the steps don't pile up.
    cooldown = 60

    step_adjustment {
      metric_interval_lower_bound = 0
      metric_interval_upper_bound = local.compute_step_s
      scaling_adjustment          = 1
    }

    step_adjustment {
      metric_interval_lower_bound = local.compute_step_s
      metric_interval_upper_bound = 2 * local.compute_step_s
      scaling_adjustment          = 2
    }

    step_adjustment {
      metric_interval_lower_bound = 2 * local.compute_step_s
      scaling_adjustment          = 4
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "compute_scale_out" {
  alarm_name        = "${local.name}-compute-worker-scale-out"
  alarm_description = "The oldest queued job is at least ${var.compute_scale_out_age_s} s old. Adds compute worker tasks."

  namespace   = local.metrics_namespace
  metric_name = local.queue_age_metric
  dimensions  = local.queue_age_dimensions
  statistic   = "Maximum"
  period      = 60

  # One period is enough: a job that has waited this long is a backlog, not a
  # spike.
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = var.compute_scale_out_age_s
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"

  alarm_actions = [aws_appautoscaling_policy.compute_scale_out.arn]
}

resource "aws_appautoscaling_policy" "compute_scale_in" {
  name               = "${local.name}-compute-worker-scale-in"
  policy_type        = "StepScaling"
  service_namespace  = aws_appautoscaling_target.service["compute-worker"].service_namespace
  scalable_dimension = aws_appautoscaling_target.service["compute-worker"].scalable_dimension
  resource_id        = aws_appautoscaling_target.service["compute-worker"].resource_id

  step_scaling_policy_configuration {
    adjustment_type         = "ChangeInCapacity"
    metric_aggregation_type = "Maximum"
    cooldown                = 300

    # One task at a time. ECS sends SIGTERM to the task it removes. The worker
    # stops claiming, finishes its jobs, and exits within its stop timeout.
    step_adjustment {
      metric_interval_upper_bound = 0
      scaling_adjustment          = -1
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "compute_scale_in" {
  alarm_name        = "${local.name}-compute-worker-scale-in"
  alarm_description = "The oldest queued job has stayed under ${var.compute_scale_in_age_s} s for 10 minutes. Removes one compute worker task."

  namespace   = local.metrics_namespace
  metric_name = local.queue_age_metric
  dimensions  = local.queue_age_dimensions
  statistic   = "Maximum"
  period      = 60

  comparison_operator = "LessThanThreshold"
  threshold           = var.compute_scale_in_age_s
  evaluation_periods  = 10
  datapoints_to_alarm = 10
  treat_missing_data  = "notBreaching"

  alarm_actions = [aws_appautoscaling_policy.compute_scale_in.arn]
}
