# Partial backend config — supply with:
#   terraform init -backend-config=backend.hcl
# First init on a machine that still holds the old local terraform.tfstate:
#   terraform init -backend-config=backend.hcl -migrate-state
terraform {
  backend "s3" {}
}
