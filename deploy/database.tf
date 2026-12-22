# RDS for PostgreSQL in the private subnets. It's the queue and the store.
#
# There is no parameter group: the default job transport ("pg") polls the
# requests table and needs no setting that RDS doesn't have by default. The
# Kafka transport ("cdc") is out of scope here. It would need logical
# replication (rds.logical_replication), Debezium, and a Kafka cluster, and
# none of them is created. The publication that the first migration creates
# stays unused.

resource "aws_db_subnet_group" "main" {
  name       = local.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_instance" "main" {
  identifier = local.name

  engine                     = "postgres"
  engine_version             = var.db_engine_version
  auto_minor_version_upgrade = true
  instance_class             = var.db_instance_class

  db_name  = "callbacks"
  username = "callbacks"
  password = random_password.database.result
  port     = 5432

  storage_type          = "gp3"
  allocated_storage     = var.db_allocated_storage_gb
  max_allocated_storage = var.db_max_allocated_storage_gb
  storage_encrypted     = true

  multi_az               = var.db_multi_az
  db_subnet_group_name   = aws_db_subnet_group.main.name
  vpc_security_group_ids = [aws_security_group.this["database"].id]
  publicly_accessible    = false

  backup_retention_period   = var.db_backup_retention_days
  copy_tags_to_snapshot     = true
  deletion_protection       = var.db_deletion_protection
  skip_final_snapshot       = var.db_skip_final_snapshot
  final_snapshot_identifier = "${local.name}-final"
}

# --- The ceiling that the database puts on the task counts.
#
# Each task opens at most db_pool_max connections (DB_POOL_MAX). A rolling
# deployment starts the new tasks before it stops the old ones, so a service
# that is at its maximum count runs twice as many tasks for a short time. The
# worst case is every service at its maximum, in the middle of a deployment,
# with every pool full.
#
# The budget is 80% of max_connections. The rest is for the connections that
# Postgres and RDS reserve for themselves, the migration container of each
# starting task, a person with psql, and the error in the estimate of
# max_connections.

locals {
  db_connections_at_max = {
    api             = var.api.max_count * var.api.db_pool_max
    compute-worker  = var.compute_worker.max_count * var.compute_worker.db_pool_max
    delivery-worker = var.delivery_worker.max_count * var.delivery_worker.db_pool_max
  }
  db_connections_worst_case = 2 * sum(values(local.db_connections_at_max))
  db_connection_budget      = floor(var.db_max_connections * 0.8)
}

# Creates nothing in AWS. It exists so that a plan fails when the task counts
# could use more connections than the database has.
resource "terraform_data" "db_connection_budget" {
  lifecycle {
    precondition {
      condition     = local.db_connections_worst_case <= local.db_connection_budget
      error_message = "The services could open ${local.db_connections_worst_case} database connections (2 x the sum of max_count x db_pool_max, because a rolling deployment doubles the tasks). The budget is ${local.db_connection_budget}, which is 80% of db_max_connections. Lower a max_count or a db_pool_max, choose a larger db_instance_class and raise db_max_connections to match, or put RDS Proxy in front of the database."
    }
  }
}
