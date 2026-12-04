terraform {
  required_version = ">= 1.9"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  # Local state on purpose: a handful of IAM objects, one operator. The state holds no secret: the
  # secret's VALUE is written by Walter and never read here, and Walter's access key is made with
  # the CLI (README.md), not by Terraform. It does hold the account id, so it is gitignored. Keep a
  # copy somewhere safe, or move it to a remote backend.
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { purpose = var.name }
  }
}
