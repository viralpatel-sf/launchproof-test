# The full launch test: one small queue, deployed for real into the test account.
terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  # The workflows pass the bucket name.
  backend "s3" {
    key    = "launchproof-test/terraform.tfstate"
    region = "us-east-1"
  }
}

provider "aws" {
  region = "us-east-1"

  default_tags {
    tags = {
      owner        = "data-team"
      "aws-apn-id" = "ra-n6etkly5ab56m"
      project      = "launchproof-test"
    }
  }
}

resource "aws_sqs_queue" "orders" {
  name = "launchproof-test-orders"
}
