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
    region = "ap-south-1" # where the state bucket is; the queue goes to us-east-1
  }
}

provider "aws" {
  region = "us-east-1"

  default_tags {
    tags = {
      owner        = "data-team"
      "aws-apn-id" = "ra-fctibmbwtdshy"
      project      = "launchproof-test"
    }
  }
}

resource "aws_sqs_queue" "orders" {
  name = "launchproof-test-orders"
}

resource "aws_sqs_queue" "returns" {
  name = "launchproof-test-returns"
}
