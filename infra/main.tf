# Test only: dummy credentials and an invented state file. Never contacts AWS.
terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region                      = "us-east-1"
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true

  default_tags {
    tags = {
      owner        = "data-team"
      "aws-apn-id" = "ra-cx5zklve6vjbw"
      project      = "example"
    }
  }
}

resource "aws_sqs_queue" "q" {
  name = "q"
}

resource "aws_sqs_queue" "r" {
  name = "r"
  tags = { team = "x" }
}

resource "aws_sqs_queue" "reports" {
  name = "reports"
}

resource "aws_sqs_queue" "alerts" {
  name = "alerts"
}
