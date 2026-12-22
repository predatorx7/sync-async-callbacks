# ElastiCache for Valkey in the private subnets. It holds the rate limits,
# the API key cache, and the queue gauges. None of it is the only copy of
# anything: the service keeps working, with fewer protections, when the cache
# is away.
#
# Connections are encrypted. The service builds its client from REDIS_URL
# with redis-py, which turns on TLS for a rediss:// URL, so no code changes.

resource "aws_elasticache_subnet_group" "main" {
  name       = local.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_elasticache_replication_group" "main" {
  replication_group_id = local.name
  description          = "Rate limits, API key cache, and queue gauges."

  engine                     = "valkey"
  engine_version             = var.cache_engine_version
  auto_minor_version_upgrade = true
  node_type                  = var.cache_node_type
  port                       = 6379

  num_cache_clusters         = 1 + var.cache_replicas
  automatic_failover_enabled = var.cache_replicas > 0
  multi_az_enabled           = var.cache_replicas > 0

  subnet_group_name  = aws_elasticache_subnet_group.main.name
  security_group_ids = [aws_security_group.this["cache"].id]

  at_rest_encryption_enabled = true
  transit_encryption_enabled = true

  apply_immediately = true
}

locals {
  redis_url = "rediss://${aws_elasticache_replication_group.main.primary_endpoint_address}:6379/0"
}
