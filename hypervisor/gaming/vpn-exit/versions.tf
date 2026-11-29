terraform {
  required_version = ">= 1.9"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  # Local state on purpose: one small instance, one operator. The state holds no secret (the server's
  # private key is made on the instance and never leaves it), but it does hold the account id and the
  # exit's address, so it is gitignored. Keep a copy somewhere safe, or move it to a remote backend.
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Name = var.name }
  }
}
