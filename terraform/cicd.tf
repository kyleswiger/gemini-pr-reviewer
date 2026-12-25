# -----------------------------------------------------------------------------
# Keyless CI/CD: GitHub Actions roles assumed via OIDC.
#
#   deploy — .github/workflows/deploy.yml. Runs `terraform plan` + `apply` of
#            this stack on every merge to main. Trusted ONLY for the `prod`
#            GitHub Environment, which requires the owner's approval, so a
#            push to main cannot reach AWS on its own and a pull_request or
#            branch-ref token is never accepted.
#   drift  — .github/workflows/drift.yml. Weekly read-only `terraform plan`
#            that fails when main and the live stack differ. Trusted only for
#            the `drift` environment (no reviewers, main only) so it does not
#            wait for an approval every week. It cannot write anything, not
#            even the state lock (the job plans with -lock=false).
#
# THESE ROLES CANNOT CHANGE THEMSELVES. Their IAM write grants cover only the
# Lambda execution role, and an explicit Deny covers their own roles. A change
# to this file therefore fails the CI apply with AccessDenied: the owner
# applies cicd.tf changes by hand (README "Deploying"), exactly like the
# one-time bootstrap. Both roles can still *read* themselves, because they
# live in this stack's state and every plan refreshes them.
#
# THE DEPLOY ROLE IS AS POWERFUL AS ANY POLICY IT WRITES. iam:PutRolePolicy on
# the execution role plus lambda:UpdateFunctionCode means a deploy can grant
# that role anything and run code as it. The control is the `prod` environment:
# a required reviewer (the owner) and main as the only deployment branch, so
# only reviewed, merged, approved code gets these credentials. The follow-up
# that would actually cap it is a permissions boundary on
# aws_iam_role.lambda_exec (lambda.tf), with PutRolePolicy conditioned on it.
#
# The execution role's existence and trust policy are NOT CI's: creating,
# deleting or re-trusting it is a by-hand apply like cicd.tf.
#
# No AWS account value is written here: ARNs are built from
# aws_caller_identity, and the state bucket follows the shared
# `kyleswiger-tfstate-<account id>` convention (must match backend.hcl).
# -----------------------------------------------------------------------------

variable "github_deploy_enabled" {
  description = "Create the GitHub Actions deploy/drift roles. Forks without a GitHub OIDC provider in their account set this to false."
  type        = bool
  default     = true
}

variable "github_repository" {
  description = "GitHub repository (owner/name) whose `prod` / `drift` environments may assume the CI roles."
  type        = string
  default     = "kyleswiger/gemini-pr-reviewer"
}

variable "github_repository_immutable" {
  description = <<-EOT
    The same repository in GitHub's immutable-ID subject form
    (owner@<owner id>/name@<repo id>). Newer repos mint OIDC `sub` claims in this
    form instead of owner/name; both are trusted, as exact strings. Re-read with
    `gh api repos/<owner>/<name> -q '"\(.owner.login)@\(.owner.id)/\(.name)@\(.id)"'`.
  EOT
  type        = string
  default     = "kyleswiger@5436172/gemini-pr-reviewer@1215315242"
}

variable "tf_state_key" {
  description = "State object key. Must match `key` in backend.hcl."
  type        = string
  default     = "gemini-pr-reviewer/terraform.tfstate"
}

variable "tf_lock_table" {
  description = "DynamoDB lock table. Must match `dynamodb_table` in backend.hcl."
  type        = string
  default     = "terraform-locks"
}

locals {
  cicd_count = var.github_deploy_enabled ? 1 : 0

  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region

  tf_state_bucket = "kyleswiger-tfstate-${local.account_id}"
  tf_state_prefix = dirname(var.tf_state_key)
  # The S3 backend keeps a checksum item next to the lock item; both are keyed
  # by "<bucket>/<key>". Plan reads the digest even with -lock=false.
  tf_lock_id   = "${local.tf_state_bucket}/${var.tf_state_key}"
  tf_digest_id = "${local.tf_state_bucket}/${var.tf_state_key}-md5"

  oidc_subject_prefixes = [
    "repo:${var.github_repository}",
    "repo:${var.github_repository_immutable}",
  ]

  # Everything this stack names. Built from var.project_name, not resource
  # references, so a replaced resource keeps the same grant.
  exec_role_arn      = "arn:aws:iam::${local.account_id}:role/${var.project_name}-lambda-exec"
  project_roles_arn  = "arn:aws:iam::${local.account_id}:role/${var.project_name}-*"
  function_arn       = "arn:aws:lambda:${local.region}:${local.account_id}:function:${var.project_name}"
  log_group_arn      = "arn:aws:logs:${local.region}:${local.account_id}:log-group:/aws/lambda/${var.project_name}"
  basic_exec_managed = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"

  ci_role_names = {
    deploy = "${var.project_name}-deploy-github-actions-role"
    drift  = "${var.project_name}-drift-github-actions-role"
  }
  ci_role_arns = [for n in values(local.ci_role_names) : "arn:aws:iam::${local.account_id}:role/${n}"]
}

module "ci_deploy" {
  count  = local.cicd_count
  source = "github.com/kyleswiger/aws-deployment-tooling//terraform-modules/github-oidc-role?ref=v1.2.1"

  name_prefix = "${var.project_name}-deploy"
  github_repo = var.github_repository
  # The account's GitHub OIDC provider already exists (owned by another
  # stack); a second one for the same issuer fails with EntityAlreadyExists.
  create_oidc_provider = false

  # A job that declares `environment: prod` gets `...:environment:prod` as its
  # sub, never a ref — so this is the only claim deploy.yml can present, and
  # GitHub only mints it after the environment's reviewer approves.
  subject_claims = [for p in local.oidc_subject_prefixes : "${p}:environment:prod"]

  tags = { Purpose = "deploy" }
}

module "ci_drift" {
  count  = local.cicd_count
  source = "github.com/kyleswiger/aws-deployment-tooling//terraform-modules/github-oidc-role?ref=v1.2.1"

  name_prefix          = "${var.project_name}-drift"
  github_repo          = var.github_repository
  create_oidc_provider = false
  subject_claims       = [for p in local.oidc_subject_prefixes : "${p}:environment:drift"]

  tags = { Purpose = "drift-check" }
}

# -----------------------------------------------------------------------------
# Policies. Attached out of module: policy_statements has no `condition`
# field, and the state, lock, PassRole and attach grants all need one.
# -----------------------------------------------------------------------------

# Read-only: everything `terraform plan` of this stack calls. Shared by both
# roles.
data "aws_iam_policy_document" "ci_plan" {
  statement {
    sid       = "ReadStateObject"
    actions   = ["s3:GetObject"]
    resources = ["arn:aws:s3:::${local.tf_state_bucket}/${var.tf_state_key}"]
  }

  # ListBucket only on this stack's prefix (and the workspace prefix init
  # lists) — the bucket holds every other stack's state too.
  statement {
    sid       = "ListOwnStateKeys"
    actions   = ["s3:ListBucket"]
    resources = ["arn:aws:s3:::${local.tf_state_bucket}"]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["${local.tf_state_prefix}/*", "env:/*"]
    }
  }

  statement {
    sid       = "ReadStateDigest"
    actions   = ["dynamodb:GetItem"]
    resources = ["arn:aws:dynamodb:${local.region}:${local.account_id}:table/${var.tf_lock_table}"]
    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = [local.tf_lock_id, local.tf_digest_id]
    }
  }

  # aws_iam_role / aws_iam_role_policy / aws_iam_role_policy_attachment
  # refresh: the execution role plus this file's own two roles.
  statement {
    sid = "ReadProjectRoles"
    actions = [
      "iam:GetRole",
      "iam:GetRolePolicy",
      "iam:ListAttachedRolePolicies",
      "iam:ListRolePolicies",
      "iam:ListRoleTags",
    ]
    resources = [local.project_roles_arn]
  }

  # data.aws_iam_openid_connect_provider (inside the module) looks the provider
  # up by URL: List, then Get on each candidate.
  statement {
    sid       = "FindOidcProvider"
    actions   = ["iam:GetOpenIDConnectProvider"]
    resources = ["arn:aws:iam::${local.account_id}:oidc-provider/*"]
  }

  # Not resource-scopable.
  statement {
    sid = "UnscopedReads"
    actions = [
      "iam:ListOpenIDConnectProviders",
      "logs:DescribeLogGroups",
    ]
    resources = ["*"]
  }

  # aws_lambda_function, _function_url, _permission, _event_invoke_config.
  statement {
    sid = "ReadFunction"
    actions = [
      "lambda:GetFunction",
      "lambda:GetFunctionCodeSigningConfig",
      "lambda:GetFunctionConfiguration",
      "lambda:GetFunctionEventInvokeConfig",
      "lambda:GetFunctionUrlConfig",
      "lambda:GetPolicy",
      "lambda:ListTags",
      "lambda:ListVersionsByFunction",
    ]
    resources = [local.function_arn, "${local.function_arn}:*"]
  }

  statement {
    sid       = "ReadLogGroup"
    actions   = ["logs:ListTagsForResource", "logs:ListTagsLogGroup"]
    resources = [local.log_group_arn, "${local.log_group_arn}:*"]
  }

  # No SSM grant: the stack only builds SSM ARNs for the execution role's
  # policy; it never reads a parameter.
}

# Write: what `terraform apply` of lambda.tf needs, scoped to the resources it
# names. Deploy role only.
data "aws_iam_policy_document" "ci_apply" {
  statement {
    sid       = "WriteStateObject"
    actions   = ["s3:PutObject"]
    resources = ["arn:aws:s3:::${local.tf_state_bucket}/${var.tf_state_key}"]
  }

  statement {
    sid       = "LockOwnState"
    actions   = ["dynamodb:PutItem", "dynamodb:DeleteItem"]
    resources = ["arn:aws:dynamodb:${local.region}:${local.account_id}:table/${var.tf_lock_table}"]
    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = [local.tf_lock_id, local.tf_digest_id]
    }
  }

  statement {
    sid = "ManageExecutionRole"
    # Inline policies, tags and description only (see the header: PutRolePolicy
    # is what makes this role as strong as the policy it writes). No
    # CreateRole/DeleteRole/UpdateAssumeRolePolicy: the role already exists
    # after the bootstrap apply.
    actions = [
      "iam:DeleteRolePolicy",
      "iam:PutRolePolicy",
      "iam:TagRole",
      "iam:UntagRole",
      "iam:UpdateRole",
      "iam:UpdateRoleDescription",
    ]
    resources = [local.exec_role_arn]
  }

  # aws_iam_role_policy_attachment.lambda_basic. Only that managed policy can
  # be attached; this does not bound the role (PutRolePolicy above can write
  # any inline policy), it only keeps the managed-policy path explicit.
  statement {
    sid       = "AttachBasicExecutionOnly"
    actions   = ["iam:AttachRolePolicy", "iam:DetachRolePolicy"]
    resources = [local.exec_role_arn]
    condition {
      test     = "ArnEquals"
      variable = "iam:PolicyARN"
      values   = [local.basic_exec_managed]
    }
  }

  statement {
    sid       = "PassExecutionRoleToLambda"
    actions   = ["iam:PassRole"]
    resources = [local.exec_role_arn]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["lambda.amazonaws.com"]
    }
  }

  statement {
    sid = "ManageFunction"
    actions = [
      "lambda:AddPermission",
      "lambda:CreateFunction",
      "lambda:CreateFunctionUrlConfig",
      "lambda:DeleteFunction",
      "lambda:DeleteFunctionEventInvokeConfig",
      "lambda:DeleteFunctionUrlConfig",
      # deploy.yml's liveness check (unsigned request -> 401). Adds no power:
      # this role can already replace the function's code.
      "lambda:InvokeFunction",
      "lambda:PutFunctionEventInvokeConfig",
      "lambda:RemovePermission",
      "lambda:TagResource",
      "lambda:UntagResource",
      "lambda:UpdateFunctionCode",
      "lambda:UpdateFunctionConfiguration",
      "lambda:UpdateFunctionEventInvokeConfig",
      "lambda:UpdateFunctionUrlConfig",
    ]
    resources = [local.function_arn, "${local.function_arn}:*"]
  }

  statement {
    sid = "ManageLogGroup"
    actions = [
      "logs:CreateLogGroup",
      "logs:DeleteLogGroup",
      "logs:DeleteRetentionPolicy",
      "logs:PutRetentionPolicy",
      "logs:TagLogGroup",
      "logs:TagResource",
      "logs:UntagLogGroup",
      "logs:UntagResource",
    ]
    resources = [local.log_group_arn, "${local.log_group_arn}:*"]
  }

  # Defence in depth: nothing above matches these ARNs, and Deny wins over any
  # Allow added later by mistake.
  statement {
    sid    = "NoSelfModification"
    effect = "Deny"
    actions = [
      "iam:AttachRolePolicy",
      "iam:DeleteRole",
      "iam:DeleteRolePermissionsBoundary",
      "iam:DeleteRolePolicy",
      "iam:DetachRolePolicy",
      "iam:PutRolePermissionsBoundary",
      "iam:PutRolePolicy",
      "iam:TagRole",
      "iam:UntagRole",
      "iam:UpdateAssumeRolePolicy",
      "iam:UpdateRole",
      "iam:UpdateRoleDescription",
    ]
    resources = local.ci_role_arns
  }
}

resource "aws_iam_role_policy" "ci_deploy_plan" {
  count  = local.cicd_count
  name   = "${var.project_name}-ci-plan"
  role   = module.ci_deploy[0].role_name
  policy = data.aws_iam_policy_document.ci_plan.json
}

resource "aws_iam_role_policy" "ci_deploy_apply" {
  count  = local.cicd_count
  name   = "${var.project_name}-ci-apply"
  role   = module.ci_deploy[0].role_name
  policy = data.aws_iam_policy_document.ci_apply.json
}

resource "aws_iam_role_policy" "ci_drift_plan" {
  count  = local.cicd_count
  name   = "${var.project_name}-ci-plan"
  role   = module.ci_drift[0].role_name
  policy = data.aws_iam_policy_document.ci_plan.json
}

# Sensitive: contains the account id, and CI logs are public.
output "ci_deploy_role_arn" {
  description = "Role for deploy.yml. Set as the AWS_DEPLOY_ROLE_ARN repository variable."
  value       = one(module.ci_deploy[*].role_arn)
  sensitive   = true
}

output "ci_drift_role_arn" {
  description = "Role for drift.yml. Set as the AWS_DRIFT_ROLE_ARN repository variable."
  value       = one(module.ci_drift[*].role_arn)
  sensitive   = true
}
