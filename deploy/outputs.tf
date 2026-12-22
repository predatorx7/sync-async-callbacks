output "api_url" {
  description = "Base URL of the API. The reference is at /docs."
  value       = "https://${local.api_host}"
}

output "grafana_url" {
  description = "Grafana. Sign in as admin with the grafana_admin_password output."
  value       = "https://${local.grafana_host}"
}

output "name_servers" {
  description = "Add these as NS records for the domain at your DNS provider."
  value       = aws_route53_zone.main.name_servers
}

output "instance_id" {
  description = "The server. Open a shell with: aws ssm start-session --target <instance_id>"
  value       = aws_instance.app.id
}

output "public_ip" {
  description = "The Elastic IP that both host names point to."
  value       = aws_eip.app.public_ip
}

output "api_keys" {
  description = "API key of each caller."
  value       = { for name in local.callers : name => random_password.api_key[name].result }
  sensitive   = true
}

output "webhook_secrets" {
  description = "Webhook signing secret of each caller."
  value       = local.webhook_secrets
  sensitive   = true
}

output "grafana_admin_password" {
  description = "Password of the Grafana admin user."
  value       = random_password.grafana_admin.result
  sensitive   = true
}
