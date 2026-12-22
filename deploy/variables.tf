# --- What to deploy.

variable "domain" {
  description = "Domain that this deployment owns, for example demo.example.com. OpenTofu creates a hosted zone for it and serves the API at api.<domain>."
  type        = string

  validation {
    condition     = can(regex("^([a-z0-9]([a-z0-9-]*[a-z0-9])?\\.)+[a-z]{2,}$", var.domain))
    error_message = "Enter a lowercase domain name without a scheme or a trailing dot, for example demo.example.com."
  }
}

variable "region" {
  description = "AWS region."
  type        = string
  default     = "ap-south-1"
}

variable "image_tag" {
  description = "Tag of the image to run, as printed by push-image.sh. The same tag with the suffix -migrate names the migration image."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_][A-Za-z0-9_.-]{0,100}$", var.image_tag)) && var.image_tag != "latest"
    error_message = "Enter the tag that push-image.sh printed. The tag latest is refused: it doesn't say which code runs, and a rollback can't return to it."
  }
}

variable "signup_enabled" {
  description = "Whether the API lets anyone create a caller without an existing API key (SIGNUP_ENABLED)."
  type        = bool
  default     = false
}

variable "seed_callers" {
  description = "Names of the callers that the API creates at startup. OpenTofu generates an API key and a webhook secret for each."
  type        = set(string)
  default     = ["demo", "partner"]

  validation {
    condition     = alltrue([for name in var.seed_callers : can(regex("^[a-z0-9][a-z0-9-]{0,62}$", name))])
    error_message = "A caller name has lowercase letters, digits, and hyphens only. Colons and semicolons separate the fields of SEED_API_KEYS."
  }
}

# --- Network.

variable "vpc_cidr" {
  description = "Address range of the VPC. The subnets are carved out of it: a /24 in each zone for the public side and a /20 in each zone for the private side, when this is a /16."
  type        = string
  default     = "10.0.0.0/16"

  validation {
    condition     = can(cidrhost(var.vpc_cidr, 0)) && try(tonumber(split("/", var.vpc_cidr)[1]) >= 16 && tonumber(split("/", var.vpc_cidr)[1]) <= 19, false)
    error_message = "Enter an IPv4 range between /16 and /19, for example 10.0.0.0/16."
  }
}

variable "nat_gateway_per_zone" {
  description = "false: one NAT gateway serves both zones. That halves the cost, but if its zone fails, no task can reach the internet or the AWS APIs. true: one NAT gateway in each zone."
  type        = bool
  default     = false
}

# --- The three services. Each task holds up to db_pool_max database
# connections, so the maximum counts are limited by var.db_max_connections.
# See the precondition in database.tf.

variable "api" {
  description = "Size and task count of the API service. cpu is in CPU units (1024 is one vCPU) and memory is in MiB; they must be a combination that Fargate offers. The minimum is 2 so that each zone has a task."
  type = object({
    cpu         = optional(number, 1024)
    memory      = optional(number, 2048)
    min_count   = optional(number, 2)
    max_count   = optional(number, 6)
    db_pool_max = optional(number, 10)
  })
  default = {}

  validation {
    condition     = var.api.min_count >= 1 && var.api.max_count >= var.api.min_count
    error_message = "The API needs min_count of at least 1 and max_count of at least min_count."
  }
}

variable "compute_worker" {
  description = "Size and task count of the compute worker. It runs one hashing thread per vCPU. min_count can't be 0: the worker publishes the queue-age metric that its own scaling reads, so nothing would start the first task again."
  type = object({
    cpu         = optional(number, 2048)
    memory      = optional(number, 4096)
    min_count   = optional(number, 1)
    max_count   = optional(number, 8)
    db_pool_max = optional(number, 5)
  })
  default = {}

  validation {
    condition     = var.compute_worker.min_count >= 1 && var.compute_worker.max_count >= var.compute_worker.min_count
    error_message = "The compute worker needs min_count of at least 1, because it publishes the metric that scales it, and max_count of at least min_count."
  }
}

variable "delivery_worker" {
  description = "Size and task count of the delivery worker. It's network-bound and runs one event loop, so a task gains little from more than one vCPU."
  type = object({
    cpu         = optional(number, 512)
    memory      = optional(number, 1024)
    min_count   = optional(number, 1)
    max_count   = optional(number, 4)
    db_pool_max = optional(number, 10)
  })
  default = {}

  validation {
    condition     = var.delivery_worker.min_count >= 1 && var.delivery_worker.max_count >= var.delivery_worker.min_count
    error_message = "The delivery worker needs min_count of at least 1 and max_count of at least min_count."
  }
}

# --- Service settings that the deployment depends on.

variable "job_lease_s" {
  description = "Seconds a compute worker holds a job before another worker may claim it (JOB_LEASE_S). A stopping worker gets this long, plus 15 seconds, to finish."
  type        = number
  default     = 60

  validation {
    condition     = var.job_lease_s >= 10 && var.job_lease_s <= 105
    error_message = "Enter 10 to 105 seconds. Fargate waits at most 120 seconds for a container to stop, and the stop timeout is the lease plus 15 seconds."
  }
}

variable "delivery_lease_s" {
  description = "Seconds a delivery worker holds a callback before another worker may claim it (DELIVERY_LEASE_S). A stopping worker gets this long, plus 15 seconds, to finish."
  type        = number
  default     = 60

  validation {
    condition     = var.delivery_lease_s >= 10 && var.delivery_lease_s <= 105
    error_message = "Enter 10 to 105 seconds. Fargate waits at most 120 seconds for a container to stop, and the stop timeout is the lease plus 15 seconds."
  }
}

variable "queue_delay_target_s" {
  description = "Age of the oldest queued job, in seconds, past which POST /async answers 429 (QUEUE_DELAY_TARGET_S). The compute worker scales out before the queue reaches it."
  type        = number
  default     = 30
}

# --- Autoscaling signals.

variable "api_cpu_target_percent" {
  description = "Average CPU use that the API service is scaled to hold."
  type        = number
  default     = 60

  validation {
    condition     = var.api_cpu_target_percent >= 10 && var.api_cpu_target_percent <= 90
    error_message = "Enter a percentage from 10 to 90."
  }
}

variable "api_requests_per_target" {
  description = "Requests per minute for each API task that the API service is scaled to hold. This is a starting value: set it from a load test of your own mix of sync and async requests."
  type        = number
  default     = 1000
}

variable "delivery_cpu_target_percent" {
  description = "Average CPU use that the delivery worker service is scaled to hold."
  type        = number
  default     = 50

  validation {
    condition     = var.delivery_cpu_target_percent >= 10 && var.delivery_cpu_target_percent <= 90
    error_message = "Enter a percentage from 10 to 90."
  }
}

variable "compute_scale_out_age_s" {
  description = "The compute worker service adds tasks when the oldest queued job is at least this many seconds old."
  type        = number
  default     = 10

  validation {
    condition     = var.compute_scale_out_age_s > var.compute_scale_in_age_s && var.compute_scale_out_age_s < var.queue_delay_target_s
    error_message = "The scale-out age must be above compute_scale_in_age_s and below queue_delay_target_s. Otherwise the API refuses work before the service adds capacity."
  }
}

variable "compute_scale_in_age_s" {
  description = "The compute worker service removes one task when the oldest queued job has stayed younger than this many seconds for 10 minutes."
  type        = number
  default     = 2

  validation {
    condition     = var.compute_scale_in_age_s > 0
    error_message = "Enter a value above 0."
  }
}

# --- Database.

variable "db_engine_version" {
  description = "PostgreSQL version. The schema calls uuidv7(), which exists from version 18. Give the major version only to let RDS choose the minor version."
  type        = string
  default     = "18"

  validation {
    condition     = try(tonumber(split(".", var.db_engine_version)[0]) >= 18, false)
    error_message = "The engine must be PostgreSQL 18 or later, because the schema calls uuidv7()."
  }
}

variable "db_instance_class" {
  description = "RDS instance class. If you change it, change db_max_connections to match."
  type        = string
  default     = "db.t4g.medium"
}

variable "db_max_connections" {
  description = "The max_connections of the database. RDS derives it from the memory of the instance class, so this value is an estimate that you confirm with SHOW max_connections. The default is deliberately below the 450 that the RDS formula gives for 4 GiB. The task counts are checked against 80% of it."
  type        = number
  default     = 400

  validation {
    condition     = var.db_max_connections >= 20
    error_message = "Enter the max_connections of the instance class, which is at least 20."
  }
}

variable "db_allocated_storage_gb" {
  description = "Size of the database volume in GiB. RDS grows it on its own up to db_max_allocated_storage_gb."
  type        = number
  default     = 20
}

variable "db_max_allocated_storage_gb" {
  description = "Upper limit for the automatic growth of the database volume, in GiB."
  type        = number
  default     = 100
}

variable "db_multi_az" {
  description = "Whether the database has a standby in the second zone. A standby doubles the price of the instance and the storage."
  type        = bool
  default     = true
}

variable "db_backup_retention_days" {
  description = "Days that RDS keeps automated backups. 0 would turn backups off, so it's refused."
  type        = number
  default     = 7

  validation {
    condition     = var.db_backup_retention_days >= 1 && var.db_backup_retention_days <= 35
    error_message = "Enter 1 to 35 days. The database is the only copy of the requests."
  }
}

variable "db_deletion_protection" {
  description = "Whether RDS refuses to delete the database. To destroy the deployment, first apply with this set to false."
  type        = bool
  default     = true
}

variable "db_skip_final_snapshot" {
  description = "Whether tofu destroy deletes the database without taking a last snapshot."
  type        = bool
  default     = false
}

# --- Cache.

variable "cache_node_type" {
  description = "ElastiCache node type."
  type        = string
  default     = "cache.t4g.micro"
}

variable "cache_engine_version" {
  description = "Valkey version."
  type        = string
  default     = "8.0"
}

variable "cache_replicas" {
  description = "Number of cache replicas. 0 means one node: if it fails, the service keeps answering without rate limits and key cache until ElastiCache replaces it. 1 adds a replica in the second zone with automatic failover."
  type        = number
  default     = 0

  validation {
    condition     = contains([0, 1, 2, 3, 4, 5], var.cache_replicas)
    error_message = "Enter a whole number from 0 to 5."
  }
}

# --- Observability.

variable "log_retention_days" {
  description = "Days that CloudWatch keeps the logs."
  type        = number
  default     = 30

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.log_retention_days)
    error_message = "CloudWatch accepts only certain values, such as 7, 14, 30, 60, 90, 180, and 365."
  }
}

variable "trace_sample_percent" {
  description = "Share of traces that the collector sends to X-Ray. The API records every request, and X-Ray charges for each trace, so the default keeps one in twenty."
  type        = number
  default     = 5

  validation {
    condition     = var.trace_sample_percent >= 0 && var.trace_sample_percent <= 100
    error_message = "Enter a percentage from 0 to 100."
  }
}

variable "collector_image" {
  description = "Image of the AWS Distro for OpenTelemetry collector. The metric names and dimensions that the alarms read were checked against the source of this version."
  type        = string
  default     = "public.ecr.aws/aws-observability/aws-otel-collector:v0.51.0"
}

variable "alarm_email" {
  description = "Address that receives the alarms. Leave it null to create the topic without a subscriber."
  type        = string
  default     = null
}
