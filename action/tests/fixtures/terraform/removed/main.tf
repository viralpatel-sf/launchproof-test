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
}
resource "aws_sqs_queue" "q" {
 name="q"
}
resource "aws_sqs_queue" "r" {
 name="r"
 tags={ team="x" }
}
