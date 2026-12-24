# Generates the plan fixtures. Uses dummy credentials and never contacts AWS.
terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "default_tags" {
  type    = map(string)
  default = {}
}

variable "bucket_tags" {
  type    = map(string)
  default = null
}

provider "aws" {
  region                      = "us-east-1"
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_metadata_api_check     = true
  skip_requesting_account_id  = true
  skip_region_validation      = true

  default_tags {
    tags = var.default_tags
  }
}

resource "aws_s3_bucket" "data" {
  bucket = "launchproof-example-data"
  tags   = var.bucket_tags
}

resource "aws_sqs_queue" "jobs" {
  name = "launchproof-example-jobs"
}

# Has no tags argument at all.
resource "aws_sqs_queue_policy" "jobs" {
  queue_url = "https://sqs.us-east-1.amazonaws.com/111122223333/example"
  policy    = jsonencode({ Version = "2012-10-17", Statement = [] })
}

# One tag value is unknown until deploy.
resource "aws_sns_topic" "events" {
  name = "launchproof-example-events"
  tags = { queue = aws_sqs_queue.jobs.arn }
}

# Uses tag blocks and does not inherit default_tags.
resource "aws_autoscaling_group" "web" {
  name               = "launchproof-example-web"
  min_size           = 1
  max_size           = 1
  availability_zones = ["us-east-1a"]
  launch_configuration = "example"
  tag {
    key                 = "Name"
    value               = "web"
    propagate_at_launch = true
  }
}
