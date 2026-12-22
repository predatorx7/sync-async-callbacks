variable "domain" {
  description = "Domain that this deployment owns, for example demo.example.com. The API is served at api.<domain> and Grafana at grafana.<domain>."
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

variable "instance_type" {
  description = "EC2 instance type. It must be a Graviton (arm64) type, because the server runs the arm64 image. The work is CPU-bound hashing, so the default is compute-optimized with 4 vCPUs."
  type        = string
  default     = "c7g.xlarge"

  validation {
    condition     = can(regex("^[a-z]+[0-9]+g[a-z]*\\.", var.instance_type))
    error_message = "Choose a Graviton instance type, such as c7g.xlarge or m7g.large."
  }
}

variable "ami_id" {
  description = "AMI to boot. Leave it null to read the current Amazon Linux 2023 arm64 AMI from the public SSM parameter. Set it to pin an image, or when your credentials can't read SSM parameters."
  type        = string
  default     = null
}

variable "repo_url" {
  description = "Public Git repository that the server clones."
  type        = string
  default     = "https://github.com/predatorx7/sync-async-callbacks.git"
}

variable "git_ref" {
  description = "Branch, tag, or commit that the server checks out. It must already be pushed, and it must contain the deploy/ directory."
  type        = string
  default     = "main"
}

variable "root_volume_gb" {
  description = "Size of the root volume in GiB. It holds the images, the database, and the telemetry."
  type        = number
  default     = 30
}
