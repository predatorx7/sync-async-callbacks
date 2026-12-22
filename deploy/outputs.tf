output "api_url" {
  description = "Base URL of the API. The reference is at /docs."
  value       = "https://${local.api_host}"
}

output "name_servers" {
  description = "Add these as NS records for the domain at your DNS provider."
  value       = aws_route53_zone.main.name_servers
}

output "ecr_repository_url" {
  description = "Repository that push-image.sh pushes to."
  value       = aws_ecr_repository.app.repository_url
}

output "log_groups" {
  description = "CloudWatch log group of each service, and the group that holds the metric events."
  value = merge(
    { for service, group in aws_cloudwatch_log_group.service : service => group.name },
    { metrics = aws_cloudwatch_log_group.metrics.name },
  )
}

output "dashboard_url" {
  description = "The CloudWatch dashboard."
  value       = "https://${var.region}.console.aws.amazon.com/cloudwatch/home?region=${var.region}#dashboards/dashboard/${aws_cloudwatch_dashboard.main.dashboard_name}"
}

output "alarm_topic_arn" {
  description = "SNS topic that receives the alarms. Subscribe to it, or set alarm_email."
  value       = aws_sns_topic.alarms.arn
}

output "db_connections" {
  description = "The most database connections that the services can open, and the budget they're checked against."
  value = {
    worst_case = local.db_connections_worst_case
    budget     = local.db_connection_budget
  }
}

output "api_keys" {
  description = "API key of each seeded caller."
  value       = { for name in var.seed_callers : name => random_password.api_key[name].result }
  sensitive   = true
}

output "webhook_secrets" {
  description = "Webhook signing secret of each seeded caller."
  value       = local.webhook_secrets
  sensitive   = true
}
