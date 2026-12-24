terraform {
 required_providers {
 aws = { source = "hashicorp/aws" }
 }
}
provider "aws" {
 region="us-east-1"
 access_key="t"
 secret_key="t"
 skip_credentials_validation=true
 skip_requesting_account_id=true
 skip_metadata_api_check=true
 default_tags {
 tags = local.t
 }
}
provider "aws" {
 region="us-east-1"
 access_key="t"
 secret_key="t"
 skip_credentials_validation=true
 skip_requesting_account_id=true
 skip_metadata_api_check=true
 alias="plain"
}

locals {
 t = { owner = aws_sqs_queue.seed.arn }
}
resource "aws_sqs_queue" "seed" {
 name="seed"
 provider=aws.plain
}
resource "aws_sqs_queue" "q" {
 name="q"
}
module "m" {
 source="./m"
}
module "n" {
 source="./m"
 providers={ aws = aws.plain }
}
