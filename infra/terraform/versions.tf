terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
  # Local state (listed under "Not production-ready" in DECISIONS.md); use S3 + locking in a team.
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "rf-alert-manager", ManagedBy = "terraform" }
  }
}
