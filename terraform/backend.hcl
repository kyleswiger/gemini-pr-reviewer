# Remote state in the shared state bucket, same layout as the other repos.
# Locking uses the shared DynamoDB table: the pinned Terraform (1.9.6, CI and
# the existing state) predates S3-native locking (`use_lockfile`, 1.10+).
bucket         = "kyleswiger-tfstate-495407107865"
key            = "gemini-pr-reviewer/terraform.tfstate"
region         = "us-east-1"
dynamodb_table = "terraform-locks"
encrypt        = true
