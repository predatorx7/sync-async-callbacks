terraform {
  # The files and their tests are checked with OpenTofu 1.13, which CI uses too.
  required_version = ">= 1.13"

  # The exact versions and their checksums are in .terraform.lock.hcl.
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.7"
    }
  }

  # The state is a local file unless you add a backend here. It holds every
  # generated secret, so a team keeps it in a remote, encrypted backend with
  # locking. See "Where the secrets live" in README.md.
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = local.name
      ManagedBy = "opentofu"
    }
  }
}

data "aws_caller_identity" "current" {}

locals {
  # Prefix of every resource name.
  name     = "callbacks"
  api_host = "api.${var.domain}"
}
